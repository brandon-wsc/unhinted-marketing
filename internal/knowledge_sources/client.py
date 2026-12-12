"""Remote read-only MCP client for outbound Knowledge Sources (ADR 0075)."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from internal.knowledge_sources.normalizer import normalize_mcp_content
from internal.knowledge_sources.oauth import (
    TOKEN_REFRESH_MARGIN_SECONDS,
    KnowledgeOAuthError,
    TokenRefreshRequest,
    decrypt_optional_secret,
    discover_oauth_metadata,
    refresh_oauth_token,
)
from internal.knowledge_sources.ssrf import (
    KnowledgeRequestOptions,
    guarded_knowledge_request,
    validate_knowledge_source_url_async,
)
from internal.llm.keys import encrypt_key
from internal.llm.ssrf import UnsafeUrlError
from internal.memory.database import open_session
from internal.memory.repos.knowledge_sources import (
    KnowledgeGrantUpsert,
    KnowledgeQueryAuditInput,
    get_knowledge_grant,
    get_knowledge_source_by_slug,
    record_knowledge_query_audit,
    set_knowledge_grant_status,
    suspend_drifted_tool,
    upsert_knowledge_grant,
)
from schemas.tools import QueryKnowledgeSourceResponse

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from internal.memory.models import (
        KnowledgeQueryAuditStatus,
        KnowledgeSource,
        KnowledgeSourceAuthMode,
        KnowledgeSourceTool,
        KnowledgeSourceTransport,
    )

_MCP_ACCEPT_HEADER = "application/json, text/event-stream"


class KnowledgeClientError(Exception):
    """Generic remote MCP transport or protocol error."""


class KnowledgeUnauthorizedError(KnowledgeClientError):
    """Remote MCP server returned HTTP 401."""


class KnowledgeTimeoutError(KnowledgeClientError):
    """Remote MCP server exceeded the hard request timeout."""


@dataclass(frozen=True)
class DiscoveredTool:
    name: str
    description: str | None
    input_schema: dict[str, object]
    output_schema: dict[str, object] | None
    schema_hash: str


@dataclass(frozen=True)
class DiscoveryResult:
    endpoint_url: str
    transport: KnowledgeSourceTransport
    tools: list[DiscoveredTool]
    oauth_metadata: dict[str, object] | None
    auth_required: bool = False


@dataclass(frozen=True)
class KnowledgeQueryRequest:
    company_id: uuid.UUID
    user_id: uuid.UUID
    source_slug: str
    query: str
    tool_name: str | None = None
    session_id: uuid.UUID | None = None
    turn_id: uuid.UUID | None = None
    request_options: KnowledgeRequestOptions | None = None


@dataclass(frozen=True)
class _SourceSnapshot:
    source_id: uuid.UUID
    company_id: uuid.UUID
    slug: str
    endpoint_url: str
    transport: KnowledgeSourceTransport
    auth_mode: KnowledgeSourceAuthMode
    oauth_metadata: dict[str, object] | None
    oauth_client_secret: str | None
    tool_name: str
    pinned_schema_hash: str


@dataclass(frozen=True)
class _CredentialSnapshot:
    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    scopes: str | None = None


def compute_tool_schema_hash(tool: Mapping[str, object]) -> str:
    """Compute canonical SHA-256 hash of a tool's name, description, and schemas."""
    canonical = {
        "name": tool.get("name"),
        "description": tool.get("description"),
        "inputSchema": tool.get("inputSchema"),
        "outputSchema": tool.get("outputSchema", None),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_sse_data_line(line: str) -> dict[str, object] | None:
    if not line.startswith("data:"):
        return None
    raw = line[5:].strip()
    if not raw:
        return None
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return None
    if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
        return parsed
    return None


def _parse_sse_rpc_payload(text: str) -> dict[str, object]:
    matches = [_parse_sse_data_line(line) for line in text.splitlines()]
    valid = [obj for obj in matches if obj is not None]
    if not valid:
        msg = "SSE stream did not contain a JSON-RPC response."
        raise KnowledgeClientError(msg)
    return valid[-1]


def _decode_rpc_body(response: httpx.Response, body: bytes) -> dict[str, object]:
    content_type = response.headers.get("content-type", "").lower()
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = "Remote MCP response is not valid UTF-8."
        raise KnowledgeClientError(msg) from exc
    if "text/event-stream" in content_type:
        return _parse_sse_rpc_payload(text)
    try:
        parsed: object = json.loads(text)
    except ValueError as exc:
        msg = "Remote MCP response is not valid JSON."
        raise KnowledgeClientError(msg) from exc
    if not isinstance(parsed, dict):
        msg = "Remote MCP JSON-RPC payload must be an object."
        raise KnowledgeClientError(msg)
    return parsed


def _build_rpc_options(
    payload: dict[str, object],
    *,
    bearer_token: str | None,
    options: KnowledgeRequestOptions | None,
) -> KnowledgeRequestOptions:
    base = options or KnowledgeRequestOptions()
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": _MCP_ACCEPT_HEADER,
    }
    if base.headers:
        headers.update({str(k): str(v) for k, v in base.headers.items()})
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    return replace(base, headers=headers, json_body=payload, content=None)


