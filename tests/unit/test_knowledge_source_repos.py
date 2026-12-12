from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from internal.memory.models import (
    KnowledgeGrant,
    KnowledgeQueryAudit,
    KnowledgeSource,
    KnowledgeSourceTool,
)
from internal.memory.repos.knowledge_sources import (
    KnowledgeGrantUpsert,
    KnowledgeQueryAuditInput,
    NewKnowledgeSource,
    PinnedToolSpec,
    create_knowledge_source,
    delete_knowledge_grant,
    delete_knowledge_source,
    record_knowledge_query_audit,
    replace_knowledge_source_tools,
    set_knowledge_grant_status,
    suspend_drifted_tool,
    upsert_knowledge_grant,
)


def _mock_db() -> MagicMock:
    db = MagicMock()
    db.added = []
    db.add.side_effect = db.added.append
    db.flush = AsyncMock()
    db.execute = AsyncMock()
    db.delete = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.get = AsyncMock(return_value=None)
    return db


@pytest.mark.asyncio
async def test_create_knowledge_source_pins_approved_tools() -> None:
    db = _mock_db()
    company_id = uuid.uuid4()
    admin_id = uuid.uuid4()

    source = await create_knowledge_source(
        db,
        NewKnowledgeSource(
            company_id=company_id,
            slug="acme-kb",
            name="Acme KB",
            endpoint_url="https://kb.acme.example/mcp",
            usage_hint="Store promotions and product specs",
            created_by=admin_id,
        ),
        tools=[
            PinnedToolSpec(
                tool_name="search_docs",
                pinned_schema_hash="h1",
                pinned_input_schema={"type": "object"},
                pinned_output_schema=None,
            )
        ],
    )

    assert isinstance(source, KnowledgeSource)
    assert source.slug == "acme-kb"
    added_tools = [row for row in db.added if isinstance(row, KnowledgeSourceTool)]
    assert len(added_tools) == 1
    assert added_tools[0].tool_name == "search_docs"
    assert added_tools[0].pinned_schema_hash == "h1"
    assert added_tools[0].status == "approved"
    assert added_tools[0].approved_by == admin_id


@pytest.mark.asyncio
async def test_replace_knowledge_source_tools_replaces_existing() -> None:
    db = _mock_db()
    source_id = uuid.uuid4()
    admin_id = uuid.uuid4()

    created = await replace_knowledge_source_tools(
        db,
        source_id,
        [
            PinnedToolSpec(
                tool_name="search_docs",
                pinned_schema_hash="h2",
                pinned_input_schema={"type": "object"},
            )
        ],
        approved_by=admin_id,
    )

    db.execute.assert_awaited_once()
    assert len(created) == 1
    assert created[0].pinned_schema_hash == "h2"
    assert created[0].status == "approved"


@pytest.mark.asyncio
async def test_suspend_drifted_tool_marks_tool_and_source() -> None:
    db = _mock_db()
    source_id = uuid.uuid4()
    tool = KnowledgeSourceTool(
        source_id=source_id,
        tool_name="search_docs",
        pinned_schema_hash="h1",
        pinned_input_schema={},
        status="approved",
    )
    source = KnowledgeSource(
        id=source_id,
        company_id=uuid.uuid4(),
        slug="acme-kb",
        name="Acme KB",
        endpoint_url="https://kb.acme.example/mcp",
        usage_hint="hint",
        status="active",
    )
    db.scalar = AsyncMock(return_value=tool)
    db.get = AsyncMock(return_value=source)

    await suspend_drifted_tool(db, source_id, "search_docs")

    assert tool.status == "drift_suspended"
    assert source.status == "needs_reapproval"


@pytest.mark.asyncio
async def test_upsert_and_update_and_delete_knowledge_grant() -> None:
    db = _mock_db()
    source_id = uuid.uuid4()
    user_id = uuid.uuid4()

    created = await upsert_knowledge_grant(
        db,
        KnowledgeGrantUpsert(
            source_id=source_id,
            user_id=user_id,
            access_token_encrypted="enc-1",
            refresh_token_encrypted="ref-1",
        ),
    )
    assert isinstance(created, KnowledgeGrant)
    assert created.access_token_encrypted == "enc-1"

    db.scalar = AsyncMock(return_value=created)
    updated = await upsert_knowledge_grant(
        db,
        KnowledgeGrantUpsert(
            source_id=source_id,
            user_id=user_id,
            access_token_encrypted="enc-2",
            refresh_token_encrypted="ref-2",
            status="active",
        ),
    )
    assert updated is created
    assert updated.access_token_encrypted == "enc-2"

    expired = await set_knowledge_grant_status(db, source_id, user_id, "expired")
    assert expired is created
    assert created.status == "expired"

    assert await delete_knowledge_grant(db, source_id, user_id) is True
    db.delete.assert_awaited_once_with(created)


@pytest.mark.asyncio
async def test_delete_knowledge_source_and_record_audit() -> None:
    db = _mock_db()
    company_id = uuid.uuid4()
    source_id = uuid.uuid4()
    user_id = uuid.uuid4()

    assert await delete_knowledge_source(db, company_id, source_id) is False

    audit = await record_knowledge_query_audit(
        db,
        KnowledgeQueryAuditInput(
            company_id=company_id,
            user_id=user_id,
            source_id=source_id,
            tool_name="search_docs",
            auth_mode="user_oauth",
            status="ok",
            slice_count=3,
            latency_ms=140,
        ),
    )
    assert isinstance(audit, KnowledgeQueryAudit)
    assert audit.status == "ok"
    assert audit.slice_count == 3
