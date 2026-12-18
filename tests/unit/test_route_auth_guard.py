"""Route auth check (scripts/check_route_auth.py) — ADR 0010 §6 live membership."""

from __future__ import annotations

from scripts.check_route_auth import (
    GUARD_EXPECTATIONS,
    ROOT,
    check_guards,
    check_source,
    route_files,
)

SESSION_NO_GUARD = '''
@router.get("/{session_id}")
async def get_session(session_id, user=Depends(get_current_user)):
    return {"ok": True}
'''

SESSION_VIA_HELPER = '''
async def _require_owned_session(db, session_id, user):
    return await require_owned_session(db, session_id, user.id)


@router.get("/{session_id}")
async def get_session(session_id, user=Depends(get_current_user)):
    await _require_owned_session(None, session_id, user)
'''

COMPANY_NO_GUARD = '''
@router.get("/{company_id}/products")
async def list_products(company_id, user=Depends(get_current_user)):
    return []
'''

COMPANY_WITH_ACCESS = '''
@router.get("/{company_id}/products")
async def list_products(company_id, user=Depends(get_current_user)):
    await require_company_access(company_id, user, None)
'''

COMPANY_PREFIX_NO_GUARD = '''
router = APIRouter(prefix="/companies/{company_id}/things")


@router.get("/list")
async def list_things(user=Depends(get_current_user)):
    return []
'''

COMPANY_ALIAS_NO_GUARD = '''
@router.get("/things")
async def list_things(_company_id, user=Depends(get_current_user)):
    return []
'''

COMPANY_BODY_NO_GUARD = '''
@router.post("/sessions")
async def create_session(body: CreateSessionRequest, user=Depends(get_current_user)):
    return {}
'''

PLAIN_BODY_ROUTE = '''
@router.post("/messages")
async def post_message(body: PlainRequest, user=Depends(get_current_user)):
    return {}
'''

ATTACHMENT_NO_GUARD = '''
@router.get("/{attachment_id}/download")
async def download_attachment(attachment_id, user=Depends(get_current_user)):
    return b""
'''

ADMIN_PLATFORM_ROUTE = '''
@router.get("/sessions/{session_id}/trace")
async def session_trace(session_id, _admin: AdminUser):
    return {}
'''

LEGACY_OWNED_SESSION_GUARD = '''
async def require_owned_session(db, session_id, user_id, *, company_id=None):
    session = await repos.get_session(db, session_id)
    if session is None or session.user_id != user_id:
        raise SessionAccessDeniedError()
    return session
'''


def test_repo_guards_pass():
    for rel, expectations in GUARD_EXPECTATIONS.items():
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert check_guards(source, rel, expectations) == []


def test_owned_session_guard_without_membership_is_flagged():
    findings = check_guards(
        LEGACY_OWNED_SESSION_GUARD,
        "internal/session/guards.py",
        {"require_owned_session": frozenset({"user_has_org_access"})},
    )
    assert len(findings) == 1
    assert "user_has_org_access" in findings[0].message


def test_repo_routes_pass():
    failures = []
    for path in route_files():
        rel = path.relative_to(ROOT).as_posix()
        findings = check_source(path.read_text(encoding="utf-8"), rel)
        failures.extend(f"{f.file}:{f.line} {f.handler}: {f.message}" for f in findings)
    assert failures == []


def test_session_route_without_guard_is_flagged():
    findings = check_source(SESSION_NO_GUARD, "synthetic.py")
    assert len(findings) == 1
    assert "require_owned_session" in findings[0].message
    assert findings[0].handler == "get_session"


def test_session_route_with_helper_guard_passes():
    assert check_source(SESSION_VIA_HELPER, "synthetic.py") == []


def test_company_route_without_membership_check_is_flagged():
    findings = check_source(COMPANY_NO_GUARD, "synthetic.py")
    assert len(findings) == 1
    assert "require_company_access" in findings[0].message


def test_company_route_with_access_dependency_passes():
    assert check_source(COMPANY_WITH_ACCESS, "synthetic.py") == []


def test_router_prefix_company_scope_is_flagged():
    findings = check_source(COMPANY_PREFIX_NO_GUARD, "synthetic.py")
    assert len(findings) == 1
    assert "require_company_access" in findings[0].message


def test_aliased_company_id_param_is_flagged():
    findings = check_source(COMPANY_ALIAS_NO_GUARD, "synthetic.py")
    assert len(findings) == 1
    assert "require_company_access" in findings[0].message


def test_body_schema_with_company_id_is_flagged():
    findings = check_source(COMPANY_BODY_NO_GUARD, "synthetic.py")
    assert len(findings) == 1
    assert "require_company_access" in findings[0].message


def test_body_schema_without_company_id_is_not_flagged():
    assert check_source(PLAIN_BODY_ROUTE, "synthetic.py") == []


def test_attachment_route_without_membership_check_is_flagged():
    findings = check_source(ATTACHMENT_NO_GUARD, "synthetic.py")
    assert len(findings) == 1
    assert "user_has_org_access" in findings[0].message


def test_platform_admin_route_is_exempt():
    assert check_source(ADMIN_PLATFORM_ROUTE, "synthetic.py") == []


PUBLIC_NO_RATE_LIMIT = '''
@router.post("/verify-email")
async def verify_email(body: VerifyEmailRequest, db=Depends(get_db)):
    return {}
'''

PUBLIC_RATE_LIMITED = '''
@router.post("/verify-email")
async def verify_email(request, db=Depends(get_db)):
    await enforce_auth_rate_limit(request, bucket="verify_email")
    return {}
'''

ALLOWLISTED_LOGOUT = '''
@router.post("/logout")
async def logout(db=Depends(get_db)):
    return {}
'''

PLATFORM_ALIAS_ROUTE = '''
AdminRead = Annotated[User, Depends(require_platform_level(PlatformLevel.ADMIN))]


@router.get("/instance/settings")
async def get_instance_settings(_admin: AdminRead, db=Depends(get_db)):
    return {}
'''


def test_public_route_without_rate_limit_is_flagged():
    findings = check_source(PUBLIC_NO_RATE_LIMIT, "synthetic.py")
    assert len(findings) == 1
    assert "enforce_auth_rate_limit" in findings[0].message


def test_public_route_with_rate_limit_passes():
    assert check_source(PUBLIC_RATE_LIMITED, "synthetic.py") == []


def test_allowlisted_public_route_passes():
    assert check_source(ALLOWLISTED_LOGOUT, "cmd/api/routes/auth.py") == []


def test_platform_alias_route_is_exempt_from_public_rule():
    assert check_source(PLATFORM_ALIAS_ROUTE, "synthetic.py") == []
