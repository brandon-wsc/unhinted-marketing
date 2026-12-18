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
    R2  handler carries a company scope (router prefix or path ``{company_id}``,
        a ``*company_id*`` parameter, or a request-body schema with
        ``company_id``) → ``require_company_access`` /
        ``require_company_settings_editor`` / ``user_has_org_access``
    R3  ``{attachment_id}`` route → ``user_has_org_access``
    R4  a public route (no user/platform guard) → ``enforce_*rate_limit``, or
        an explicit ``PUBLIC_ROUTES_ALLOW`` entry with a reason. Auth routes
        forgot the limiter twice (verify-email, OAuth authorize/token), so a
        new unauthenticated endpoint must make the choice consciously.

Platform-gated routes (``AdminUser`` / ``AdminRead`` / ``SuperAdmin``) are
exempt: they read across companies by design (ADR 0005) and gate on platform
level instead.

Run: ``python -m scripts.check_route_auth``
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROUTES_DIR = ROOT / "cmd" / "api" / "routes"
SCHEMAS_DIR = ROOT / "schemas"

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
AUTH_GUARDS = frozenset(
    {
        "get_current_user",
        "require_platform_level",
        "require_company_access",
        "require_company_settings_editor",
        "require_owned_session",
        "user_has_org_access",
    }
)
PUBLIC_ROUTES_ALLOW: dict[tuple[str, str], str] = {
    ("auth.py", "logout"): "clears the refresh cookie only; no credential issued",
    ("invites.py", "preview_company_invite"): (
        "read-only preview by bearer invite token; registration is rate-limited (ADR 0070)"
    ),
    ("knowledge_sources.py", "knowledge_source_oauth_callback"): (
        "CSRF/state-verified OAuth callback (ADR 0075)"
    ),
    ("mcp.py", "protected_resource_metadata"): "static OAuth discovery document",
    ("mcp.py", "authorization_server_metadata"): "static OAuth discovery document",
    ("media.py", "get_media"): "local-store media download (ADR 0024)",
    ("meta.py", "get_meta"): "static instance metadata",
    ("setup.py", "setup_status"): "pre-setup status probe; setup POST is rate-limited",
    ("social.py", "oauth_callback"): "OAuth state/CSRF-verified callback",
    ("social.py", "oauth_relay_finish"): "one-time relay ticket, state/CSRF-verified",
    ("social.py", "meta_deauthorize"): "HMAC-signed Meta callback (ADR 0033)",
    ("social.py", "meta_data_deletion"): "HMAC-signed Meta callback (ADR 0033)",
    ("social.py", "meta_data_deletion_status"): "confirmation-code lookup, no mutation",
    ("social.py", "meta_relay_event"): "relay-signed platform event (ADR 0033 §3)",
}


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    handler: str
    message: str


RouteFn = ast.AsyncFunctionDef | ast.FunctionDef


def _schema_company_models() -> frozenset[str]:
    names: set[str] = set()
    for path in SCHEMAS_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            has_company_id = any(
                isinstance(body, ast.AnnAssign)
                and isinstance(body.target, ast.Name)
                and body.target.id == "company_id"
                for body in node.body
            )
            if has_company_id:
                names.add(node.name)
    return frozenset(names)


COMPANY_BODY_MODELS = _schema_company_models()