def _extract_sse_endpoint_url(base_url: str, body: bytes) -> str:
    text = body.decode("utf-8", errors="replace")
    pending_endpoint = False
    for line in text.splitlines():
        if line.startswith("event:"):
            pending_endpoint = line[6:].strip() == "endpoint"
        elif pending_endpoint and line.startswith("data:"):
            raw = line[5:].strip()
            if raw:
                return str(httpx.URL(base_url).join(raw))
    msg = "SSE stream did not advertise a message endpoint."
    raise KnowledgeClientError(msg)


def _check_sse_handshake(response: httpx.Response, endpoint_url: str, body: bytes) -> str:
    if response.status_code == 401:
        msg = "Remote MCP server rejected credentials (401)."
        raise KnowledgeUnauthorizedError(msg)
    if response.status_code >= 400:
        msg = f"Remote MCP SSE endpoint returned HTTP {response.status_code}."
        raise KnowledgeClientError(msg)
    return _extract_sse_endpoint_url(endpoint_url, body)


async def _resolve_rpc_endpoint(
    endpoint_url: str,
    transport: KnowledgeSourceTransport,
    *,
    bearer_token: str | None,
    options: KnowledgeRequestOptions | None,
) -> str:
    if transport != "sse":
        return endpoint_url
    base = options or KnowledgeRequestOptions()
    headers = {"Accept": "text/event-stream"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    req_opts = replace(base, headers=headers, json_body=None, content=None)
    try:
        response, body, _ = await guarded_knowledge_request("GET", endpoint_url, options=req_opts)
    except (httpx.TimeoutException, TimeoutError) as exc:
        msg = "Remote MCP SSE handshake timed out."
        raise KnowledgeTimeoutError(msg) from exc
    except UnsafeUrlError:
        raise
    except httpx.HTTPError as exc:
        msg = "Remote MCP SSE handshake failed."
        raise KnowledgeClientError(msg) from exc
    return _check_sse_handshake(response, endpoint_url, body)


def _extract_rpc_result(
    response: httpx.Response, body: bytes, method: str
) -> dict[str, object]:
    if response.status_code == 401:
        msg = "Remote MCP server rejected credentials (401)."
        raise KnowledgeUnauthorizedError(msg)
    if response.status_code >= 400:
        msg = f"Remote MCP server returned HTTP {response.status_code}."
        raise KnowledgeClientError(msg)
    rpc = _decode_rpc_body(response, body)
    if "error" in rpc:
        msg = f"Remote MCP returned JSON-RPC error for {method}."
        raise KnowledgeClientError(msg)
    result = rpc.get("result")
    if not isinstance(result, dict):
        msg = f"Remote MCP returned non-object result for {method}."
        raise KnowledgeClientError(msg)
    return result


async def _rpc_call(
    endpoint_url: str,
    method: str,
    params: Mapping[str, object],
    *,
    bearer_token: str | None = None,
    options: KnowledgeRequestOptions | None = None,
) -> tuple[dict[str, object], bool]:
    payload: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": dict(params),
    }
    req_opts = _build_rpc_options(payload, bearer_token=bearer_token, options=options)
    try:
        response, body, truncated = await guarded_knowledge_request(
            "POST", endpoint_url, options=req_opts
        )
    except (httpx.TimeoutException, TimeoutError) as exc:
        msg = "Remote MCP request timed out."
        raise KnowledgeTimeoutError(msg) from exc
    except UnsafeUrlError:
        raise
    except httpx.HTTPError as exc:
        msg = "Remote MCP request failed."
        raise KnowledgeClientError(msg) from exc
    return _extract_rpc_result(response, body, method), truncated


