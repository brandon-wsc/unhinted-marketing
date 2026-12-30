import uuid
from datetime import datetime

from sqlalchemy import (
    delete,
    desc,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.media_ref_type import validate_stored_media_ref
from internal.memory.models import (
    PreviewDraft,
    PreviewImage,
    Session,
    ToolReceipt,
    User,
)
from internal.memory.repos._common import affected_rows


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
        url=validate_stored_media_ref(url),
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
        image_url=validate_stored_media_ref(image_url),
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
    return affected_rows(result)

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
    return affected_rows(result)
