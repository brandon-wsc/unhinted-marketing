import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth.deps import get_current_user
from internal.auth.invites import hash_invite_token, normalize_invite_email
from internal.auth.rate_limit import enforce_auth_rate_limit
from internal.auth.service import (
    AuthError,
    change_password,
    get_user_with_memberships,
    issue_user_session,
    login_user,
    logout_user,
    refresh_session,
    register_cloud_user,
    register_user,
    update_display_name,
    verify_user_password,
)
from internal.auth.verification import consume_verification_token, resend_verification
from internal.config import settings
from internal.memory import repos
from internal.memory.database import get_db
from internal.memory.models import User
from internal.notify.verification import deliver_verification_email
from schemas.auth import (
    AlreadyVerifiedResponse,
    ChangePasswordRequest,
    LoginRequest,
    MessageResponse,
    OrganizationSummary,
    RegisterPendingResponse,
    RegisterRequest,
    ResendVerificationRequest,
    TokenResponse,
    UserResponse,
    UserUpdate,
    VerifyEmailRequest,
    VerifyPasswordRequest,
)
from schemas.mcp import ConnectedApp, MintedPersonalToken, MintPersonalTokenRequest

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE = "refresh_token"
# Cookie Path must match the mounted auth routes (ADR 0006).
REFRESH_COOKIE_PATH = "/api/auth"


def _user_response(user: User) -> UserResponse:
    orgs = [
        OrganizationSummary(
            id=m.organization.id,
            name=m.organization.name,
            slug=m.organization.slug,
            role=m.role,
        )
        for m in user.memberships
    ]
    return UserResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        platform_level=user.platform_level,
        created_at=user.created_at,
        organizations=orgs,
    )


def _set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE,
        value=token,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite=settings.refresh_cookie_samesite,
        max_age=settings.jwt_refresh_expire_days * 86400,
        path=REFRESH_COOKIE_PATH,
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(key=REFRESH_COOKIE, path=REFRESH_COOKIE_PATH)


def _token_response(
    user: User, access_token: str, refresh_token: str, response: Response
) -> TokenResponse:
    _set_refresh_cookie(response, refresh_token)
    return TokenResponse(
        access_token=access_token,
        expires_in=settings.jwt_access_expire_minutes * 60,
        user=_user_response(user),
    )


async def _invite_allows_registration(db: AsyncSession, token: str | None, email: str) -> bool:
    """ADR 0026 — on-prem register requires a pending invite for this email."""
    if not token:
        return False
    invite = await repos.get_org_invite_by_token_hash(db, hash_invite_token(token))
    if not invite or invite.revoked_at or invite.accepted_at:
        return False
    if invite.expires_at < datetime.now(UTC):
        return False
    return normalize_invite_email(email) == invite.email


async def _reject_onprem_without_invite(db: AsyncSession, body: RegisterRequest) -> None:
    if settings.deployment_mode != "onprem":
        return
    instance = await repos.get_instance_settings(db)
    if instance is None or instance.setup_completed_at is None:
        raise HTTPException(status_code=403, detail="setup_required")
    if not await _invite_allows_registration(db, body.invite_token, body.email):
        raise HTTPException(status_code=403, detail="invite_required")


