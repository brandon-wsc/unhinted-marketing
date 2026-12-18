"""Route auth check — id-scoped routes must reach a live membership check.

ADR 0010 §6 makes org membership a per-request check: removing a member cuts
their access on the next request. A route that authorizes by row ownership or
by a company id alone keeps serving a removed member. This gate walks
``cmd/api/routes/*.py`` and requires each id-scoped handler to reach the
matching guard, directly or through helpers in the same module:

    R0  the shared guards themselves keep the live check:
        ``require_owned_session`` and ``require_company_access`` reach
        ``user_has_org_access``; ``enforce_member_token_limit`` reads
        ``get_org_membership`` and denies with ``SessionAccessDeniedError``
    R1  ``{session_id}`` route → ``require_owned_session``
    R2  handler takes ``company_id`` (path or query param) →
        ``require_company_access`` / ``require_company_settings_editor`` /
        ``user_has_org_access``
    R3  ``{attachment_id}`` route → ``user_has_org_access``

Platform-gated routes (``AdminUser``) are exempt: they read across companies
by design (ADR 0005) and gate on platform level instead.

Run: ``python -m scripts.check_route_auth``
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROUTES_DIR = ROOT / "cmd" / "api" / "routes"

# R0: shared guards that must keep their live membership check.
GUARD_EXPECTATIONS: dict[str, dict[str, frozenset[str]]] = {
    "internal/session/guards.py": {
        "require_owned_session": frozenset({"user_has_org_access"}),
        "enforce_member_token_limit": frozenset(
            {"get_org_membership", "SessionAccessDeniedError"}
        ),
    },
    "internal/auth/org.py": {
        "require_company_access": frozenset({"user_has_org_access"}),
        "require_company_settings_editor": frozenset({"require_company_access"}),
    },
}
ROUTE_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "api_route", "head", "options"}
)

SESSION_GUARDS = frozenset({"require_owned_session"})
COMPANY_GUARDS = frozenset(
    {
        "require_company_access",
        "require_company_settings_editor",
        "user_has_org_access",
    }
)
ATTACHMENT_GUARDS = frozenset({"user_has_org_access"})


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    handler: str
    message: str


RouteFn = ast.AsyncFunctionDef | ast.FunctionDef


def _route_paths(fn: RouteFn) -> list[str]:
    paths: list[str] = []
    for deco in fn.decorator_list:
        if not isinstance(deco, ast.Call) or not isinstance(deco.func, ast.Attribute):
            continue
        if deco.func.attr not in ROUTE_METHODS or not deco.args:
            continue
        first = deco.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            paths.append(first.value)
    return paths


def _param_names(fn: RouteFn) -> set[str]:
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    return {arg.arg for arg in args}


def _platform_gated(fn: RouteFn) -> bool:
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    for arg in args:
        if arg.annotation is None:
            continue
        text = ast.unparse(arg.annotation)
        if "require_platform_level" in text or "AdminUser" in text:
            return True
    return False


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _arg_names(arg: ast.expr) -> set[str]:
    names = {node.id for node in ast.walk(arg) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(arg) if isinstance(node, ast.Attribute)}
    names |= {
        name
        for node in ast.walk(arg)
        if isinstance(node, ast.Call) and (name := _call_name(node)) is not None
    }
    return names


def _direct_callees(fn: RouteFn) -> set[str]:
    calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)]
    names = {name for call in calls if (name := _call_name(call)) is not None}
    for call in calls:
        if _call_name(call) == "Depends":
            for arg in call.args:
                names |= _arg_names(arg)
    return names


def _callees(tree: ast.Module) -> dict[str, set[str]]:
    """Direct callees per module-level function, including ``Depends(x)`` deps."""
    return {
        node.name: _direct_callees(node)
        for node in tree.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
    }


def _reachable(handler: str, callees: dict[str, set[str]]) -> set[str]:
    """Callees reachable from ``handler`` through same-module helpers."""
    seen: set[str] = set()
    stack = list(callees.get(handler, ()))
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in callees:
            stack.extend(callees[name])
    return seen


def _handler_finding(fn: RouteFn, filename: str, message: str) -> Finding:
    return Finding(filename, fn.lineno, fn.name, message)


def _check_session_rule(
    fn: RouteFn, filename: str, paths: list[str], reach: set[str]
) -> Finding | None:
    if not any("{session_id}" in path for path in paths) or reach & SESSION_GUARDS:
        return None
    return _handler_finding(
        fn,
        filename,
        f"route {paths[0]!r} takes {{session_id}} but does not reach require_owned_session "
        "— sessions must re-check live org membership (ADR 0010 §6)",
    )


def _check_company_rule(
    fn: RouteFn, filename: str, paths: list[str], reach: set[str]
) -> Finding | None:
    takes_company = "company_id" in _param_names(fn) or any(
        "{company_id}" in path for path in paths
    )
    if not takes_company or reach & COMPANY_GUARDS:
        return None
    return _handler_finding(
        fn,
        filename,
        f"route {paths[0]!r} takes company_id but does not reach require_company_access / "
        "require_company_settings_editor / user_has_org_access — company scope must "
        "re-check live membership (ADR 0010 §6)",
    )


def _check_attachment_rule(
    fn: RouteFn, filename: str, paths: list[str], reach: set[str]
) -> Finding | None:
    if not any("{attachment_id}" in path for path in paths) or reach & ATTACHMENT_GUARDS:
        return None
    return _handler_finding(
        fn,
        filename,
        f"route {paths[0]!r} takes {{attachment_id}} but does not reach "
        "user_has_org_access — attachment access must re-check live org "
        "membership (ADR 0010 §6)",
    )


def check_source(source: str, filename: str) -> list[Finding]:
    """Run the route auth rules over one route module's source."""
    tree = ast.parse(source, filename=filename)
    callees = _callees(tree)
    findings: list[Finding] = []
    for node in tree.body:
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        paths = _route_paths(node)
        if not paths or _platform_gated(node):
            continue
        reach = _reachable(node.name, callees)
        findings.extend(
            finding
            for finding in (
                _check_session_rule(node, filename, paths, reach),
                _check_company_rule(node, filename, paths, reach),
                _check_attachment_rule(node, filename, paths, reach),
            )
            if finding is not None
        )
    return findings


