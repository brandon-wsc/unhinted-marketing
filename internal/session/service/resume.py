"""Session service resume flows: image OK + angle pick (ADR 0004 / 0028 / 0030)."""

from __future__ import annotations

import asyncio
import copy
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory import repos
from internal.session import graph, graph_state
from internal.session.leases import (
    LeaseConflictError,
    LeaseFencedError,
    LeaseOp,
    session_leases,
)
from internal.session.nodes import offered_angles, offered_personas
from internal.session.service import attachments, invoke, park, persist
from internal.session.service.errors import SessionTurnConflict
from internal.session.service.park import (
    _PARK_ENTRY_KIND,
    _PARK_NODE,
    ParkKind,
)

if TYPE_CHECKING:
    from internal.memory.models import Session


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
    await park._restore_parked_after_resume_cancel(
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
    ) = await invoke._invoke_graph(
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
    result = await persist._persist_after_invoke(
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
        await park._repark_graph(db, session, kind)
        parked = dict(session.state or {})
        parked.update(park._park_flag_data(kind))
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
    parked_restore.update(park._park_flag_data(kind))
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
    await park._require_parked(session, "image")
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
    session_graph = graph.get_session_graph()
    update: dict[str, Any] = {"chosen_angle": chosen, "messages": message_dicts}
    if picked_persona is not None:
        update["chosen_persona"] = picked_persona
    if picked_format is not None:
        update["chosen_image_format"] = picked_format
    if attachment_ids is not None:
        update["attachments"] = await attachments._hydrate_session_attachments(
            db, session.id, referenced_ids=attachment_ids
        )
    await session_graph.aupdate_state(graph_state.session_config(session.id), update)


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
    await park._require_parked(session, "angle")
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
