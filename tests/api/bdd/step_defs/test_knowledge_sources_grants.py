"""Step defs for features/knowledge_sources_grants.feature (ADR 0075)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from cmd.api.routes import knowledge_sources as ks_routes
from internal.knowledge_sources.oauth import KnowledgeTokenResponse
from internal.llm.keys import decrypt_key
from internal.memory.database import open_session
from internal.memory.models import KnowledgeSourceAuthMode
from internal.memory.repos.knowledge_sources import (
    NewKnowledgeSource,
    create_knowledge_source,
    get_knowledge_grant,
)
from tests.api.helpers import auth_header, join_org, register_user

scenarios("../features/knowledge_sources_grants.feature")

RAW_ACCESS_TOKEN = "live-provider-access-token-secret-999"
RAW_REFRESH_TOKEN = "live-provider-refresh-token-secret-888"


@given(
    parsers.parse(
        'company "{company_slug}" has an active Knowledge Source "{slug}" with auth_mode "{auth_mode}"'
    )
)
def company_has_active_source(api, bdd_ctx, company_slug: str, slug: str, auth_mode: str) -> None:
    owner = api.run(
        register_user(api.client, email=f"owner-{company_slug}-{uuid.uuid4().hex[:6]}@example.com")
    )
    company_id = uuid.UUID(owner["user"]["organizations"][0]["id"])
    owner_id = uuid.UUID(owner["user"]["id"])

    mode: KnowledgeSourceAuthMode = (
        "org_shared_token" if auth_mode == "org_shared_token" else "user_oauth"
    )
    assert mode == auth_mode

    async def _seed() -> uuid.UUID:
        async with open_session() as db:
            row = await create_knowledge_source(
                db,
                NewKnowledgeSource(
                    company_id=company_id,
                    slug=slug,
                    name="Acme Knowledge Base",
                    endpoint_url="https://kb.acme.example/mcp",
                    usage_hint="Internal product facts",
                    auth_mode=mode,
                    oauth_metadata={
                        "issuer": "https://auth.acme.example",
                        "authorization_endpoint": "https://auth.acme.example/authorize",
                        "token_endpoint": "https://auth.acme.example/token",
                        "client_id": "unhinted-client",
                        "scopes": "kb:read",
                    },
                    created_by=owner_id,
                ),
            )
            await db.commit()
            return row.id

    bdd_ctx["company_id"] = company_id
    bdd_ctx["source_id"] = api.run(_seed())
    bdd_ctx["source_slug"] = slug


@given(parsers.parse('I am signed in as member "{email}"'))
def signed_in_member(api, bdd_ctx, email: str) -> None:
    member = api.run(register_user(api.client, email=email))
    member_id = uuid.UUID(member["user"]["id"])

    async def _join() -> None:
        async with open_session() as db:
            await join_org(
                db, user_id=member_id, company_id=bdd_ctx["company_id"], role="member"
            )
            await db.commit()

    api.run(_join())
    bdd_ctx["member_id"] = member_id
    bdd_ctx["member_token"] = member["access_token"]


@when(
    parsers.parse(
        'I start OAuth for "{slug}" and complete the provider callback with a valid code and state'
    )
)
def start_and_complete_oauth(monkeypatch: pytest.MonkeyPatch, api, bdd_ctx, slug: str) -> None:
    _ = slug
    company_id = bdd_ctx["company_id"]
    source_id = bdd_ctx["source_id"]
    start_res = api.post(
        f"/api/companies/{company_id}/knowledge-sources/{source_id}/oauth/start",
        headers=auth_header(bdd_ctx["member_token"]),
    )
    assert start_res.status_code == 200, start_res.text
    auth_url = start_res.json()["authorization_url"]
    query = parse_qs(urlsplit(auth_url).query)
    assert query["code_challenge_method"] == ["S256"]
    state = query["state"][0]

    async def _fake_exchange(req):
        assert req.code == "provider-auth-code-123"
        assert len(req.code_verifier) >= 43
        return KnowledgeTokenResponse(
            access_token=RAW_ACCESS_TOKEN,
            refresh_token=RAW_REFRESH_TOKEN,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scopes="kb:read",
        )

    monkeypatch.setattr(ks_routes, "exchange_oauth_code", _fake_exchange)
    cb_res = api.get(
        "/api/knowledge-sources/oauth/callback",
        params={"code": "provider-auth-code-123", "state": state},
        follow_redirects=False,
    )
    assert cb_res.status_code == 302, cb_res.text
    bdd_ctx["callback_res"] = cb_res


@then(
    parsers.parse(
        'an encrypted Knowledge Grant is stored for "{slug}" and "{email}" with status "{expected_status}"'
    )
)
def encrypted_grant_stored(api, bdd_ctx, slug: str, email: str, expected_status: str) -> None:
    _ = (slug, email)

    async def _load():
        async with open_session() as db:
            return await get_knowledge_grant(db, bdd_ctx["source_id"], bdd_ctx["member_id"])

    grant = api.run(_load())
    assert grant is not None
    assert grant.status == expected_status
    assert grant.access_token_encrypted != RAW_ACCESS_TOKEN
    assert decrypt_key(grant.access_token_encrypted) == RAW_ACCESS_TOKEN
    assert grant.refresh_token_encrypted is not None
    assert decrypt_key(grant.refresh_token_encrypted) == RAW_REFRESH_TOKEN


@then("the raw access token is never returned in API responses")
def raw_token_never_returned(api, bdd_ctx) -> None:
    res = api.get(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources/grants",
        headers=auth_header(bdd_ctx["member_token"]),
    )
    assert res.status_code == 200, res.text
    assert RAW_ACCESS_TOKEN not in res.text
    assert RAW_REFRESH_TOKEN not in res.text
    items = res.json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "ready"
