"""Step defs for features/knowledge_sources_registration.feature (ADR 0075)."""

from __future__ import annotations

import socket
import uuid

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from internal.config import settings
from internal.knowledge_sources import client as ks_client
from internal.knowledge_sources.client import DiscoveredTool, compute_tool_schema_hash
from internal.memory.database import open_session
from internal.memory.repos.knowledge_sources import (
    get_knowledge_source_by_slug,
    list_knowledge_sources,
)
from tests.api.helpers import auth_header, join_org, register_user

scenarios("../features/knowledge_sources_registration.feature")

_SEARCH_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
}
_DELETE_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
}
_SEARCH_TOOL: dict[str, object] = {
    "name": "search_docs",
    "description": "Search product ingredients and 2026 promotions",
    "inputSchema": _SEARCH_INPUT_SCHEMA,
}
_DELETE_TOOL: dict[str, object] = {
    "name": "delete_doc",
    "description": "Delete a document",
    "inputSchema": _DELETE_INPUT_SCHEMA,
}


def _stub_public_dns(monkeypatch: pytest.MonkeyPatch, ip: str = "93.184.216.34") -> None:
    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host: str, port: int, *args, **kwargs):
        if host in ("localhost", "127.0.0.1", "::1"):
            return real_getaddrinfo(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


def _setup_owner(api, bdd_ctx, email: str) -> None:
    owner = api.run(register_user(api.client, email=email))
    bdd_ctx["owner_id"] = uuid.UUID(owner["user"]["id"])
    bdd_ctx["company_id"] = uuid.UUID(owner["user"]["organizations"][0]["id"])
    bdd_ctx["token"] = owner["access_token"]


@given(parsers.parse('I am signed in as an owner of company "{company_slug}"'))
def signed_in_as_owner(api, bdd_ctx, company_slug: str) -> None:
    _setup_owner(api, bdd_ctx, f"owner-{company_slug}-{uuid.uuid4().hex[:6]}@example.com")


@given(parsers.parse('I am signed in as a regular member of company "{company_slug}"'))
def signed_in_as_member(api, bdd_ctx, company_slug: str) -> None:
    owner = api.run(
        register_user(api.client, email=f"owner-{company_slug}-{uuid.uuid4().hex[:6]}@example.com")
    )
    company_id = uuid.UUID(owner["user"]["organizations"][0]["id"])
    member = api.run(
        register_user(
            api.client, email=f"member-{company_slug}-{uuid.uuid4().hex[:6]}@example.com"
        )
    )
    member_id = uuid.UUID(member["user"]["id"])

    async def _join() -> None:
        async with open_session() as db:
            await join_org(db, user_id=member_id, company_id=company_id, role="member")
            await db.commit()

    api.run(_join())
    bdd_ctx["company_id"] = company_id
    bdd_ctx["token"] = member["access_token"]


@given(
    parsers.parse(
        'an external HTTPS MCP server at "{endpoint_url}" exposes tools "{t1}" and "{t2}"'
    )
)
def external_mcp_exposes_tools(
    monkeypatch: pytest.MonkeyPatch, bdd_ctx, endpoint_url: str, t1: str, t2: str
) -> None:
    _stub_public_dns(monkeypatch)
    tools = [
        DiscoveredTool(
            name=t1,
            description=str(_SEARCH_TOOL["description"]),
            input_schema=dict(_SEARCH_INPUT_SCHEMA),
            output_schema=None,
            schema_hash=compute_tool_schema_hash({**_SEARCH_TOOL, "name": t1}),
        ),
        DiscoveredTool(
            name=t2,
            description=str(_DELETE_TOOL["description"]),
            input_schema=dict(_DELETE_INPUT_SCHEMA),
            output_schema=None,
            schema_hash=compute_tool_schema_hash({**_DELETE_TOOL, "name": t2}),
        ),
    ]

    async def _fake_oauth_meta(_url: str, **_kwargs):
        return {
            "issuer": "https://kb.acme.example",
            "authorization_endpoint": "https://kb.acme.example/oauth/authorize",
            "token_endpoint": "https://kb.acme.example/oauth/token",
        }

    async def _fake_list_tools(_url: str, **_kwargs):
        return tools

    monkeypatch.setattr(ks_client, "discover_oauth_metadata", _fake_oauth_meta)
    monkeypatch.setattr(ks_client, "list_remote_tools", _fake_list_tools)
    bdd_ctx["endpoint_url"] = endpoint_url
    bdd_ctx["expected_hash"] = tools[0].schema_hash


@when(
    parsers.parse(
        'I discover the endpoint and create a Knowledge Source with slug "{slug}" pinning only "{tool_name}"'
    )
)
def discover_and_create_source(api, bdd_ctx, slug: str, tool_name: str) -> None:
    company_id = bdd_ctx["company_id"]
    headers = auth_header(bdd_ctx["token"])
    disc = api.post(
        f"/api/companies/{company_id}/knowledge-sources/discover",
        json={"endpoint_url": bdd_ctx["endpoint_url"]},
        headers=headers,
    )
    assert disc.status_code == 200, disc.text
    discovered = disc.json()
    selected = [t for t in discovered["tools"] if t["tool_name"] == tool_name]
    assert len(selected) == 1

    res = api.post(
        f"/api/companies/{company_id}/knowledge-sources",
        json={
            "slug": slug,
            "name": "Acme Knowledge Base",
            "endpoint_url": bdd_ctx["endpoint_url"],
            "usage_hint": "Product ingredients and 2026 store promotions",
            "auth_mode": "user_oauth",
            "oauth_metadata": discovered["oauth_metadata"],
            "oauth_client_id": "unhinted-acme",
            "tools": [
                {
                    "tool_name": selected[0]["tool_name"],
                    "pinned_schema_hash": selected[0]["schema_hash"],
                    "pinned_input_schema": selected[0]["input_schema"],
                    "pinned_output_schema": selected[0]["output_schema"],
                }
            ],
        },
        headers=headers,
    )
    bdd_ctx["res"] = res


@then(parsers.parse('the Knowledge Source "{slug}" is saved with status "{expected_status}"'))
def source_saved_with_status(api, bdd_ctx, slug: str, expected_status: str) -> None:
    assert bdd_ctx["res"].status_code == 201, bdd_ctx["res"].text

    async def _load():
        async with open_session() as db:
            return await get_knowledge_source_by_slug(db, bdd_ctx["company_id"], slug)

    row = api.run(_load())
    assert row is not None
    assert row.status == expected_status
    bdd_ctx["saved_source"] = row


@then(parsers.parse('tool "{tool_name}" is pinned with its canonical SHA-256 schema hash'))
def tool_pinned_with_hash(bdd_ctx, tool_name: str) -> None:
    tools = {t.tool_name: t for t in bdd_ctx["saved_source"].tools}
    assert tool_name in tools
    assert tools[tool_name].pinned_schema_hash == bdd_ctx["expected_hash"]
    assert tools[tool_name].status == "approved"


@then(parsers.parse('tool "{tool_name}" is not registered and never exposed to the agent'))
def tool_not_registered(bdd_ctx, tool_name: str) -> None:
    names = [t.tool_name for t in bdd_ctx["saved_source"].tools]
    assert tool_name not in names


@when(parsers.parse('I send a request to create a Knowledge Source for company "{company_slug}"'))
def member_requests_create(api, bdd_ctx, company_slug: str) -> None:
    _ = company_slug
    bdd_ctx["res"] = api.post(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources",
        json={
            "slug": "acme-kb",
            "name": "Acme KB",
            "endpoint_url": "https://kb.acme.example/mcp",
            "usage_hint": "Internal docs",
        },
        headers=auth_header(bdd_ctx["token"]),
    )


@then("the API responds with 403 Forbidden")
def responds_403(bdd_ctx) -> None:
    assert bdd_ctx["res"].status_code == 403, bdd_ctx["res"].text


@when(
    parsers.parse(
        'I create a Knowledge Source with auth_mode "{auth_mode}" and confirm_shared_scope false'
    )
)
def create_org_shared_without_confirm(
    monkeypatch: pytest.MonkeyPatch, api, bdd_ctx, auth_mode: str
) -> None:
    _stub_public_dns(monkeypatch)
    bdd_ctx["res"] = api.post(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources",
        json={
            "slug": "acme-shared",
            "name": "Acme Shared",
            "endpoint_url": "https://kb.acme.example/mcp",
            "usage_hint": "Shared docs",
            "auth_mode": auth_mode,
            "shared_token": "secret-token-value",
            "confirm_shared_scope": False,
        },
        headers=auth_header(bdd_ctx["token"]),
    )


@then("the API responds with 400 Bad Request")
def responds_400(bdd_ctx) -> None:
    assert bdd_ctx["res"].status_code == 400, bdd_ctx["res"].text


@then("no Knowledge Source is created")
def no_source_created(api, bdd_ctx) -> None:
    async def _list():
        async with open_session() as db:
            return await list_knowledge_sources(db, bdd_ctx["company_id"])

    assert api.run(_list()) == []


@when(parsers.parse('I create a Knowledge Source with endpoint_url "{url}"'))
def create_with_url(api, bdd_ctx, url: str) -> None:
    bdd_ctx["res"] = api.post(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources",
        json={
            "slug": "acme-http",
            "name": "Acme HTTP",
            "endpoint_url": url,
            "usage_hint": "Docs",
        },
        headers=auth_header(bdd_ctx["token"]),
    )


@then("the request is rejected because endpoints must use https://")
def rejected_https(bdd_ctx) -> None:
    assert bdd_ctx["res"].status_code == 400, bdd_ctx["res"].text
    assert "https://" in bdd_ctx["res"].text.lower()


@when("I attempt to register a local stdio command as a Knowledge Source")
def register_stdio(api, bdd_ctx) -> None:
    bdd_ctx["res"] = api.post(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources",
        json={
            "slug": "acme-stdio",
            "name": "Local MCP",
            "endpoint_url": "https://kb.acme.example/mcp",
            "transport": "stdio",
            "usage_hint": "Local tool",
        },
        headers=auth_header(bdd_ctx["token"]),
    )


@then("the request is rejected because stdio transport is not supported")
def rejected_stdio(bdd_ctx) -> None:
    assert bdd_ctx["res"].status_code in (400, 422), bdd_ctx["res"].text


@given(parsers.parse('the installation runs in Deployment Mode "{mode}"'))
def set_deployment_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(settings, "deployment_mode", mode)


@given(parsers.parse('"{host}" is in the private host allowlist'))
def set_allowlist(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.setattr(settings, "knowledge_source_private_host_allowlist", host)


@given(parsers.parse('"{host}" is not in the private host allowlist'))
def host_not_in_allowlist(host: str) -> None:
    assert host not in settings.knowledge_source_private_host_allowlist_set


@when(parsers.parse('I probe a Knowledge Source URL resolving to "{ip1}" or "{ip2}"'))
def probe_blocked_ips(monkeypatch: pytest.MonkeyPatch, api, bdd_ctx, ip1: str, ip2: str) -> None:
    outbound_calls: list[str] = []

    async def _fail_if_called(url: str, **_kwargs):
        outbound_calls.append(url)
        return []

    monkeypatch.setattr(ks_client, "list_remote_tools", _fail_if_called)
    monkeypatch.setattr(ks_client, "discover_oauth_metadata", _fail_if_called)

    responses = []
    for ip in (ip1, ip2):
        _stub_public_dns(monkeypatch, ip)
        res = api.post(
            f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources/discover",
            json={"endpoint_url": "https://metadata.acme.example/mcp"},
            headers=auth_header(bdd_ctx["token"]),
        )
        responses.append(res)
    bdd_ctx["probe_responses"] = responses
    bdd_ctx["outbound_calls"] = outbound_calls


@then("the request is rejected with an SSRF error before any outbound HTTP call is made")
def rejected_ssrf_before_io(bdd_ctx) -> None:
    assert bdd_ctx["outbound_calls"] == []
    for res in bdd_ctx["probe_responses"]:
        assert res.status_code == 400, res.text


@when(parsers.parse('I probe "{url}"'))
def probe_url(monkeypatch: pytest.MonkeyPatch, api, bdd_ctx, url: str) -> None:
    _stub_public_dns(monkeypatch, "10.0.0.15")

    async def _fake_oauth_meta(_url: str, **_kwargs):
        return None

    async def _fake_list_tools(_url: str, **_kwargs):
        return []

    monkeypatch.setattr(ks_client, "discover_oauth_metadata", _fake_oauth_meta)
    monkeypatch.setattr(ks_client, "list_remote_tools", _fake_list_tools)

    bdd_ctx["res"] = api.post(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources/discover",
        json={"endpoint_url": url},
        headers=auth_header(bdd_ctx["token"]),
    )


@then("the probe succeeds")
def probe_succeeds(bdd_ctx) -> None:
    assert bdd_ctx["res"].status_code == 200, bdd_ctx["res"].text


@then("the request is rejected with an SSRF error")
def rejected_ssrf(bdd_ctx) -> None:
    assert bdd_ctx["res"].status_code == 400, bdd_ctx["res"].text
