"""Session service: persist rows + invoke LangGraph with DB context."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, Literal, assert_never

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from internal.llm import resolve
from internal.llm.resolve import llm_bundle_scope
from internal.llm.router import LlmProviderError
from internal.media.storage import resolve_stored_url
from internal.memory import repos
from internal.memory.database import open_session
from internal.memory.models import (
    Attachment,
    AttachmentSession,
    Session,
    SessionMessage,
)
from internal.session import graph_state, image_plan, previews
from internal.session.events import session_event_bus
from internal.session.graph import (
    ANGLE_GATE_NODE,
    IMAGE_PARK_NODE,
    get_session_graph,
)
from internal.session.leases import (
    STOP_HARD_WAIT_SECONDS,
    LeaseConflictError,
    LeaseFencedError,
    LeaseHandle,
    LeaseOp,
    LeaseRowSnapshot,
    OpKind,
    session_leases,
)
from internal.session.nodes import angle_pick_payload, offered_angles, offered_personas
from internal.session.state import MODE_PREVIEW
from internal.session.trace import turn_trace

logger = logging.getLogger(__name__)


class SessionTurnConflict(Exception):
    """Busy or parked — caller should map to HTTP 409."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(detail)


def _extract_llm_provider_error(exc: BaseException) -> LlmProviderError | None:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, LlmProviderError):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def _uses_cjk(text: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" for c in text)


def _turn_failure_reply(user_content: str) -> str:
    """User-facing copy when the graph dies for a non-LLM reason."""
    if _uses_cjk(user_content):
        return "呢輪處理失敗，請再試一次。"
    return "This turn failed. Please try again."


def _llm_failure_reply(user_content: str, err: LlmProviderError) -> str:
    extra = f" · {err.model}" if err.model else ""
    if _uses_cjk(user_content):
        return f"AI 服務暫時唔可用（{err.kind}{extra}）：{err.message}"
    return f"AI service unavailable ({err.kind}{extra}): {err.message}"


def user_turn_metadata(
    existing: dict[str, Any] | None,
    progress_events: list[dict[str, Any]],
    duration_ms: int | None,
) -> dict[str, Any] | None:
    """Merge agent.progress trail + turn wall-clock into user-message metadata.

    Returns None when there is nothing to persist (no user-facing progress).
    """
    actions = [
        ev.get("data") or {}
        for ev in progress_events
        if ev.get("type") == "agent.progress" and isinstance(ev.get("data"), dict)
    ]
    if not actions:
        return None
    meta = dict(existing or {})
    meta["agent_actions"] = actions
    if duration_ms is not None and duration_ms >= 0:
        meta["duration_ms"] = int(duration_ms)
    return meta


# ADR 0047 §5 — the doc_profile subset carried on a hydrated digest.
_ATTACHMENT_PROFILE_FIELDS = ("title", "pages", "outline", "kind_guess", "preview", "partial")


def _attachment_digest(row: Attachment) -> dict[str, Any]:
    """Digest for one attachment: {id, filename, status} + doc_profile subset."""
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
    """ADR 0047 §13 — hydrate per-turn digests from the attachment_sessions join.

    A library attachment referenced by this message may have no join row yet;
    the first message reference inserts one so the join stays the source of
    truth for hydration and last-session GC.
    """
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


async def graph_is_parked(session_id: uuid.UUID) -> bool:
    graph = get_session_graph()
    snapshot = await graph.aget_state(graph_state.session_config(session_id))
    return bool(snapshot.next)


async def graph_parked_node(session_id: uuid.UUID) -> str | None:
    """First node name the graph is parked before, or None."""
    graph = get_session_graph()
    snapshot = await graph.aget_state(graph_state.session_config(session_id))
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
    graph = get_session_graph()
    saver = getattr(graph, "checkpointer", None)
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
    graph = get_session_graph()
    config = graph_state.session_config(session.id)
    try:
        await graph.aupdate_state(config, values, as_node=as_node)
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
        snapshot = await get_session_graph().aget_state(graph_state.session_config(session.id))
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


def _stamp_user_turn_meta(user_msg: Any | None, progress_events: list[dict[str, Any]], duration_ms: int | None) -> None:
    if user_msg is None:
        return
    meta = user_turn_metadata(user_msg.metadata_ or {}, progress_events, duration_ms)
    if meta is not None:
        user_msg.metadata_ = meta
        flag_modified(user_msg, "metadata_")


async def _stage_image_park_preview(
    db: AsyncSession,
    session: Session,
    values: dict[str, Any],
    *,
    still_interrupted: bool,
    parked_node: str | None,
    provider_error: LlmProviderError | None,
) -> dict[str, Any] | None:
    draft_values = values.get("draft") if isinstance(values.get("draft"), dict) else None
    plan_values = values.get("image_plan") if isinstance(values.get("image_plan"), dict) else None
    if not (
        still_interrupted
        and parked_node == IMAGE_PARK_NODE
        and provider_error is None
        and draft_values
        and str(draft_values.get("caption") or "").strip()
        and plan_values
    ):
        return None
    staged_preview = await image_plan._stage_pending_image_draft(
        db,
        session,
        copy=draft_values,
        image_plan=plan_values,
        source_signal_ids=list(values.get("source_signal_ids") or []),
    )
    if staged_preview:
        values["draft"] = staged_preview["copy"]
        values["image_plan"] = staged_preview["image_plan"]
        values["image_format"] = staged_preview["image_format"]
        values["image_url"] = staged_preview["image_url"]
        values["revision"] = staged_preview["revision"]
        values["approval_token"] = staged_preview["approval_token"]
        values["mode"] = MODE_PREVIEW
    return staged_preview


async def _save_new_assistant_messages(
    db: AsyncSession,
    session: Session,
    values: dict[str, Any],
    message_dicts: list[dict[str, Any]],
    entry: LeaseOp | None,
) -> list:
    prior_count = len(message_dicts)
    new_messages = (values.get("messages") or [])[prior_count:]
    saved_assistant: list = []
    for msg in new_messages:
        if msg.get("role") == "assistant":
            saved = await repos.add_session_message(
                db,
                session_id=session.id,
                role="assistant",
                content=str(msg.get("content") or ""),
            )
            saved_assistant.append(saved)
            if entry is not None:
                session_leases.track_message(session.id, saved.id)
    return saved_assistant


def _session_state_from_values(
    session: Session, values: dict[str, Any], parked_node: str | None
) -> dict[str, Any]:
    return {
        "brief": values.get("brief") or {},
        "draft": values.get("draft") or {},
        "image_plan": values.get("image_plan") or {},
        "image_url": values.get("image_url"),
        "revision": values.get("revision") or 0,
        "source_signal_ids": values.get("source_signal_ids") or [],
        "reviewer_feedback": values.get("reviewer_feedback") or "",
        "review_attempts": values.get("review_attempts") or 0,
        "pending_confirm": values.get("pending_confirm") or False,
        "approval_token": values.get("approval_token"),
        "need_image": values.get("need_image", False),
        "company_context": values.get("company_context") or {},
        "voice_pack": values.get("voice_pack") or {},
        "audience_catalog": values.get("audience_catalog") or [],
        "active_persona": values.get("active_persona"),
        "ranked_signals": values.get("ranked_signals") or [],
        "trend_notes": values.get("trend_notes") or "",
        "primary_product": values.get("primary_product"),
        "related_products": values.get("related_products") or [],
        "product_clarify": bool(values.get("product_clarify")),
        "product_context_ids": values.get("product_context_ids") or [],
        "product_candidates": values.get("product_candidates") or [],
        "grounding_ok": values.get("grounding_ok", True),
        "error": values.get("error"),
        "chosen_persona": values.get("chosen_persona"),
        "image_format": values.get("image_format"),
        "chosen_image_format": values.get("chosen_image_format"),
        # ADR 0047 — digest list hydrated this turn; resume paths without a
        # fresh hydration fall back to the persisted digests.
        "attachments": values.get("attachments") or (session.state or {}).get("attachments") or [],
        # ADR 0057 — rolling recap pair; folds older turns for agent context.
        "thread_summary": values.get("thread_summary") or "",
        "summary_upto": values.get("summary_upto") or 0,
        "awaiting_image_ok": parked_node == IMAGE_PARK_NODE,
        "awaiting_angle_pick": parked_node == ANGLE_GATE_NODE,
    }


def _merge_turn_discard(
    next_state: dict[str, Any],
    session: Session,
    *,
    still_interrupted: bool,
    user_msg: Any | None,
    pre_state: dict[str, Any],
    pre_mode: str | None,
    original_mode: str,
    entry: LeaseOp | None,
) -> None:
    if not still_interrupted:
        return
    if user_msg is not None:
        next_state["turn_discard"] = {
            "pre_state": graph_state.strip_discard_meta(pre_state),
            "pre_mode": pre_mode if isinstance(pre_mode, str) and pre_mode else original_mode,
            "accepted_revision": int((pre_state or {}).get("revision") or 0),
            "user_message_id": str(user_msg.id),
            "message_ids": [
                str(mid) for mid in (entry.message_ids if entry else [user_msg.id])
            ],
        }
    elif isinstance((session.state or {}).get("turn_discard"), dict):
        next_state["turn_discard"] = dict(session.state["turn_discard"])
        if entry is not None and entry.message_ids:
            merged = list(next_state["turn_discard"].get("message_ids") or [])
            merged.extend(str(mid) for mid in entry.message_ids)
            next_state["turn_discard"]["message_ids"] = merged


def _append_failure_events(
    events: list[dict[str, Any]],
    values: dict[str, Any],
    provider_error: LlmProviderError | None,
) -> None:
    if provider_error:
        events.append({"type": "llm.failed", "data": provider_error.to_event_data()})
    elif values.get("error"):
        err = str(values["error"])
        if "Reviewer failed" in err:
            events.append({"type": "review.failed", "data": {"error": err}})
        else:
            events.append({"type": "llm.failed", "data": {"error": err, "kind": "provider"}})


def _append_park_events(
    events: list[dict[str, Any]], values: dict[str, Any], parked_node: str | None
) -> None:
    if parked_node == IMAGE_PARK_NODE:
        events.append({"type": "draft.awaiting_image_ok", "data": {"awaiting": True}})
    elif parked_node == ANGLE_GATE_NODE:
        events.append(
            {"type": "draft.awaiting_angle_pick", "data": angle_pick_payload(values)}
        )


def _append_text_events(events: list[dict[str, Any]], values: dict[str, Any]) -> None:
    if values.get("brief"):
        events.append({"type": "brief.updated", "data": values["brief"]})
    if values.get("source_signal_ids"):
        events.append(
            {"type": "signals.updated", "data": {"source_signal_ids": values["source_signal_ids"]}}
        )
    if values.get("draft"):
        events.append({"type": "draft.copy_updated", "data": values["draft"]})


def _append_image_events(
    events: list[dict[str, Any]],
    values: dict[str, Any],
    *,
    still_interrupted: bool,
    staged_preview: dict[str, Any] | None,
) -> None:
    if staged_preview:
        events.append({"type": "draft.image_plan_updated", "data": staged_preview["image_plan"]})
        events.append(
            {
                "type": "preview.updated",
                "data": previews.preview_updated_payload(
                    revision=int(staged_preview["revision"]),
                    approval_token=str(staged_preview["approval_token"]),
                    image_url=staged_preview.get("image_url"),
                    copy=staged_preview["copy"],
                    platform=staged_preview.get("platform"),
                    media=staged_preview.get("media") or [],
                    source_signals=staged_preview.get("source_signals"),
                ),
            }
        )
    if values.get("image_plan") and not still_interrupted:
        events.append({"type": "draft.image_plan_updated", "data": values["image_plan"]})
    if not still_interrupted and values.get("image_url"):
        events.append(
            {
                "type": "draft.updated",
                "data": {"image_url": resolve_stored_url(values["image_url"])},
            }
        )


def _append_content_events(
    events: list[dict[str, Any]],
    values: dict[str, Any],
    *,
    still_interrupted: bool,
    staged_preview: dict[str, Any] | None,
) -> None:
    _append_text_events(events, values)
    _append_image_events(
        events,
        values,
        still_interrupted=still_interrupted,
        staged_preview=staged_preview,
    )


async def _maybe_upsert_ready_preview(
    db: AsyncSession,
    session: Session,
    values: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    mode: str,
    still_interrupted: bool,
) -> None:
    if not (
        mode == MODE_PREVIEW
        and values.get("approval_token")
        and values.get("revision")
        and not still_interrupted
    ):
        return
    existing_draft = await repos.get_latest_preview_draft(db, session.id)
    rev = int(values["revision"])
    if not existing_draft or existing_draft.revision < rev:
        platform = (existing_draft.platform if existing_draft else None) or previews.DEFAULT_PLATFORM
        draft_copy = previews.normalize_draft_copy(values.get("draft"))
        media_ids, media, primary_url, primary_plan = await previews._media_for_new_draft(
            db,
            session,
            image_url=values.get("image_url"),
            image_plan=values.get("image_plan") if isinstance(values.get("image_plan"), dict) else None,
            image_format=values.get("image_format") if isinstance(values.get("image_format"), str) else None,
            reuse_media_ids=None,
            create_image_row=True,
        )
        await repos.upsert_preview_draft(
            db,
            session_id=session.id,
            revision=rev,
            copy=draft_copy,
            image_url=primary_url,
            image_plan=primary_plan,
            media_ids=media_ids,
            source_signal_ids=values.get("source_signal_ids") or [],
            approval_token=str(values["approval_token"]),
            platform=platform,
        )
        events.append(
            {
                "type": "preview.updated",
                "data": previews.preview_updated_payload(
                    revision=rev,
                    approval_token=str(values["approval_token"]),
                    image_url=primary_url,
                    copy=draft_copy,
                    platform=platform,
                    media=media,
                    source_signals=await previews.resolve_source_signals(
                        db, list(values.get("source_signal_ids") or [])
                    ),
                ),
            }
        )


async def _persist_after_invoke(
    db: AsyncSession,
    session: Session,
    *,
    user_msg: Any | None,
    message_dicts: list[dict[str, Any]],
    values: dict[str, Any],
    still_interrupted: bool,
    parked_node: str | None,
    progress_events: list[dict[str, Any]],
    provider_error: LlmProviderError | None,
    user_content: str,
    pre_state: dict[str, Any],
    entry: LeaseOp | None,
    duration_ms: int | None = None,
    pre_mode: str | None = None,
) -> dict[str, Any]:
    if entry is not None and not await session_leases.verify_active(db, entry):
        raise LeaseFencedError("session lease lost during invoke")
    _stamp_user_turn_meta(user_msg, progress_events, duration_ms)

    original_mode = session.mode
    staged_preview = await _stage_image_park_preview(
        db,
        session,
        values,
        still_interrupted=still_interrupted,
        parked_node=parked_node,
        provider_error=provider_error,
    )
    saved_assistant = await _save_new_assistant_messages(
        db, session, values, message_dicts, entry
    )
    mode = values.get("mode") or session.mode
    session.mode = mode
    next_state = _session_state_from_values(session, values, parked_node)
    _merge_turn_discard(
        next_state,
        session,
        still_interrupted=still_interrupted,
        user_msg=user_msg,
        pre_state=pre_state,
        pre_mode=pre_mode,
        original_mode=original_mode,
        entry=entry,
    )
    session.state = next_state

    events: list[dict[str, Any]] = list(progress_events)
    _append_failure_events(events, values, provider_error)
    _append_park_events(events, values, parked_node)
    if not provider_error:
        _append_content_events(
            events,
            values,
            still_interrupted=still_interrupted,
            staged_preview=staged_preview,
        )
        await _maybe_upsert_ready_preview(
            db,
            session,
            values,
            events,
            mode=mode,
            still_interrupted=still_interrupted,
        )
        if values.get("pending_confirm"):
            events.append({"type": "confirm.pending", "data": {}})

    for msg in saved_assistant:
        events.append(
            {
                "type": "message.assistant",
                "data": {"id": str(msg.id), "content": msg.content},
            }
        )

    repos.touch_session(session)
    await db.flush()
    await session_event_bus.publish_many(session.id, events)
    return {
        "session": session,
        "assistant_messages": saved_assistant,
        "interrupted": still_interrupted,
        "events": events,
        "values": values,
    }




async def _state_after_provider_error(
    graph: Any,
    config: dict[str, Any],
    session_id: uuid.UUID,
    provider_error: LlmProviderError,
    user_content: str,
    message_dicts: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool, str | None]:
    logger.warning(
        "LLM provider error during session turn (session=%s model=%s kind=%s): %s",
        session_id,
        provider_error.model,
        provider_error.kind,
        provider_error.message,
    )
    try:
        snapshot = await graph.aget_state(config)
        values = dict(snapshot.values or {})
        still_interrupted = bool(snapshot.next)
        parked_node = str(snapshot.next[0]) if snapshot.next else None
    except Exception:
        logger.exception("aget_state after LLM error failed (session=%s)", session_id)
        values = {}
        still_interrupted = False
        parked_node = None
    values["error"] = provider_error.message
    values["messages"] = [
        *(values.get("messages") or message_dicts),
        {"role": "assistant", "content": _llm_failure_reply(user_content, provider_error)},
    ]
    return values, still_interrupted, parked_node


async def _invoke_graph(
    session: Session,
    *,
    graph_input: dict[str, Any] | None,
    user_content: str,
    message_dicts: list[dict[str, Any]],
) -> tuple[
    dict[str, Any],
    bool,
    str | None,
    LlmProviderError | None,
    list[dict[str, Any]],
    int,
]:
    # Capture PKs before invoke — a failed node can expire the ORM row, and
    # lazy-loading session.id in except/finally then masks the original error.
    session_id = session.id
    user_id = session.user_id
    company_id = session.company_id
    graph = get_session_graph()
    config = graph_state.session_config(session_id)
    provider_error: LlmProviderError | None = None
    values: dict[str, Any] = {}
    still_interrupted = False
    parked_node: str | None = None
    progress_events: list[dict[str, Any]] = []
    started = time.perf_counter()

    async with open_session() as bundle_db:
        bundle = await resolve.load_company_llm_bundle(bundle_db, company_id)
    with (
        llm_bundle_scope(bundle),
        turn_trace(
            session_id=session_id,
            user_id=user_id,
            company_id=company_id,
        ),
    ):
        session_event_bus.begin_turn_progress(session_id)
        try:
            result = await graph.ainvoke(graph_input, config)
            snapshot = await graph.aget_state(config)
            values = dict(snapshot.values or result or {})
            still_interrupted = bool(snapshot.next)
            parked_node = str(snapshot.next[0]) if snapshot.next else None
        except asyncio.CancelledError:
            progress_events = session_event_bus.end_turn_progress(session_id)
            raise
        except Exception as exc:
            provider_error = _extract_llm_provider_error(exc)
            if provider_error is None:
                logger.exception("Session turn failed (session=%s)", session_id)
                fail_msg = _turn_failure_reply(user_content)
                values = {
                    "error": fail_msg,
                    "messages": [
                        *message_dicts,
                        {"role": "assistant", "content": fail_msg},
                    ],
                }
                still_interrupted = False
            else:
                values, still_interrupted, parked_node = await _state_after_provider_error(
                    graph, config, session_id, provider_error, user_content, message_dicts
                )
        finally:
            if not progress_events:
                progress_events = session_event_bus.end_turn_progress(session_id)

    duration_ms = max(0, int((time.perf_counter() - started) * 1000))
    return (
        values,
        still_interrupted,
        parked_node,
        provider_error,
        progress_events,
        duration_ms,
    )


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
    await _adelete_graph_thread(session.id)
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
    park_kind = await session_park_kind(session)
    if park_kind == "angle":
        return await choose_angle_turn(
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
        await _interrupt_turn_state(db, session, entry=entry, user_msg=user_msg)
    else:
        await _discard_turn_state(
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
        graph_input["attachments"] = await _hydrate_session_attachments(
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
    ) = await _invoke_graph(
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
        await _repark_graph(db, session, "image")
        still_interrupted = True
        parked_node = IMAGE_PARK_NODE
    return await _persist_after_invoke(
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


async def _resume_pick_messages(
    db: AsyncSession,
    session_id: uuid.UUID,
    user_pick_text: str | None,
    attachment_ids: list[uuid.UUID] | None,
) -> tuple[Any | None, list[dict[str, Any]]]:
    existing = await repos.list_session_messages(db, session_id)
    user_msg = None
    if user_pick_text is not None:
        last = existing[-1] if existing else None
        already_persisted = (
            last is not None
            and last.role == "user"
            and last.content.strip() == user_pick_text.strip()
        )
        if not already_persisted:
            user_msg = await repos.add_session_message(
                db,
                session_id=session_id,
                role="user",
                content=user_pick_text,
                metadata=(
                    {"attachment_ids": [str(aid) for aid in attachment_ids]}
                    if attachment_ids
                    else None
                ),
            )
        elif attachment_ids and last is not None:
            # Idempotent retry carrying NEW refs — merge them onto the
            # already-persisted row or its chips/digests silently drop.
            meta = dict(last.metadata_ or {})
            existing_ids = [str(i) for i in (meta.get("attachment_ids") or [])]
            merged = existing_ids + [
                str(aid) for aid in attachment_ids if str(aid) not in existing_ids
            ]
            if merged != existing_ids:
                meta["attachment_ids"] = merged
                last.metadata_ = meta
    message_dicts = [{"role": m.role, "content": m.content} for m in existing]
    if user_msg is not None and user_pick_text is not None:
        message_dicts.append({"role": "user", "content": user_pick_text})
    return user_msg, message_dicts


async def _compensate_cancelled_resume(
    db: AsyncSession,
    session: Session,
    entry: LeaseOp,
    *,
    parked_restore: dict[str, Any],
    kind: ParkKind,
) -> None:
    if entry.forfeit or (entry.lease is not None and entry.lease.lost):
        await db.rollback()
        entry.discarded.set()
        return
    await _restore_parked_after_resume_cancel(
        db,
        session,
        parked_state=entry.parked_restore or parked_restore,
        message_ids=list(entry.message_ids),
        kind=kind,
    )
    await db.commit()
    entry.discarded.set()


async def _begin_resume_lease(
    db: AsyncSession,
    session: Session,
    parked_restore: dict[str, Any],
    user_msg: Any,
    message_dicts: list[dict[str, Any]],
    kind: ParkKind,
) -> LeaseOp:
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("_resume_parked_turn requires a running asyncio task")
    try:
        entry = await session_leases.begin(
            db, session.id, task=task, kind=_PARK_ENTRY_KIND[kind]
        )
    except LeaseConflictError as exc:
        raise SessionTurnConflict("busy", "Session turn already in progress") from exc
    entry.pre_state = graph_state.strip_discard_meta(parked_restore)
    entry.user_message_id = user_msg.id if user_msg else uuid.uuid4()
    entry.parked_restore = parked_restore
    # A typed pick joins the original draft turn's discard scope (persisted via
    # entry.message_ids merge); a bare resume deletes no prior user rows.
    entry.message_ids = [user_msg.id] if user_msg else []
    entry.prior_message_count = len(message_dicts)
    entry.pre_mode = session.mode
    entry.accepted_revision = int((entry.pre_state or {}).get("revision") or 0)
    await session_leases.persist_anchor(db, entry)
    return entry


async def _invoke_resume_turn(
    db: AsyncSession,
    session: Session,
    *,
    kind: ParkKind,
    parked_restore: dict[str, Any],
    message_dicts: list[dict[str, Any]],
    entry: LeaseOp,
    apply_pick: Callable[[list[dict[str, Any]]], Awaitable[None]] | None,
    error_state_extra: dict[str, Any],
) -> dict[str, Any]:
    if apply_pick is not None:
        await apply_pick(message_dicts)
    # ADR 0066 — Tx1 boundary: awaiting_* stays set in Postgres until
    # Tx3 so a crash mid-resume keeps the parked card for Retry/Discard.
    await db.commit()
    (
        values,
        still_interrupted,
        parked_node,
        provider_error,
        progress_events,
        duration_ms,
    ) = await _invoke_graph(
        session,
        graph_input=None,
        user_content="",
        message_dicts=message_dicts,
    )
    if provider_error:
        # Keep the parked card so Retry can resume — a failed downstream
        # node's checkpoint may have no interrupt; re-seat like Stop
        # mid-resume.
        still_interrupted = True
        parked_node = _PARK_NODE[kind]
        values = {
            **graph_state.strip_discard_meta(parked_restore),
            **values,
            **error_state_extra,
            "error": values.get("error") or provider_error.message,
            "messages": values.get("messages") or message_dicts,
        }
    result = await _persist_after_invoke(
        db,
        session,
        # user_msg stays None: a pick joins the original draft turn's
        # discard anchor instead of starting a fresh one.
        user_msg=None,
        message_dicts=message_dicts,
        values=values,
        still_interrupted=still_interrupted,
        parked_node=parked_node,
        progress_events=progress_events,
        provider_error=provider_error,
        user_content="",
        pre_state=graph_state.strip_discard_meta(parked_restore),
        entry=entry,
        duration_ms=duration_ms,
    )
    if provider_error:
        await _repark_graph(db, session, kind)
        parked = dict(session.state or {})
        parked.update(_park_flag_data(kind))
        session.state = parked
        result["interrupted"] = True
    return result


async def _resume_parked_turn(
    db: AsyncSession,
    session: Session,
    *,
    kind: ParkKind,
    user_pick_text: str | None = None,
    attachment_ids: list[uuid.UUID] | None = None,
    apply_pick: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    error_state_extra: dict[str, Any],
) -> dict[str, Any]:
    session_id = session.id
    parked_restore = copy.deepcopy(dict(session.state or {}))
    parked_restore.update(_park_flag_data(kind))
    repos.touch_session(session)
    user_msg, message_dicts = await _resume_pick_messages(
        db, session_id, user_pick_text, attachment_ids
    )
    entry = await _begin_resume_lease(
        db, session, parked_restore, user_msg, message_dicts, kind
    )
    try:
        return await _invoke_resume_turn(
            db,
            session,
            kind=kind,
            parked_restore=parked_restore,
            message_dicts=message_dicts,
            entry=entry,
            apply_pick=apply_pick,
            error_state_extra=error_state_extra,
        )
    except LeaseFencedError:
        await db.rollback()
        entry.discarded.set()
        raise SessionTurnConflict("busy", "Session turn was superseded")
    except asyncio.CancelledError:
        await _compensate_cancelled_resume(
            db, session, entry, parked_restore=parked_restore, kind=kind
        )
        raise
    finally:
        await session_leases.clear(db, session_id, entry=entry)


async def resume_image_turn(
    db: AsyncSession,
    session: Session,
    *,
    image_format: str | None = None,
) -> dict[str, Any]:
    """Resume parked graph at interrupt_before executor_image_gen (ADR 0004 / 0036).

    Format is already locked on the pending script. A different ``image_format``
    is a new regret cycle, not a late switch.
    """
    await _require_parked(session, "image")
    if image_format is not None:
        from internal.session.image_format import normalize_image_format
        from internal.session.nodes import recommended_image_format

        requested = normalize_image_format(image_format)
        locked = recommended_image_format(session.state or {})
        if requested != locked:
            raise ValueError(
                "Image format is locked for this version. "
                "Change the creative direction to write a new script."
            )

    return await _resume_parked_turn(
        db,
        session,
        kind="image",
        apply_pick=None,
        error_state_extra={"need_image": True},
    )


async def _apply_angle_pick(
    db: AsyncSession,
    session: Session,
    message_dicts: list[dict[str, Any]],
    *,
    chosen: str,
    picked_persona: str | None,
    picked_format: str | None,
    attachment_ids: list[uuid.UUID] | None,
) -> None:
    graph = get_session_graph()
    update: dict[str, Any] = {"chosen_angle": chosen, "messages": message_dicts}
    if picked_persona is not None:
        update["chosen_persona"] = picked_persona
    if picked_format is not None:
        update["chosen_image_format"] = picked_format
    if attachment_ids is not None:
        update["attachments"] = await _hydrate_session_attachments(
            db, session.id, referenced_ids=attachment_ids
        )
    await graph.aupdate_state(graph_state.session_config(session.id), update)


def _chosen_angle(
    state: dict[str, Any], angle_index: int | None, angle_text: str | None
) -> str:
    offered = offered_angles(state.get("brief"))
    chosen: str | None = None
    if angle_index is not None:
        if not (0 <= angle_index < len(offered)):
            raise ValueError("angle_index out of range")
        chosen = offered[angle_index]
    elif angle_text and angle_text.strip():
        chosen = angle_text.strip()
    if not chosen:
        raise ValueError("Provide angle_index or angle")
    return chosen


def _chosen_persona(state: dict[str, Any], persona: str | None) -> str | None:
    if persona is None:
        return None
    slug = persona.strip()
    if not slug:
        return None
    slugs = {p["slug"] for p in offered_personas(state.get("audience_catalog"))}
    if slug not in slugs:
        raise ValueError("persona is not in the offered catalog")
    return slug


def _chosen_image_format(image_format: str | None) -> str | None:
    if image_format is None:
        return None
    from internal.session.image_format import normalize_image_format

    return normalize_image_format(image_format)


async def choose_angle_turn(
    db: AsyncSession,
    session: Session,
    *,
    angle_index: int | None = None,
    angle_text: str | None = None,
    persona: str | None = None,
    image_format: str | None = None,
    attachment_ids: list[uuid.UUID] | None = None,
) -> dict[str, Any]:
    """Resume parked graph at interrupt_before angle_gate (ADR 0030).

    ``angle_index`` picks ``brief.angles[i]`` (0-based, option card);
    ``angle_text`` is a free-form pick — a typed ``POST /messages`` reply while
    angle-parked lands here and is persisted as a user row. Typed replies are
    angle-only (ADR 0030 §3); ``persona`` and ``image_format`` are bundled-card
    fields and may be omitted to keep the agent recommendation / a prior sticky
    pick / current format.
    """
    await _require_parked(session, "angle")
    state = session.state or {}
    chosen = _chosen_angle(state, angle_index, angle_text)
    picked_persona = _chosen_persona(state, persona)
    picked_format = _chosen_image_format(image_format)
    apply_pick = partial(
        _apply_angle_pick,
        db,
        session,
        chosen=chosen,
        picked_persona=picked_persona,
        picked_format=picked_format,
        attachment_ids=attachment_ids,
    )
    return await _resume_parked_turn(
        db,
        session,
        kind="angle",
        user_pick_text=chosen if angle_index is None and angle_text is not None else None,
        attachment_ids=attachment_ids,
        apply_pick=apply_pick,
        error_state_extra={"chosen_angle": None},
    )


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
        await _restore_parked_after_resume_cancel(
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
        await _interrupt_turn_state(db, session, entry=entry)
    else:
        pre_state = compensation.get("pre_state")
        raw_rev = compensation.get("accepted_revision")
        await _discard_turn_state(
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
    awaiting = _session_park_flags(session)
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
    awaiting = _session_park_flags(session)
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
        await _interrupt_turn_state(db, session, entry=entry)
    elif entry.kind in ("resume_image", "choose_angle") and entry.parked_restore is not None:
        await _restore_parked_after_resume_cancel(
            db,
            session,
            parked_state=entry.parked_restore,
            message_ids=list(entry.message_ids),
            kind="angle" if entry.kind == "choose_angle" else "image",
        )
    else:
        await _discard_turn_state(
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
        awaiting = _session_park_flags(session)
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
    awaiting = _session_park_flags(session)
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
    preview = await _discard_turn_state(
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
        **_park_flag_data(None),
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

    if await session_is_parked(session):
        return await _stop_parked_session(db, session)

    return await _stop_response(
        db,
        session,
        status="idle",
        interrupted=False,
        **_park_flag_data(None),
    )