def _parse_discovered_tool(raw: object) -> DiscoveredTool | None:
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    desc = raw.get("description")
    input_schema = raw.get("inputSchema")
    output_schema = raw.get("outputSchema")
    return DiscoveredTool(
        name=name.strip(),
        description=desc if isinstance(desc, str) else None,
        input_schema=dict(input_schema) if isinstance(input_schema, dict) else {},
        output_schema=dict(output_schema) if isinstance(output_schema, dict) else None,
        schema_hash=compute_tool_schema_hash(raw),
    )


async def list_remote_tools(
    endpoint_url: str,
    *,
    transport: KnowledgeSourceTransport = "streamable_http",
    bearer_token: str | None = None,
    options: KnowledgeRequestOptions | None = None,
) -> list[DiscoveredTool]:
    """Fetch remote MCP ``tools/list`` and compute canonical schema hashes."""
    rpc_url = await _resolve_rpc_endpoint(
        endpoint_url, transport, bearer_token=bearer_token, options=options
    )
    result, _ = await _rpc_call(
        rpc_url, "tools/list", {}, bearer_token=bearer_token, options=options
    )
    raw_tools = result.get("tools")
    if not isinstance(raw_tools, list):
        return []
    parsed = [_parse_discovered_tool(item) for item in raw_tools]
    return [tool for tool in parsed if tool is not None]


async def call_remote_tool(
    endpoint_url: str,
    tool_name: str,
    arguments: Mapping[str, object],
    *,
    bearer_token: str | None = None,
    options: KnowledgeRequestOptions | None = None,
) -> tuple[object, bool]:
    """Invoke a remote MCP tool via ``tools/call`` and return ``(content, truncated)``."""
    result, truncated = await _rpc_call(
        endpoint_url,
        "tools/call",
        {"name": tool_name, "arguments": dict(arguments)},
        bearer_token=bearer_token,
        options=options,
    )
    return result.get("content", result), truncated


async def discover_knowledge_source(
    endpoint_url: str,
    *,
    transport: KnowledgeSourceTransport = "streamable_http",
    bearer_token: str | None = None,
    options: KnowledgeRequestOptions | None = None,
) -> DiscoveryResult:
    """SSRF-checked probe of a Knowledge Source endpoint without persisting."""
    await validate_knowledge_source_url_async(
        endpoint_url,
        deployment_mode=options.deployment_mode if options else None,
        private_host_allowlist=options.private_host_allowlist if options else None,
    )
    oauth_meta = await discover_oauth_metadata(endpoint_url, options=options)
    auth_required = False
    try:
        tools = await list_remote_tools(
            endpoint_url, transport=transport, bearer_token=bearer_token, options=options
        )
    except KnowledgeUnauthorizedError:
        tools = []
        auth_required = True
    return DiscoveryResult(
        endpoint_url=endpoint_url,
        transport=transport,
        tools=tools,
        oauth_metadata=oauth_meta,
        auth_required=auth_required,
    )


def _select_approved_tool(
    tools: list[KnowledgeSourceTool], requested: str | None
) -> KnowledgeSourceTool | None:
    approved = [t for t in tools if t.status == "approved" and t.enabled]
    if requested is not None:
        return next((t for t in approved if t.tool_name == requested), None)
    return approved[0] if len(approved) == 1 else None


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _needs_refresh(expires_at: datetime | None) -> bool:
    aware = _as_utc(expires_at)
    if aware is None:
        return False
    return aware <= datetime.now(UTC) + timedelta(seconds=TOKEN_REFRESH_MARGIN_SECONDS)


def _is_expired(expires_at: datetime | None) -> bool:
    aware = _as_utc(expires_at)
    return aware is not None and aware <= datetime.now(UTC)