def _router_prefixes(tree: ast.Module) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for node in tree.body:
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Call)
            and _call_name(node.value) == "APIRouter"
        ):
            continue
        prefix = ""
        for kw in node.value.keywords:
            if (
                kw.arg == "prefix"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                prefix = kw.value.value
        prefixes[node.targets[0].id] = prefix
    return prefixes


def _decorator_path(deco: ast.expr, prefixes: dict[str, str]) -> str | None:
    if not isinstance(deco, ast.Call) or not isinstance(deco.func, ast.Attribute):
        return None
    if deco.func.attr not in ROUTE_METHODS or not deco.args:
        return None
    first = deco.args[0]
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return None
    owner = deco.func.value
    prefix = prefixes.get(owner.id, "") if isinstance(owner, ast.Name) else ""
    return f"{prefix}{first.value}"


def _route_paths(fn: RouteFn, prefixes: dict[str, str]) -> list[str]:
    return [
        path
        for deco in fn.decorator_list
        if (path := _decorator_path(deco, prefixes)) is not None
    ]


def _params(fn: RouteFn) -> list[ast.arg]:
    return [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]


def _param_names(fn: RouteFn) -> set[str]:
    return {arg.arg for arg in _params(fn)}


def _platform_alias_names(tree: ast.Module) -> frozenset[str]:
    names: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if value is None or "require_platform_level" not in ast.unparse(value):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names.update(
            target.id for target in targets if isinstance(target, ast.Name)
        )
    return frozenset(names)


def _platform_gated(fn: RouteFn, aliases: frozenset[str]) -> bool:
    for arg in _params(fn):
        if arg.annotation is None:
            continue
        text = ast.unparse(arg.annotation)
        if "require_platform_level" in text or "AdminUser" in text:
            return True
        if any(re.search(rf"\b{re.escape(alias)}\b", text) for alias in aliases):
            return True
    return False


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _arg_names(arg: ast.expr) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(arg):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if name is not None:
                names.add(name)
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


def _check_session_rule(
    fn: RouteFn, filename: str, paths: list[str], reach: set[str]
) -> Finding | None:
    if not any("{session_id}" in path for path in paths) or reach & SESSION_GUARDS:
        return None
    return Finding(
        filename,
        fn.lineno,
        fn.name,
        f"route {paths[0]!r} takes {{session_id}} but does not reach require_owned_session "
        "— sessions must re-check live org membership (ADR 0010 §6)",
    )


def _takes_company_id(fn: RouteFn, paths: list[str]) -> bool:
    if any("{company_id}" in path for path in paths):
        return True
    if any("company_id" in name for name in _param_names(fn)):
        return True
    annotation = " ".join(
        ast.unparse(arg.annotation) for arg in _params(fn) if arg.annotation is not None
    )
    return any(
        re.search(rf"\b{re.escape(model)}\b", annotation) is not None
        for model in COMPANY_BODY_MODELS
    )


def _check_company_rule(
    fn: RouteFn, filename: str, paths: list[str], reach: set[str]
) -> Finding | None:
    if not _takes_company_id(fn, paths) or reach & COMPANY_GUARDS:
        return None
    return Finding(
        filename,
        fn.lineno,
        fn.name,
        f"route {paths[0]!r} takes company_id but does not reach require_company_access / "
        "require_company_settings_editor / user_has_org_access — company scope must "
        "re-check live membership (ADR 0010 §6)",
    )


def _check_attachment_rule(
    fn: RouteFn, filename: str, paths: list[str], reach: set[str]
) -> Finding | None:
    if not any("{attachment_id}" in path for path in paths) or reach & ATTACHMENT_GUARDS:
        return None
    return Finding(
        filename,
        fn.lineno,
        fn.name,
        f"route {paths[0]!r} takes {{attachment_id}} but does not reach "
        "user_has_org_access — attachment access must re-check live org "
        "membership (ADR 0010 §6)",
    )


def _is_rate_limited(reach: set[str]) -> bool:
    return any(
        name.startswith("enforce_") and name.endswith("_rate_limit")
        for name in reach
    )


def _check_public_rule(
    fn: RouteFn, filename: str, reach: set[str]
) -> Finding | None:
    if reach & AUTH_GUARDS or _is_rate_limited(reach):
        return None
    if (Path(filename).name, fn.name) in PUBLIC_ROUTES_ALLOW:
        return None
    return Finding(
        filename,
        fn.lineno,
        fn.name,
        f"route {fn.name!r} is public (no user/platform auth) and does not reach "
        "enforce_auth_rate_limit — rate-limit public endpoints or add it to "
        "PUBLIC_ROUTES_ALLOW with a reason",
    )


def check_source(source: str, filename: str) -> list[Finding]:
    tree = ast.parse(source, filename=filename)
    callees = _callees(tree)
    prefixes = _router_prefixes(tree)
    platform_aliases = _platform_alias_names(tree)
    findings: list[Finding] = []
    for node in tree.body:
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        paths = _route_paths(node, prefixes)
        if not paths:
            continue
        platform = _platform_gated(node, platform_aliases)
        reach = _reachable(node.name, callees)
        if platform:
            continue
        findings.extend(
            finding
            for finding in (
                _check_session_rule(node, filename, paths, reach),
                _check_company_rule(node, filename, paths, reach),
                _check_attachment_rule(node, filename, paths, reach),
                _check_public_rule(node, filename, reach),
            )
            if finding is not None
        )
    return findings


def check_guards(
    source: str, filename: str, expectations: dict[str, frozenset[str]]
) -> list[Finding]:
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
