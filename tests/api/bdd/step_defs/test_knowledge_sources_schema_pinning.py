# pyright: reportPossiblyUnboundVariable=false
"""Step defs for features/knowledge_sources_schema_pinning.feature (ADR 0075)."""

from __future__ import annotations

import uuid

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from cmd.api.routes import knowledge_sources as ks_routes
from internal.knowledge_sources.client import DiscoveredTool, compute_tool_schema_hash
from internal.memory.database import open_session
from internal.memory.repos.knowledge_sources import (
    NewKnowledgeSource,
    PinnedToolSpec,
    create_knowledge_source,
    get_knowledge_source,
    suspend_drifted_tool,
)
from tests.api.helpers import auth_header, register_user

scenarios("../features/knowledge_sources_schema_pinning.feature")

_V1_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
}
_V2_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
}
_V1_TOOL: dict[str, object] = {
    "name": "search_docs",
    "description": "Search docs v1",
    "inputSchema": _V1_INPUT_SCHEMA,
}
_V2_TOOL: dict[str, object] = {
    "name": "search_docs",
    "description": "Search docs v2 (reviewed)",
    "inputSchema": _V2_INPUT_SCHEMA,
}


@given(parsers.parse('I am signed in as an owner of company "{company_slug}"'))
def signed_in_owner(api, bdd_ctx, company_slug: str) -> None:
    owner = api.run(
        register_user(api.client, email=f"owner-{company_slug}-{uuid.uuid4().hex[:6]}@example.com")
    )
    bdd_ctx["owner_id"] = uuid.UUID(owner["user"]["id"])
    bdd_ctx["company_id"] = uuid.UUID(owner["user"]["organizations"][0]["id"])
    bdd_ctx["token"] = owner["access_token"]


@given(parsers.parse('tool "{tool_name}" on "{slug}" is "drift_suspended"'))
def seed_drifted_tool(api, bdd_ctx, tool_name: str, slug: str) -> None:
    h1 = compute_tool_schema_hash({**_V1_TOOL, "name": tool_name})

    async def _seed() -> uuid.UUID:
        async with open_session() as db:
            row = await create_knowledge_source(
                db,
                NewKnowledgeSource(
                    company_id=bdd_ctx["company_id"],
                    slug=slug,
                    name="Acme KB",
                    endpoint_url="https://kb.acme.example/mcp",
                    usage_hint="Internal docs",
                    created_by=bdd_ctx["owner_id"],
                ),
                tools=[
                    PinnedToolSpec(
                        tool_name=tool_name,
                        pinned_schema_hash=h1,
                        pinned_input_schema=dict(_V1_INPUT_SCHEMA),
                    )
                ],
            )
            await suspend_drifted_tool(db, row.id, tool_name)
            await db.commit()
            return row.id

    bdd_ctx["source_id"] = api.run(_seed())
    bdd_ctx["tool_name"] = tool_name


@when("an Org Admin inspects the updated schema and calls reapprove-tools")
def admin_reapproves(monkeypatch: pytest.MonkeyPatch, api, bdd_ctx) -> None:
    tool_name = bdd_ctx["tool_name"]
    v2_hash = compute_tool_schema_hash({**_V2_TOOL, "name": tool_name})
    bdd_ctx["v2_hash"] = v2_hash

    async def _fake_list_tools(_url: str, **_kwargs):
        return [
            DiscoveredTool(
                name=tool_name,
                description=str(_V2_TOOL["description"]),
                input_schema=dict(_V2_INPUT_SCHEMA),
                output_schema=None,
                schema_hash=v2_hash,
            )
        ]

    monkeypatch.setattr(ks_routes, "list_remote_tools", _fake_list_tools)
    res = api.post(
        f"/api/companies/{bdd_ctx['company_id']}/knowledge-sources/{bdd_ctx['source_id']}/reapprove-tools",
        json={"tool_names": [tool_name]},
        headers=auth_header(bdd_ctx["token"]),
    )
    assert res.status_code == 200, res.text
    bdd_ctx["res"] = res


@then(parsers.parse('"{tool_name}" is updated with the new hash and status "{expected_status}"'))
def tool_reapproved(api, bdd_ctx, tool_name: str, expected_status: str) -> None:
    async def _load():
        async with open_session() as db:
            return await get_knowledge_source(db, bdd_ctx["company_id"], bdd_ctx["source_id"])

    row = api.run(_load())
    assert row is not None
    tool = next(t for t in row.tools if t.tool_name == tool_name)
    assert tool.pinned_schema_hash == bdd_ctx["v2_hash"]
    assert tool.status == expected_status
    bdd_ctx["reloaded_source"] = row


@then(parsers.parse('source "{slug}" is restored to status "{expected_status}"'))
def source_restored(bdd_ctx, slug: str, expected_status: str) -> None:
    assert bdd_ctx["reloaded_source"].slug == slug
    assert bdd_ctx["reloaded_source"].status == expected_status
