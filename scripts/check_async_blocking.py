"""Async blocking-call gate — no sync/blocking calls on the event loop.

Two shipped fixes came from this class: ``embed_texts`` / product upload
parsing inside async routes and repos (b21a2bc), and the pytrends fetch
inside an async ingest (f7305c5). The git-conventions skill tells reviewers
to flag blocking sync calls in ``async def``; this check turns the rule into
a gate.

Rules:
    R1  A call inside an ``async def`` may not target a known blocking API:
        ``time.sleep``, ``requests.*``, sync ``httpx`` helpers, sync
        ``smtplib``, ``urllib.request.urlopen``, ``subprocess.*``,
        ``os.system`` / ``os.popen``, ``TrendReq``, or the repo's sync
        ONNX/parse helpers (``embed_texts``, ``embed_query``,
        ``parse_product_upload``).
    R2  The function argument handed to ``asyncio.to_thread`` /
        ``run_in_threadpool`` / ``anyio.to_thread.run_sync`` /
        ``loop.run_in_executor`` is offloaded and exempt.

Escape hatch: ``# async-blocking-allow: <reason>`` on the call line — a
bare marker with no reason does not suppress. Run:

    python -m scripts.check_async_blocking
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("cmd", "internal", "scripts")
ALLOW_MARKER = re.compile(r"#\s*async-blocking-allow:\s*\S")
SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
OFFLOAD_NAMES = frozenset(
    {"to_thread", "run_in_threadpool", "run_sync", "run_in_executor"}
)
DIRECT_BLOCKING = frozenset(
    {
        "embed_texts",
        "embed_query",
        "parse_product_upload",
        "urlopen",
        "TrendReq",
    }
)
ROOT_METHODS: dict[str, frozenset[str] | None] = {
    "requests": None,
    "httpx": frozenset(
        {
            "Client",
            "get",
            "post",
            "put",
            "patch",
            "delete",
            "head",
            "request",
            "stream",
        }
    ),
    "subprocess": frozenset({"run", "call", "check_call", "check_output", "Popen"}),
    "os": frozenset({"system", "popen"}),
    "smtplib": frozenset({"SMTP", "SMTP_SSL"}),
    "time": frozenset({"sleep"}),
}


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    function: str
    call: str
    message: str


def _dotted_name(node: ast.expr) -> tuple[str, ...]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return tuple(reversed(parts))


def _is_offload(name: tuple[str, ...]) -> bool:
    return bool(name) and name[-1] in OFFLOAD_NAMES


def _is_root_blocking(name: tuple[str, ...]) -> bool:
    if not name or name[0] not in ROOT_METHODS:
        return False
    methods = ROOT_METHODS[name[0]]
    return methods is None or (len(name) > 1 and name[-1] in methods)


def _is_blocking_call(name: tuple[str, ...]) -> bool:
    return (bool(name) and name[-1] in DIRECT_BLOCKING) or _is_root_blocking(name)


def _iter_in_scope(node: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, SCOPE_NODES):
            continue
        yield child
        yield from _iter_in_scope(child)


def _offload_function_arg(
    call: ast.Call, name: tuple[str, ...]
) -> ast.expr | None:
    index = 1 if name[-1] == "run_in_executor" else 0
    if index >= len(call.args):
        return None
    return call.args[index]


def _skipped_ids(call: ast.Call, name: tuple[str, ...]) -> set[int]:
    arg = _offload_function_arg(call, name)
    if arg is None or isinstance(arg, ast.Call):
        return set()
    return {id(inner) for inner in ast.walk(arg)}


def _scoped_calls(fn: ast.AsyncFunctionDef) -> list[ast.Call]:
    nodes = list(_iter_in_scope(fn))
    skipped: set[int] = set()
    calls: list[ast.Call] = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name = _dotted_name(node.func)
        if _is_offload(name):
            skipped |= _skipped_ids(node, name)
            continue
        calls.append(node)
    return [call for call in calls if id(call) not in skipped]


def _is_suppressed(call: ast.Call, lines: list[str]) -> bool:
    end = call.end_lineno if call.end_lineno is not None else call.lineno
    return any(
        ALLOW_MARKER.search(lines[line - 1]) for line in range(call.lineno, end + 1)
    )


def _check_async_fn(
    node: ast.AsyncFunctionDef, filename: str, lines: list[str]
) -> list[Finding]:
    findings: list[Finding] = []
    for call in _scoped_calls(node):
        name = _dotted_name(call.func)
        if not _is_blocking_call(name) or _is_suppressed(call, lines):
            continue
        display = ".".join(name)
        findings.append(
            Finding(
                filename,
                call.lineno,
                node.name,
                display,
                f"blocking call {display}() inside async {node.name} — offload with "
                "asyncio.to_thread / run_in_threadpool",
            )
        )
    return findings


def check_source(source: str, filename: str) -> list[Finding]:
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines()
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            findings.extend(_check_async_fn(node, filename, lines))
    return findings


def scope_files() -> list[Path]:
    files: list[Path] = []
    for dirname in SCAN_DIRS:
        files.extend(
            path
            for path in sorted((ROOT / dirname).rglob("*.py"))
            if "__pycache__" not in path.parts
        )
    return files


def main() -> int:
    files = scope_files()
    findings: list[Finding] = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        findings.extend(check_source(path.read_text(encoding="utf-8"), rel))

    if findings:
        for finding in sorted(findings, key=lambda f: (f.file, f.line)):
            print(f"{finding.file}:{finding.line}: {finding.function}: {finding.message}")
        print(
            f"\nasync blocking: {len(findings)} finding(s) — blocking calls must run "
            "off the event loop."
        )
        return 1
    print(f"async blocking ok — {len(files)} source file(s) checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
