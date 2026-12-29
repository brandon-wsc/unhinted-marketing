import hashlib
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import (
    and_,
    case,
    delete,
    desc,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    Edge,
    Entity,
    LiveQuestion,
    RawNewsEvent,
    RecommendedQuestions,
    SafetyIncident,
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
    status: str,
    track: str,
    state_hash: str | None,
    expires_at: datetime | None,
    ingested_at: datetime,
) -> dict:
    return {
        "title": title,
        "url": url,
        "excerpt": excerpt,
        "metrics": metrics,
        "status": status,
        "track": track,
        "state_hash": state_hash,
        "expires_at": expires_at,
        "ingested_at": ingested_at,
    }


def _conflict_update_fields(
    fields: dict,
    *,
    status: str,
    state_hash: str | None,
    now: datetime,
    preserve_ingested_at_if_unchanged: bool,
) -> dict:
    if not (preserve_ingested_at_if_unchanged and state_hash is not None):
        return fields
    return {
        **fields,
        "ingested_at": case(
            (
                and_(
                    RawNewsEvent.state_hash == state_hash,
                    RawNewsEvent.status == status,
                ),
                RawNewsEvent.ingested_at,
            ),
            else_=now,
        ),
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
    status: str = "active",
    track: str = "rss",
    state_hash: str | None = None,
    expires_at: datetime | None = None,
    preserve_ingested_at_if_unchanged: bool = False,
) -> RawNewsEvent:
    """Insert or refresh a signal.

    ``signal_id`` and ``url_hash`` are both unique. RSS + Tavily often share a
    URL with different ids — collide on ``url_hash`` must not abort the outer
    transaction. Keep the first ``signal_id`` so existing refs stay stable.
    """
    dedupe_key = signal_id if track in ("breaking", "calendar") else (url or signal_id)
    hash_val = url_hash(dedupe_key)
    now = ingested_at or datetime.now(UTC)
    fields = _signal_update_fields(
        title=title,
        url=url,
        excerpt=excerpt,
        metrics=metrics,
        status=status,
        track=track,
        state_hash=state_hash,
        expires_at=expires_at,
        ingested_at=now,
    )
    conflict_fields = _conflict_update_fields(
        fields,
        status=status,
        state_hash=state_hash,
        now=now,
        preserve_ingested_at_if_unchanged=preserve_ingested_at_if_unchanged,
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
            set_=conflict_fields,
        )
        .returning(RawNewsEvent)
    )
    try:
        async with db.begin_nested():
            row = await db.scalar(stmt)
            assert row is not None
            return row
    except IntegrityError:
        # audit-allow(ERR-01): url_hash collision updates the existing row to preserve first signal_id
        existing = await db.scalar(
            select(RawNewsEvent).where(
                or_(RawNewsEvent.signal_id == signal_id, RawNewsEvent.url_hash == hash_val)
            )
        )
        if existing is None:
            raise
        unchanged = (
            preserve_ingested_at_if_unchanged
            and state_hash is not None
            and existing.state_hash == state_hash
            and existing.status == status
        )
        existing.title = title
        existing.url = url
        existing.excerpt = excerpt
        existing.metrics = metrics
        existing.status = status
        existing.track = track
        existing.state_hash = state_hash
        existing.expires_at = expires_at
        if not unchanged:
            existing.ingested_at = now
        await db.flush()
        return existing


async def expire_missing_official_signals(
    db: AsyncSession,
    *,
    sources: Sequence[str],
    active_signal_ids: set[str],
    now: datetime,
) -> int:
    """Transition vanished official signals to ``expired``."""
    if not sources:
        return 0
    stmt = (
        update(RawNewsEvent)
        .where(
            RawNewsEvent.source.in_(sources),
            RawNewsEvent.status.in_(("potential", "active")),
        )
        .values(status="expired", expires_at=now)
    )
    if active_signal_ids:
        stmt = stmt.where(~RawNewsEvent.signal_id.in_(active_signal_ids))
    result = await db.execute(stmt)
    return affected_rows(result)


async def upsert_safety_incident(
    db: AsyncSession,
    *,
    incident_key: str,
    source: str,
    title: str,
    summary: str,
    scope: str,
    expires_at: datetime,
) -> SafetyIncident:
    stmt = (
        insert(SafetyIncident)
        .values(
            id=uuid.uuid4(),
            incident_key=incident_key,
            source=source,
            title=title,
            summary=summary,
            scope=scope,
            expires_at=expires_at,
        )
        .on_conflict_do_update(
            index_elements=["incident_key"],
            set_={
                "source": source,
                "title": title,
                "summary": summary,
                "scope": scope,
                "expires_at": expires_at,
            },
        )
        .returning(SafetyIncident)
    )
    row = await db.scalar(stmt)
    assert row is not None
    return row


async def list_active_safety_incidents(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int = 10,
) -> list[SafetyIncident]:
    cutoff = now or datetime.now(UTC)
    q = (
        select(SafetyIncident)
        .where(SafetyIncident.expires_at > cutoff)
        .order_by(desc(SafetyIncident.created_at))
        .limit(limit)
    )
    result = await db.scalars(q)
    return list(result.all())


async def list_active_breaking_signals(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int = 2,
) -> list[RawNewsEvent]:
    cutoff = now or datetime.now(UTC)
    q = (
        select(RawNewsEvent)
        .where(
            RawNewsEvent.region == "HK",
            RawNewsEvent.track == "breaking",
            RawNewsEvent.status == "active",
            or_(RawNewsEvent.expires_at.is_(None), RawNewsEvent.expires_at > cutoff),
        )
        .order_by(desc(RawNewsEvent.ingested_at))
        .limit(limit)
    )
    result = await db.scalars(q)
    return list(result.all())


async def list_top_signals(
    db: AsyncSession,
    *,
    limit: int = 20,
    region: str = "HK",
    since: datetime | None = None,
    sources: Sequence[str] | None = None,
) -> list[RawNewsEvent]:
    now = datetime.now(UTC)
    track_rank = case(
        (RawNewsEvent.track == "breaking", 0),
        (RawNewsEvent.track == "calendar", 1),
        else_=2,
    )
    q = select(RawNewsEvent).where(
        RawNewsEvent.region == region,
        RawNewsEvent.status != "expired",
        or_(RawNewsEvent.expires_at.is_(None), RawNewsEvent.expires_at > now),
    )
    if since:
        q = q.where(RawNewsEvent.ingested_at >= since)
    if sources:
        q = q.where(RawNewsEvent.source.in_(sources))
    q = q.order_by(track_rank, desc(RawNewsEvent.ingested_at)).limit(limit)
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
    """Delete all ingested signals, safety incidents, graph edges, topic entities, and question cache."""
    live_questions = await db.execute(delete(LiveQuestion))
    questions = await db.execute(delete(RecommendedQuestions))
    incidents = await db.execute(delete(SafetyIncident))
    edges = await db.execute(delete(Edge))
    signals = await db.execute(delete(RawNewsEvent))
    topics = await db.execute(delete(Entity).where(Entity.entity_type == "topic"))
    await db.commit()
    return {
        "live_questions": affected_rows(live_questions),
        "recommended_questions": affected_rows(questions),
        "safety_incidents": affected_rows(incidents),
        "edges": affected_rows(edges),
        "raw_news_events": affected_rows(signals),
        "topic_entities": affected_rows(topics),
    }
