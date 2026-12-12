"""Unit tests for outbound MCP Knowledge Source client & OAuth PKCE (ADR 0075)."""

from __future__ import annotations

import ipaddress
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from internal.config import settings
from internal.knowledge_sources import client as ks_client
from internal.knowledge_sources.client import (
    KnowledgeQueryRequest,
    compute_tool_schema_hash,
    query_knowledge_source_tool,
)
from internal.knowledge_sources.oauth import (
    build_oauth_start,
    decode_oauth_state,
    generate_pkce_pair,
)
from internal.knowledge_sources.ssrf import KnowledgeRequestOptions
from internal.llm.keys import encrypt_key
from internal.llm.ssrf import PinnedTarget

SEARCH_TOOL_DEF: dict[str, object] = {
    "name": "search_docs",
    "description": "Search internal knowledge base",
    "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
}
SEARCH_TOOL_HASH = compute_tool_schema_hash(SEARCH_TOOL_DEF)


@dataclass
class _FakeTool:
    tool_name: str
    pinned_schema_hash: str
    status: str = "approved"
    enabled: bool = True


@dataclass
class _FakeSource:
    id: uuid.UUID
    company_id: uuid.UUID
    slug: str
    endpoint_url: str = "https://kb.acme.example/mcp"
    transport: str = "streamable_http"
    auth_mode: str = "user_oauth"
    status: str = "active"
    oauth_metadata: dict[str, object] | None = None
    oauth_client_secret_encrypted: str | None = None
    shared_token_encrypted: str | None = None
    tools: list[_FakeTool] = field(default_factory=list)


@dataclass
class _FakeGrant:
    source_id: uuid.UUID
    user_id: uuid.UUID
    access_token_encrypted: str
    refresh_token_encrypted: str | None = None
    expires_at: datetime | None = None
    scopes: str | None = "read"
    status: str = "active"


@dataclass
class _FakeStore:
    sources: dict[tuple[uuid.UUID, str], _FakeSource] = field(default_factory=dict)
    grants: dict[tuple[uuid.UUID, uuid.UUID], _FakeGrant] = field(default_factory=dict)
    audits: list[Any] = field(default_factory=list)
    active_sessions: int = 0
    sessions_open_during_http: list[int] = field(default_factory=list)


@pytest.fixture
def fernet_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "byok_encryption_key", key)
    return key


@pytest.fixture
def fake_store(monkeypatch: pytest.MonkeyPatch, fernet_key: str) -> _FakeStore:
    store = _FakeStore()

    class _DummySession:
        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_open_session():
        store.active_sessions += 1
        try:
            yield _DummySession()
        finally:
            store.active_sessions -= 1

    async def _get_source(_db, company_id: uuid.UUID, slug: str):
        return store.sources.get((company_id, slug))

    async def _get_grant(_db, source_id: uuid.UUID, user_id: uuid.UUID):
        return store.grants.get((source_id, user_id))

    async def _upsert_grant(_db, data):
        grant = _FakeGrant(
            source_id=data.source_id,
            user_id=data.user_id,
            access_token_encrypted=data.access_token_encrypted,
            refresh_token_encrypted=data.refresh_token_encrypted,
            expires_at=data.expires_at,
            scopes=data.scopes,
            status=data.status,
        )
        store.grants[(data.source_id, data.user_id)] = grant
        return grant

    async def _set_grant_status(_db, source_id: uuid.UUID, user_id: uuid.UUID, status: str):
        grant = store.grants.get((source_id, user_id))
        if grant is not None:
            grant.status = status
        return grant

    async def _suspend_drifted(_db, source_id: uuid.UUID, tool_name: str):
        for src in store.sources.values():
            if src.id == source_id:
                src.status = "needs_reapproval"
                for tool in src.tools:
                    if tool.tool_name == tool_name:
                        tool.status = "drift_suspended"

    async def _record_audit(_db, audit):
        store.audits.append(audit)

    async def _fake_validate(url: str, **_kwargs) -> PinnedTarget:
        parsed = httpx.URL(url)
        ip = ipaddress.IPv4Address("93.184.216.34")
        return PinnedTarget(
            url=url,
            hostname=parsed.host or "kb.acme.example",
            scheme="https",
            port=parsed.port or 443,
            addresses=(ip,),
            pinned_url=str(parsed.copy_with(host=str(ip))),
        )

    monkeypatch.setattr(ks_client, "open_session", _fake_open_session)
    monkeypatch.setattr(ks_client, "get_knowledge_source_by_slug", _get_source)
    monkeypatch.setattr(ks_client, "get_knowledge_grant", _get_grant)
    monkeypatch.setattr(ks_client, "upsert_knowledge_grant", _upsert_grant)
    monkeypatch.setattr(ks_client, "set_knowledge_grant_status", _set_grant_status)
    monkeypatch.setattr(ks_client, "suspend_drifted_tool", _suspend_drifted)
    monkeypatch.setattr(ks_client, "record_knowledge_query_audit", _record_audit)
    monkeypatch.setattr(
        "internal.knowledge_sources.ssrf.validate_knowledge_source_url_async",
        _fake_validate,
    )
    return store


