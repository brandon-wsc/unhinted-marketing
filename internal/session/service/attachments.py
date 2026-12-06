# pyright: reportUnusedFunction=false

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.models import (
    Attachment,
    AttachmentSession,
)

_ATTACHMENT_PROFILE_FIELDS = ("title", "pages", "outline", "kind_guess", "preview", "partial")


def _attachment_digest(row: Attachment) -> dict[str, Any]:
    profile = row.doc_profile or {}
    digest: dict[str, Any] = {
        "id": str(row.id),
        "filename": row.filename,
        "status": row.status,
        "owner_scope": row.owner_scope,
        "doc_profile": dict(profile),
    }
    for key in _ATTACHMENT_PROFILE_FIELDS:
        if key in profile:
            digest[key] = profile[key]
    return digest


async def _hydrate_session_attachments(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    referenced_ids: list[uuid.UUID],
) -> list[dict[str, Any]]:
    for attachment_id in dict.fromkeys(referenced_ids):
        if await db.get(AttachmentSession, (attachment_id, session_id)) is None:
            db.add(AttachmentSession(attachment_id=attachment_id, session_id=session_id))
    rows = await db.scalars(
        select(Attachment)
        .join(AttachmentSession, AttachmentSession.attachment_id == Attachment.id)
        .where(AttachmentSession.session_id == session_id)
        .order_by(Attachment.created_at)
    )
    return [_attachment_digest(row) for row in rows]