async def _write_audit(
    req: KnowledgeQueryRequest,
    snap: _SourceSnapshot,
    *,
    status: KnowledgeQueryAuditStatus,
    started_at: float,
    slice_count: int = 0,
) -> None:
    latency_ms = max(0, int((time.monotonic() - started_at) * 1000))
    async with open_session() as db:
        await record_knowledge_query_audit(
            db,
            KnowledgeQueryAuditInput(
                company_id=req.company_id,
                user_id=req.user_id,
                source_id=snap.source_id,
                tool_name=snap.tool_name,
                auth_mode=snap.auth_mode,
                status=status,
                session_id=req.session_id,
                turn_id=req.turn_id,
                slice_count=slice_count,
                latency_ms=latency_ms,
            ),
        )
        await db.commit()


async def _load_credentials(
    source: KnowledgeSource, user_id: uuid.UUID, db_session: AsyncSession
) -> _CredentialSnapshot | None:
    if source.auth_mode == "org_shared_token":
        token = decrypt_optional_secret(source.shared_token_encrypted)
        return _CredentialSnapshot(access_token=token) if token else None
    grant = await get_knowledge_grant(db_session, source.id, user_id)
    if grant is None or grant.status != "active":
        return None
    access = decrypt_optional_secret(grant.access_token_encrypted)
    if not access:
        return None
    return _CredentialSnapshot(
        access_token=access,
        refresh_token=decrypt_optional_secret(grant.refresh_token_encrypted),
        expires_at=_as_utc(grant.expires_at),
        scopes=grant.scopes,
    )


async def _load_phase_one(
    req: KnowledgeQueryRequest, started_at: float
) -> tuple[_SourceSnapshot | None, _CredentialSnapshot | None, QueryKnowledgeSourceResponse | None]:
    async with open_session() as db:
        source = await get_knowledge_source_by_slug(db, req.company_id, req.source_slug)
        if source is None or source.status != "active":
            return None, None, QueryKnowledgeSourceResponse(
                source_slug=req.source_slug, error="source_unavailable"
            )
        tool = _select_approved_tool(list(source.tools), req.tool_name)
        if tool is None:
            await record_knowledge_query_audit(
                db,
                KnowledgeQueryAuditInput(
                    company_id=req.company_id,
                    user_id=req.user_id,
                    source_id=source.id,
                    tool_name=req.tool_name or "",
                    auth_mode=source.auth_mode,
                    status="tool_not_allowed",
                    session_id=req.session_id,
                    turn_id=req.turn_id,
                    latency_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                ),
            )
            await db.commit()
            return None, None, QueryKnowledgeSourceResponse(
                source_slug=req.source_slug, error="tool_not_allowed"
            )
        creds = await _load_credentials(source, req.user_id, db)
        if creds is None:
            await record_knowledge_query_audit(
                db,
                KnowledgeQueryAuditInput(
                    company_id=req.company_id,
                    user_id=req.user_id,
                    source_id=source.id,
                    tool_name=tool.tool_name,
                    auth_mode=source.auth_mode,
                    status="auth_required",
                    session_id=req.session_id,
                    turn_id=req.turn_id,
                    latency_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                ),
            )
            await db.commit()
            return None, None, QueryKnowledgeSourceResponse(
                source_slug=req.source_slug, auth_required=True
            )
        snapshot = _SourceSnapshot(
            source_id=source.id,
            company_id=source.company_id,
            slug=source.slug,
            endpoint_url=source.endpoint_url,
            transport=source.transport,
            auth_mode=source.auth_mode,
            oauth_metadata=dict(source.oauth_metadata) if source.oauth_metadata else None,
            oauth_client_secret=decrypt_optional_secret(source.oauth_client_secret_encrypted),
            tool_name=tool.tool_name,
            pinned_schema_hash=tool.pinned_schema_hash,
        )
        return snapshot, creds, None


async def _mark_grant_expired(source_id: uuid.UUID, user_id: uuid.UUID) -> None:
    async with open_session() as db:
        await set_knowledge_grant_status(db, source_id, user_id, "expired")
        await db.commit()


