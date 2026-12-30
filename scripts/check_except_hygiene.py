"""Broad except hygiene gate — block silent or undocumented broad catches.

Complements the advisory PR judge (``scripts/except_audit.py``) with a
deterministic local and CI gate over runtime trees ``internal/`` and ``cmd/``.

Rules:
    E1  An unlogged, non-raising broad ``except`` (bare ``except:``,
        ``except Exception:``, ``except BaseException:``, or a tuple containing
        either) is banned unless documented with
        ``# audit-allow(ERR-NN): <reason>`` (or ``*``) on the handler or its
        ``try`` line, or listed in ``UNLOGGED_BROAD_ALLOW``. The same applies
        to ``contextlib.suppress(Exception)`` / ``suppress(BaseException)``.
    E2  Logged, non-raising, undocumented broad ``except`` handlers are
        ratcheted per file via ``BROAD_EXCEPT_BASELINE`` (default ``0`` for
        any unlisted file).

Documentation is scoped to one handler — a marker on one handler never
exempts another handler in the same function.

Run: ``python -m scripts.check_except_hygiene``
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("internal", "cmd")
ALLOW_RE = re.compile(
    r"#\s*audit-allow\((ERR-\d+|TEST-\d+|\*)\)\s*:\s*\S+(?:\s+\S+)+"
)
BROAD_NAMES = frozenset({"Exception", "BaseException"})
LOG_METHODS = frozenset(
    {"debug", "info", "warning", "error", "exception", "critical", "log"}
)

UNLOGGED_BROAD_ALLOW: dict[tuple[str, str], str] = {
    ("internal/llm/probes.py", "_probe_vertex_express_generate"): (
        "BYOK live probe returns structured ByokProbeResult(ok=False) on SDK/transport error"
    ),
    ("internal/llm/probes.py", "probe_chat_model_live"): (
        "BYOK live probe returns structured ByokProbeResult(ok=False) on provider error"
    ),
    ("internal/llm/probes.py", "_probe_dedicated_image"): (
        "BYOK image probe returns structured ByokProbeResult(ok=False) on HTTP/SSRF error"
    ),
    ("internal/llm/probes.py", "_probe_litellm_image"): (
        "BYOK image probe returns structured ByokProbeResult(ok=False) on provider error"
    ),
    ("internal/memory/database.py", "_register_pgvector"): (
        "pgvector extension may be absent on a fresh DB before migrate; retrieval falls back"
    ),
    ("internal/memory/document_ingest.py", "_parse_attachment"): (
        "delegates failure logging and status update to _mark_failed(db, attachment, exc)"
    ),
    ("internal/perception/question_graph/nodes.py", "_llm_compose_questions"): (
        "records parse_ok=False and compose_llm_failed via mark_last_call before returning []"
    ),
    ("cmd/api/routes/sessions.py", "_session_origin"): (
        "drops malformed legacy JSONB origin payload instead of breaking session serialization"
    ),
    ("cmd/api/routes/sessions.py", "_brief_from_state"): (
        "drops malformed legacy checkpoint brief payload instead of breaking session hydration"
    ),
}

BROAD_EXCEPT_BASELINE: dict[str, int] = {
    "cmd/api/routes/sessions.py": 3,
    "cmd/worker/main.py": 3,
    "internal/llm/probes.py": 2,
    "internal/llm/recorder.py": 2,
    "internal/llm/router/streaming.py": 1,
    "internal/mcp/tools.py": 1,
    "internal/media/gc.py": 1,
    "internal/media/migrate.py": 2,
    "internal/media/storage.py": 2,
    "internal/memory/embeddings.py": 2,
    "internal/memory/wake.py": 1,
    "internal/notify/invites.py": 1,
    "internal/notify/verification.py": 1,
    "internal/perception/live_questions.py": 3,
    "internal/perception/question_generator.py": 1,
    "internal/perception/question_graph/graph.py": 1,
    "internal/perception/question_graph/nodes.py": 2,
    "internal/perception/question_graph/runner.py": 2,
    "internal/session/draft_harness.py": 1,
    "internal/session/harness.py": 5,
    "internal/session/image_plan.py": 1,
    "internal/session/ingest.py": 2,
    "internal/session/leases.py": 3,
    "internal/session/nodes.py": 4,
    "internal/session/previews.py": 2,
    "internal/session/research_harness.py": 1,
    "internal/session/semantic_gate.py": 2,
    "internal/session/service/invoke.py": 2,
    "internal/session/service/park.py": 4,
    "internal/session/trace.py": 1,
}

_FuncNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    function: str
    rule: str
    message: str


def _is_broad_handler(node: ast.ExceptHandler) -> bool:
    if node.type is None:
        return True
    if isinstance(node.type, ast.Name):
        return node.type.id in BROAD_NAMES
    if isinstance(node.type, ast.Tuple):
        return any(
            isinstance(elt, ast.Name) and elt.id in BROAD_NAMES
            for elt in node.type.elts
        )
    return False


def _walk_own_scope(node: ast.AST) -> list[ast.AST]:
    found: list[ast.AST] = []
    stack: list[tuple[ast.AST, bool]] = [(node, True)]
    while stack:
        current, is_root = stack.pop()
        if not is_root and isinstance(
            current,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
        ):
            continue
        found.append(current)
        stack.extend((child, False) for child in ast.iter_child_nodes(current))
    return found


def _has_raise(handler: ast.ExceptHandler) -> bool:
    return any(
        isinstance(node, ast.Raise)
        for stmt in handler.body
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in _walk_own_scope(stmt)
    )


def _collect_imports(tree: ast.Module) -> dict[str, str]:
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                imports[local] = alias.name if alias.asname else alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return imports


def _dotted_name(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def _is_broad_suppress(call: ast.Call, imports: dict[str, str]) -> bool:
    raw = _dotted_name(call.func)
    if not raw:
        return False
    first, _, rest = raw.partition(".")
    target = imports.get(first, first)
    resolved = f"{target}.{rest}" if rest else target
    if resolved != "contextlib.suppress":
        return False
    return any(
        isinstance(arg, ast.Name) and arg.id in BROAD_NAMES for arg in call.args
    )


def _has_log_call(handler: ast.ExceptHandler) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in LOG_METHODS
        for stmt in handler.body
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in _walk_own_scope(stmt)
    )


def _range_has_allow(lines: list[str], start: int, end: int) -> bool:
    lo = max(1, start)
    hi = min(len(lines), end)
    return any(ALLOW_RE.search(lines[line - 1]) for line in range(lo, hi + 1))


def _comment_line_has_allow(lines: list[str], lineno: int) -> bool:
    current = lineno
    while 1 <= current <= len(lines):
        stripped = lines[current - 1].strip()
        if not stripped.startswith("#"):
            return False
        if ALLOW_RE.search(stripped):
            return True
        current -= 1
    return False


def _is_documented(
    node: ast.ExceptHandler | ast.With | ast.AsyncWith,
    lines: list[str],
    *,
    try_line: int | None = None,
) -> bool:
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    if _range_has_allow(lines, node.lineno, end):
        return True
    if _comment_line_has_allow(lines, node.lineno - 1):
        return True
    if try_line is None:
        return False
    return _comment_line_has_allow(lines, try_line - 1) or _range_has_allow(
        lines, try_line, try_line
    )


class _Collector(ast.NodeVisitor):
    def __init__(self, filename: str, lines: list[str], imports: dict[str, str]) -> None:
        self.filename = filename
        self.lines = lines
        self.imports = imports
        self.fn_stack: list[_FuncNode] = []
        self.try_stack: list[int] = []
        self.unlogged_findings: list[Finding] = []
        self.logged_handlers: list[tuple[int, str]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.fn_stack.append(node)
        self.generic_visit(node)
        self.fn_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.fn_stack.append(node)
        self.generic_visit(node)
        self.fn_stack.pop()

    def visit_Try(self, node: ast.Try) -> None:
        self.try_stack.append(node.lineno)
        self.generic_visit(node)
        self.try_stack.pop()

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self._check_handler(node)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        self._check_suppress(node)
        self.generic_visit(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._check_suppress(node)
        self.generic_visit(node)

    def _check_suppress(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            expr = item.context_expr
            if not isinstance(expr, ast.Call) or not _is_broad_suppress(
                expr, self.imports
            ):
                continue
            if _is_documented(node, self.lines):
                continue
            fn_name = self.fn_stack[-1].name if self.fn_stack else "<module>"
            self.unlogged_findings.append(
                Finding(
                    self.filename,
                    node.lineno,
                    fn_name,
                    "E1",
                    "unlogged broad contextlib.suppress without audit-allow — narrow "
                    "the exception type or document with "
                    "# audit-allow(ERR-0X): <reason>",
                )
            )

    def _check_handler(self, node: ast.ExceptHandler) -> None:
        if not _is_broad_handler(node) or _has_raise(node):
            return
        fn = self.fn_stack[-1] if self.fn_stack else None
        try_line = self.try_stack[-1] if self.try_stack else None
        if _is_documented(node, self.lines, try_line=try_line):
            return
        fn_name = fn.name if fn is not None else "<module>"
        if _has_log_call(node):
            self.logged_handlers.append((node.lineno, fn_name))
            return
        if (self.filename, fn_name) in UNLOGGED_BROAD_ALLOW:
            return
        self.unlogged_findings.append(
            Finding(
                self.filename,
                node.lineno,
                fn_name,
                "E1",
                "unlogged broad except without audit-allow — narrow the exception type, "
                "re-raise, or document with # audit-allow(ERR-0X): <reason>",
            )
        )


def check_source(source: str, filename: str) -> list[Finding]:
    tree = ast.parse(source, filename=filename)
    collector = _Collector(filename, source.splitlines(), _collect_imports(tree))
    collector.visit(tree)
    findings = list(collector.unlogged_findings)
    limit = BROAD_EXCEPT_BASELINE.get(filename, 0)
    count = len(collector.logged_handlers)
    if count > limit:
        findings.extend(
            Finding(
                filename,
                line,
                fn_name,
                "E2",
                f"undocumented broad except exceeds baseline ({count} > {limit}) — "
                "narrow the exception type, re-raise, or document with "
                "# audit-allow(ERR-0X): <reason>",
            )
            for line, fn_name in collector.logged_handlers[limit:]
        )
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
            print(
                f"{finding.file}:{finding.line}: [{finding.rule}] "
                f"{finding.function}: {finding.message}"
            )
        print(
            f"\nexcept hygiene: {len(findings)} finding(s) — narrow broad catches, "
            "re-raise, or document with # audit-allow(ERR-0X): <reason>."
        )
        return 1
    print(f"except hygiene ok — {len(files)} source file(s) checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
