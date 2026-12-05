import asyncio
import hashlib
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Text,
    and_,
    cast,
    delete,
    desc,
    exists,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Result
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from internal.config import settings
from internal.jobs.queue import (
    JOB_LEASE_MINUTES,
    JOB_RETRY_BASE_SECONDS,
    JOB_RETRY_MAX_SECONDS,
    KIND_QUESTIONS,
)
from internal.memory.embeddings import embed_texts
from internal.memory.models import (
    Attachment,
    AttachmentSession,
    ByokModel,
    ByokProvider,
    ByokRouting,
    Edge,
    EmailVerificationToken,
    Entity,
    InstanceSettings,
    InviteRole,
    Job,
    LlmCallRecord,
    MigrationDoneKey,
    OrganizationMember,
    OrgInvite,
    OrgRole,
    PreviewDraft,
    PreviewImage,
    Product,
    ProductProposal,
    ProposalStatus,
    QuestionNodeStep,
    QuestionRun,
    RawNewsEvent,
    RecommendedQuestions,
    RoutingSlotName,
    Session,
    SessionMessage,
    SocialAccount,
    StorageConfig,
    StorageMigration,
    ToolReceipt,
    User,
)
from internal.memory.product_import import build_search_document
from internal.memory.product_sku import allocate_unique_sku


def url_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _affected_rows(result: Result[Any]) -> int:
    """`rowcount` lives on ``CursorResult`` (DML), not the ``execute`` return type.

    Duck-typed read: unit tests substitute mock results for ``db.execute``."""
    return int(getattr(result, "rowcount", 0) or 0)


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


async def get_company(db: AsyncSession, company_id: uuid.UUID) -> Entity | None:
    return await db.scalar(
        select(Entity).where(Entity.id == company_id, Entity.entity_type == "company")
    )


async def list_companies(db: AsyncSession) -> list[Entity]:
    result = await db.scalars(select(Entity).where(Entity.entity_type == "company"))
    return list(result.all())


async def user_has_org_access(db: AsyncSession, user_id: uuid.UUID, company_id: uuid.UUID) -> bool:
    row = await db.scalar(
        select(OrganizationMember.id).where(
            OrganizationMember.user_id == user_id,
            OrganizationMember.organization_id == company_id,
        )
    )
    return row is not None


async def get_org_membership(
    db: AsyncSession, user_id: uuid.UUID, company_id: uuid.UUID
) -> OrganizationMember | None:
    return await db.scalar(
        select(OrganizationMember).where(
            OrganizationMember.user_id == user_id,
            OrganizationMember.organization_id == company_id,
        )
    )


async def list_org_members(
    db: AsyncSession, company_id: uuid.UUID
) -> list[tuple[OrganizationMember, User]]:
    result = await db.execute(
        select(OrganizationMember, User)
        .join(User, OrganizationMember.user_id == User.id)
        .where(OrganizationMember.organization_id == company_id)
        .order_by(OrganizationMember.created_at)
    )
    return list(result.all())


async def get_org_member_by_email(
    db: AsyncSession, company_id: uuid.UUID, email: str
) -> OrganizationMember | None:
    return await db.scalar(
        select(OrganizationMember)
        .join(User, OrganizationMember.user_id == User.id)
        .where(
            OrganizationMember.organization_id == company_id,
            func.lower(User.email) == email,
        )
    )


async def update_company_name(db: AsyncSession, company: Entity, name: str) -> Entity:
    company.name = name.strip()
    await db.flush()
    return company


async def update_org_member_role(
    db: AsyncSession, membership: OrganizationMember, role: OrgRole
) -> OrganizationMember:
    membership.role = role
    await db.flush()
    return membership


async def update_org_member_limit(
    db: AsyncSession, membership: OrganizationMember, monthly_token_limit: int | None
) -> OrganizationMember:
    """ADR 0041: set/clear a member's platform-key monthly cap (None = unlimited)."""
    membership.monthly_token_limit = monthly_token_limit
    await db.flush()
    return membership


def member_month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Current UTC calendar month as [start, end) — the ADR 0041 usage period."""
    now = now or datetime.now(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start.replace(day=28) + timedelta(days=7)).replace(day=1)
    return start, end


async def sum_member_tokens_by_source(
    db: AsyncSession, *, user_id: uuid.UUID, company_id: uuid.UUID, since: datetime
) -> dict[str, int]:
    """Tokens per key_source spent by one member in one org since ``since`` (ADR 0041).

    The cap counts the member's whole spend — platform key ('env') and org BYOK
    ('org') are both the org's bill. Records flush asynchronously after the call,
    so this lags in-flight turns slightly.
    """
    rows = await db.execute(
        select(
            LlmCallRecord.key_source,
            func.coalesce(func.sum(LlmCallRecord.total_tokens), 0),
        )
        .where(
            LlmCallRecord.user_id == user_id,
            LlmCallRecord.company_id == company_id,
            LlmCallRecord.created_at >= since,
        )
        .group_by(LlmCallRecord.key_source)
    )
    return {src or "": int(total or 0) for src, total in rows.all()}


async def sum_org_tokens_by_source(
    db: AsyncSession, *, company_id: uuid.UUID, since: datetime
) -> dict[uuid.UUID, dict[str, int]]:
    """Tokens per member × key_source for the org since ``since`` (one grouped scan)."""
    rows = await db.execute(
        select(
            LlmCallRecord.user_id,
            LlmCallRecord.key_source,
            func.coalesce(func.sum(LlmCallRecord.total_tokens), 0),
        )
        .where(
            LlmCallRecord.company_id == company_id,
            LlmCallRecord.created_at >= since,
            LlmCallRecord.user_id.is_not(None),
        )
        .group_by(LlmCallRecord.user_id, LlmCallRecord.key_source)
    )
    out: dict[uuid.UUID, dict[str, int]] = {}
    for user_id, source, total in rows.all():
        if user_id is None:
            continue
        out.setdefault(user_id, {})[source or ""] = int(total or 0)
    return out


async def delete_org_member(db: AsyncSession, membership: OrganizationMember) -> None:
    await db.delete(membership)
    await db.flush()


async def user_has_any_org(db: AsyncSession, user_id: uuid.UUID) -> bool:
    row = await db.scalar(
        select(OrganizationMember.id).where(OrganizationMember.user_id == user_id)
    )
    return row is not None


async def list_user_memberships(db: AsyncSession, user_id: uuid.UUID) -> list[OrganizationMember]:
    result = await db.scalars(
        select(OrganizationMember).where(OrganizationMember.user_id == user_id)
    )
    return list(result.all())


async def count_org_members(db: AsyncSession, company_id: uuid.UUID) -> int:
    n = await db.scalar(
        select(func.count())
        .select_from(OrganizationMember)
        .where(OrganizationMember.organization_id == company_id)
    )
    return int(n or 0)


async def delete_company(db: AsyncSession, company: Entity) -> None:
    await db.delete(company)
    await db.flush()


async def _rehome_solo_products_to_mine(
    db: AsyncSession,
    *,
    from_company_id: uuid.UUID,
    to_company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Move all catalog rows onto dest as Mine (ADR 0015). Org SKU wins over Mine dupes."""
    rows = list(
        (await db.scalars(select(Product).where(Product.company_id == from_company_id))).all()
    )
    org_rows = [row for row in rows if row.owner_scope == "org"]
    mine_rows = [row for row in rows if row.owner_scope == "user"]
    taken_skus: set[str] = set()
    for row in org_rows:
        row.company_id = to_company_id
        row.owner_scope = "user"
        row.user_id = user_id
        taken_skus.add(row.sku)
    await db.flush()
    for row in mine_rows:
        if row.sku in taken_skus:
            await db.delete(row)
            continue
        row.company_id = to_company_id
        row.user_id = user_id
        taken_skus.add(row.sku)
    await db.flush()


async def clear_bootstrap_solo_org(
    db: AsyncSession, user_id: uuid.UUID, *, dest_company_id: uuid.UUID
) -> bool:
    """ADR 0013/0015: drop a register-bootstrap org so invite accept can proceed.

    Returns True if the user has no membership, or their only membership was
    sole owner of a single-member org (products rehomed to dest Mine, org
    deleted). Returns False if a real team membership blocks accept (caller
    should 409).
    """
    memberships = await list_user_memberships(db, user_id)
    if not memberships:
        return True
    if len(memberships) != 1:
        return False
    membership = memberships[0]
    if membership.role != "owner":
        return False
    if await count_org_members(db, membership.organization_id) != 1:
        return False
    company = await get_company(db, membership.organization_id)
    if company is None:
        return False
    await _rehome_solo_products_to_mine(
        db,
        from_company_id=company.id,
        to_company_id=dest_company_id,
        user_id=user_id,
    )
    await db.delete(membership)
    await db.flush()
    await delete_company(db, company)
    return True