async def _try_refresh_grant(
    snap: _SourceSnapshot,
    creds: _CredentialSnapshot,
    req: KnowledgeQueryRequest,
) -> _CredentialSnapshot | None:
    if snap.auth_mode != "user_oauth" or not creds.refresh_token or not snap.oauth_metadata:
        return None
    token_ep = snap.oauth_metadata.get("token_endpoint")
    client_id = snap.oauth_metadata.get("client_id")
    if not isinstance(token_ep, str) or not isinstance(client_id, str):
        return None
    resource = snap.oauth_metadata.get("resource")
    try:
        refreshed = await refresh_oauth_token(
            TokenRefreshRequest(
                token_endpoint=token_ep,
                client_id=client_id,
                refresh_token=creds.refresh_token,
                client_secret=snap.oauth_client_secret,
                resource=resource if isinstance(resource, str) else None,
            ),
            options=req.request_options,
        )
    except KnowledgeOAuthError as exc:
        if exc.code == "invalid_grant":
            await _mark_grant_expired(snap.source_id, req.user_id)
            return None
        if exc.code == "ssrf_blocked":
            raise UnsafeUrlError(exc.message) from exc
        raise KnowledgeClientError(exc.message) from exc
    next_refresh = refreshed.refresh_token or creds.refresh_token
    async with open_session() as db:
        await upsert_knowledge_grant(
            db,
            KnowledgeGrantUpsert(
                source_id=snap.source_id,
                user_id=req.user_id,
                access_token_encrypted=encrypt_key(refreshed.access_token),
                refresh_token_encrypted=encrypt_key(next_refresh) if next_refresh else None,
                expires_at=refreshed.expires_at,
                scopes=refreshed.scopes or creds.scopes,
                status="active",
            ),
        )
        await db.commit()
    return _CredentialSnapshot(
        access_token=refreshed.access_token,
        refresh_token=next_refresh,
        expires_at=refreshed.expires_at,
        scopes=refreshed.scopes or creds.scopes,
    )


async def _prepare_active_credentials(
    snap: _SourceSnapshot,
    creds: _CredentialSnapshot,
    req: KnowledgeQueryRequest,
) -> tuple[_CredentialSnapshot | None, bool]:
    if snap.auth_mode != "user_oauth" or not _needs_refresh(creds.expires_at):
        return creds, False
    if creds.refresh_token:
        refreshed = await _try_refresh_grant(snap, creds, req)
        return refreshed, True
    if _is_expired(creds.expires_at):
        await _mark_grant_expired(snap.source_id, req.user_id)
        return None, True
    return creds, False


async def _fetch_live_tools_with_retry(
    snap: _SourceSnapshot,
    creds: _CredentialSnapshot,
    req: KnowledgeQueryRequest,
    *,
    already_refreshed: bool,
) -> tuple[list[DiscoveredTool], _CredentialSnapshot, bool]:
    try:
        tools = await list_remote_tools(
            snap.endpoint_url,
            transport=snap.transport,
            bearer_token=creds.access_token,
            options=req.request_options,
        )
    except KnowledgeUnauthorizedError:
        if already_refreshed or snap.auth_mode != "user_oauth":
            raise
        refreshed = await _try_refresh_grant(snap, creds, req)
        if refreshed is None:
            raise
        tools = await list_remote_tools(
            snap.endpoint_url,
            transport=snap.transport,
            bearer_token=refreshed.access_token,
            options=req.request_options,
        )
        return tools, refreshed, True
    return tools, creds, already_refreshed


async def _call_tool_with_retry(
    snap: _SourceSnapshot,
    creds: _CredentialSnapshot,
    req: KnowledgeQueryRequest,
    *,
    already_refreshed: bool,
) -> tuple[object, bool]:
    async def _invoke(token: str) -> tuple[object, bool]:
        rpc_url = await _resolve_rpc_endpoint(
            snap.endpoint_url, snap.transport, bearer_token=token, options=req.request_options
        )
        return await call_remote_tool(
            rpc_url,
            snap.tool_name,
            {"query": req.query},
            bearer_token=token,
            options=req.request_options,
        )

    try:
        return await _invoke(creds.access_token)
    except KnowledgeUnauthorizedError:
        if already_refreshed or snap.auth_mode != "user_oauth":
            raise
        refreshed = await _try_refresh_grant(snap, creds, req)
        if refreshed is None:
            raise
        return await _invoke(refreshed.access_token)


