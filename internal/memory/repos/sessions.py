import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from sqlalchemy import (
    Text,
    cast,
    delete,
    desc,
    exists,
    func,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    Attachment,
    AttachmentSession,
    PreviewDraft,
    Session,
    SessionMessage,
)
from internal.memory.repos._common import affected_rows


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
    company_ids: Sequence[uuid.UUID] | None = None,
    limit: int = 40,
) -> list[tuple[Session, str | None]]:
    """Return sessions pinned-first then newest, with display title.

    ``company_ids`` restricts to the caller's live memberships (None = no
    membership filter, for internal/admin callers).
    """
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
    if company_ids is not None:
        stmt = stmt.where(Session.company_id.in_(company_ids))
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
    company_ids: Sequence[uuid.UUID] | None = None,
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
    if company_ids is not None:
        stmt = stmt.where(Session.company_id.in_(company_ids))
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
    return affected_rows(result)