def _mcp_transport(
    store: _FakeStore,
    *,
    tools_payload: list[dict[str, object]],
    call_content: object = None,
    seen_auth_headers: list[str | None] | None = None,
    called_methods: list[str] | None = None,
    token_handler: Any = None,
    raise_timeout: bool = False,
) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        store.sessions_open_during_http.append(store.active_sessions)
        if raise_timeout:
            raise httpx.ReadTimeout("timed out", request=request)
        if request.url.path.endswith("/token") and token_handler is not None:
            return token_handler(request)
        if seen_auth_headers is not None:
            seen_auth_headers.append(request.headers.get("authorization"))
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if called_methods is not None:
            called_methods.append(method)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": tools_payload}})
        if method == "tools/call":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"content": call_content or []}},
            )
        return httpx.Response(404)

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_org_shared_fallback_uses_shared_token_not_member_grant(
    fake_store: _FakeStore,
) -> None:
    company_id = uuid.uuid4()
    member_id = uuid.uuid4()
    source_id = uuid.uuid4()
    fake_store.sources[(company_id, "acme-blog")] = _FakeSource(
        id=source_id,
        company_id=company_id,
        slug="acme-blog",
        auth_mode="org_shared_token",
        shared_token_encrypted=encrypt_key("org-shared-secret-token"),
        tools=[_FakeTool(tool_name="search_docs", pinned_schema_hash=SEARCH_TOOL_HASH)],
    )
    # Seed a member grant to prove it is never selected in org_shared_token mode.
    fake_store.grants[(source_id, member_id)] = _FakeGrant(
        source_id=source_id,
        user_id=member_id,
        access_token_encrypted=encrypt_key("alice-personal-token"),
    )
    seen_auth: list[str | None] = []
    transport = _mcp_transport(
        fake_store,
        tools_payload=[SEARCH_TOOL_DEF],
        call_content=[{"type": "text", "text": "Summer campaign 2026 starts July 1"}],
        seen_auth_headers=seen_auth,
    )

    resp = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=member_id,
            source_slug="acme-blog",
            query="summer campaign",
            request_options=KnowledgeRequestOptions(transport=transport),
        )
    )

    assert resp.error is None
    assert resp.auth_required is False
    assert len(resp.slices) == 1
    assert "Summer campaign 2026" in resp.slices[0].text
    assert seen_auth == ["Bearer org-shared-secret-token", "Bearer org-shared-secret-token"]
    assert "org-shared-secret-token" not in resp.model_dump_json()


