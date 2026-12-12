# pyright: reportUnusedFunction=false

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from internal.media.storage import resolve_stored_url
from internal.memory import repos
from internal.session import graph_state, image_plan, previews
from internal.session.events import session_event_bus
from internal.session.graph import (
    ANGLE_GATE_NODE,
    IMAGE_PARK_NODE,
)
from internal.session.leases import (
    LeaseFencedError,
    LeaseOp,
    session_leases,
)
from internal.session.nodes import angle_pick_payload
from internal.session.service.metadata import user_turn_metadata
from internal.session.state import MODE_PREVIEW

if TYPE_CHECKING:
    from internal.llm.router import LlmProviderError
    from internal.memory.models import Session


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


def _auth_required_slugs(values: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(str(s) for s in (values.get("knowledge_auth_required") or []) if s))


def _assistant_knowledge_metadata(values: dict[str, Any]) -> dict[str, Any] | None:
    meta: dict[str, Any] = {}
    auth_slugs = _auth_required_slugs(values)
    if auth_slugs:
        meta["knowledge_auth_required"] = auth_slugs
    citations = [
        {
            "ref": str(item.get("ref") or ""),
            "title": item.get("title"),
            "source_slug": str(item.get("source_slug") or ""),
        }
        for item in (values.get("knowledge_slices") or [])
        if isinstance(item, dict) and item.get("ref")
    ]
    if citations:
        meta["knowledge_citations"] = citations
    return meta or None


async def _save_new_assistant_messages(
    db: AsyncSession,
    session: Session,
    values: dict[str, Any],
    message_dicts: list[dict[str, Any]],
    entry: LeaseOp | None,
) -> list:
    prior_count = len(message_dicts)
    new_messages = (values.get("messages") or [])[prior_count:]
    assistant_meta = _assistant_knowledge_metadata(values)
    saved_assistant: list = []
    for idx, msg in enumerate(new_messages):
        if msg.get("role") == "assistant":
            is_last = idx == len(new_messages) - 1
            saved = await repos.add_session_message(
                db,
                session_id=session.id,
                role="assistant",
                content=str(msg.get("content") or ""),
                metadata=assistant_meta if is_last else None,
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
        "attachments": values.get("attachments") or (session.state or {}).get("attachments") or [],
        "knowledge_sources": (
            values["knowledge_sources"]
            if "knowledge_sources" in values
            else ((session.state or {}).get("knowledge_sources") or [])
        ),
        "knowledge_auth_required": _auth_required_slugs(values),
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
    auth_slugs = _auth_required_slugs(values)
    if auth_slugs:
        events.append(
            {
                "type": "knowledge.auth_required",
                "data": {"source_slugs": auth_slugs},
            }
        )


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
