"""DB session I/O gate — ban external LLM/HTTP calls inside AsyncSession functions.

Holding an open SQLAlchemy ``AsyncSession`` transaction across slow external
LLM or HTTP calls pins a Postgres pool connection and risks lock contention.
Fetch external data before opening a DB session (or commit/close before the
external call).

Rules (runtime trees ``internal/`` and ``cmd/``):
    Any ``async def`` whose parameter annotations reference ``AsyncSession``
    must not call external LLM/HTTP I/O helpers (``IO_CALL_NAMES`` or raw
    ``httpx`` client/send calls) unless the function is listed in
    ``DB_SESSION_IO_ALLOW`` with a reason or the call line carries
    ``# db-session-io-allow: <reason>``.

Run: ``python -m scripts.check_db_session_io``
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("internal", "cmd")
ALLOW_MARKER = re.compile(r"#\s*db-session-io-allow:\s*\S")
ASYNC_SESSION_RE = re.compile(r"\bAsyncSession\b")

IO_CALL_NAMES = frozenset(
    {
        "complete_json",
        "complete_text",
        "astream_text",
        "generate_image",
        "guarded_request",
        "guarded_knowledge_request",
        "search_tavily",
        "fetch_feed",
        "fetch_hko_warnsum",
        "fetch_hko_swt",
        "fetch_hko_fnd",
        "fetch_td_traffic_xml",
        "fetch_1823_holidays_json",
        "compat_http",
        "publish_social_post",
    }
)

HTTPX_IO_CALLS = frozenset(
    {
        "AsyncClient",
        "Client",
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "request",
        "stream",
    }
)

DB_SESSION_IO_ALLOW: dict[tuple[str, str], str] = {
    ("internal/tools/publish.py", "execute_publish"): (
        "commits inflight receipt via _before_external_publish hook before Meta HTTP calls (fe059e3)"
    ),
}


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    function: str
    call: str
    message: str


@dataclass(frozen=True)
class _Imports:
    modules: dict[str, str]
    symbols: dict[str, str]


def _collect_imports(tree: ast.Module) -> _Imports:
    modules: dict[str, str] = {}
    symbols: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                bound = alias.name if alias.asname else alias.name.split(".")[0]
                modules[local] = bound
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                symbols[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return _Imports(modules, symbols)


def _dotted_name(node: ast.expr) -> tuple[str, ...]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ()
    parts.append(node.id)
    return tuple(reversed(parts))


def _resolve(parts: tuple[str, ...], imports: _Imports) -> tuple[str, ...]:
    if not parts:
        return ()
    target = imports.symbols.get(parts[0]) or imports.modules.get(parts[0])
    if target is None:
        return parts
    return (*target.split("."), *parts[1:])


def _annotation_references_async_session(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return False
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id == "AsyncSession":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "AsyncSession":
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and ASYNC_SESSION_RE.search(node.value)
        ):
            return True
    return False


def _takes_async_session(node: ast.AsyncFunctionDef) -> bool:
    params = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
    return any(_annotation_references_async_session(arg.annotation) for arg in params)


def _is_io_call(raw: tuple[str, ...], resolved: tuple[str, ...]) -> bool:
    if not raw:
        return False
    if raw[-1] in IO_CALL_NAMES or (resolved and resolved[-1] in IO_CALL_NAMES):
        return True
    return resolved[0] == "httpx" and len(resolved) >= 2 and resolved[1] in HTTPX_IO_CALLS


def _is_suppressed(node: ast.Call, lines: list[str]) -> bool:
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return any(
        ALLOW_MARKER.search(lines[line - 1]) for line in range(node.lineno, end + 1)
    )


class _Collector(ast.NodeVisitor):
    def __init__(self, filename: str, lines: list[str], imports: _Imports) -> None:
        self.filename = filename
        self.lines = lines
        self.imports = imports
        self.fn_stack: list[tuple[str, bool]] = []
        self.findings: list[Finding] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.fn_stack.append((node.name, False))
        self.generic_visit(node)
        self.fn_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.fn_stack.append((node.name, _takes_async_session(node)))
        self.generic_visit(node)
        self.fn_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        self._check(node)
        self.generic_visit(node)

    def _check(self, node: ast.Call) -> None:
        if not self.fn_stack:
            return
        function, has_db = self.fn_stack[-1]
        if not has_db:
            return
        raw = _dotted_name(node.func)
        resolved = _resolve(raw, self.imports)
        if not _is_io_call(raw, resolved):
            return
        if (self.filename, function) in DB_SESSION_IO_ALLOW or _is_suppressed(node, self.lines):
            return
        display = ".".join(raw)
        self.findings.append(
            Finding(
                self.filename,
                node.lineno,
                function,
                display,
                f"AsyncSession function calls external I/O {display}() — move external I/O "
                "outside the DB session or add DB_SESSION_IO_ALLOW / "
                "# db-session-io-allow: <reason>",
            )
        )


def check_source(source: str, filename: str) -> list[Finding]:
    tree = ast.parse(source, filename=filename)
    imports = _collect_imports(tree)
    collector = _Collector(filename, source.splitlines(), imports)
    collector.visit(tree)
    return collector.findings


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
            f"\ndb session io: {len(findings)} finding(s) — move external LLM/HTTP calls "
            "outside AsyncSession functions."
        )
        return 1
    print(f"db session io ok — {len(files)} source file(s) checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