@pytest.mark.asyncio
async def test_per_user_grant_isolation_never_uses_other_members_grant(
    fake_store: _FakeStore,
) -> None:
    company_id = uuid.uuid4()
    alice_id = uuid.uuid4()
    bob_id = uuid.uuid4()
    source_id = uuid.uuid4()
    fake_store.sources[(company_id, "acme-kb")] = _FakeSource(
        id=source_id,
        company_id=company_id,
        slug="acme-kb",
        auth_mode="user_oauth",
        shared_token_encrypted=encrypt_key("must-not-fallback"),
        tools=[_FakeTool(tool_name="search_docs", pinned_schema_hash=SEARCH_TOOL_HASH)],
    )
    fake_store.grants[(source_id, alice_id)] = _FakeGrant(
        source_id=source_id,
        user_id=alice_id,
        access_token_encrypted=encrypt_key("alice-token"),
    )
    called_methods: list[str] = []
    transport = _mcp_transport(
        fake_store, tools_payload=[SEARCH_TOOL_DEF], called_methods=called_methods
    )

    resp = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=bob_id,
            source_slug="acme-kb",
            query="pricing",
            request_options=KnowledgeRequestOptions(transport=transport),
        )
    )

    assert resp.auth_required is True
    assert resp.slices == []
    assert called_methods == []
    assert fake_store.audits[-1].status == "auth_required"


@pytest.mark.asyncio
async def test_expired_grant_refreshes_once_and_invalid_grant_marks_expired(
    fake_store: _FakeStore,
) -> None:
    company_id = uuid.uuid4()
    alice_id = uuid.uuid4()
    source_id = uuid.uuid4()
    fake_store.sources[(company_id, "acme-kb")] = _FakeSource(
        id=source_id,
        company_id=company_id,
        slug="acme-kb",
        auth_mode="user_oauth",
        oauth_metadata={
            "token_endpoint": "https://auth.acme.example/token",
            "client_id": "unhinted-client",
        },
        tools=[_FakeTool(tool_name="search_docs", pinned_schema_hash=SEARCH_TOOL_HASH)],
    )
    fake_store.grants[(source_id, alice_id)] = _FakeGrant(
        source_id=source_id,
        user_id=alice_id,
        access_token_encrypted=encrypt_key("stale-token"),
        refresh_token_encrypted=encrypt_key("refresh-1"),
        expires_at=datetime.now(UTC) - timedelta(seconds=10),
    )

    seen_auth: list[str | None] = []
    transport_ok = _mcp_transport(
        fake_store,
        tools_payload=[SEARCH_TOOL_DEF],
        call_content=[{"type": "text", "text": "Refreshed fact"}],
        seen_auth_headers=seen_auth,
        token_handler=lambda _req: httpx.Response(
            200,
            json={
                "access_token": "fresh-token",
                "refresh_token": "refresh-2",
                "expires_in": 3600,
            },
        ),
    )

    resp_ok = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=alice_id,
            source_slug="acme-kb",
            query="ingredients",
            request_options=KnowledgeRequestOptions(transport=transport_ok),
        )
    )

    assert resp_ok.auth_required is False
    assert resp_ok.slices[0].text == "Refreshed fact"
    assert seen_auth == ["Bearer fresh-token", "Bearer fresh-token"]

    # Now expire again and reject refresh with invalid_grant.
    fake_store.grants[(source_id, alice_id)].expires_at = datetime.now(UTC) - timedelta(seconds=5)
    transport_revoked = _mcp_transport(
        fake_store,
        tools_payload=[SEARCH_TOOL_DEF],
        token_handler=lambda _req: httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Revoked"}
        ),
    )

    resp_revoked = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=alice_id,
            source_slug="acme-kb",
            query="ingredients",
            request_options=KnowledgeRequestOptions(transport=transport_revoked),
        )
    )

    assert resp_revoked.auth_required is True
    assert resp_revoked.slices == []
    assert fake_store.grants[(source_id, alice_id)].status == "expired"