def check_guards(
    source: str, filename: str, expectations: dict[str, frozenset[str]]
) -> list[Finding]:
    """R0: every named shared guard reaches its required live-check symbols."""
    tree = ast.parse(source, filename=filename)
    callees = _callees(tree)
    lines = {
        node.name: node.lineno
        for node in tree.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
    }
    findings: list[Finding] = []
    for handler, required in expectations.items():
        missing = sorted(required - _reachable(handler, callees))
        if handler not in callees:
            findings.append(Finding(filename, 1, handler, "guard function is missing"))
        elif missing:
            findings.append(
                Finding(
                    filename,
                    lines[handler],
                    handler,
                    f"guard no longer reaches {', '.join(missing)} — live org-membership "
                    "check removed (ADR 0010 §6)",
                )
            )
    return findings


def route_files() -> list[Path]:
    return sorted(ROUTES_DIR.glob("*.py"))


def main() -> int:
    findings: list[Finding] = []
    files = route_files()
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        findings.extend(check_source(path.read_text(encoding="utf-8"), rel))
    for rel, expectations in GUARD_EXPECTATIONS.items():
        findings.extend(
            check_guards((ROOT / rel).read_text(encoding="utf-8"), rel, expectations)
        )

    if findings:
        for finding in sorted(findings, key=lambda f: (f.file, f.line)):
            print(f"{finding.file}:{finding.line}: {finding.handler}: {finding.message}")
        print(
            f"\nroute auth: {len(findings)} finding(s) — id-scoped routes must reach "
            "the live org-membership guard (ADR 0010 §6)."
        )
        return 1
    print(f"route auth ok — {len(files)} route file(s) checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
