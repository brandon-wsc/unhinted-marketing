"""Repository helpers for outbound Knowledge Sources (ADR 0075)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from internal.memory.models import (
    KnowledgeGrant,
    KnowledgeGrantStatus,
    KnowledgeQueryAudit,
    KnowledgeQueryAuditStatus,
    KnowledgeSource,
    KnowledgeSourceAuthMode,
    KnowledgeSourceStatus,
    KnowledgeSourceTool,
    KnowledgeSourceTransport,
)

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class NewKnowledgeSource:
    company_id: uuid.UUID
    slug: str
    name: str
    endpoint_url: str
    usage_hint: str
    transport: KnowledgeSourceTransport = "streamable_http"
    auth_mode: KnowledgeSourceAuthMode = "user_oauth"
    oauth_metadata: dict[str, Any] | None = None
    oauth_client_secret_encrypted: str | None = None
    shared_token_encrypted: str | None = None
    shared_token_last4: str | None = None
    created_by: uuid.UUID | None = None


@dataclass(frozen=True)
class PinnedToolSpec:
    tool_name: str
    pinned_schema_hash: str
    pinned_input_schema: dict[str, Any]
    pinned_output_schema: dict[str, Any] | None = None
    enabled: bool = True


@dataclass(frozen=True)
class KnowledgeGrantUpsert:
    source_id: uuid.UUID
    user_id: uuid.UUID
    access_token_encrypted: str
    refresh_token_encrypted: str | None = None
    expires_at: datetime | None = None
    scopes: str | None = None
    status: KnowledgeGrantStatus = "active"


@dataclass(frozen=True)
class KnowledgeQueryAuditInput:
    company_id: uuid.UUID
    user_id: uuid.UUID
    source_id: uuid.UUID
    tool_name: str
    auth_mode: KnowledgeSourceAuthMode
    status: KnowledgeQueryAuditStatus
    session_id: uuid.UUID | None = None
    turn_id: uuid.UUID | None = None
    slice_count: int = 0
    latency_ms: int = 0


async def list_knowledge_sources(
    db: AsyncSession, company_id: uuid.UUID
) -> list[KnowledgeSource]:
    stmt = (
        select(KnowledgeSource)
        .where(KnowledgeSource.company_id == company_id)
        .options(selectinload(KnowledgeSource.tools))
        .order_by(KnowledgeSource.created_at.asc())
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def get_knowledge_source(
    db: AsyncSession, company_id: uuid.UUID, source_id: uuid.UUID
) -> KnowledgeSource | None:
    stmt = (
        select(KnowledgeSource)
        .where(
            KnowledgeSource.company_id == company_id,
            KnowledgeSource.id == source_id,
        )
        .options(selectinload(KnowledgeSource.tools))
    )
    return await db.scalar(stmt)


async def get_knowledge_source_by_slug(
    db: AsyncSession, company_id: uuid.UUID, slug: str
) -> KnowledgeSource | None:
    stmt = (
        select(KnowledgeSource)
        .where(
            KnowledgeSource.company_id == company_id,
            KnowledgeSource.slug == slug,
        )
        .options(selectinload(KnowledgeSource.tools))
    )
    return await db.scalar(stmt)


def _add_approved_tools(
    db: AsyncSession,
    source_id: uuid.UUID,
    tools: list[PinnedToolSpec],
    *,
    approved_by: uuid.UUID | None,
) -> list[KnowledgeSourceTool]:
    now = datetime.now(UTC)
    created: list[KnowledgeSourceTool] = []
    for tool in tools:
        row = KnowledgeSourceTool(
            source_id=source_id,
            tool_name=tool.tool_name,
            pinned_schema_hash=tool.pinned_schema_hash,
            pinned_input_schema=tool.pinned_input_schema,
            pinned_output_schema=tool.pinned_output_schema,
            enabled=tool.enabled,
            status="approved",
            approved_by=approved_by,
            approved_at=now,
        )
        db.add(row)
        created.append(row)
    return created


async def create_knowledge_source(
    db: AsyncSession,
    spec: NewKnowledgeSource,
    *,
    tools: list[PinnedToolSpec] | None = None,
) -> KnowledgeSource:
    row = KnowledgeSource(
        company_id=spec.company_id,
        slug=spec.slug,
        name=spec.name,
        endpoint_url=spec.endpoint_url,
        transport=spec.transport,
        usage_hint=spec.usage_hint,
        auth_mode=spec.auth_mode,
        oauth_metadata=spec.oauth_metadata,
        oauth_client_secret_encrypted=spec.oauth_client_secret_encrypted,
        shared_token_encrypted=spec.shared_token_encrypted,
        shared_token_last4=spec.shared_token_last4,
        created_by=spec.created_by,
    )
    db.add(row)
    await db.flush()
    if tools:
        _add_approved_tools(db, row.id, tools, approved_by=spec.created_by)
        await db.flush()
    return row


async def replace_knowledge_source_tools(
    db: AsyncSession,
    source_id: uuid.UUID,
    tools: list[PinnedToolSpec],
    *,
    approved_by: uuid.UUID | None,
) -> list[KnowledgeSourceTool]:
    await db.execute(
        delete(KnowledgeSourceTool).where(KnowledgeSourceTool.source_id == source_id)
    )
    created = _add_approved_tools(db, source_id, tools, approved_by=approved_by)
    await db.flush()
    return created


async def upsert_approved_tools(
    db: AsyncSession,
    source_id: uuid.UUID,
    tools: list[PinnedToolSpec],
    *,
    approved_by: uuid.UUID | None,
) -> list[KnowledgeSourceTool]:
    existing_rows = list(
        (
            await db.scalars(
                select(KnowledgeSourceTool).where(KnowledgeSourceTool.source_id == source_id)
            )
        ).all()
    )
    by_name = {row.tool_name: row for row in existing_rows}
    now = datetime.now(UTC)
    updated: list[KnowledgeSourceTool] = []
    for spec in tools:
        existing = by_name.get(spec.tool_name)
        if existing is not None:
            existing.pinned_schema_hash = spec.pinned_schema_hash
            existing.pinned_input_schema = spec.pinned_input_schema
            existing.pinned_output_schema = spec.pinned_output_schema
            existing.enabled = spec.enabled
            existing.status = "approved"
            existing.approved_by = approved_by
            existing.approved_at = now
            updated.append(existing)
        else:
            updated.extend(
                _add_approved_tools(db, source_id, [spec], approved_by=approved_by)
            )
    await db.flush()
    return updated


async def suspend_drifted_tool(
    db: AsyncSession,
    source_id: uuid.UUID,
    tool_name: str,
) -> None:
    tool_stmt = select(KnowledgeSourceTool).where(
        KnowledgeSourceTool.source_id == source_id,
        KnowledgeSourceTool.tool_name == tool_name,
    )
    tool = await db.scalar(tool_stmt)
    if tool is not None:
        tool.status = "drift_suspended"
    source = await db.get(KnowledgeSource, source_id)
    if source is not None:
        source.status = "needs_reapproval"
    await db.flush()


async def set_knowledge_source_status(
    db: AsyncSession,
    source: KnowledgeSource,
    status: KnowledgeSourceStatus,
) -> KnowledgeSource:
    source.status = status
    await db.flush()
    return source


async def delete_knowledge_source(
    db: AsyncSession, company_id: uuid.UUID, source_id: uuid.UUID
) -> bool:
    row = await get_knowledge_source(db, company_id, source_id)
    if row is None:
        return False
    await db.delete(row)
    await db.flush()
    return True


async def get_knowledge_grant(
    db: AsyncSession, source_id: uuid.UUID, user_id: uuid.UUID
) -> KnowledgeGrant | None:
    stmt = select(KnowledgeGrant).where(
        KnowledgeGrant.source_id == source_id,
        KnowledgeGrant.user_id == user_id,
    )
    return await db.scalar(stmt)


async def list_user_knowledge_grants(
    db: AsyncSession, company_id: uuid.UUID, user_id: uuid.UUID
) -> list[KnowledgeGrant]:
    stmt = (
        select(KnowledgeGrant)
        .join(KnowledgeSource, KnowledgeGrant.source_id == KnowledgeSource.id)
        .where(
            KnowledgeSource.company_id == company_id,
            KnowledgeGrant.user_id == user_id,
        )
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def upsert_knowledge_grant(
    db: AsyncSession, data: KnowledgeGrantUpsert
) -> KnowledgeGrant:
    existing = await get_knowledge_grant(db, data.source_id, data.user_id)
    if existing is None:
        row = KnowledgeGrant(
            source_id=data.source_id,
            user_id=data.user_id,
            access_token_encrypted=data.access_token_encrypted,
            refresh_token_encrypted=data.refresh_token_encrypted,
            expires_at=data.expires_at,
            scopes=data.scopes,
            status=data.status,
        )
        db.add(row)
        await db.flush()
        return row
    existing.access_token_encrypted = data.access_token_encrypted
    existing.refresh_token_encrypted = data.refresh_token_encrypted
    existing.expires_at = data.expires_at
    existing.scopes = data.scopes
    existing.status = data.status
    await db.flush()
    return existing


async def set_knowledge_grant_status(
    db: AsyncSession,
    source_id: uuid.UUID,
    user_id: uuid.UUID,
    status: KnowledgeGrantStatus,
) -> KnowledgeGrant | None:
    row = await get_knowledge_grant(db, source_id, user_id)
    if row is None:
        return None
    row.status = status
    await db.flush()
    return row


async def delete_knowledge_grant(
    db: AsyncSession, source_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    row = await get_knowledge_grant(db, source_id, user_id)
    if row is None:
        return False
    await db.delete(row)
    await db.flush()
    return True


async def record_knowledge_query_audit(
    db: AsyncSession, entry: KnowledgeQueryAuditInput
) -> KnowledgeQueryAudit:
    row = KnowledgeQueryAudit(
        company_id=entry.company_id,
        user_id=entry.user_id,
        session_id=entry.session_id,
        turn_id=entry.turn_id,
        source_id=entry.source_id,
        tool_name=entry.tool_name,
        auth_mode=entry.auth_mode,
        status=entry.status,
        slice_count=entry.slice_count,
        latency_ms=entry.latency_ms,
    )
    db.add(row)
    await db.flush()
    return row
