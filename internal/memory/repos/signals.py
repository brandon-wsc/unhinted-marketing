import hashlib
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import (
    delete,
    desc,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    Edge,
    Entity,
    RawNewsEvent,
    RecommendedQuestions,
)
from internal.memory.repos._common import affected_rows


def url_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

def _signal_update_fields(
    *,
    title: str,
    url: str | None,
    excerpt: str | None,
    metrics: dict,
    ingested_at: datetime,
) -> dict:
    return {
        "title": title,
        "url": url,
        "excerpt": excerpt,
        "metrics": metrics,
        "ingested_at": ingested_at,
    }

async def upsert_signal(
    db: AsyncSession,
    *,
    signal_id: str,
    source: str,
    title: str,
    url: str | None,
    excerpt: str | None,
    metrics: dict,
    region: str = "HK",
    ingested_at: datetime | None = None,
) -> RawNewsEvent:
    """Insert or refresh a signal.

    ``signal_id`` and ``url_hash`` are both unique. RSS + Tavily often share a
    URL with different ids — collide on ``url_hash`` must not abort the outer
    transaction. Keep the first ``signal_id`` so existing refs stay stable.
    """
    dedupe_key = url or signal_id
    hash_val = url_hash(dedupe_key)
    now = ingested_at or datetime.now(UTC)
    fields = _signal_update_fields(
        title=title, url=url, excerpt=excerpt, metrics=metrics, ingested_at=now
    )
    stmt = (
        insert(RawNewsEvent)
        .values(
            id=uuid.uuid4(),
            signal_id=signal_id,
            source=source,
            url_hash=hash_val,
            region=region,
            **fields,
        )
        .on_conflict_do_update(
            index_elements=["signal_id"],
            set_=fields,
        )
        .returning(RawNewsEvent)
    )
    try:
        async with db.begin_nested():
            row = await db.scalar(stmt)
            assert row is not None
            return row
    except IntegrityError:
        existing = await db.scalar(
            select(RawNewsEvent).where(
                or_(RawNewsEvent.signal_id == signal_id, RawNewsEvent.url_hash == hash_val)
            )
        )
        if existing is None:
            raise
        existing.title = title
        existing.url = url
        existing.excerpt = excerpt
        existing.metrics = metrics
        existing.ingested_at = now
        await db.flush()
        return existing

async def list_top_signals(
    db: AsyncSession,
    *,
    limit: int = 20,
    region: str = "HK",
    since: datetime | None = None,
    sources: Sequence[str] | None = None,
) -> list[RawNewsEvent]:
    q = select(RawNewsEvent).where(RawNewsEvent.region == region)
    if since:
        q = q.where(RawNewsEvent.ingested_at >= since)
    if sources:
        q = q.where(RawNewsEvent.source.in_(sources))
    q = q.order_by(desc(RawNewsEvent.ingested_at)).limit(limit)
    result = await db.scalars(q)
    return list(result.all())

async def get_signals_by_ids(db: AsyncSession, signal_ids: list[str]) -> list[RawNewsEvent]:
    if not signal_ids:
        return []
    result = await db.scalars(select(RawNewsEvent).where(RawNewsEvent.signal_id.in_(signal_ids)))
    return list(result.all())

async def create_edge(
    db: AsyncSession,
    *,
    edge_type: str,
    source_signal_id: str,
    from_entity_id: uuid.UUID | None = None,
    to_entity_id: uuid.UUID | None = None,
    metadata: dict | None = None,
) -> Edge:
    edge = Edge(
        edge_type=edge_type,
        source_signal_id=source_signal_id,
        from_entity_id=from_entity_id,
        to_entity_id=to_entity_id,
        metadata_=metadata or {},
    )
    db.add(edge)
    await db.flush()
    return edge

async def get_or_create_topic_entity(
    db: AsyncSession, *, slug: str, name: str, profile: dict | None = None
) -> Entity:
    existing = await db.scalar(select(Entity).where(Entity.slug == slug))
    if existing:
        existing.name = name
        if profile is not None:
            existing.profile = profile
        return existing
    entity = Entity(entity_type="topic", slug=slug, name=name, profile=profile)
    db.add(entity)
    await db.flush()
    return entity

async def list_personas(db: AsyncSession) -> list[Entity]:
    result = await db.scalars(select(Entity).where(Entity.entity_type == "persona"))
    return list(result.all())

async def signal_has_promotion_edge(db: AsyncSession, signal_id: str) -> bool:
    row = await db.scalar(
        select(Edge.id)
        .where(Edge.source_signal_id == signal_id, Edge.edge_type == "AFFECTS")
        .limit(1)
    )
    return row is not None

async def reset_market_signals(db: AsyncSession) -> dict[str, int]:
    """Delete all ingested signals, graph edges, topic entities, and question cache."""
    questions = await db.execute(delete(RecommendedQuestions))
    edges = await db.execute(delete(Edge))
    signals = await db.execute(delete(RawNewsEvent))
    topics = await db.execute(delete(Entity).where(Entity.entity_type == "topic"))
    await db.commit()
    return {
        "recommended_questions": affected_rows(questions),
        "edges": affected_rows(edges),
        "raw_news_events": affected_rows(signals),
        "topic_entities": affected_rows(topics),
    }