async def _register_pending_cloud(
    db: AsyncSession,
    body: RegisterRequest,
    response: Response,
    background_tasks: BackgroundTasks,
) -> RegisterPendingResponse | None:
    if settings.deployment_mode != "cloud":
        return None
    try:
        user, raw_token = await register_cloud_user(
            db,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
            organization_name=body.organization_name,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if raw_token is not None:
        next_path = f"/invite/{body.invite_token}" if body.invite_token else None
        background_tasks.add_task(
            deliver_verification_email,
            to_email=user.email,
            raw_token=raw_token,
            next_path=next_path,
        )
    response.status_code = 202
    return RegisterPendingResponse(status="pending_verification", email=user.email)


@router.post(
    "/register",
    status_code=201,
    response_model=None,
    responses={
        201: {"model": TokenResponse},
        202: {"model": RegisterPendingResponse},
    },
)
async def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse | RegisterPendingResponse:
    await enforce_auth_rate_limit(request, bucket="register")
    await _reject_onprem_without_invite(db, body)
    pending = await _register_pending_cloud(db, body, response, background_tasks)
    if pending is not None:
        return pending

    try:
        user, access, refresh = await register_user(
            db,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
            organization_name=body.organization_name,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    user = await get_user_with_memberships(db, user.id)
    if user is None:
        raise HTTPException(status_code=500, detail="user_load_failed")
    return _token_response(user, access, refresh, response)


@router.post("/verify-email", response_model=TokenResponse | AlreadyVerifiedResponse)
async def verify_email(
    body: VerifyEmailRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse | AlreadyVerifiedResponse:
    await enforce_auth_rate_limit(request, bucket="verify_email")
    result = await consume_verification_token(db, raw_token=body.token)
    if result == "expired":
        raise HTTPException(status_code=400, detail="verification_token_expired")
    if result == "invalid":
        raise HTTPException(status_code=400, detail="verification_token_invalid")
    if result == "already_verified":
        return AlreadyVerifiedResponse(status="already_verified")

    _, user = result
    access, refresh = await issue_user_session(db, user)
    await db.commit()
    loaded = await get_user_with_memberships(db, user.id)
    if loaded is None:
        raise HTTPException(status_code=500, detail="user_load_failed")
    return _token_response(loaded, access, refresh, response)


@router.post("/verify-email/resend", response_model=MessageResponse)
async def resend_verify_email(
    body: ResendVerificationRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MessageResponse:
    await enforce_auth_rate_limit(request, bucket="resend_verification")
    result = await resend_verification(
        db,
        email=str(body.email) if body.email is not None else None,
        raw_token=body.token,
    )
    if result is not None:
        user, raw_token = result
        background_tasks.add_task(
            deliver_verification_email,
            to_email=user.email,
            raw_token=raw_token,
        )
    return MessageResponse(message="ok")


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    await enforce_auth_rate_limit(request, bucket="login")
    try:
        user, access, refresh = await login_user(db, email=body.email, password=body.password)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    user = await get_user_with_memberships(db, user.id)
    if user is None:
        raise HTTPException(status_code=500, detail="user_load_failed")
    return _token_response(user, access, refresh, response)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    await enforce_auth_rate_limit(request, bucket="refresh")
    raw = request.cookies.get(REFRESH_COOKIE)
    if not raw:
        raise HTTPException(status_code=401, detail="Refresh token missing")
    try:
        user, access, new_refresh = await refresh_session(db, raw_refresh_token=raw)
    except AuthError as exc:
        _clear_refresh_cookie(response)
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    user = await get_user_with_memberships(db, user.id)
    if user is None:
        raise HTTPException(status_code=500, detail="user_load_failed")
    return _token_response(user, access, new_refresh, response)


@router.post("/logout", response_model=MessageResponse)
async def logout(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MessageResponse:
    raw = request.cookies.get(REFRESH_COOKIE)
    if raw:
        await logout_user(db, raw_refresh_token=raw)
    _clear_refresh_cookie(response)
    return MessageResponse(message="Logged out")


@router.get("/me", response_model=UserResponse)
async def me(user: Annotated[User, Depends(get_current_user)]) -> UserResponse:
    return _user_response(user)


@router.patch("/me", response_model=UserResponse)
async def patch_me(
    body: UserUpdate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    """ADR 0046 — self-service display-name update; email stays immutable."""
    try:
        await update_display_name(db, user, body.display_name)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return _user_response(user)


@router.post("/me/verify-password", response_model=MessageResponse)
async def verify_me_password(
    body: VerifyPasswordRequest,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
) -> MessageResponse:
    """ADR 0055 — step 1: confirm the current password before unlocking step 2."""
    await enforce_auth_rate_limit(request, bucket="verify_password")
    try:
        verify_user_password(user, body.password)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return MessageResponse(message="ok")


@router.post("/me/password", response_model=MessageResponse)
async def change_me_password(
    body: ChangePasswordRequest,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MessageResponse:
    """ADR 0055 — step 2: the server re-checks current_password before saving."""
    await enforce_auth_rate_limit(request, bucket="change_password")
    try:
        await change_password(
            db, user, current_password=body.current_password, new_password=body.new_password
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return MessageResponse(message="Password changed")


def _connected_app(grant, pat=None) -> ConnectedApp:
    return ConnectedApp(
        id=grant.id,
        client_id=grant.client_id,
        client_name=grant.client_name,
        company_id=grant.company_id,
        scopes=list(grant.scopes or []),
        created_at=grant.created_at,
        last_used_at=grant.last_used_at,
        kind="pat" if pat is not None else "oauth",
        token_prefix=pat.token_prefix if pat is not None else None,
        expires_at=pat.expires_at if pat is not None else None,
    )


@router.get("/me/connected-apps")
async def list_connected_apps(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[ConnectedApp]:
    """ADR 0051 §4 — non-revoked MCP grants for the /account page."""
    from internal.mcp import grants as grant_repo
    from internal.mcp import personal_tokens

    grants = await grant_repo.list_connected_apps(db, user.id)
    pats = await personal_tokens.list_pats(db, user.id)
    return [_connected_app(g, pats.get(g.id)) for g in grants]


@router.post("/me/mcp-tokens", status_code=201)
async def mint_mcp_token(
    body: MintPersonalTokenRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MintedPersonalToken:
    """ADR 0056 — self-issued static bearer for headless MCP clients."""
    from internal.mcp import oauth, personal_tokens

    if not await repos.user_has_org_access(db, user.id, body.company_id):
        raise HTTPException(status_code=403, detail="Not a member of this company")
    try:
        scopes = oauth.merge_consent_scopes(list(oauth.DEFAULT_SCOPES), body.extra_scopes)
    except oauth.OAuthError as exc:
        raise HTTPException(status_code=400, detail=exc.description) from exc
    expires_at = (
        datetime.now(UTC) + timedelta(days=body.expires_in_days)
        if body.expires_in_days is not None
        else None
    )
    try:
        grant, row, token = await personal_tokens.mint_pat(
            db,
            user_id=user.id,
            company_id=body.company_id,
            name=body.name,
            scopes=scopes,
            expires_at=expires_at,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return MintedPersonalToken(token=token, app=_connected_app(grant, row))


@router.delete("/me/connected-apps/{grant_id}", status_code=204)
async def revoke_connected_app(
    grant_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Revoke the grant; the next MCP call with its tokens is refused."""
    from internal.mcp import grants as grant_repo

    if not await grant_repo.revoke_grant(db, user_id=user.id, grant_id=grant_id):
        raise HTTPException(status_code=404, detail="Connected app not found")
    await db.commit()