async def _handle_drift(
    snap: _SourceSnapshot, req: KnowledgeQueryRequest, started_at: float
) -> QueryKnowledgeSourceResponse:
    async with open_session() as db:
        await suspend_drifted_tool(db, snap.source_id, snap.tool_name)
        await record_knowledge_query_audit(
            db,
            KnowledgeQueryAuditInput(
                company_id=req.company_id,
                user_id=req.user_id,
                source_id=snap.source_id,
                tool_name=snap.tool_name,
                auth_mode=snap.auth_mode,
                status="drift_suspended",
                session_id=req.session_id,
                turn_id=req.turn_id,
                latency_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            ),
        )
        await db.commit()
    return QueryKnowledgeSourceResponse(
        source_slug=snap.slug, error="schema_drift_suspended"
    )


async def _execute_remote_query(
    snap: _SourceSnapshot,
    creds: _CredentialSnapshot,
    req: KnowledgeQueryRequest,
    *,
    already_refreshed: bool,
    started_at: float,
) -> QueryKnowledgeSourceResponse:
    live_tools, active_creds, did_refresh = await _fetch_live_tools_with_retry(
        snap, creds, req, already_refreshed=already_refreshed
    )
    live = next((t for t in live_tools if t.name == snap.tool_name), None)
    if live is None or live.schema_hash != snap.pinned_schema_hash:
        return await _handle_drift(snap, req, started_at)
    content, truncated = await _call_tool_with_retry(
        snap, active_creds, req, already_refreshed=did_refresh
    )
    response = normalize_mcp_content(
        content,
        source_slug=snap.slug,
        tool_name=snap.tool_name,
        input_truncated=truncated,
    )
    await _write_audit(
        req,
        snap,
        status="ok",
        slice_count=len(response.slices),
        started_at=started_at,
    )
    return response


async def _run_with_error_mapping(
    snap: _SourceSnapshot,
    active_creds: _CredentialSnapshot,
    req: KnowledgeQueryRequest,
    *,
    already_refreshed: bool,
    started_at: float,
) -> QueryKnowledgeSourceResponse:
    try:
        return await _execute_remote_query(
            snap, active_creds, req, already_refreshed=already_refreshed, started_at=started_at
        )
    except KnowledgeUnauthorizedError:
        if snap.auth_mode == "user_oauth":
            await _mark_grant_expired(snap.source_id, req.user_id)
        await _write_audit(req, snap, status="auth_required", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, auth_required=True)
    except KnowledgeTimeoutError:
        await _write_audit(req, snap, status="timeout", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, error="timeout")
    except UnsafeUrlError:
        await _write_audit(req, snap, status="ssrf_blocked", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, error="ssrf_blocked")
    except KnowledgeClientError:
        await _write_audit(req, snap, status="error", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, error="client_error")


async def query_knowledge_source_tool(
    req: KnowledgeQueryRequest,
) -> QueryKnowledgeSourceResponse:
    """Execute one fail-closed, SSRF-guarded, schema-pinned Knowledge Source query."""
    started_at = time.monotonic()
    snap, creds, early = await _load_phase_one(req, started_at)
    if early is not None or snap is None or creds is None:
        return early or QueryKnowledgeSourceResponse(
            source_slug=req.source_slug, error="source_unavailable"
        )

    try:
        active_creds, refreshed = await _prepare_active_credentials(snap, creds, req)
    except UnsafeUrlError:
        await _write_audit(req, snap, status="ssrf_blocked", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, error="ssrf_blocked")
    except KnowledgeClientError:
        await _write_audit(req, snap, status="error", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, error="client_error")
    if active_creds is None:
        await _write_audit(req, snap, status="auth_required", started_at=started_at)
        return QueryKnowledgeSourceResponse(source_slug=snap.slug, auth_required=True)

    return await _run_with_error_mapping(
        snap, active_creds, req, already_refreshed=refreshed, started_at=started_at
    )


__all__ = [
    "DiscoveredTool",
    "DiscoveryResult",
    "KnowledgeClientError",
    "KnowledgeQueryRequest",
    "KnowledgeTimeoutError",
    "KnowledgeUnauthorizedError",
    "call_remote_tool",
    "compute_tool_schema_hash",
    "discover_knowledge_source",
    "list_remote_tools",
    "query_knowledge_source_tool",
]
