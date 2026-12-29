"""Outbound HTTP gate — raw HTTP clients only in guarded helpers / trusted adapters.

User-supplied or external URLs go through ``guarded_request`` /
``guarded_knowledge_request`` (DNS pinning, private-IP denial, redirect
revalidation). ``c9a1eab`` fixed cross-origin redirect credentials inside the
knowledge helper; this gate stops the next outbound call from bypassing the
helpers with a raw client.

Rules (runtime trees ``internal/`` and ``cmd/``):
    R1  A call to a raw outbound HTTP API (``httpx.AsyncClient`` /
        ``httpx.Client`` / ``httpx.*`` send helpers, ``requests.*``,
        ``urllib.request.urlopen`` / ``Request`` / ``build_opener``,
        ``aiohttp.ClientSession``, ``http.client.HTTP(S)Connection``) is
        banned unless it sits inside an ``OUTBOUND_ALLOW`` trusted adapter
        with a recorded reason.
    R2  ``# outbound-http-allow: <reason>`` on the call line suppresses one
        call; a bare marker without a reason does not.
    R3  Passing ``follow_redirects=True`` on any call in ``internal/`` or
        ``cmd/`` is banned even inside ``OUTBOUND_ALLOW`` adapters unless the
        call line carries ``# outbound-http-allow: <reason>``.

Run: ``python -m scripts.check_outbound_http``
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("internal", "cmd")
ALLOW_MARKER = re.compile(r"#\s*outbound-http-allow:\s*\S")
HTTPX_RAW = frozenset(
    {
        "AsyncClient",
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
)
URLLIB_RAW = frozenset({"urlopen", "Request", "build_opener"})
HTTP_CLIENT_RAW = frozenset({"HTTPConnection", "HTTPSConnection"})
OUTBOUND_ALLOW: dict[tuple[str, str], str] = {
    ("internal/llm/ssrf.py", "guarded_request"): "guarded SSRF fetch helper implementation",
    ("internal/knowledge_sources/ssrf.py", "guarded_knowledge_request"): (
        "guarded SSRF fetch helper implementation"
    ),
    ("internal/llm/image_api.py", "compat_http"): (
        "env provider base URL is trusted config; org source uses guarded_request"
    ),
    ("internal/tools/publish.py", "_publish_instagram"): (
        "fixed Meta Graph API endpoint (ADR 0022)"
    ),
    ("internal/auth/meta_oauth.py", "_exchange_ig_user_token"): (
        "fixed Instagram/Meta Graph endpoints"
    ),
    ("internal/auth/meta_oauth.py", "redeem_relay_ticket"): (
        "operator-configured relay URL; signed one-time ticket"
    ),
    ("internal/perception/tavily.py", "search_tavily"): "fixed Tavily search endpoint",
    ("internal/memory/wake.py", "_kick_http"): (
        "operator-configured kick URLs; shared-secret header"
    ),
    ("internal/mcp/clients.py", "fetch_client_metadata"): (
        "dedicated CIMD validator: https-only, public-IP precheck, redirects refused, body capped"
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
class Imports:
    modules: dict[str, str]
    symbols: dict[str, str]


def _collect_imports(tree: ast.Module) -> Imports:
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
    return Imports(modules, symbols)


def _dotted_name(node: ast.expr) -> tuple[str, ...]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ()
    parts.append(node.id)
    return tuple(reversed(parts))


def _resolve(parts: tuple[str, ...], imports: Imports) -> tuple[str, ...]:
    if not parts:
        return ()
    target = imports.symbols.get(parts[0]) or imports.modules.get(parts[0])
    if target is None:
        return parts
    return (*target.split("."), *parts[1:])


def _is_httpx_raw(name: tuple[str, ...]) -> bool:
    return name[0] == "httpx" and len(name) >= 2 and name[1] in HTTPX_RAW


def _is_requests_raw(name: tuple[str, ...]) -> bool:
    return name[0] == "requests" and len(name) >= 2


def _is_urllib_raw(name: tuple[str, ...]) -> bool:
    return name[:2] == ("urllib", "request") and len(name) >= 3 and name[2] in URLLIB_RAW


def _is_other_raw(name: tuple[str, ...]) -> bool:
    if name[:2] == ("aiohttp", "ClientSession"):
        return True
    return name[:2] == ("http", "client") and len(name) >= 3 and name[2] in HTTP_CLIENT_RAW


def _is_raw_http_call(name: tuple[str, ...]) -> bool:
    if not name:
        return False
    return (
        _is_httpx_raw(name)
        or _is_requests_raw(name)
        or _is_urllib_raw(name)
        or _is_other_raw(name)
    )


def _is_suppressed(node: ast.Call, lines: list[str]) -> bool:
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return any(
        ALLOW_MARKER.search(lines[line - 1]) for line in range(node.lineno, end + 1)
    )


def _has_follow_redirects_true(node: ast.Call) -> bool:
    return any(
        kw.arg == "follow_redirects"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is True
        for kw in node.keywords
    )


class _Collector(ast.NodeVisitor):
    def __init__(self, filename: str, lines: list[str], imports: Imports) -> None:
        self.filename = filename
        self.lines = lines
        self.imports = imports
        self.stack: list[str] = []
        self.findings: list[Finding] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        self._check(node)
        self.generic_visit(node)

    def _check(self, node: ast.Call) -> None:
        raw = _dotted_name(node.func)
        function = self.stack[-1] if self.stack else "<module>"
        suppressed = _is_suppressed(node, self.lines)
        if _has_follow_redirects_true(node) and not suppressed:
            display = ".".join(raw) if raw else "<call>"
            self.findings.append(
                Finding(
                    self.filename,
                    node.lineno,
                    function,
                    display,
                    "follow_redirects=True bypasses redirect re-validation and credential "
                    "stripping — use guarded_request / guarded_knowledge_request or "
                    "follow_redirects=False",
                )
            )
        if not raw:
            return
        resolved = _resolve(raw, self.imports)
        if not _is_raw_http_call(resolved):
            return
        if (self.filename, function) in OUTBOUND_ALLOW or suppressed:
            return
        display = ".".join(raw)
        self.findings.append(
            Finding(
                self.filename,
                node.lineno,
                function,
                display,
                f"raw outbound HTTP call {display}() outside a guarded helper — use "
                "guarded_request / guarded_knowledge_request or add an OUTBOUND_ALLOW reason",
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
            f"\noutbound http: {len(findings)} finding(s) — raw HTTP clients must sit "
            "behind guarded helpers or an allowlisted trusted adapter."
        )
        return 1
    print(f"outbound http ok — {len(files)} source file(s) checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
