# pyright: reportUnusedFunction=false
"""Session service park state: queries + LangGraph checkpoint re-park surgery."""

from __future__ import annotations

import copy
import logging
import uuid
from typing import Any, Literal, assert_never

from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory import repos
from internal.memory.models import (
    Session,
    SessionMessage,
)
from internal.session import graph, graph_state, previews
from internal.session.events import session_event_bus
from internal.session.graph import (
    ANGLE_GATE_NODE,
    IMAGE_PARK_NODE,
)
from internal.session.leases import (
    LeaseOp,
    OpKind,
    session_leases,
)
from internal.session.service.errors import SessionTurnConflict

logger = logging.getLogger(__name__)


async def graph_is_parked(session_id: uuid.UUID) -> bool:
    session_graph = graph.get_session_graph()
    snapshot = await session_graph.aget_state(graph_state.session_config(session_id))
    return bool(snapshot.next)


async def graph_parked_node(session_id: uuid.UUID) -> str | None:
    """First node name the graph is parked before, or None."""
    session_graph = graph.get_session_graph()
    snapshot = await session_graph.aget_state(graph_state.session_config(session_id))
    nxt = snapshot.next or ()
    return str(nxt[0]) if nxt else None


ParkKind = Literal["image", "angle"]
"""User-facing interrupt_before parks (ADR 0004 image OK, ADR 0028 angle pick)."""

ParkState = Literal["image", "angle", "unknown"]
"""session_park_kind result — 'unknown' = parked at a node we do not model."""

_PARK_FLAG: dict[ParkKind, str] = {
    "image": "awaiting_image_ok",
    "angle": "awaiting_angle_pick",
}
_PARK_NODE: dict[ParkKind, str] = {
    "image": IMAGE_PARK_NODE,
    "angle": ANGLE_GATE_NODE,
}
_PARK_ENTRY_KIND: dict[ParkKind, OpKind] = {
    "image": "resume_image",
    "angle": "choose_angle",
}
_PARK_NOT_PARKED: dict[ParkKind, str] = {
    "image": "Session is not awaiting image confirmation",
    "angle": "Session is not awaiting an angle pick",
}


async def session_park_kind(session: Session) -> ParkState | None:
    """Which interrupt the session waits on, or None when not parked."""
    state = session.state or {}
    if state.get("awaiting_image_ok"):
        return "image"
    if state.get("awaiting_angle_pick"):
        return "angle"
    try:
        node = await graph_parked_node(session.id)
    except Exception:
        logger.debug("Could not read graph interrupt state", exc_info=True)
        return None
    if node == IMAGE_PARK_NODE:
        return "image"
    if node == ANGLE_GATE_NODE:
        return "angle"
    return "unknown" if node else None


async def session_is_parked(session: Session) -> bool:
    return await session_park_kind(session) is not None


async def _require_parked(session: Session, kind: ParkKind) -> None:
    """Busy/parked guard shared by resume turn entry points."""
    if await session_leases.is_busy(session.id):
        raise SessionTurnConflict("busy", "Session turn already in progress")
    if await session_park_kind(session) != kind:
        raise SessionTurnConflict("not_parked", _PARK_NOT_PARKED[kind])


async def _adelete_graph_thread(session_id: uuid.UUID) -> None:
    session_graph = graph.get_session_graph()
    saver = getattr(session_graph, "checkpointer", None)
    if saver is None:
        return
    delete = getattr(saver, "adelete_thread", None)
    if delete is None:
        return
    try:
        await delete(str(session_id))
    except Exception:
        logger.warning(
            "Failed to adelete_thread for session=%s",
            session_id,
            exc_info=True,
        )


async def _repark_graph_at_interrupt(
    db: AsyncSession,
    session: Session,
    *,
    as_node: str,
    extra_values: dict[str, Any],
) -> None:
    """After cancelling a resume, wipe the mid-run checkpoint and re-seat the park.

    ``aupdate_state(..., as_node=...)`` re-runs the router that schedules the
    interrupt node, which pauses again via ``interrupt_before``.
    """
    await _adelete_graph_thread(session.id)
    msgs = await repos.list_session_messages(db, session.id)
    message_dicts = [{"role": m.role, "content": m.content} for m in msgs]
    values = graph_state.graph_values(session, message_dicts)
    values.update(extra_values)
    session_graph = graph.get_session_graph()
    config = graph_state.session_config(session.id)
    try:
        await session_graph.aupdate_state(config, values, as_node=as_node)
    except Exception:
        # audit-allow(ERR-03): the checkpoint was already deleted and the
        # caller restores park flags in session.state — resume paths rebuild
        # graph values from the DB regardless, so raising here would only
        # roll back the cancel that already committed.
        logger.warning(
            "Failed to re-park graph at %s (session=%s)",
            as_node,
            session.id,
            exc_info=True,
        )


async def _repark_graph_at_image_interrupt(
    db: AsyncSession,
    session: Session,
) -> None:
    """as_node=session_agent + agent_next=executor_image_gen re-seats the park.

    ADR 0064: the image-plan vertex is gone — the whitelist router schedules
    executor_image_gen from the agent's own conditional edge, which pauses
    again via ``interrupt_before``. The plan is already in session state.
    """
    await _repark_graph_at_interrupt(
        db,
        session,
        as_node="session_agent",
        extra_values={
            "agent_next": "executor_image_gen",
            "need_image": True,
            "reviewer_passed": True,
        },
    )


