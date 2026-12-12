"""HTTP routes for outbound MCP Knowledge Sources and Knowledge Grants (ADR 0075)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from internal.auth.deps import get_current_user
from internal.auth.org import require_company_access, require_company_settings_editor
from internal.config import settings
from internal.knowledge_sources.client import (
    DiscoveredTool,
    KnowledgeClientError,
    KnowledgeTimeoutError,
    discover_knowledge_source,
    list_remote_tools,
)
from internal.knowledge_sources.oauth import (
    KNOWLEDGE_OAUTH_CSRF_COOKIE,
    KNOWLEDGE_OAUTH_STATE_TTL_SECONDS,
    KnowledgeOAuthError,
    TokenExchangeRequest,
    build_callback_url,
    build_oauth_start,
    decode_oauth_state,
    decrypt_optional_secret,
    exchange_oauth_code,
)
from internal.knowledge_sources.ssrf import validate_knowledge_source_url_async
from internal.llm.keys import ByokEncryptionError, encrypt_key, mask_key
from internal.llm.ssrf import UnsafeUrlError
from internal.memory.database import get_db, open_session
from internal.memory.models import KnowledgeGrant, KnowledgeSource, User
from internal.memory.repos.knowledge_sources import (
    KnowledgeGrantUpsert,
    NewKnowledgeSource,
    PinnedToolSpec,
    create_knowledge_source,
    delete_knowledge_grant,
    delete_knowledge_source,
    get_knowledge_source,
    get_knowledge_source_by_slug,
    list_knowledge_sources,
    list_user_knowledge_grants,
    set_knowledge_source_status,
    upsert_approved_tools,
    upsert_knowledge_grant,
)
from schemas.knowledge_sources import (
    KnowledgeGrantListResponse,
    KnowledgeGrantMemberStatus,
    KnowledgeGrantStatus,
    KnowledgeOAuthMetadata,
    KnowledgeOAuthStartResponse,
    KnowledgeSourceCreate,
    KnowledgeSourceDiscoverRequest,
    KnowledgeSourceDiscoverResponse,
    KnowledgeSourceListResponse,
    KnowledgeSourceReapproveRequest,
    KnowledgeSourceResponse,
    KnowledgeSourceToolPreview,
    KnowledgeSourceToolResponse,
    KnowledgeSourceUpdate,
)

router = APIRouter(prefix="/companies/{company_id}/knowledge-sources", tags=["knowledge-sources"])
oauth_callback_router = APIRouter(prefix="/knowledge-sources", tags=["knowledge-sources"])


def _encrypt_or_503(raw: str) -> str:
    try:
        return encrypt_key(raw)
    except ByokEncryptionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def _to_oauth_metadata(raw: dict[str, object] | None) -> KnowledgeOAuthMetadata | None:
    if not raw:
        return None
    return KnowledgeOAuthMetadata.model_validate(raw)


def _to_response(row: KnowledgeSource) -> KnowledgeSourceResponse:
    tools = [
        KnowledgeSourceToolResponse(
            id=tool.id,
            tool_name=tool.tool_name,
            pinned_schema_hash=tool.pinned_schema_hash,
            pinned_input_schema=dict(tool.pinned_input_schema or {}),
            pinned_output_schema=(
                dict(tool.pinned_output_schema)
                if tool.pinned_output_schema is not None
                else None
            ),
            enabled=tool.enabled,
            status=tool.status,
            approved_at=tool.approved_at,
        )
        for tool in sorted(row.tools, key=lambda t: t.tool_name)
    ]
    return KnowledgeSourceResponse(
        id=row.id,
        company_id=row.company_id,
        slug=row.slug,
        name=row.name,
        endpoint_url=row.endpoint_url,
        transport=row.transport,
        usage_hint=row.usage_hint,
        auth_mode=row.auth_mode,
        oauth_metadata=_to_oauth_metadata(row.oauth_metadata),
        has_oauth_client_secret=bool(row.oauth_client_secret_encrypted),
        has_shared_token=bool(row.shared_token_encrypted),
        shared_token_last4=row.shared_token_last4,
        status=row.status,
        tools=tools,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _merge_oauth_metadata(
    base: dict[str, object] | None,
    override: KnowledgeOAuthMetadata | None,
    client_id: str | None,
) -> dict[str, object] | None:
    merged: dict[str, object] = {}
    if base:
        merged.update(base)
    if override is not None:
        merged.update(override.model_dump(exclude_none=True))
    if client_id is not None and client_id.strip():
        merged["client_id"] = client_id.strip()
    return merged or None


def _validate_shared_token_create(body: KnowledgeSourceCreate) -> tuple[str | None, str | None]:
    if body.auth_mode != "org_shared_token":
        if body.shared_token and body.shared_token.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="shared_token can only be set when auth_mode is org_shared_token.",
            )
        return None, None
    token = (body.shared_token or "").strip()
    if not body.confirm_shared_scope:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="org_shared_token requires confirm_shared_scope=true.",
        )
    if not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="org_shared_token requires a non-empty shared_token.",
        )
    return _encrypt_or_503(token), mask_key(token)


def _clear_or_reject_shared_token(
    row: KnowledgeSource, body: KnowledgeSourceUpdate, *, supplying_token: bool
) -> None:
    if supplying_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="shared_token can only be set when auth_mode is org_shared_token.",
        )
    if row.auth_mode == "org_shared_token" and body.auth_mode == "user_oauth":
        row.shared_token_encrypted = None
        row.shared_token_last4 = None


def _apply_shared_token_update(row: KnowledgeSource, body: KnowledgeSourceUpdate) -> None:
    target_mode = body.auth_mode or row.auth_mode
    supplying_token = body.shared_token is not None and bool(body.shared_token.strip())
    if target_mode != "org_shared_token":
        _clear_or_reject_shared_token(row, body, supplying_token=supplying_token)
        return
    switching = body.auth_mode == "org_shared_token" and row.auth_mode != "org_shared_token"
    if not (switching or supplying_token):
        return
    if not body.confirm_shared_scope:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="org_shared_token requires confirm_shared_scope=true.",
        )
    if supplying_token:
        token = (body.shared_token or "").strip()
        row.shared_token_encrypted = _encrypt_or_503(token)
        row.shared_token_last4 = mask_key(token)
    elif not row.shared_token_encrypted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="org_shared_token requires a non-empty shared_token.",
        )


def _grant_member_status(
    source: KnowledgeSource, grant: KnowledgeGrant | None
) -> KnowledgeGrantMemberStatus:
    if source.auth_mode == "org_shared_token":
        return "org_shared"
    if grant is None:
        return "auth_required"
    if grant.status == "active":
        return "ready"
    return grant.status


@router.get("", response_model=KnowledgeSourceListResponse)
async def list_sources(
    company_id: Annotated[uuid.UUID, Depends(require_company_settings_editor)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> KnowledgeSourceListResponse:
    rows = await list_knowledge_sources(db, company_id)
    return KnowledgeSourceListResponse(items=[_to_response(row) for row in rows])


@router.post("/discover", response_model=KnowledgeSourceDiscoverResponse)
async def discover_source(
    _company_id: Annotated[uuid.UUID, Depends(require_company_settings_editor)],
    body: KnowledgeSourceDiscoverRequest,
) -> KnowledgeSourceDiscoverResponse:
    try:
        result = await discover_knowledge_source(
            body.endpoint_url,
            transport=body.transport,
            bearer_token=body.bearer_token,
        )
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except KnowledgeTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)
        ) from exc
    except KnowledgeClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return KnowledgeSourceDiscoverResponse(
        endpoint_url=result.endpoint_url,
        transport=result.transport,
        oauth_metadata=_to_oauth_metadata(result.oauth_metadata),
        tools=[
            KnowledgeSourceToolPreview(
                tool_name=t.name,
                description=t.description,
                input_schema=t.input_schema,
                output_schema=t.output_schema,
                schema_hash=t.schema_hash,
            )
            for t in result.tools
        ],
        auth_required=result.auth_required,
    )


@router.post("", response_model=KnowledgeSourceResponse, status_code=status.HTTP_201_CREATED)
async def create_source(
    company_id: Annotated[uuid.UUID, Depends(require_company_settings_editor)],
    user: Annotated[User, Depends(get_current_user)],
    body: KnowledgeSourceCreate,
) -> KnowledgeSourceResponse:
    try:
        await validate_knowledge_source_url_async(body.endpoint_url)
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    shared_encrypted, shared_last4 = _validate_shared_token_create(body)
    client_secret_enc = (
        _encrypt_or_503(body.oauth_client_secret.strip())
        if body.oauth_client_secret and body.oauth_client_secret.strip()
        else None
    )
    pinned = [
        PinnedToolSpec(
            tool_name=t.tool_name,
            pinned_schema_hash=t.pinned_schema_hash,
            pinned_input_schema=dict(t.pinned_input_schema),
            pinned_output_schema=(
                dict(t.pinned_output_schema) if t.pinned_output_schema is not None else None
            ),
            enabled=t.enabled,
        )
        for t in body.tools
    ]
    async with open_session() as db:
        if await get_knowledge_source_by_slug(db, company_id, body.slug) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Knowledge Source slug {body.slug!r} already exists.",
            )
        created = await create_knowledge_source(
            db,
            NewKnowledgeSource(
                company_id=company_id,
                slug=body.slug,
                name=body.name,
                endpoint_url=body.endpoint_url,
                transport=body.transport,
                usage_hint=body.usage_hint,
                auth_mode=body.auth_mode,
                oauth_metadata=_merge_oauth_metadata(
                    None, body.oauth_metadata, body.oauth_client_id
                ),
                oauth_client_secret_encrypted=client_secret_enc,
                shared_token_encrypted=shared_encrypted,
                shared_token_last4=shared_last4,
                created_by=user.id,
            ),
            tools=pinned,
        )
        await db.commit()
        reloaded = await get_knowledge_source(db, company_id, created.id)
        assert reloaded is not None
        return _to_response(reloaded)


def _apply_source_fields(row: KnowledgeSource, body: KnowledgeSourceUpdate) -> None:
    if body.name is not None:
        row.name = body.name.strip()
    if body.usage_hint is not None:
        row.usage_hint = body.usage_hint.strip()
    if body.status is not None:
        row.status = body.status
    if body.auth_mode is not None:
        row.auth_mode = body.auth_mode


def _apply_oauth_update(row: KnowledgeSource, body: KnowledgeSourceUpdate) -> None:
    if body.oauth_metadata is not None or body.oauth_client_id is not None:
        row.oauth_metadata = _merge_oauth_metadata(
            row.oauth_metadata, body.oauth_metadata, body.oauth_client_id
        )
    if body.oauth_client_secret is not None and body.oauth_client_secret.strip():
        row.oauth_client_secret_encrypted = _encrypt_or_503(body.oauth_client_secret.strip())


@router.patch("/{source_id}", response_model=KnowledgeSourceResponse)
async def update_source(
    company_id: Annotated[uuid.UUID, Depends(require_company_settings_editor)],
    source_id: uuid.UUID,
    body: KnowledgeSourceUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> KnowledgeSourceResponse:
    row = await get_knowledge_source(db, company_id, source_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
        )
    _apply_shared_token_update(row, body)
    _apply_source_fields(row, body)
    _apply_oauth_update(row, body)
    await db.commit()
    reloaded = await get_knowledge_source(db, company_id, source_id)
    assert reloaded is not None
    return _to_response(reloaded)


def _match_reapproved_tools(
    requested: list[str], live_tools: list[DiscoveredTool]
) -> list[PinnedToolSpec]:
    by_name = {tool.name: tool for tool in live_tools}
    missing = [name for name in requested if name not in by_name]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Remote MCP server did not advertise tools: {', '.join(missing)}",
        )
    specs: list[PinnedToolSpec] = []
    for name in dict.fromkeys(requested):
        tool = by_name[name]
        output = dict(tool.output_schema) if tool.output_schema is not None else None
        specs.append(
            PinnedToolSpec(
                tool_name=tool.name,
                pinned_schema_hash=tool.schema_hash,
                pinned_input_schema=dict(tool.input_schema),
                pinned_output_schema=output,
                enabled=True,
            )
        )
    return specs


async def _list_remote_tools_or_http(
    endpoint_url: str,
    transport: str,
    bearer: str | None,
) -> list[DiscoveredTool]:
    try:
        return await list_remote_tools(
            endpoint_url,
            transport="sse" if transport == "sse" else "streamable_http",
            bearer_token=bearer,
        )
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except KnowledgeTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)
        ) from exc
    except KnowledgeClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/{source_id}/reapprove-tools", response_model=KnowledgeSourceResponse)
async def reapprove_source_tools(
    company_id: Annotated[uuid.UUID, Depends(require_company_settings_editor)],
    user: Annotated[User, Depends(get_current_user)],
    source_id: uuid.UUID,
    body: KnowledgeSourceReapproveRequest,
) -> KnowledgeSourceResponse:
    async with open_session() as db:
        row = await get_knowledge_source(db, company_id, source_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
            )
        endpoint_url = row.endpoint_url
        transport = row.transport
        bearer = body.bearer_token or (
            decrypt_optional_secret(row.shared_token_encrypted)
            if row.auth_mode == "org_shared_token"
            else None
        )

    live_tools = await _list_remote_tools_or_http(endpoint_url, transport, bearer)
    pinned = _match_reapproved_tools(body.tool_names, live_tools)
    async with open_session() as db:
        row = await get_knowledge_source(db, company_id, source_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
            )
        await upsert_approved_tools(db, source_id, pinned, approved_by=user.id)
        reloaded = await get_knowledge_source(db, company_id, source_id)
        assert reloaded is not None
        if not any(t.status == "drift_suspended" for t in reloaded.tools):
            await set_knowledge_source_status(db, reloaded, "active")
        await db.commit()
        final = await get_knowledge_source(db, company_id, source_id)
        assert final is not None
        return _to_response(final)


@router.delete("/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_source(
    company_id: Annotated[uuid.UUID, Depends(require_company_settings_editor)],
    source_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    deleted = await delete_knowledge_source(db, company_id, source_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
        )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/grants", response_model=KnowledgeGrantListResponse)
async def list_grants(
    company_id: Annotated[uuid.UUID, Depends(require_company_access)],
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> KnowledgeGrantListResponse:
    sources = await list_knowledge_sources(db, company_id)
    grants = await list_user_knowledge_grants(db, company_id, user.id)
    grant_by_source = {g.source_id: g for g in grants}
    items = [
        KnowledgeGrantStatus(
            source_id=src.id,
            source_slug=src.slug,
            source_name=src.name,
            auth_mode=src.auth_mode,
            status=_grant_member_status(src, grant_by_source.get(src.id)),
            expires_at=(
                grant_by_source[src.id].expires_at if src.id in grant_by_source else None
            ),
            scopes=grant_by_source[src.id].scopes if src.id in grant_by_source else None,
        )
        for src in sources
        if src.status == "active"
    ]
    return KnowledgeGrantListResponse(items=items)


@router.post("/{source_id}/oauth/start", response_model=KnowledgeOAuthStartResponse)
async def start_source_oauth(
    company_id: Annotated[uuid.UUID, Depends(require_company_access)],
    user: Annotated[User, Depends(get_current_user)],
    source_id: uuid.UUID,
    request: Request,
    response: Response,
) -> KnowledgeOAuthStartResponse:
    async with open_session() as db:
        row = await get_knowledge_source(db, company_id, source_id)
        if row is None or row.status != "active":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
            )
        if row.auth_mode != "user_oauth":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Knowledge Source does not use user_oauth.",
            )
        oauth_metadata = dict(row.oauth_metadata) if row.oauth_metadata else None

    try:
        redirect_uri = build_callback_url(fallback_base_url=str(request.base_url))
        started = build_oauth_start(
            source_id=source_id,
            company_id=company_id,
            user_id=user.id,
            oauth_metadata=oauth_metadata,
            redirect_uri=redirect_uri,
        )
    except KnowledgeOAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message
        ) from exc

    response.set_cookie(
        key=KNOWLEDGE_OAUTH_CSRF_COOKIE,
        value=started.csrf_token,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite="lax",
        max_age=KNOWLEDGE_OAUTH_STATE_TTL_SECONDS,
        path="/api/knowledge-sources",
    )
    return KnowledgeOAuthStartResponse(authorization_url=started.authorization_url)


def _callback_redirect_target(slug: str) -> str:
    from internal.instance.config import get_snapshot

    base = (get_snapshot().web_base_url or "").strip().rstrip("/")
    return f"{base}/settings?ks_connected={slug}" if base else f"/settings?ks_connected={slug}"


@oauth_callback_router.get("/oauth/callback")
async def knowledge_source_oauth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
) -> RedirectResponse:
    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing OAuth code or state.",
        )
    csrf_cookie = request.cookies.get(KNOWLEDGE_OAUTH_CSRF_COOKIE) or ""
    try:
        payload = decode_oauth_state(state, expected_csrf=csrf_cookie)
    except KnowledgeOAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message
        ) from exc

    async with open_session() as db:
        row = await get_knowledge_source(db, payload.company_id, payload.source_id)
        if row is None or row.auth_mode != "user_oauth":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
            )
        meta = dict(row.oauth_metadata or {})
        slug = row.slug
        client_secret = decrypt_optional_secret(row.oauth_client_secret_encrypted)

    token_endpoint = meta.get("token_endpoint")
    client_id = meta.get("client_id")
    if not isinstance(token_endpoint, str) or not isinstance(client_id, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Knowledge Source OAuth metadata missing token_endpoint or client_id.",
        )
    resource = meta.get("resource")
    try:
        tokens = await exchange_oauth_code(
            TokenExchangeRequest(
                token_endpoint=token_endpoint,
                client_id=client_id,
                code=code,
                redirect_uri=payload.redirect_uri,
                code_verifier=payload.code_verifier,
                client_secret=client_secret,
                resource=resource if isinstance(resource, str) else None,
            )
        )
    except KnowledgeOAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message
        ) from exc

    async with open_session() as db:
        await upsert_knowledge_grant(
            db,
            KnowledgeGrantUpsert(
                source_id=payload.source_id,
                user_id=payload.user_id,
                access_token_encrypted=_encrypt_or_503(tokens.access_token),
                refresh_token_encrypted=(
                    _encrypt_or_503(tokens.refresh_token) if tokens.refresh_token else None
                ),
                expires_at=tokens.expires_at,
                scopes=tokens.scopes,
                status="active",
            ),
        )
        await db.commit()

    redirect = RedirectResponse(
        url=_callback_redirect_target(slug), status_code=status.HTTP_302_FOUND
    )
    redirect.delete_cookie(key=KNOWLEDGE_OAUTH_CSRF_COOKIE, path="/api/knowledge-sources")
    return redirect


@router.delete("/{source_id}/grant", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_grant(
    company_id: Annotated[uuid.UUID, Depends(require_company_access)],
    user: Annotated[User, Depends(get_current_user)],
    source_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    row = await get_knowledge_source(db, company_id, source_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge Source not found"
        )
    await delete_knowledge_grant(db, source_id, user.id)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