async def create_org_member(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    role: OrgRole,
    monthly_token_limit: int | None = None,
) -> OrganizationMember:
    membership = OrganizationMember(
        user_id=user_id,
        organization_id=company_id,
        role=role,
        monthly_token_limit=monthly_token_limit,
    )
    db.add(membership)
    await db.flush()
    return membership


async def create_org_invite(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    email: str,
    role: InviteRole,
    token_hash: str,
    invited_by: uuid.UUID,
    expires_at: datetime,
    monthly_token_limit: int | None = None,
) -> OrgInvite:
    invite = OrgInvite(
        organization_id=organization_id,
        email=email,
        role=role,
        token_hash=token_hash,
        invited_by=invited_by,
        expires_at=expires_at,
        monthly_token_limit=monthly_token_limit,
    )
    db.add(invite)
    await db.flush()
    return invite


async def list_pending_org_invites(db: AsyncSession, company_id: uuid.UUID) -> list[OrgInvite]:
    result = await db.scalars(
        select(OrgInvite)
        .where(
            OrgInvite.organization_id == company_id,
            OrgInvite.accepted_at.is_(None),
            OrgInvite.revoked_at.is_(None),
        )
        .order_by(OrgInvite.created_at.desc())
    )
    return list(result.all())


async def get_org_invite(
    db: AsyncSession, company_id: uuid.UUID, invite_id: uuid.UUID
) -> OrgInvite | None:
    return await db.scalar(
        select(OrgInvite).where(
            OrgInvite.id == invite_id,
            OrgInvite.organization_id == company_id,
        )
    )


async def get_org_invite_by_token_hash(db: AsyncSession, token_hash: str) -> OrgInvite | None:
    return await db.scalar(
        select(OrgInvite)
        .options(selectinload(OrgInvite.organization))
        .where(OrgInvite.token_hash == token_hash)
    )


async def revoke_org_invite(db: AsyncSession, invite: OrgInvite) -> OrgInvite:
    invite.revoked_at = datetime.now(UTC)
    await db.flush()
    return invite


async def accept_org_invite(db: AsyncSession, invite: OrgInvite) -> OrgInvite:
    invite.accepted_at = datetime.now(UTC)
    await db.flush()
    return invite


async def get_email_verification_token_by_hash(
    db: AsyncSession, token_hash: str
) -> EmailVerificationToken | None:
    return await db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.token_hash == token_hash)
        .options(selectinload(EmailVerificationToken.user))
    )


async def get_latest_email_verification_token(
    db: AsyncSession, user_id: uuid.UUID
) -> EmailVerificationToken | None:
    return await db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.user_id == user_id)
        .order_by(EmailVerificationToken.created_at.desc())
        .limit(1)
    )


async def update_company_profile(db: AsyncSession, company: Entity, *, patch: dict) -> Entity:
    """Shallow-merge keys into company.profile JSONB (preserves unrelated keys)."""
    from sqlalchemy.orm.attributes import flag_modified

    profile = dict(company.profile or {})
    profile.update(patch)
    company.profile = profile
    flag_modified(company, "profile")
    await db.flush()
    return company


async def save_recommended_questions(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    questions: list[dict],
    source_signal_ids: list[str],
    ttl_hours: int = 12,
) -> RecommendedQuestions:
    now = datetime.now(UTC)
    row = RecommendedQuestions(
        company_id=company_id,
        questions=questions,
        source_signal_ids=source_signal_ids,
        generated_at=now,
        expires_at=now + timedelta(hours=ttl_hours),
    )
    db.add(row)
    await db.flush()
    return row


async def get_latest_questions(
    db: AsyncSession, company_id: uuid.UUID
) -> RecommendedQuestions | None:
    return await db.scalar(
        select(RecommendedQuestions)
        .where(RecommendedQuestions.company_id == company_id)
        .order_by(desc(RecommendedQuestions.generated_at))
        .limit(1)
    )


def _append_history_signals(signal_ids: list[str], question: dict[str, Any]) -> None:
    for sid in question.get("source_signal_ids") or []:
        if sid and str(sid) not in signal_ids:
            signal_ids.append(str(sid))


def _question_history_lists(batches: list[Any]) -> dict[str, list[str]]:
    texts: list[str] = []
    signal_ids: list[str] = []
    for batch in batches:
        for q in batch or []:
            if not isinstance(q, dict):
                continue
            text = (q.get("text") or "").strip()
            if text:
                texts.append(text)
            _append_history_signals(signal_ids, q)
    return {"texts": texts, "signal_ids": signal_ids}


async def list_recent_question_history(
    db: AsyncSession, company_id: uuid.UUID, *, days: int, skip_latest: bool = False
) -> dict[str, list[str]]:
    """Recently served question texts + signal ids (text + trend-combo dedupe)."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    result = await db.scalars(
        select(RecommendedQuestions.questions)
        .where(
            RecommendedQuestions.company_id == company_id,
            RecommendedQuestions.generated_at >= cutoff,
        )
        .order_by(desc(RecommendedQuestions.generated_at))
        .limit(20)
    )
    batches = list(result.all())
    if skip_latest and batches:
        batches = batches[1:]
    return _question_history_lists(batches)


async def get_question_item(
    db: AsyncSession, company_id: uuid.UUID, question_id: str
) -> dict | None:
    """Look up one landing-card question in the company's latest cache (handoff)."""
    row = await get_latest_questions(db, company_id)
    if row is None:
        return None
    for q in row.questions or []:
        if isinstance(q, dict) and str(q.get("id") or "") == question_id:
            return q
    return None


async def create_question_run(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    trigger: str,
) -> QuestionRun:
    run = QuestionRun(company_id=company_id, status="running", trigger=trigger)
    db.add(run)
    await db.flush()
    return run


async def finish_question_run(
    db: AsyncSession,
    run: QuestionRun,
    *,
    status: str,
    quality_flags: list[str] | None = None,
    error: str | None = None,
) -> QuestionRun:
    run.status = status
    run.quality_flags = quality_flags or []
    run.error = error
    run.finished_at = datetime.now(UTC)
    await db.flush()
    return run


async def get_active_question_run(db: AsyncSession, company_id: uuid.UUID) -> QuestionRun | None:
    return await db.scalar(
        select(QuestionRun)
        .where(QuestionRun.company_id == company_id, QuestionRun.status == "running")
        .order_by(desc(QuestionRun.started_at))
        .limit(1)
    )


async def get_latest_question_run(db: AsyncSession, company_id: uuid.UUID) -> QuestionRun | None:
    return await db.scalar(
        select(QuestionRun)
        .where(QuestionRun.company_id == company_id)
        .order_by(desc(QuestionRun.started_at))
        .limit(1)
    )


async def list_question_runs(
    db: AsyncSession, company_id: uuid.UUID, *, limit: int = 20
) -> list[QuestionRun]:
    result = await db.scalars(
        select(QuestionRun)
        .where(QuestionRun.company_id == company_id)
        .order_by(desc(QuestionRun.started_at))
        .limit(limit)
    )
    return list(result.all())


async def save_question_node_step(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    seq: int,
    node: str,
    input: dict,
    output: dict,
) -> QuestionNodeStep:
    step = QuestionNodeStep(run_id=run_id, seq=seq, node=node, input=input, output=output)
    db.add(step)
    await db.flush()
    return step


async def list_question_node_steps(db: AsyncSession, run_id: uuid.UUID) -> list[QuestionNodeStep]:
    result = await db.scalars(
        select(QuestionNodeStep)
        .where(QuestionNodeStep.run_id == run_id)
        .order_by(QuestionNodeStep.seq)
    )
    return list(result.all())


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
        "recommended_questions": _affected_rows(questions),
        "edges": _affected_rows(edges),
        "raw_news_events": _affected_rows(signals),
        "topic_entities": _affected_rows(topics),
    }


