"""Session service Stop: local/foreign takeover + discard/interrupt compensation."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.session import graph_state, previews
from internal.session.leases import (
    STOP_HARD_WAIT_SECONDS,
    LeaseHandle,
    LeaseOp,
    LeaseRowSnapshot,
    session_leases,
)
from internal.session.service import park
from internal.session.service.errors import SessionTurnConflict

if TYPE_CHECKING:
    from internal.memory.models import Session

logger = logging.getLogger(__name__)


async def _stop_response(db: AsyncSession, session: Session, **fields: Any) -> dict[str, Any]:
    """Attach the latest preview so the Stop body can repaint the pane."""
    if "preview" not in fields:
        fields["preview"] = await previews.latest_preview_payload(db, session)
    return fields


def _anchor_message_ids(compensation: dict[str, Any]) -> list[uuid.UUID]:
    """message_ids from a persisted lease compensation anchor."""
    ids: list[uuid.UUID] = []
    raw = compensation.get("message_ids")
    if isinstance(raw, list):
        for item in raw:
            with contextlib.suppress(ValueError, TypeError):
                ids.append(uuid.UUID(str(item)))
    return ids


async def _compensate_from_anchor(
    db: AsyncSession,
    session: Session,
    compensation: dict[str, Any] | None,
    *,
    mode: str,
) -> None:
    """Finish Stop compensation on behalf of a dead lease owner (ADR 0067 §2).

    The anchor persisted at Tx1 carries everything the owner's own cancel
    path would have used, keyed on the inner op kind — the same three
    branches the local timeout fallback runs.
    """
    if not compensation:
        return
    op_kind = compensation.get("kind")
    message_ids = _anchor_message_ids(compensation)
    parked_restore = compensation.get("parked_restore")
    if op_kind in ("resume_image", "choose_angle") and isinstance(parked_restore, dict):
        await park._restore_parked_after_resume_cancel(
            db,
            session,
            parked_state=parked_restore,
            message_ids=message_ids,
            kind="angle" if op_kind == "choose_angle" else "image",
        )
    elif mode == "interrupt" and op_kind == "message":
        entry = LeaseOp(task=None, kind="message")
        raw_user_msg = compensation.get("user_message_id")
        with contextlib.suppress(ValueError, TypeError):
            entry.user_message_id = uuid.UUID(str(raw_user_msg))
        entry.prior_message_count = int(compensation.get("prior_message_count") or 0)
        await park._interrupt_turn_state(db, session, entry=entry)
    else:
        pre_state = compensation.get("pre_state")
        raw_rev = compensation.get("accepted_revision")
        await park._discard_turn_state(
            db,
            session,
            pre_state=pre_state if isinstance(pre_state, dict) else {},
            message_ids=message_ids,
            pre_mode=(
                compensation.get("pre_mode")
                if isinstance(compensation.get("pre_mode"), str)
                else None
            ),
            accepted_revision=raw_rev if isinstance(raw_rev, int) else None,
        )


async def _stop_foreign_owned(
    db: AsyncSession,
    session: Session,
    *,
    row: LeaseRowSnapshot,
    mode: str,
) -> dict[str, Any]:
    """Stamp the cancel, wake the owner over the event transport, then wait
    for release — taking over only after the row goes dead or the hard cap
    hits (ADR 0067 §2). The stamp commits on its own session so the owner's
    heartbeat sees it even when the pubsub wakeup is dropped."""
    sid = session.id
    await session_leases.request_cancel(None, sid, row.lease_id, mode)
    await db.rollback()
    remaining = await session_leases.wait_release(
        sid, lease_id=row.lease_id, timeout=STOP_HARD_WAIT_SECONDS
    )
    if remaining is not None:
        taken = await session_leases.takeover(db, sid, remaining.lease_id)
        if taken is not None:
            await _compensate_from_anchor(db, session, taken.compensation, mode=mode)
    await db.refresh(session)
    awaiting = park._session_park_flags(session)
    return await _stop_response(
        db,
        session,
        status="cancelled",
        interrupted=any(awaiting.values()),
        kept=mode == "interrupt",
        **awaiting,
    )


async def _cancel_run_driver(
    db: AsyncSession,
    session: Session,
    handle: LeaseHandle,
    *,
    mode: str,
) -> dict[str, Any]:
    """MCP Run holding the lease between inner turns — cancel the driver task
    and wait for its release path (60s cap, then finish cleanup ourselves)."""
    sid = session.id
    owner_task = handle.task
    assert owner_task is not None
    owner_task.cancel()
    row = await session_leases.get(None, sid)
    if row is not None:
        await session_leases.request_cancel(None, sid, row.lease_id, mode)
    await db.rollback()
    done_waiter = asyncio.ensure_future(handle.done.wait())
    try:
        await asyncio.wait_for(
            asyncio.wait({done_waiter, owner_task}, return_when=asyncio.FIRST_COMPLETED),
            timeout=60.0,
        )
    except TimeoutError:
        logger.error("Timed out waiting for run release (session=%s)", sid)
    finally:
        done_waiter.cancel()
    if not handle.done.is_set():
        await session_leases.release_handle(handle)
    await db.refresh(session)
    awaiting = park._session_park_flags(session)
    return await _stop_response(
        db,
        session,
        status="cancelled",
        interrupted=any(awaiting.values()),
        kept=False,
        **awaiting,
    )


async def _discard_after_stop_timeout(
    db: AsyncSession, session: Session, entry: LeaseOp, sid: uuid.UUID
) -> None:
    logger.error("Timed out waiting for turn discard (session=%s)", sid)
    if entry.discarded.is_set():
        return
    if entry.mode == "interrupt" and entry.kind == "message":
        await park._interrupt_turn_state(db, session, entry=entry)
    elif entry.kind in ("resume_image", "choose_angle") and entry.parked_restore is not None:
        await park._restore_parked_after_resume_cancel(
            db,
            session,
            parked_state=entry.parked_restore,
            message_ids=list(entry.message_ids),
            kind="angle" if entry.kind == "choose_angle" else "image",
        )
    else:
        await park._discard_turn_state(
            db,
            session,
            pre_state=entry.pre_state,
            message_ids=list(entry.message_ids),
        )
    entry.discarded.set()


async def _stop_inflight_turn(
    db: AsyncSession, session: Session, entry: LeaseOp, sid: uuid.UUID, mode: str
) -> dict[str, Any]:
    if entry.kind == "image_op":
        raise SessionTurnConflict("busy", "Session image operation in progress")
    if entry.cancelling:
        await db.rollback()
        await entry.discarded.wait()
        await db.refresh(session)
        awaiting = park._session_park_flags(session)
        return await _stop_response(
            db,
            session,
            status="cancelled",
            interrupted=any(awaiting.values()),
            kept=entry.mode == "interrupt",
            **awaiting,
        )
    if mode == "interrupt" and entry.kind == "message":
        entry.mode = "interrupt"
    entry.cancelling = True
    if entry.lease is not None:
        await session_leases.request_cancel(None, sid, entry.lease.lease_id, entry.mode)
    assert entry.task is not None
    entry.task.cancel()
    await db.rollback()
    try:
        await asyncio.wait_for(entry.discarded.wait(), timeout=60.0)
    except TimeoutError:
        await _discard_after_stop_timeout(db, session, entry, sid)
    await session_leases.clear(db, sid, entry=entry)
    await db.refresh(session)
    awaiting = park._session_park_flags(session)
    return await _stop_response(
        db,
        session,
        status="cancelled",
        interrupted=any(awaiting.values()),
        kept=entry.mode == "interrupt" and entry.kind == "message",
        **awaiting,
    )


def _parked_discard_ids(anchor: dict[str, Any]) -> list[uuid.UUID]:
    message_ids: list[uuid.UUID] = []
    raw_ids = anchor.get("message_ids") or []
    if isinstance(raw_ids, list):
        for raw in raw_ids:
            try:
                message_ids.append(uuid.UUID(str(raw)))
            except ValueError:
                continue
    if not message_ids and anchor.get("user_message_id"):
        with contextlib.suppress(ValueError):
            message_ids.append(uuid.UUID(str(anchor["user_message_id"])))
    return message_ids


async def _stop_parked_session(db: AsyncSession, session: Session) -> dict[str, Any]:
    state = dict(session.state or {})
    anchor_raw = state.get("turn_discard")
    anchor = anchor_raw if isinstance(anchor_raw, dict) else {}
    pre_state = anchor.get("pre_state") if isinstance(anchor.get("pre_state"), dict) else {}
    pre_state = graph_state.strip_discard_meta(pre_state)
    pre_mode = anchor.get("pre_mode") if isinstance(anchor.get("pre_mode"), str) else None
    raw_accepted = anchor.get("accepted_revision")
    accepted_revision = raw_accepted if isinstance(raw_accepted, int) else None
    preview = await park._discard_turn_state(
        db,
        session,
        pre_state=pre_state,
        message_ids=_parked_discard_ids(anchor),
        pre_mode=pre_mode,
        accepted_revision=accepted_revision,
    )
    return {
        "status": "cancelled",
        "interrupted": False,
        "preview": preview,
        **park._park_flag_data(None),
    }


async def _reap_expired_lease(
    db: AsyncSession, sid: uuid.UUID, row: LeaseRowSnapshot | None
) -> LeaseRowSnapshot | None:
    if row is not None and row.expired:
        # Dead lease — ADR 0066 crash semantics already left user_msg and
        # parked flags consistent. Reap the row and follow the ordinary
        # idle/parked path.
        await session_leases.takeover(db, sid, row.lease_id)
        return None
    return row


async def stop_session_turn(
    db: AsyncSession,
    session: Session,
    *,
    mode: str = "discard",
) -> dict[str, Any]:
    """Cancel in-flight turn or discard parked interrupt (ADR 0004 / 0028 / 0035).

    Stopping mid resume (image or angle) re-parks at that interrupt (CTA
    returns). Stopping a normal message turn or an idle parked session
    discards the turn — unless ``mode="interrupt"``, which keeps an in-flight
    message turn's messages instead (queue-interrupt path).
    """
    sid = session.id
    row = await _reap_expired_lease(db, sid, await session_leases.get(db, sid))
    handle = session_leases.get_local(sid)
    entry = handle.op if handle is not None else None
    owner_task = handle.task if handle is not None else None

    if row is not None and row.kind in ("image_op", "deleting"):
        raise SessionTurnConflict("busy", "Session image operation in progress")

    if row is not None and row.owner_id != session_leases.owner_id:
        return await _stop_foreign_owned(db, session, row=row, mode=mode)

    if entry is not None and entry.task is not None and not entry.task.done():
        return await _stop_inflight_turn(db, session, entry, sid, mode)

    if handle is not None and owner_task is not None and not owner_task.done():
        return await _cancel_run_driver(db, session, handle, mode=mode)

    if await park.session_is_parked(session):
        return await _stop_parked_session(db, session)

    return await _stop_response(
        db,
        session,
        status="idle",
        interrupted=False,
        **park._park_flag_data(None),
    )
