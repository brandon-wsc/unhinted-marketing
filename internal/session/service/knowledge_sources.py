"""Session turn hydration for outbound Knowledge Sources (ADR 0075)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from internal.memory.repos.knowledge_sources import (
    list_knowledge_sources,
    list_user_knowledge_grants,
)
from schemas.knowledge_sources import KnowledgeSourceDigest

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from internal.memory.models import KnowledgeGrant, KnowledgeSource


def _grant_status_for_source(
    source: KnowledgeSource,
    grant: KnowledgeGrant | None,
) -> Literal["ready", "auth_required", "org_shared"]:
    if source.auth_mode == "org_shared_token":
        return "org_shared"
    if grant is None or grant.status != "active":
        return "auth_required"
    if grant.expires_at is not None and not grant.refresh_token_encrypted:
        expires = (
            grant.expires_at.replace(tzinfo=UTC)
            if grant.expires_at.tzinfo is None
            else grant.expires_at
        )
        if expires <= datetime.now(UTC):
            return "auth_required"
    return "ready"


async def hydrate_session_knowledge_sources(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """Build agent-visible digests for active company Knowledge Sources."""
    sources = await list_knowledge_sources(db, company_id)
    active = [src for src in sources if src.status == "active"]
    if not active:
        return []
    grants = await list_user_knowledge_grants(db, company_id, user_id)
    grants_by_source = {grant.source_id: grant for grant in grants}
    digests: list[dict[str, Any]] = []
    for src in active:
        approved_tools = sorted(
            t.tool_name for t in src.tools if t.status == "approved" and t.enabled
        )
        digest = KnowledgeSourceDigest(
            source_slug=src.slug,
            name=src.name,
            usage_hint=src.usage_hint,
            grant_status=_grant_status_for_source(src, grants_by_source.get(src.id)),
            approved_tools=approved_tools,
        )
        digests.append(digest.model_dump())
    return digests
