"""Session service turn execution: message turns + image-park revise (ADR 0036)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory import repos
from internal.memory.database import open_session
from internal.session import graph_state
from internal.session.graph import IMAGE_PARK_NODE
from internal.session.leases import (
    LeaseConflictError,
    LeaseFencedError,
    LeaseOp,
    session_leases,
)
from internal.session.service import attachments, invoke, park, persist, resume
from internal.session.service.errors import SessionTurnConflict

if TYPE_CHECKING:
    from internal.memory.models import Session, SessionMessage

logger = logging.getLogger(__name__)


async def revise_while_image_parked(
    db: AsyncSession,
    session: Session,
    *,
    user_content: str,
    source_question_id: str | None = None,
    attachment_ids: list[uuid.UUID] | None = None,
) -> dict[str, Any]:
    """Revise while awaiting Execute, then re-park (ADR 0036).

    A direction change writes a new script and image plan. A caption-only
    edit updates the pending caption and keeps the locked plan. Neither
    accepts the version. Does not ``stopTurn`` and does not ``ainvoke(None)``.
    The discard anchor stays the last accepted version, not the pending
    script being replaced.
    """
    if await session_leases.is_busy(session.id):
        raise SessionTurnConflict("busy", "Session turn already in progress")
    state = dict(session.state or {})
    anchor_raw = state.get("turn_discard")
    anchor = anchor_raw if isinstance(anchor_raw, dict) else {}
    accepted = anchor.get("pre_state") if isinstance(anchor.get("pre_state"), dict) else state
    accepted = graph_state.strip_discard_meta(accepted)
    pre_mode = anchor.get("pre_mode") if isinstance(anchor.get("pre_mode"), str) else session.mode
    await park._adelete_graph_thread(session.id)
    # ADR 0066 — keep awaiting_image_ok=true in Postgres through the turn;
    # Tx3 re-parks with the new staged script, so a crash keeps the card.
    return await run_session_turn(
        db,
        session,
        user_content=user_content,
        source_question_id=source_question_id,
        attachment_ids=attachment_ids,
        discard_pre_state=accepted,
        pre_mode=pre_mode,
        skip_park_check=True,
        hold_image_park=True,
    )


async def _redirect_parked_message(
    db: AsyncSession,
    session: Session,
    *,
    user_content: str,
    source_question_id: str | None,
    attachment_ids: list[uuid.UUID] | None,
    skip_park_check: bool,
) -> dict[str, Any] | None:
    if skip_park_check:
        return None
    park_kind = await park.session_park_kind(session)
    if park_kind == "angle":
        return await resume.choose_angle_turn(
            db, session, angle_text=user_content, attachment_ids=attachment_ids
        )
    if park_kind == "image":
        return await revise_while_image_parked(
            db,
            session,
            user_content=user_content,
            source_question_id=source_question_id,
            attachment_ids=attachment_ids,
        )
    if park_kind is not None:
        raise SessionTurnConflict(
            "parked",
            "Session is awaiting a parked confirmation — resume or stop",
        )
    return None


async def _seed_question_refs(
    db: AsyncSession,
    session: Session,
    graph_input: dict[str, Any],
    source_question_id: str | None,
) -> None:
    if not source_question_id:
        return
    item = await repos.get_question_item(db, session.company_id, source_question_id)
    refs = [str(sid) for sid in (item or {}).get("source_signal_ids") or [] if sid]
    if refs:
        graph_input["source_signal_ids"] = refs
        graph_input["handoff_signal_ids"] = refs


async def _compensate_cancelled_message(
    db: AsyncSession, session: Session, entry: LeaseOp, user_msg: Any
) -> None:
    if entry.forfeit or (entry.lease is not None and entry.lease.lost):
        await db.rollback()
        entry.discarded.set()
        return
    if entry.mode == "interrupt":
        await park._interrupt_turn_state(db, session, entry=entry, user_msg=user_msg)
    else:
        await park._discard_turn_state(
            db,
            session,
            pre_state=entry.pre_state,
            message_ids=list(entry.message_ids),
        )
    await db.commit()
    entry.discarded.set()


async def _busy_or_parked_redirect(
    db: AsyncSession,
    session: Session,
    *,
    user_content: str,
    source_question_id: str | None,
    attachment_ids: list[uuid.UUID] | None,
    skip_park_check: bool,
) -> dict[str, Any] | None:
    if await session_leases.is_busy(session.id):
        raise SessionTurnConflict("busy", "Session turn already in progress")
    return await _redirect_parked_message(
        db,
        session,
        user_content=user_content,
        source_question_id=source_question_id,
        attachment_ids=attachment_ids,
        skip_park_check=skip_park_check,
    )


async def _stage_message_turn(
    db: AsyncSession,
    session: Session,
    *,
    user_content: str,
    attachment_ids: list[uuid.UUID] | None,
    discard_pre_state: dict[str, Any] | None,
    source_question_id: str | None,
    hold_image_park: bool,
) -> tuple[str, dict[str, Any], SessionMessage, list[dict[str, str]], dict[str, Any]]:
    session_id = session.id
    turn_mode = session.mode
    pre_state = (
        graph_state.strip_discard_meta(discard_pre_state)
        if discard_pre_state is not None
        else graph_state.strip_discard_meta(session.state)
    )
    user_msg = await repos.add_session_message(
        db,
        session_id=session_id,
        role="user",
        content=user_content,
        metadata=(
            {"attachment_ids": [str(aid) for aid in attachment_ids]} if attachment_ids else None
        ),
    )
    repos.touch_session(session)
    existing = await repos.list_session_messages(db, session_id)
    message_dicts = [{"role": m.role, "content": m.content} for m in existing]
    graph_input = graph_state.graph_values(session, message_dicts)
    if attachment_ids is not None:
        # ADR 0047 §5/§13 — message turns hydrate digests fresh from the
        # attachment_sessions join; this message's refs land join rows first.
        graph_input["attachments"] = await attachments._hydrate_session_attachments(
            db, session_id, referenced_ids=attachment_ids
        )
    # Always overwrite. A previous parked turn can leave the flag on the
    # checkpoint; a normal revise must be allowed to accept the caption.
    graph_input["hold_image_park"] = hold_image_park
    await _seed_question_refs(db, session, graph_input, source_question_id)
    return turn_mode, pre_state, user_msg, message_dicts, graph_input


async def _begin_message_lease(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    pre_state: dict[str, Any],
    user_msg: SessionMessage,
    message_dicts: list[dict[str, str]],
    pre_mode: str | None,
    turn_mode: str,
) -> LeaseOp:
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("run_session_turn requires a running asyncio task")
    try:
        entry = await session_leases.begin(db, session_id, task=task, kind="message")
    except LeaseConflictError as exc:
        raise SessionTurnConflict("busy", "Session turn already in progress") from exc
    entry.pre_state = pre_state
    entry.user_message_id = user_msg.id
    entry.message_ids = [user_msg.id]
    entry.prior_message_count = len(message_dicts)
    entry.pre_mode = pre_mode or turn_mode
    entry.accepted_revision = int((pre_state or {}).get("revision") or 0)
    await session_leases.persist_anchor(db, entry)
    return entry


async def _finish_message_turn(
    db: AsyncSession,
    session: Session,
    *,
    user_msg: SessionMessage,
    message_dicts: list[dict[str, str]],
    graph_input: dict[str, Any],
    user_content: str,
    pre_state: dict[str, Any],
    entry: LeaseOp,
    pre_mode: str | None,
    turn_mode: str,
    hold_image_park: bool,
) -> dict[str, Any]:
    # ADR 0066 — Tx1 boundary: user_msg + hydration are durable here;
    # the graph invoke below holds zero DB connections.
    await db.commit()
    (
        values,
        still_interrupted,
        parked_node,
        provider_error,
        progress_events,
        duration_ms,
    ) = await invoke._invoke_graph(
        session,
        graph_input=graph_input,
        user_content=user_content,
        message_dicts=message_dicts,
    )
    if hold_image_park and parked_node != IMAGE_PARK_NODE:
        # ADR 0036: a typed send while image-parked must end back on the
        # Discard | Execute park. A caption-only revise re-parks via
        # reviewer → hold_locked_plan, but the agent can legitimately
        # exit elsewhere (inline reply, ack_confirm), so the service —
        # which owns the park — re-seats the interrupt rather than
        # trusting the model.
        await park._repark_graph(db, session, "image")
        still_interrupted = True
        parked_node = IMAGE_PARK_NODE
    return await persist._persist_after_invoke(
        db,
        session,
        user_msg=user_msg,
        message_dicts=message_dicts,
        values=values,
        still_interrupted=still_interrupted,
        parked_node=parked_node,
        progress_events=progress_events,
        provider_error=provider_error,
        user_content=user_content,
        pre_state=pre_state,
        entry=entry,
        duration_ms=duration_ms,
        pre_mode=pre_mode or turn_mode,
    )


async def run_session_turn(
    db: AsyncSession,
    session: Session,
    *,
    user_content: str,
    source_question_id: str | None = None,
    attachment_ids: list[uuid.UUID] | None = None,
    discard_pre_state: dict[str, Any] | None = None,
    pre_mode: str | None = None,
    skip_park_check: bool = False,
    hold_image_park: bool = False,
) -> dict[str, Any]:
    """Append user message, invoke graph (never blind-resume), persist side-effects.

    ``attachment_ids`` comes pre-validated from POST /messages (ADR 0047 §3/§14).
    ``None`` marks a non-message entry point (initial message, parked resumes)
    — hydration is skipped and the persisted digests carry over via
    ``graph_state.graph_values``. A list (even empty) re-hydrates from the join.
    """
    redirected = await _busy_or_parked_redirect(
        db,
        session,
        user_content=user_content,
        source_question_id=source_question_id,
        attachment_ids=attachment_ids,
        skip_park_check=skip_park_check,
    )
    if redirected is not None:
        return redirected
    turn_mode, pre_state, user_msg, message_dicts, graph_input = await _stage_message_turn(
        db,
        session,
        user_content=user_content,
        attachment_ids=attachment_ids,
        discard_pre_state=discard_pre_state,
        source_question_id=source_question_id,
        hold_image_park=hold_image_park,
    )
    session_id = session.id
    entry = await _begin_message_lease(
        db,
        session_id,
        pre_state=pre_state,
        user_msg=user_msg,
        message_dicts=message_dicts,
        pre_mode=pre_mode,
        turn_mode=turn_mode,
    )
    try:
        return await _finish_message_turn(
            db,
            session,
            user_msg=user_msg,
            message_dicts=message_dicts,
            graph_input=graph_input,
            user_content=user_content,
            pre_state=pre_state,
            entry=entry,
            pre_mode=pre_mode,
            turn_mode=turn_mode,
            hold_image_park=hold_image_park,
        )
    except LeaseFencedError:
        await db.rollback()
        entry.discarded.set()
        raise SessionTurnConflict("busy", "Session turn was superseded")
    except asyncio.CancelledError:
        await _compensate_cancelled_message(db, session, entry, user_msg)
        raise
    finally:
        await session_leases.clear(db, session_id, entry=entry)


async def run_detached_turn(
    session_id: uuid.UUID,
    invoke: Callable[[AsyncSession, Session], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Run a session turn on its own task + DB session, awaited under shield."""

    async def _runner() -> dict[str, Any]:
        async with open_session() as turn_db:
            turn_session = await repos.get_session(turn_db, session_id)
            if turn_session is None:
                raise SessionTurnConflict("deleted", "Session was deleted")
            result = await invoke(turn_db, turn_session)
            await turn_db.commit()
            return result

    task = asyncio.create_task(_runner())
    # Consume a failure nobody awaits (client disconnect → unobserved task).
    task.add_done_callback(_log_detached_failure)
    return await asyncio.shield(task)


def _log_detached_failure(task: asyncio.Task[dict[str, Any]]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Detached session turn failed", exc_info=exc)