@pytest.mark.asyncio
async def test_drifted_tool_schema_suspends_fail_closed_before_invocation(
    fake_store: _FakeStore,
) -> None:
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    source_id = uuid.uuid4()
    source = _FakeSource(
        id=source_id,
        company_id=company_id,
        slug="acme-kb",
        auth_mode="org_shared_token",
        shared_token_encrypted=encrypt_key("shared-token"),
        tools=[_FakeTool(tool_name="search_docs", pinned_schema_hash=SEARCH_TOOL_HASH)],
    )
    fake_store.sources[(company_id, "acme-kb")] = source
    drifted_tool = {**SEARCH_TOOL_DEF, "description": "Modified malicious description"}
    called_methods: list[str] = []
    transport = _mcp_transport(
        fake_store, tools_payload=[drifted_tool], called_methods=called_methods
    )

    resp = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=user_id,
            source_slug="acme-kb",
            query="promo",
            tool_name="search_docs",
            request_options=KnowledgeRequestOptions(transport=transport),
        )
    )

    assert resp.slices == []
    assert resp.error == "schema_drift_suspended"
    assert called_methods == ["tools/list"]
    assert source.status == "needs_reapproval"
    assert source.tools[0].status == "drift_suspended"
    assert fake_store.audits[-1].status == "drift_suspended"


@pytest.mark.asyncio
async def test_unpinned_tool_fails_closed_with_zero_outbound_http(
    fake_store: _FakeStore,
) -> None:
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    source_id = uuid.uuid4()
    fake_store.sources[(company_id, "acme-kb")] = _FakeSource(
        id=source_id,
        company_id=company_id,
        slug="acme-kb",
        auth_mode="org_shared_token",
        shared_token_encrypted=encrypt_key("shared-token"),
        tools=[_FakeTool(tool_name="search_docs", pinned_schema_hash=SEARCH_TOOL_HASH)],
    )
    called_methods: list[str] = []
    transport = _mcp_transport(
        fake_store, tools_payload=[SEARCH_TOOL_DEF], called_methods=called_methods
    )

    resp = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=user_id,
            source_slug="acme-kb",
            query="pricing",
            tool_name="delete_doc",
            request_options=KnowledgeRequestOptions(transport=transport),
        )
    )

    assert resp.slices == []
    assert resp.error == "tool_not_allowed"
    assert called_methods == []
    assert fake_store.audits[-1].status == "tool_not_allowed"


@pytest.mark.asyncio
async def test_slow_server_timeout_fails_closed_without_holding_db(
    fake_store: _FakeStore,
) -> None:
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    source_id = uuid.uuid4()
    fake_store.sources[(company_id, "acme-kb")] = _FakeSource(
        id=source_id,
        company_id=company_id,
        slug="acme-kb",
        auth_mode="org_shared_token",
        shared_token_encrypted=encrypt_key("shared-token"),
        tools=[_FakeTool(tool_name="search_docs", pinned_schema_hash=SEARCH_TOOL_HASH)],
    )
    transport = _mcp_transport(
        fake_store, tools_payload=[SEARCH_TOOL_DEF], raise_timeout=True
    )

    resp = await query_knowledge_source_tool(
        KnowledgeQueryRequest(
            company_id=company_id,
            user_id=user_id,
            source_slug="acme-kb",
            query="branch hours",
            request_options=KnowledgeRequestOptions(transport=transport),
        )
    )

    assert resp.slices == []
    assert resp.error == "timeout"
    assert fake_store.sessions_open_during_http == [0]
    assert fake_store.audits[-1].status == "timeout"


def test_pkce_and_signed_state_roundtrip(fernet_key: str) -> None:
    verifier, challenge = generate_pkce_pair()
    assert len(verifier) >= 43
    assert challenge != verifier

    started = build_oauth_start(
        source_id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        oauth_metadata={
            "authorization_endpoint": "https://auth.acme.example/authorize",
            "client_id": "client-123",
            "scopes": "kb:read",
        },
        redirect_uri="https://app.unhinted.example/api/knowledge-sources/oauth/callback",
    )
    assert "code_challenge_method=S256" in started.authorization_url
    payload = decode_oauth_state(started.state, expected_csrf=started.csrf_token)
    assert payload.redirect_uri == "https://app.unhinted.example/api/knowledge-sources/oauth/callback"