async def _repark_graph_at_angle_gate(
    db: AsyncSession,
    session: Session,
) -> None:
    """as_node="session_agent" with agent_next=angle_gate re-seats the park.

    ADR 0064: the brainstormer vertex is gone — the whitelist router
    schedules ``angle_gate`` from the agent's conditional edge, which pauses
    again via ``interrupt_before``. Clearing the pick is still required so a
    leftover match does not read as chosen on Retry.
    """
    await _repark_graph_at_interrupt(
        db,
        session,
        as_node="session_agent",
        extra_values={"agent_next": "angle_gate", "chosen_angle": None},
    )


async def _discard_turn_state(
    db: AsyncSession,
    session: Session,
    *,
    pre_state: dict[str, Any],
    message_ids: list[uuid.UUID],
    pre_mode: str | None = None,
    accepted_revision: int | None = None,
) -> dict[str, Any] | None:
    """Restore pre-turn session.state, delete turn messages, wipe graph thread.

    Pending preview revisions written for an unexecuted image version are
    removed so Discard shows the last accepted caption (ADR 0036). Returns
    the surviving preview payload (or None when no draft row remains).
    """
    session_event_bus.end_turn_progress(session.id)
    restored = graph_state.strip_discard_meta(pre_state)
    restored.update(_park_flag_data(None))
    if isinstance(pre_mode, str) and pre_mode:
        session.mode = pre_mode
    if message_ids:
        await repos.delete_session_messages_by_ids(db, session.id, message_ids)
    accepted = previews.discard_revision_ceiling(restored, accepted_revision)
    await repos.delete_preview_drafts_above(db, session.id, accepted)
    surviving = await repos.get_latest_preview_draft(db, session.id)
    previews.apply_surviving_draft(restored, surviving)
    session.state = restored
    await _adelete_graph_thread(session.id)
    await db.flush()
    preview = await previews.latest_preview_payload(db, session)
    await session_event_bus.publish_many(
        session.id,
        [
            {
                "type": "turn.cancelled",
                "data": {
                    "reason": "stop",
                    **_park_flag_data(None),
                    "preview": preview,
                },
            }
        ],
    )
    return preview


async def _interrupt_turn_state(
    db: AsyncSession,
    session: Session,
    *,
    entry: LeaseOp,
    user_msg: Any | None = None,
) -> None:
    """Interrupt-mode cancel: keep the turn's messages (ADR 0035).

    Unlike discard, nothing is deleted and ``session.state`` is left alone —
    it is only written at end-of-turn, so it still holds pre-turn values.
    Assistant output from completed graph nodes is salvaged via the last
    checkpoint; mid-node streamed tokens are SSE-only and lost either way.
    The graph thread is still wiped — the next turn rebuilds context from the
    persisted transcript.
    """
    session_event_bus.end_turn_progress(session.id)
    try:
        snapshot = await graph.get_session_graph().aget_state(graph_state.session_config(session.id))
        values = dict(snapshot.values or {})
    except Exception:
        logger.warning(
            "aget_state after interrupt failed (session=%s)",
            session.id,
            exc_info=True,
        )
        values = {}
    for msg in (values.get("messages") or [])[entry.prior_message_count :]:
        if msg.get("role") == "assistant":
            saved = await repos.add_session_message(
                db,
                session_id=session.id,
                role="assistant",
                content=str(msg.get("content") or ""),
            )
            session_leases.track_message(session.id, saved.id)
    if user_msg is None:
        user_msg = await db.get(SessionMessage, entry.user_message_id)
    if user_msg is not None:
        # Assign a new dict — plain attribute instrumentation marks it dirty.
        user_msg.metadata_ = {**dict(user_msg.metadata_ or {}), "interrupted": True}
    await _adelete_graph_thread(session.id)
    await db.flush()
    await session_event_bus.publish_many(
        session.id,
        [
            {
                "type": "turn.cancelled",
                "data": {"reason": "interrupt", "kept": True, **_park_flag_data(None)},
            }
        ],
    )


async def _repark_graph(db: AsyncSession, session: Session, kind: ParkKind) -> None:
    """Re-seat the interrupt for `kind` (module-level fns stay patch points)."""
    if kind == "angle":
        await _repark_graph_at_angle_gate(db, session)
    elif kind == "image":
        await _repark_graph_at_image_interrupt(db, session)
    else:
        assert_never(kind)


def _park_flag_data(kind: ParkKind | None) -> dict[str, bool]:
    """awaiting_* payload for turn.cancelled / stop responses."""
    return {flag: k == kind for k, flag in _PARK_FLAG.items()}


def _session_park_flags(session: Session) -> dict[str, bool]:
    """awaiting_* flags from session.state — for stop/cancelled responses."""
    state = session.state or {}
    return {flag: bool(state.get(flag)) for flag in _PARK_FLAG.values()}


async def _restore_parked_after_resume_cancel(
    db: AsyncSession,
    session: Session,
    *,
    parked_state: dict[str, Any],
    message_ids: list[uuid.UUID],
    kind: ParkKind = "image",
) -> None:
    """Cancel in-flight resume: keep draft/brief and re-show the parked CTA."""
    session_event_bus.end_turn_progress(session.id)
    restored = copy.deepcopy(parked_state)
    restored.update(_park_flag_data(kind))
    session.state = restored
    if message_ids:
        await repos.delete_session_messages_by_ids(db, session.id, message_ids)
    await _repark_graph(db, session, kind)
    await db.flush()
    await session_event_bus.publish_many(
        session.id,
        [
            {
                "type": "turn.cancelled",
                "data": {"reason": "stop", **_park_flag_data(kind)},
            }
        ],
    )