async def create_session(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    mode: str = "CHAT",
) -> Session:
    row = Session(user_id=user_id, company_id=company_id, mode=mode, state={})
    db.add(row)
    await db.flush()
    return row


async def get_session(db: AsyncSession, session_id: uuid.UUID) -> Session | None:
    return await db.scalar(select(Session).where(Session.id == session_id))


async def lock_session_for_update(db: AsyncSession, session_id: uuid.UUID) -> None:
    """Take ``FOR UPDATE`` on the session row before ``latest.revision + 1`` so
    concurrent draft/media edits queue instead of colliding on
    ``uq_preview_drafts_session_revision``.
    """
    await db.execute(select(Session.id).where(Session.id == session_id).with_for_update())


async def list_user_sessions(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID | None = None,
    limit: int = 40,
) -> list[tuple[Session, str | None]]:
    """Return sessions pinned-first then newest, with display title."""
    first_user = (
        select(SessionMessage.content)
        .where(
            SessionMessage.session_id == Session.id,
            SessionMessage.role == "user",
        )
        .order_by(SessionMessage.created_at.asc())
        .limit(1)
        .correlate(Session)
        .scalar_subquery()
    )
    stmt = select(Session, first_user).where(Session.user_id == user_id)
    if company_id is not None:
        stmt = stmt.where(Session.company_id == company_id)
    stmt = stmt.order_by(desc(Session.pinned), desc(Session.updated_at)).limit(limit)
    rows = (await db.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_user_sessions(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    q: str,
    company_id: uuid.UUID | None = None,
    limit: int = 40,
) -> list[tuple[Session, str | None, str | None, dict | None]]:
    """Search everything the user can see in a session (case-insensitive):
    title, chat messages, brief + current draft (``sessions.state`` JSONB),
    and all draft revisions (``preview_drafts.copy`` JSONB).

    Returns (session, first-user preview, first matching message content,
    latest matching draft copy). Flat newest-first order — pinned grouping
    is a browse-mode concern.
    """
    pattern = f"%{_escape_like(q)}%"
    first_user = (
        select(SessionMessage.content)
        .where(
            SessionMessage.session_id == Session.id,
            SessionMessage.role == "user",
        )
        .order_by(SessionMessage.created_at.asc())
        .limit(1)
        .correlate(Session)
        .scalar_subquery()
    )
    content_match = SessionMessage.content.ilike(pattern, escape="\\")
    first_match = (
        select(SessionMessage.content)
        .where(SessionMessage.session_id == Session.id, content_match)
        .order_by(SessionMessage.created_at.asc())
        .limit(1)
        .correlate(Session)
        .scalar_subquery()
    )
    state_match = cast(Session.state, Text).ilike(pattern, escape="\\")
    draft_copy_match = cast(PreviewDraft.copy, Text).ilike(pattern, escape="\\")
    latest_matching_draft = (
        select(PreviewDraft.copy)
        .where(PreviewDraft.session_id == Session.id, draft_copy_match)
        .order_by(PreviewDraft.revision.desc())
        .limit(1)
        .correlate(Session)
        .scalar_subquery()
    )
    stmt = (
        select(Session, first_user, first_match, latest_matching_draft)
        .where(Session.user_id == user_id)
        .where(
            or_(
                Session.title.ilike(pattern, escape="\\"),
                exists(
                    select(SessionMessage.id).where(
                        SessionMessage.session_id == Session.id,
                        content_match,
                    )
                ),
                state_match,
                exists(
                    select(PreviewDraft.id).where(
                        PreviewDraft.session_id == Session.id,
                        draft_copy_match,
                    )
                ),
            )
        )
        .order_by(desc(Session.updated_at))
        .limit(limit)
    )
    if company_id is not None:
        stmt = stmt.where(Session.company_id == company_id)
    rows = (await db.execute(stmt)).all()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def touch_session(session: Session) -> None:
    """Bump recency so history lists reorder after a turn.

    ``updated_at`` uses SQLAlchemy ``onupdate``, which only fires when the ORM
    row is dirty. A follow-up chat turn often writes an equal JSONB ``state``,
    so the row is skipped and an old session stays buried.
    """
    session.updated_at = datetime.now(UTC)


async def update_session_meta(
    db: AsyncSession,
    session: Session,
    *,
    title: str | None = None,
    clear_title: bool = False,
    pinned: bool | None = None,
) -> Session:
    if clear_title:
        session.title = None
    elif title is not None:
        cleaned = title.strip()[:200]
        session.title = cleaned or None
    if pinned is not None:
        session.pinned = pinned
    await db.flush()
    return session


async def delete_session(db: AsyncSession, session: Session) -> None:
    await db.delete(session)
    await db.flush()


async def list_session_attachments(db: AsyncSession, session_id: uuid.UUID) -> list[Attachment]:
    """Attachments this session references via the attachment_sessions join
    (ADR 0047 §13) — hydration reads the join, never ``session_id`` alone."""
    stmt = (
        select(Attachment)
        .join(AttachmentSession, AttachmentSession.attachment_id == Attachment.id)
        .where(AttachmentSession.session_id == session_id)
        .order_by(Attachment.created_at)
    )
    return list((await db.scalars(stmt)).all())


async def _release_one_attachment(
    db: AsyncSession,
    row: Attachment,
    session_id: uuid.UUID,
    keys: list[str],
    transcript_key: Callable[[uuid.UUID | str], str],
) -> None:
    if row.owner_scope != "session":
        # Saved/library rows survive; detach so the FK cascade spares them.
        if row.session_id == session_id:
            row.session_id = None
        return
    other_refs = await db.scalar(
        select(func.count())
        .select_from(AttachmentSession)
        .where(
            AttachmentSession.attachment_id == row.id,
            AttachmentSession.session_id != session_id,
        )
    )
    if other_refs:
        # Shared by fork(s) — detach so the session FK cascade spares it.
        if row.session_id == session_id:
            row.session_id = None
        return
    keys.append(row.object_key)
    keys.append(transcript_key(row.id))
    await db.delete(row)


async def release_session_attachments(db: AsyncSession, session_id: uuid.UUID) -> list[str]:
    """ADR 0047 §13 GC — run BEFORE the session row is deleted.

    Scratch rows (``owner_scope='session'``) die only when this session's join
    was the last reference; shared survivors and saved/library rows get
    ``session_id`` cleared so the session-delete FK cascade cannot kill them.
    Deletes attachment rows (chunks + join rows cascade) and returns the
    object keys whose bytes must be deleted after commit — including each
    deleted row's ``transcript.json`` (ADR 0048 §4), whose absence is harmless
    since ``delete_key`` is idempotent.
    """
    from internal.media.storage import attachment_transcript_key
    attachment_ids = set(
        (
            await db.scalars(
                select(AttachmentSession.attachment_id).where(
                    AttachmentSession.session_id == session_id
                )
            )
        ).all()
    )
    attachment_ids.update(
        (await db.scalars(select(Attachment.id).where(Attachment.session_id == session_id))).all()
    )
    if not attachment_ids:
        return []
    rows = await db.scalars(select(Attachment).where(Attachment.id.in_(attachment_ids)))
    keys: list[str] = []
    for row in rows:
        await _release_one_attachment(db, row, session_id, keys, attachment_transcript_key)
    await db.flush()
    return keys


async def add_session_message(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    role: str,
    content: str,
    metadata: dict | None = None,
    created_at: datetime | None = None,
) -> SessionMessage:
    row = SessionMessage(
        session_id=session_id,
        role=role,
        content=content,
        metadata_=metadata or {},
    )
    if created_at is not None:
        # Fork copies keep the original timeline (ADR 0017); without this every
        # copied row shares one transaction timestamp and ordering is unstable.
        row.created_at = created_at
    else:
        # server_default=func.now() is the TRANSACTION clock — a user row and
        # its assistant reply written in one commit would tie, and
        # ORDER BY created_at then has no stable order (assistant surfaced
        # above the question it answered). Stamp real time per row instead.
        row.created_at = datetime.now(UTC)
    db.add(row)
    await db.flush()
    return row


async def list_session_messages(db: AsyncSession, session_id: uuid.UUID) -> list[SessionMessage]:
    result = await db.scalars(
        select(SessionMessage)
        .where(SessionMessage.session_id == session_id)
        .order_by(SessionMessage.created_at)
    )
    return list(result.all())


async def count_session_forks(db: AsyncSession, session_id: uuid.UUID) -> int:
    """How many sessions were forked directly from this session (ADR 0017)."""
    return int(
        await db.scalar(
            select(func.count(Session.id)).where(Session.forked_from_session_id == session_id)
        )
        or 0
    )


async def list_forks_for_messages(db: AsyncSession, message_ids: list[uuid.UUID]) -> list[Session]:
    """Sessions forked from any of these messages, oldest first (ADR 0017)."""
    if not message_ids:
        return []
    rows = await db.scalars(
        select(Session)
        .where(Session.forked_from_message_id.in_(message_ids))
        .order_by(Session.created_at)
    )
    return list(rows.all())


async def delete_session_messages_by_ids(
    db: AsyncSession,
    session_id: uuid.UUID,
    message_ids: list[uuid.UUID],
) -> int:
    """Delete specific messages belonging to a session. Returns rows deleted."""
    if not message_ids:
        return 0
    result = await db.execute(
        delete(SessionMessage).where(
            SessionMessage.session_id == session_id,
            SessionMessage.id.in_(message_ids),
        )
    )
    await db.flush()
    return _affected_rows(result)


async def insert_preview_image(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    url: str | None,
    plan: dict | None,
    format: str = "single",
    role: str = "primary",
    seq: int = 0,
    status: str = "ready",
) -> PreviewImage:
    """Append-only image version (ADR 0008). Never mutate plan/url of returned rows later."""
    row = PreviewImage(
        session_id=session_id,
        seq=seq,
        role=role,
        format=format,
        status=status,
        url=url,
        plan=dict(plan or {}),
    )
    db.add(row)
    await db.flush()
    return row


async def get_preview_image(db: AsyncSession, image_id: uuid.UUID) -> PreviewImage | None:
    return await db.scalar(select(PreviewImage).where(PreviewImage.id == image_id))


async def get_preview_images_by_ids(
    db: AsyncSession, image_ids: list[uuid.UUID]
) -> list[PreviewImage]:
    if not image_ids:
        return []
    rows = (await db.scalars(select(PreviewImage).where(PreviewImage.id.in_(image_ids)))).all()
    by_id = {r.id: r for r in rows}
    return [by_id[i] for i in image_ids if i in by_id]


async def list_session_media_refs(db: AsyncSession, session_id: uuid.UUID) -> list[str]:
    """All stored preview_images.url + preview_drafts.image_url for a session (ADR 0024 GC)."""
    images = (
        await db.scalars(
            select(PreviewImage.url).where(
                PreviewImage.session_id == session_id,
                PreviewImage.url.is_not(None),
            )
        )
    ).all()
    drafts = (
        await db.scalars(
            select(PreviewDraft.image_url).where(
                PreviewDraft.session_id == session_id,
                PreviewDraft.image_url.is_not(None),
            )
        )
    ).all()
    return [u for u in (*images, *drafts) if u]


async def list_matching_media_refs(db: AsyncSession, key: str) -> list[str]:
    """Candidate remaining refs that may peel to ``key`` (refcount after session delete)."""
    like = f"%{key}"
    images = (
        await db.scalars(
            select(PreviewImage.url).where(
                or_(PreviewImage.url == key, PreviewImage.url.like(like))
            )
        )
    ).all()
    drafts = (
        await db.scalars(
            select(PreviewDraft.image_url).where(
                or_(PreviewDraft.image_url == key, PreviewDraft.image_url.like(like))
            )
        )
    ).all()
    return [u for u in (*images, *drafts) if u]


async def upsert_preview_draft(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    revision: int,
    copy: dict,
    image_url: str | None,
    image_plan: dict | None,
    source_signal_ids: list[str],
    approval_token: str,
    platform: str | None = None,
    media_ids: list[uuid.UUID] | None = None,
    created_at: datetime | None = None,
) -> PreviewDraft:
    row = PreviewDraft(
        session_id=session_id,
        revision=revision,
        copy=copy,
        image_url=image_url,
        image_plan=image_plan,
        media_ids=list(media_ids or []),
        source_signal_ids=source_signal_ids,
        approval_token=approval_token,
        platform=platform,
    )
    if created_at is not None:
        row.created_at = created_at
    db.add(row)
    await db.flush()
    return row


async def delete_preview_drafts_above(
    db: AsyncSession, session_id: uuid.UUID, revision: int
) -> int:
    """Drop unaccepted pending revisions so Discard restores the last accepted row."""
    result = await db.execute(
        delete(PreviewDraft).where(
            PreviewDraft.session_id == session_id,
            PreviewDraft.revision > revision,
        )
    )
    await db.flush()
    return _affected_rows(result)


async def get_latest_preview_draft(db: AsyncSession, session_id: uuid.UUID) -> PreviewDraft | None:
    return await db.scalar(
        select(PreviewDraft)
        .where(PreviewDraft.session_id == session_id)
        .order_by(desc(PreviewDraft.revision))
        .limit(1)
    )


async def get_preview_draft_as_of(
    db: AsyncSession, session_id: uuid.UUID, as_of: datetime
) -> PreviewDraft | None:
    """Latest draft revision that existed at `as_of` (ADR 0017 time-aligned fork)."""
    return await db.scalar(
        select(PreviewDraft)
        .where(
            PreviewDraft.session_id == session_id,
            PreviewDraft.created_at <= as_of,
        )
        .order_by(desc(PreviewDraft.revision))
        .limit(1)
    )


async def get_preview_draft_by_token(
    db: AsyncSession, session_id: uuid.UUID, approval_token: str
) -> PreviewDraft | None:
    return await db.scalar(
        select(PreviewDraft).where(
            PreviewDraft.session_id == session_id,
            PreviewDraft.approval_token == approval_token,
        )
    )


async def get_tool_receipt_by_idempotency(
    db: AsyncSession, idempotency_key: str
) -> ToolReceipt | None:
    return await db.scalar(
        select(ToolReceipt).where(ToolReceipt.idempotency_key == idempotency_key)
    )


async def create_tool_receipt(
    db: AsyncSession,
    *,
    session_id: uuid.UUID | None,
    user_id: uuid.UUID,
    tool_name: str,
    idempotency_key: str,
    status: str,
    request: dict,
    response: dict,
) -> ToolReceipt:
    row = ToolReceipt(
        session_id=session_id,
        user_id=user_id,
        tool_name=tool_name,
        idempotency_key=idempotency_key,
        status=status,
        request=request,
        response=response,
    )
    db.add(row)
    await db.flush()
    return row


# ADR 0041: publish-approval queue lifecycle on tool_receipts.status.
PUBLISH_TOOL_NAME = "publish_social_post"
PUBLISH_INFLIGHT = "inflight"
PUBLISH_PENDING_APPROVAL = "pending_approval"
PUBLISH_REJECTED = "rejected"
PUBLISH_SUPERSEDED = "superseded"


async def get_latest_publish_receipt(db: AsyncSession, session_id: uuid.UUID) -> ToolReceipt | None:
    return await db.scalar(
        select(ToolReceipt)
        .where(
            ToolReceipt.session_id == session_id,
            ToolReceipt.tool_name == PUBLISH_TOOL_NAME,
        )
        .order_by(ToolReceipt.created_at.desc())
        .limit(1)
    )


async def list_pending_publish_approvals(
    db: AsyncSession, company_id: uuid.UUID
) -> list[tuple[ToolReceipt, Session, User]]:
    """Org publish-approval queue: parked receipts + session + requester."""
    result = await db.execute(
        select(ToolReceipt, Session, User)
        .join(Session, ToolReceipt.session_id == Session.id)
        .join(User, ToolReceipt.user_id == User.id)
        .where(
            Session.company_id == company_id,
            ToolReceipt.tool_name == PUBLISH_TOOL_NAME,
            ToolReceipt.status == PUBLISH_PENDING_APPROVAL,
        )
        .order_by(ToolReceipt.created_at.asc())
    )
    return [(receipt, session, user) for receipt, session, user in result.all()]


async def get_publish_approval_receipt(
    db: AsyncSession,
    company_id: uuid.UUID,
    receipt_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> tuple[ToolReceipt, Session] | None:
    """Org-scoped publish receipt lookup for approve/reject (ADR 0041)."""
    stmt = (
        select(ToolReceipt, Session)
        .join(Session, ToolReceipt.session_id == Session.id)
        .where(
            ToolReceipt.id == receipt_id,
            Session.company_id == company_id,
            ToolReceipt.tool_name == PUBLISH_TOOL_NAME,
        )
    )
    if for_update:
        stmt = stmt.with_for_update(of=ToolReceipt)
    row = (await db.execute(stmt)).first()
    return (row[0], row[1]) if row else None


async def supersede_pending_publish_approvals(
    db: AsyncSession, *, session_id: uuid.UUID, exclude_receipt_id: uuid.UUID | None = None
) -> int:
    """Park a newer request → older parked receipts for the session go 'superseded'."""
    stmt = (
        update(ToolReceipt)
        .where(
            ToolReceipt.session_id == session_id,
            ToolReceipt.tool_name == PUBLISH_TOOL_NAME,
            ToolReceipt.status == PUBLISH_PENDING_APPROVAL,
        )
        .values(status=PUBLISH_SUPERSEDED)
    )
    if exclude_receipt_id is not None:
        stmt = stmt.where(ToolReceipt.id != exclude_receipt_id)
    result = await db.execute(stmt)
    return _affected_rows(result)


async def list_products(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    owner_scope: str,
    user_id: uuid.UUID | None = None,
    status: str | None = "active",
) -> list[Product]:
    stmt = select(Product).where(
        Product.company_id == company_id,
        Product.owner_scope == owner_scope,
    )
    if owner_scope == "user":
        if user_id is None:
            return []
        stmt = stmt.where(Product.user_id == user_id)
    if status is not None:
        stmt = stmt.where(Product.status == status)
    stmt = stmt.order_by(Product.name.asc(), Product.sku.asc())
    result = await db.scalars(stmt)
    return list(result.all())


async def list_org_skus(
    db: AsyncSession, *, company_id: uuid.UUID, status: str = "active"
) -> set[str]:
    rows = await db.scalars(
        select(Product.sku).where(
            Product.company_id == company_id,
            Product.owner_scope == "org",
            Product.status == status,
        )
    )
    return set(rows.all())


async def get_product(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    product_id: uuid.UUID,
) -> Product | None:
    return await db.scalar(
        select(Product).where(Product.id == product_id, Product.company_id == company_id)
    )


async def upsert_product_row(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    owner_scope: str,
    user_id: uuid.UUID | None,
    sku: str,
    name: str,
    search_document: str,
    profile: dict,
    embedding: list[float] | None = None,
    embed: bool = True,
    create_only: bool = False,
) -> tuple[Product, bool]:
    """Upsert by SKU. Returns (row, created). Reactivates archived rows.

    When ``create_only`` is True, an existing SKU is returned unchanged
    (``created=False``) so callers can 409 instead of silently replacing.

    When ``embedding`` is omitted and ``embed`` is True, embeds ``search_document``
    inline (COLLECT K4 re-embed on upsert).
    """
    from sqlalchemy.orm.attributes import flag_modified

    if embedding is None and embed:
        vecs = await asyncio.to_thread(embed_texts, [search_document])
        embedding = vecs[0] if vecs else None

    stmt = select(Product).where(
        Product.company_id == company_id,
        Product.owner_scope == owner_scope,
        Product.sku == sku,
    )
    if owner_scope == "user":
        stmt = stmt.where(Product.user_id == user_id)
    else:
        stmt = stmt.where(Product.user_id.is_(None))

    existing = await db.scalar(stmt)
    if existing:
        if create_only:
            return existing, False
        existing.name = name
        existing.search_document = search_document
        existing.profile = profile
        existing.status = "active"
        if embed or embedding is not None:
            existing.embedding = embedding
        flag_modified(existing, "profile")
        await db.flush()
        return existing, False

    row = Product(
        company_id=company_id,
        owner_scope=owner_scope,
        user_id=user_id if owner_scope == "user" else None,
        sku=sku,
        name=name,
        search_document=search_document,
        profile=profile,
        embedding=embedding,
        status="active",
    )
    db.add(row)
    await db.flush()
    return row, True


async def archive_product(db: AsyncSession, product: Product) -> Product:
    product.status = "archived"
    await db.flush()
    return product


async def get_scoped_product_by_sku(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    owner_scope: str,
    user_id: uuid.UUID | None,
    sku: str,
    exclude_id: uuid.UUID | None = None,
) -> Product | None:
    stmt = select(Product).where(
        Product.company_id == company_id,
        Product.owner_scope == owner_scope,
        Product.sku == sku,
    )
    if owner_scope == "user":
        stmt = stmt.where(Product.user_id == user_id)
    else:
        stmt = stmt.where(Product.user_id.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(Product.id != exclude_id)
    return await db.scalar(stmt)


async def next_unique_sku(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    owner_scope: str,
    user_id: uuid.UUID | None,
    preferred: str,
    exclude_id: uuid.UUID | None = None,
) -> str:
    base = preferred.strip() or "SKU"
    stmt = select(Product.sku).where(
        Product.company_id == company_id,
        Product.owner_scope == owner_scope,
        or_(Product.sku == base, Product.sku.startswith(f"{base}-")),
    )
    if owner_scope == "user":
        stmt = stmt.where(Product.user_id == user_id)
    else:
        stmt = stmt.where(Product.user_id.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(Product.id != exclude_id)
    taken = set(await db.scalars(stmt))
    return allocate_unique_sku(preferred, taken)


async def update_manual_product(
    db: AsyncSession,
    product: Product,
    *,
    sku: str,
    name: str,
    notes: str = "",
) -> Product:
    """Patch name / SKU / notes; keep other profile keys (import columns)."""
    from sqlalchemy.orm.attributes import flag_modified

    profile = {
        str(key): value if isinstance(value, str) else str(value)
        for key, value in (product.profile or {}).items()
        if value is not None and str(value).strip()
    }
    profile["name"] = name
    profile["sku"] = sku
    if notes:
        profile["notes"] = notes
    else:
        profile.pop("notes", None)

    search_document = build_search_document(profile, sku=sku, name=name)
    vecs = await asyncio.to_thread(embed_texts, [search_document])
    product.sku = sku
    product.name = name
    product.profile = profile
    product.search_document = search_document
    product.status = "active"
    if vecs:
        product.embedding = vecs[0]
    flag_modified(product, "profile")
    await db.flush()
    return product


async def create_manual_product(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    owner_scope: str,
    user_id: uuid.UUID | None,
    sku: str,
    name: str,
    notes: str = "",
) -> tuple[Product, bool]:
    profile: dict[str, str] = {"name": name, "sku": sku}
    if notes:
        profile["notes"] = notes
    search_document = build_search_document(profile, sku=sku, name=name)
    return await upsert_product_row(
        db,
        company_id=company_id,
        owner_scope=owner_scope,
        user_id=user_id,
        sku=sku,
        name=name,
        search_document=search_document,
        profile=profile,
        create_only=True,
    )


async def get_org_product_by_sku(
    db: AsyncSession, *, company_id: uuid.UUID, sku: str
) -> Product | None:
    return await db.scalar(
        select(Product).where(
            Product.company_id == company_id,
            Product.owner_scope == "org",
            Product.sku == sku,
            Product.status == "active",
        )
    )


async def get_pending_proposal_by_sku(
    db: AsyncSession, *, company_id: uuid.UUID, sku: str
) -> ProductProposal | None:
    return await db.scalar(
        select(ProductProposal).where(
            ProductProposal.company_id == company_id,
            ProductProposal.sku == sku,
            ProductProposal.status == "pending",
        )
    )


async def pending_proposal_ids_for_skus(
    db: AsyncSession, *, company_id: uuid.UUID, skus: list[str]
) -> dict[str, uuid.UUID]:
    if not skus:
        return {}
    rows = await db.execute(
        select(ProductProposal.sku, ProductProposal.id).where(
            ProductProposal.company_id == company_id,
            ProductProposal.status == "pending",
            ProductProposal.sku.in_(skus),
        )
    )
    return {sku: pid for sku, pid in rows.all()}


async def create_product_proposal(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    source_product: Product,
    proposed_by: uuid.UUID,
) -> ProductProposal:
    row = ProductProposal(
        company_id=company_id,
        source_product_id=source_product.id,
        proposed_by=proposed_by,
        sku=source_product.sku,
        name=source_product.name,
        profile=dict(source_product.profile or {}),
        status="pending",
    )
    db.add(row)
    await db.flush()
    return row


async def get_product_proposal(
    db: AsyncSession, *, company_id: uuid.UUID, proposal_id: uuid.UUID
) -> ProductProposal | None:
    return await db.scalar(
        select(ProductProposal).where(
            ProductProposal.id == proposal_id,
            ProductProposal.company_id == company_id,
        )
    )


async def list_product_proposals(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    status: str | None = "pending",
) -> list[ProductProposal]:
    stmt = select(ProductProposal).where(ProductProposal.company_id == company_id)
    if status is not None:
        stmt = stmt.where(ProductProposal.status == status)
    stmt = stmt.order_by(ProductProposal.created_at.desc())
    result = await db.scalars(stmt)
    return list(result.all())


async def mark_proposal_reviewed(
    db: AsyncSession,
    proposal: ProductProposal,
    *,
    status: ProposalStatus,
    reviewed_by: uuid.UUID,
) -> ProductProposal:
    proposal.status = status
    proposal.reviewed_by = reviewed_by
    proposal.reviewed_at = datetime.now(UTC)
    await db.flush()
    return proposal


ROUTING_SLOT_COLUMNS: tuple[tuple[RoutingSlotName, str], ...] = (
    ("cheap", "cheap_model_id"),
    ("medium", "medium_model_id"),
    ("strong", "strong_model_id"),
    ("image", "image_model_id"),
)


async def get_byok_routing(db: AsyncSession, company_id: uuid.UUID) -> ByokRouting | None:
    return await db.get(ByokRouting, company_id)


async def list_byok_providers(db: AsyncSession, company_id: uuid.UUID) -> list[ByokProvider]:
    stmt = (
        select(ByokProvider)
        .where(ByokProvider.company_id == company_id)
        .order_by(ByokProvider.created_at.asc())
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def get_byok_provider(
    db: AsyncSession, company_id: uuid.UUID, provider_id: uuid.UUID
) -> ByokProvider | None:
    stmt = select(ByokProvider).where(
        ByokProvider.company_id == company_id,
        ByokProvider.id == provider_id,
    )
    return await db.scalar(stmt)


async def create_byok_provider(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    label: str,
    provider_type: str,
    api_key_encrypted: str,
    key_last4: str,
    api_base: str | None,
    created_by: uuid.UUID | None,
) -> ByokProvider:
    row = ByokProvider(
        company_id=company_id,
        label=label,
        provider_type=provider_type,
        api_key_encrypted=api_key_encrypted,
        key_last4=key_last4,
        api_base=api_base,
        created_by=created_by,
        updated_by=created_by,
    )
    db.add(row)
    await db.flush()
    return row


async def list_byok_models(db: AsyncSession, company_id: uuid.UUID) -> list[ByokModel]:
    stmt = (
        select(ByokModel)
        .where(ByokModel.company_id == company_id)
        .options(selectinload(ByokModel.provider))
        .order_by(ByokModel.created_at.asc())
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def list_byok_models_for_provider(
    db: AsyncSession, company_id: uuid.UUID, provider_id: uuid.UUID
) -> list[ByokModel]:
    stmt = select(ByokModel).where(
        ByokModel.company_id == company_id,
        ByokModel.provider_id == provider_id,
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def get_byok_model(
    db: AsyncSession, company_id: uuid.UUID, model_pk: uuid.UUID
) -> ByokModel | None:
    stmt = (
        select(ByokModel)
        .where(ByokModel.company_id == company_id, ByokModel.id == model_pk)
        .options(selectinload(ByokModel.provider))
    )
    return await db.scalar(stmt)


async def get_byok_model_by_provider_model(
    db: AsyncSession,
    company_id: uuid.UUID,
    provider_id: uuid.UUID,
    model_id: str,
) -> ByokModel | None:
    stmt = (
        select(ByokModel)
        .where(
            ByokModel.company_id == company_id,
            ByokModel.provider_id == provider_id,
            ByokModel.model_id == model_id,
        )
        .options(selectinload(ByokModel.provider))
    )
    return await db.scalar(stmt)


async def create_byok_model(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    provider_id: uuid.UUID,
    model_id: str,
    capability: str,
    capability_source: str,
) -> ByokModel:
    row = ByokModel(
        company_id=company_id,
        provider_id=provider_id,
        model_id=model_id,
        capability=capability,
        capability_source=capability_source,
    )
    db.add(row)
    await db.flush()
    return row


async def upsert_byok_routing(
    db: AsyncSession,
    company_id: uuid.UUID,
    *,
    cheap_model_id: uuid.UUID | None,
    medium_model_id: uuid.UUID | None,
    strong_model_id: uuid.UUID | None,
    image_model_id: uuid.UUID | None,
) -> ByokRouting:
    row = await get_byok_routing(db, company_id)
    if row is None:
        row = ByokRouting(
            company_id=company_id,
            cheap_model_id=cheap_model_id,
            medium_model_id=medium_model_id,
            strong_model_id=strong_model_id,
            image_model_id=image_model_id,
        )
        db.add(row)
    else:
        row.cheap_model_id = cheap_model_id
        row.medium_model_id = medium_model_id
        row.strong_model_id = strong_model_id
        row.image_model_id = image_model_id
    await db.flush()
    return row


def routing_slots_for_model(routing: ByokRouting | None, model_pk: uuid.UUID) -> list[RoutingSlotName]:
    if routing is None:
        return []
    return [slot for slot, column in ROUTING_SLOT_COLUMNS if getattr(routing, column) == model_pk]


def routing_slots_for_models(routing: ByokRouting | None, model_pks: set[uuid.UUID]) -> list[RoutingSlotName]:
    if routing is None or not model_pks:
        return []
    return [slot for slot, column in ROUTING_SLOT_COLUMNS if getattr(routing, column) in model_pks]


async def list_byok_models_by_ids(
    db: AsyncSession,
    company_id: uuid.UUID,
    model_ids: list[uuid.UUID],
) -> list[ByokModel]:
    if not model_ids:
        return []
    stmt = select(ByokModel).where(
        ByokModel.company_id == company_id,
        ByokModel.id.in_(model_ids),
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def list_byok_providers_by_ids(
    db: AsyncSession,
    company_id: uuid.UUID,
    provider_ids: list[uuid.UUID],
) -> list[ByokProvider]:
    if not provider_ids:
        return []
    stmt = select(ByokProvider).where(
        ByokProvider.company_id == company_id,
        ByokProvider.id.in_(provider_ids),
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def get_social_account(
    db: AsyncSession, company_id: uuid.UUID, platform: str = "instagram"
) -> SocialAccount | None:
    return await db.scalar(
        select(SocialAccount).where(
            SocialAccount.company_id == company_id,
            SocialAccount.platform == platform,
        )
    )


async def get_social_account_by_id(db: AsyncSession, row_id: uuid.UUID) -> SocialAccount | None:
    return await db.get(SocialAccount, row_id)


def social_account_is_connected(row: SocialAccount | None) -> bool:
    """True when Confirm can publish with this row (not an OAuth placeholder)."""
    if row is None:
        return False
    return bool((row.ig_user_id or "").strip() and (row.token_last4 or "").strip())


async def list_social_accounts(db: AsyncSession, company_id: uuid.UUID) -> list[SocialAccount]:
    stmt = (
        select(SocialAccount)
        .where(SocialAccount.company_id == company_id)
        .order_by(SocialAccount.created_at.asc())
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def upsert_social_account(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    platform: str,
    ig_user_id: str,
    access_token_encrypted: str,
    token_last4: str,
    expires_at: datetime | None,
    created_by: uuid.UUID | None,
) -> SocialAccount:
    row = await get_social_account(db, company_id, platform)
    if row is None:
        row = SocialAccount(
            company_id=company_id,
            platform=platform,
            ig_user_id=ig_user_id,
            access_token_encrypted=access_token_encrypted,
            token_last4=token_last4,
            expires_at=expires_at,
            created_by=created_by,
            last_error_kind=None,
        )
        db.add(row)
    else:
        row.ig_user_id = ig_user_id
        row.access_token_encrypted = access_token_encrypted
        row.token_last4 = token_last4
        row.expires_at = expires_at
        row.last_error_kind = None
        row.last_verified_at = None
    await db.flush()
    return row


def social_pending_state_clear(row: SocialAccount) -> None:
    """Clear OAuth pending state after the exchange ends (success or failure)."""
    row.oauth_connect_state = None


async def abort_social_oauth_row(db: AsyncSession, row: SocialAccount) -> None:
    """Drop pending OAuth without disconnecting an already-linked account."""
    if social_account_is_connected(row):
        social_pending_state_clear(row)
    else:
        await db.delete(row)
    await db.flush()


async def cancel_social_oauth(
    db: AsyncSession, company_id: uuid.UUID, platform: str = "instagram"
) -> None:
    """Editor abort of an in-flight connect (timeout, cancel, popup closed)."""
    row = await get_social_account(db, company_id, platform)
    if row is None or not row.oauth_connect_state:
        return
    await abort_social_oauth_row(db, row)


async def find_social_account_by_oauth_state(db: AsyncSession, state: str) -> SocialAccount | None:
    """Resolve the SocialAccount row from a callback state.

    BYO state is `{row_id}:{blob}`; relay state prefixes the registry slug —
    `{instance_id}:{row_id}:{blob}` — so take whichever segment parses as a
    UUID.
    """
    for segment in (state or "").split(":")[:2]:
        try:
            row_uuid = uuid.UUID(segment)
        except (ValueError, AttributeError):
            continue
        return await get_social_account_by_id(db, row_uuid)
    return None


async def clear_social_oauth_state_for_state(db: AsyncSession, state: str | None) -> None:
    """Clear pending OAuth state after a failed / aborted callback.

    First-time connect leaves an empty placeholder — delete it so list /
    Confirm stay not-connected. Rotate keeps the already-connected row.
    """
    if not state:
        return
    row = await find_social_account_by_oauth_state(db, state)
    if row is None:
        return
    await abort_social_oauth_row(db, row)


async def delete_social_account(
    db: AsyncSession, company_id: uuid.UUID, platform: str = "instagram"
) -> bool:
    row = await get_social_account(db, company_id, platform)
    if row is None:
        return False
    await db.delete(row)
    return True


async def delete_social_accounts_by_ig_user_id(db: AsyncSession, ig_user_id: str) -> int:
    """Meta platform callbacks (ADR 0033): drop every connection an IG user
    has across orgs — the deauthorize/data-deletion payload only carries the
    user id, not a company."""
    result = await db.execute(delete(SocialAccount).where(SocialAccount.ig_user_id == ig_user_id))
    return _affected_rows(result)


# --- Media storage config / migrate (ADR 0025) ---

OPEN_MIGRATION_STATES = (
    "validating",
    "copying",
    "verifying",
    "ready_to_flip",
    "flipping",
    "completed",
    "cleaning",
)


async def get_active_storage_config(db: AsyncSession) -> StorageConfig | None:
    return await db.scalar(select(StorageConfig).where(StorageConfig.active.is_(True)))


async def get_storage_config(db: AsyncSession, config_id: uuid.UUID) -> StorageConfig | None:
    return await db.get(StorageConfig, config_id)


async def list_storage_configs(db: AsyncSession) -> list[StorageConfig]:
    return list((await db.scalars(select(StorageConfig))).all())


async def insert_storage_config(
    db: AsyncSession,
    *,
    backend: str,
    bucket: str | None = None,
    endpoint_url: str | None = None,
    region: str = "us-east-1",
    public_base_url: str | None = None,
    access_key: str | None = None,
    secret_key_encrypted: str | None = None,
    secret_last4: str | None = None,
    seeded_from_env: bool = False,
    active: bool = False,
    company_id: uuid.UUID | None = None,
) -> StorageConfig:
    row = StorageConfig(
        company_id=company_id,
        backend=backend,
        bucket=bucket,
        endpoint_url=endpoint_url,
        region=region or "us-east-1",
        public_base_url=public_base_url,
        access_key=access_key,
        secret_key_encrypted=secret_key_encrypted,
        secret_last4=secret_last4,
        seeded_from_env=seeded_from_env,
        active=active,
    )
    db.add(row)
    await db.flush()
    return row


async def deactivate_storage_configs(db: AsyncSession) -> None:
    rows = (await db.scalars(select(StorageConfig).where(StorageConfig.active.is_(True)))).all()
    for row in rows:
        row.active = False
    await db.flush()


async def get_open_storage_migration(db: AsyncSession) -> StorageMigration | None:
    return await db.scalar(
        select(StorageMigration)
        .where(StorageMigration.state.in_(OPEN_MIGRATION_STATES))
        .order_by(StorageMigration.created_at.desc())
        .limit(1)
    )


async def get_latest_storage_migration(db: AsyncSession) -> StorageMigration | None:
    return await db.scalar(
        select(StorageMigration).order_by(StorageMigration.created_at.desc()).limit(1)
    )


async def get_storage_migration(
    db: AsyncSession, migration_id: uuid.UUID
) -> StorageMigration | None:
    return await db.get(StorageMigration, migration_id)


async def insert_storage_migration(
    db: AsyncSession,
    *,
    target_config_id: uuid.UUID,
    source_config_id: uuid.UUID | None,
) -> StorageMigration:
    row = StorageMigration(
        state="validating",
        target_config_id=target_config_id,
        source_config_id=source_config_id,
        stats={"scanned": 0, "copied": 0, "skipped": 0, "bytes": 0, "orphans": 0},
        error_keys=[],
    )
    db.add(row)
    await db.flush()
    return row


async def claim_storage_migration_lease(
    db: AsyncSession,
    migration_id: uuid.UUID,
    *,
    lease_until: datetime,
) -> StorageMigration | None:
    """Claim or renew a lease. NULL or expired leases are claimable."""
    now = datetime.now(UTC)
    result = await db.execute(
        select(StorageMigration)
        .where(
            StorageMigration.id == migration_id,
            or_(
                StorageMigration.lease_expires_at.is_(None),
                StorageMigration.lease_expires_at < now,
            ),
        )
        .with_for_update(skip_locked=True)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    row.lease_expires_at = lease_until
    await db.flush()
    return row


async def renew_storage_migration_lease(
    db: AsyncSession,
    migration_id: uuid.UUID,
    *,
    lease_until: datetime,
) -> None:
    row = await db.get(StorageMigration, migration_id)
    if row is None:
        return
    row.lease_expires_at = lease_until
    await db.flush()


async def mark_migration_key_done(db: AsyncSession, key: str, size: int) -> None:
    await db.execute(
        insert(MigrationDoneKey)
        .values(key=key, size=size)
        .on_conflict_do_nothing(index_elements=["key"])
    )


async def is_migration_key_done(db: AsyncSession, key: str) -> bool:
    row = await db.get(MigrationDoneKey, key)
    return row is not None


async def list_done_migration_keys(db: AsyncSession) -> list[str]:
    return list((await db.scalars(select(MigrationDoneKey.key))).all())


INSTANCE_SETTINGS_ID = 1


async def get_instance_settings(db: AsyncSession) -> InstanceSettings | None:
    return await db.get(InstanceSettings, INSTANCE_SETTINGS_ID)


async def upsert_instance_settings(db: AsyncSession, **fields) -> InstanceSettings:
    """Insert the singleton row when absent, then apply ``fields``."""
    row = await get_instance_settings(db)
    if row is None:
        row = InstanceSettings(id=INSTANCE_SETTINGS_ID)
        db.add(row)
        await db.flush()
    for key, value in fields.items():
        setattr(row, key, value)
    await db.flush()
    # ADR 0058 — settings write → kick the scheduler after commit so quiet
    # mode preserves the ~1-minute apply of ADR 0050 without a 60s poll.
    from internal.memory import wake

    wake.mark_settings_changed(db)
    return row


async def mark_instance_setup_complete(db: AsyncSession) -> InstanceSettings:
    return await upsert_instance_settings(db, setup_completed_at=datetime.now(UTC))


async def clear_migration_done_keys(db: AsyncSession) -> None:
    await db.execute(delete(MigrationDoneKey))


async def list_all_media_refs(db: AsyncSession) -> list[str]:
    """All stored preview_images.url + preview_drafts.image_url + attachment
    object keys (ADR 0025 enumerate; ADR 0047 — a local→S3 flip must carry
    scratch bytes too or every uploaded file strands behind the flip).
    OCR'd attachments also yield their ``transcript.json`` key (ADR 0048 §4 —
    the stored transcript is canonical parsed text and must migrate with the
    original bytes)."""
    from internal.media.storage import attachment_transcript_key

    images = (await db.scalars(select(PreviewImage.url).where(PreviewImage.url.is_not(None)))).all()
    drafts = (
        await db.scalars(select(PreviewDraft.image_url).where(PreviewDraft.image_url.is_not(None)))
    ).all()
    attachment_rows = (
        await db.execute(select(Attachment.id, Attachment.object_key, Attachment.doc_profile))
    ).all()
    attachments = [object_key for _id, object_key, _profile in attachment_rows]
    transcripts = [
        attachment_transcript_key(attachment_id)
        for attachment_id, _key, profile in attachment_rows
        if profile.get("ocr")
    ]
    return [u for u in (*images, *drafts, *attachments, *transcripts) if u]


# --- Job queue (ADR 0039) ---------------------------------------------------

_QUESTIONS_CLAIM_LOCK_KEY = "job_claim:questions"


async def _due_questions_exists(db: AsyncSession) -> bool:
    return (
        await db.scalar(
            select(Job.id)
            .where(
                Job.kind == KIND_QUESTIONS,
                Job.status == "pending",
                Job.run_after <= func.now(),
            )
            .limit(1)
        )
        is not None
    )


async def _live_question_job_count(db: AsyncSession) -> int:
    """Running ``questions`` jobs whose lease has not expired (DB clock)."""
    cutoff = func.now() - timedelta(minutes=JOB_LEASE_MINUTES)
    return int(
        await db.scalar(
            select(func.count())
            .select_from(Job)
            .where(
                Job.kind == KIND_QUESTIONS,
                Job.status == "running",
                Job.locked_at >= cutoff,
            )
        )
        or 0
    )


async def _questions_claim_blocked(db: AsyncSession, cap: int) -> bool:
    """Whether the claim pick must exclude ``kind = 'questions'`` (ADR 0067 §4).

    ``cap <= 0`` pauses the kind. With no due questions row nothing needs
    serializing, but the kind stays excluded so a row committed between this
    check and the claim UPDATE cannot slip past the advisory-lock path. With
    a due row the claim is serialized under a transaction-scoped advisory
    lock and blocks at/over the live-lease running count.
    """
    if cap <= 0 or not await _due_questions_exists(db):
        return True
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": _QUESTIONS_CLAIM_LOCK_KEY},
    )
    return await _live_question_job_count(db) >= cap


async def enqueue_job(
    db: AsyncSession,
    *,
    kind: str,
    payload: dict | None = None,
    dedupe_key: str | None = None,
    run_after: datetime | None = None,
    max_attempts: int = 3,
) -> Job | None:
    """Insert a job; ``dedupe_key`` makes enqueue idempotent.

    Returns the new row, or ``None`` when a row with the same ``dedupe_key``
    already exists — the key is a one-shot scope, so recurring jobs include a
    time bucket (e.g. ``hot_search:{hour}``).
    """
    stmt = (
        insert(Job)
        .values(
            kind=kind,
            payload=payload or {},
            dedupe_key=dedupe_key,
            run_after=run_after or func.now(),
            max_attempts=max_attempts,
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(Job)
    )
    job = await db.scalar(stmt)
    if job is not None:
        # ADR 0058 — INSERT landed → mark the session so commit emits a
        # wake hint (pg_notify + worker kick). Dedupe no-ops stay silent.
        from internal.memory import wake

        wake.mark_jobs_changed(db)
    return job


async def claim_next_job(db: AsyncSession, *, worker_id: str) -> Job | None:
    """Atomically claim the oldest due ``pending`` job (ADR 0039 + 0067 §4).

    One UPDATE … RETURNING whose inner SELECT is FOR UPDATE SKIP LOCKED —
    concurrent workers can never claim the same row. Never split this into a
    SELECT + UPDATE pair: that drops the concurrency guarantee. Caller commits.

    ``questions`` claims additionally respect the global
    ``QUESTION_RUN_MAX_CONCURRENCY`` cap: when a due questions row exists the
    claim is serialized under a transaction-scoped advisory lock and counts
    running questions jobs under a live lease. At/over the cap (or when the
    cap is ``<= 0``, an ops pause) the claim still proceeds for other kinds.
    """
    conditions = [Job.status == "pending", Job.run_after <= func.now()]
    if await _questions_claim_blocked(db, settings.question_run_max_concurrency):
        conditions.append(Job.kind != "questions")
    due = (
        select(Job.id)
        .where(*conditions)
        .order_by(Job.run_after, Job.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    stmt = (
        update(Job)
        .where(Job.id.in_(due))
        .values(
            status="running",
            locked_at=func.now(),
            locked_by=worker_id,
            attempts=Job.attempts + 1,
        )
        .returning(Job)
    )
    return await db.scalar(stmt)


async def next_pending_due_in(db: AsyncSession) -> float | None:
    """Seconds until the earliest claimable job is due (DB clock).

    ``questions`` rows already due are hidden while the global cap is
    saturated (or paused at ``<= 0``) so callers do not hot-spin waiting for
    a slot; deferred questions rows still arm the timer so a retry wakes
    workers promptly.
    """
    conditions = [Job.status == "pending"]
    cap = settings.question_run_max_concurrency
    if cap <= 0:
        conditions.append(Job.kind != "questions")
    elif await _live_question_job_count(db) >= cap:
        conditions.append(or_(Job.kind != "questions", Job.run_after > func.now()))
    due = await db.scalar(select(func.min(Job.run_after - func.now())).where(*conditions))
    return due.total_seconds() if due is not None else None


async def finish_job(
    db: AsyncSession,
    job: Job,
    *,
    ok: bool,
    error: str | None = None,
) -> Job:
    """Stamp the outcome. Failures retry with exponential backoff in
    ``run_after`` while ``attempts < max_attempts``, else the job is ``failed``."""
    if ok:
        job.status = "succeeded"
        job.error = None
    elif job.attempts < job.max_attempts:
        job.status = "pending"
        delay = min(
            JOB_RETRY_BASE_SECONDS * 2 ** (job.attempts - 1),
            JOB_RETRY_MAX_SECONDS,
        )
        job.run_after = datetime.now(UTC) + timedelta(seconds=delay)
        job.error = (error or "")[:500] or None
        job.locked_at = None
        job.locked_by = None
    else:
        job.status = "failed"
        job.error = (error or "")[:500] or None
    await db.flush()
    if job.kind == KIND_QUESTIONS and await _due_questions_exists(db):
        # ADR 0067 §4
        from internal.memory import wake

        wake.mark_jobs_changed(db)
    return job


async def reclaim_stale_jobs(
    db: AsyncSession, *, older_than_minutes: int = JOB_LEASE_MINUTES
) -> int:
    """Return ``running`` jobs whose lease expired to ``pending``.

    A crashed worker must not wedge the queue: anything still ``running``
    with a ``locked_at`` older than the lease is claimable again. The lease
    window is evaluated on the DB clock — worker app clocks may skew.
    """
    cutoff = func.now() - timedelta(minutes=older_than_minutes)
    result = await db.execute(
        update(Job)
        .where(Job.status == "running", Job.locked_at < cutoff)
        .values(status="pending", locked_at=None, locked_by=None)
    )
    reclaimed = _affected_rows(result)
    if reclaimed:
        from internal.memory import wake

        wake.mark_jobs_changed(db)
    return reclaimed


async def has_live_questions_job(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    exclude_job_id: uuid.UUID | None = None,
    lease_minutes: int = JOB_LEASE_MINUTES,
) -> bool:
    """True when a ``questions`` job for the company is queued or executing.

    ``pending`` counts (a worker will start the fill) and so does ``running``
    under a lease younger than ``lease_minutes`` — the jobs row is the
    cross-process proof that a fill is owned (ADR 0039), which an in-process
    ``_live_run_ids`` set cannot see. ``exclude_job_id`` keeps the caller's own
    row from counting as "another worker owns this". The lease window is
    evaluated on the DB clock — worker app clocks may skew.
    """
    cutoff = func.now() - timedelta(minutes=lease_minutes)
    stmt = (
        select(Job.id)
        .where(
            Job.kind == "questions",
            Job.payload["company_id"].astext == str(company_id),
            or_(
                Job.status == "pending",
                and_(Job.status == "running", Job.locked_at >= cutoff),
            ),
        )
        .limit(1)
    )
    if exclude_job_id is not None:
        stmt = stmt.where(Job.id != exclude_job_id)
    return await db.scalar(stmt) is not None
