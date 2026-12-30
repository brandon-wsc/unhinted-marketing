"""Pending image script+plan staging and session image mutations for session routes and turns."""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.llm import resolve
from internal.llm.resolve import CompanyLlmBundle, llm_bundle_scope
from internal.llm.router import LlmProviderError
from internal.media.storage import resolve_stored_url, sniff_image_bytes
from internal.memory import repos
from internal.memory.database import open_session
from internal.memory.models import (
    Session,
)
from internal.session import graph_state, previews
from internal.session.events import session_event_bus
from internal.session.graph import (
    get_session_graph,
)
from internal.session.image_format import adapt_plan_to_format, plan_direction_changed
from internal.session.leases import (
    LeaseConflictError,
    LeaseOp,
    session_leases,
)
from internal.session.media import image_format_from_plan
from internal.session.state import MODE_PREVIEW

logger = logging.getLogger(__name__)


class ImageOpConflictError(RuntimeError):
    """Draft changed under an in-flight image op (ADR 0066) — caller maps to 409."""


async def _begin_image_op(session_id: uuid.UUID) -> LeaseOp:
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("image op requires a running asyncio task")
    try:
        return await session_leases.begin_image_op(session_id, task=task)
    except LeaseConflictError as exc:
        raise ValueError("Session turn already in progress") from exc


async def _lock_and_verify_image_op(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    image_id: uuid.UUID,
    expected_revision: int,
) -> tuple[Session, Any]:
    session = await repos.get_session(db, session_id)
    if session is None:
        raise ValueError("Session not found")
    await repos.lock_session_for_update(db, session.id)
    existing = await repos.get_latest_preview_draft(db, session.id)
    if existing is None or existing.revision != expected_revision:
        raise ImageOpConflictError("Draft changed while the operation ran — retry")
    if image_id not in list(existing.media_ids or []):
        raise ImageOpConflictError("Image is no longer part of the current draft")
    return session, existing


@dataclass
class _ImageOpSnapshot:
    session_mode: str
    session_state: dict[str, Any]
    company_id: uuid.UUID | None
    expected_revision: int
    media_ids: list[uuid.UUID]
    source_signal_ids: list[str]
    draft_copy: dict[str, Any]
    old_plan: dict[str, Any]
    old_url: str | None
    old_format: str
    old_role: str
    old_seq: int
    old_status: str


async def _read_image_op_state(
    db: AsyncSession,
    session_id: uuid.UUID,
    image_id: uuid.UUID,
) -> _ImageOpSnapshot:
    session = await repos.get_session(db, session_id)
    if session is None:
        raise ValueError("Session not found")
    if session.mode != MODE_PREVIEW:
        raise ValueError("Session is not in PREVIEW mode")
    existing = await repos.get_latest_preview_draft(db, session.id)
    if not existing:
        raise ValueError("No preview draft yet")
    media_ids = list(existing.media_ids or [])
    if image_id not in media_ids:
        raise ValueError("Image is not part of the current draft")
    old = await repos.get_preview_image(db, image_id)
    if old is None or old.session_id != session.id:
        raise ValueError("Image not found")
    session_state = dict(session.state or {})
    return _ImageOpSnapshot(
        session_mode=session.mode,
        session_state=session_state,
        company_id=session.company_id,
        expected_revision=existing.revision,
        media_ids=media_ids,
        source_signal_ids=list(existing.source_signal_ids or []),
        draft_copy=previews.normalize_draft_copy(
            existing.copy or session_state.get("draft")
        ),
        old_plan=dict(old.plan or {}),
        old_url=old.url,
        old_format=old.format,
        old_role=old.role,
        old_seq=old.seq,
        old_status=old.status,
    )


def _discard_anchor(
    session_state: dict[str, Any],
    session_mode: str,
) -> tuple[dict[str, Any], str]:
    pre_state = graph_state.strip_discard_meta(session_state)
    pre_mode = session_mode
    anchor = session_state.get("turn_discard")
    if isinstance(anchor, dict) and isinstance(anchor.get("pre_state"), dict):
        pre_state = graph_state.strip_discard_meta(anchor["pre_state"])
        if isinstance(anchor.get("pre_mode"), str):
            pre_mode = anchor["pre_mode"]
    return pre_state, pre_mode


@dataclass
class _ImageRowSpec:
    url: str | None
    plan: dict[str, Any]
    fmt: str
    role: str
    seq: int
    status: str


async def _swap_image_and_bump(
    db: AsyncSession,
    session: Session,
    *,
    image_id: uuid.UUID,
    media_ids: list[uuid.UUID],
    spec: _ImageRowSpec,
) -> dict[str, Any]:
    url = previews.storable_preview_ref(spec.url)
    row = await repos.insert_preview_image(
        db,
        session_id=session.id,
        url=url,
        plan=spec.plan,
        format=spec.fmt,
        role=spec.role,
        seq=spec.seq,
        status=spec.status if url is not None else "pending",
    )
    new_ids = _replace_media_id(media_ids, image_id, row.id)
    rows = await repos.get_preview_images_by_ids(db, new_ids)
    media, primary_url, primary_plan = previews._payloads_from_image_rows(rows)
    result = await previews._bump_preview_revision(
        db,
        session,
        media_ids=new_ids,
        media=media,
        primary_url=primary_url,
        primary_plan=primary_plan,
    )
    await db.commit()
    return result


def _replace_media_id(
    media_ids: list[uuid.UUID], old_id: uuid.UUID, new_id: uuid.UUID
) -> list[uuid.UUID]:
    return [new_id if i == old_id else i for i in media_ids]


def _fallback_direction_copy(
    draft: dict[str, Any], plan: dict[str, Any], note: str
) -> dict[str, Any]:
    """Offline script so a direction change is visible without an LLM (ADR 0036)."""
    base = str(draft.get("caption") or "").strip()
    fmt = image_format_from_plan(plan, fallback="single")
    vehicle = "4格漫畫" if fmt == "comic_4panel" else "單圖"
    detail = (note or str(plan.get("prompt") or "")).strip()
    line = f"（{vehicle}：{detail[:180]}）"
    caption = base if line and line in base else f"{base}\n\n{line}".strip()
    return previews.normalize_draft_copy(
        {
            "caption": caption or line or "（修訂草稿）",
            "hashtags": draft.get("hashtags") or [],
            "cta": draft.get("cta") or "",
        }
    )


async def _rewrite_copy_for_direction(
    bundle: CompanyLlmBundle | None,
    *,
    draft: dict[str, Any],
    plan: dict[str, Any],
    note: str,
    voice_pack: dict[str, Any],
) -> dict[str, Any]:
    """New caption that matches the pending image plan. Fallback keeps tests offline."""
    from internal.llm.router import has_llm_credentials

    with llm_bundle_scope(bundle):
        if has_llm_credentials():
            import json

            from internal.session import execute_harness as EH

            payload = {
                "draft": draft,
                "user_feedback": note,
                "reviewer_feedback": "",
                "voice_pack": voice_pack,
                "signals": [],
                "allowed_signal_ids": [],
                "image_format": image_format_from_plan(plan, fallback="single"),
                "image_plan": plan,
            }
            parsed = await EH.run_edit_copy_agent(
                json.dumps(payload, ensure_ascii=False),
            )
            if parsed and str(parsed.caption or "").strip():
                return previews.normalize_draft_copy(
                    {
                        "caption": parsed.caption,
                        "hashtags": parsed.hashtags,
                        "cta": parsed.cta,
                    }
                )
    return _fallback_direction_copy(draft, plan, note)


def _apply_pending_image_state(
    session: Session,
    staged: dict[str, Any],
    *,
    pre_state: dict[str, Any],
    pre_mode: str,
) -> None:
    """Hydrate session.state for a pending Execute card (ADR 0036)."""
    state = dict(session.state or {})
    if not isinstance(state.get("turn_discard"), dict):
        state["turn_discard"] = {
            "pre_state": graph_state.strip_discard_meta(pre_state),
            "pre_mode": pre_mode,
            "message_ids": [],
            "accepted_revision": int(pre_state.get("revision") or 0),
        }
    state["draft"] = staged["copy"]
    state["revision"] = staged["revision"]
    state["approval_token"] = staged["approval_token"]
    state["image_plan"] = staged["image_plan"]
    state["image_format"] = staged["image_format"]
    state["image_url"] = staged["image_url"]
    state["need_image"] = True
    state["awaiting_image_ok"] = True
    state["pending_confirm"] = False
    session.state = state
    session.mode = MODE_PREVIEW


async def _stage_pending_image_draft(
    db: AsyncSession,
    session: Session,
    *,
    copy: dict[str, Any],
    image_plan: dict[str, Any],
    source_signal_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    """Insert caption + plan on a new preview revision and park before image gen.

    Returns None when the latest row already matches (resume re-park).
    """
    draft_copy = previews.normalize_draft_copy(copy)
    if not draft_copy["caption"].strip():
        return None
    fmt = image_format_from_plan(
        image_plan, fallback=str((session.state or {}).get("image_format") or "single")
    )
    plan = adapt_plan_to_format(dict(image_plan), fmt)
    fmt = image_format_from_plan(plan, fallback=fmt)

    existing = await repos.get_latest_preview_draft(db, session.id)
    if existing is not None:
        same_copy = previews.normalize_draft_copy(existing.copy) == draft_copy
        same_plan = dict(existing.image_plan or {}) == dict(plan)
        if same_copy and same_plan:
            return None

    state = dict(session.state or {})
    base_rev = existing.revision if existing else int(state.get("revision") or 0)
    rev = base_rev + 1
    token = secrets.token_urlsafe(24)
    signal_ids = list(
        source_signal_ids
        if source_signal_ids is not None
        else (state.get("source_signal_ids") or [])
    )
    if existing and existing.source_signal_ids and not signal_ids:
        signal_ids = list(existing.source_signal_ids)
    platform = (existing.platform if existing else None) or previews.DEFAULT_PLATFORM

    old_ids = list(existing.media_ids or []) if existing else []
    row = await repos.insert_preview_image(
        db,
        session_id=session.id,
        url=None,
        plan=plan,
        format=fmt,
        role="primary",
        seq=0,
        status="pending",
    )
    media_ids = [row.id, *old_ids[1:]]
    rows = await repos.get_preview_images_by_ids(db, media_ids)
    media, primary_url, primary_plan = previews._payloads_from_image_rows(rows)
    stored_plan = primary_plan or plan

    await repos.upsert_preview_draft(
        db,
        session_id=session.id,
        revision=rev,
        copy=draft_copy,
        image_url=primary_url,
        image_plan=stored_plan,
        media_ids=media_ids,
        source_signal_ids=signal_ids,
        approval_token=token,
        platform=platform,
    )

    graph = get_session_graph()
    config = graph_state.session_config(session.id)
    msgs = await repos.list_session_messages(db, session.id)
    message_dicts = [{"role": m.role, "content": m.content} for m in msgs]
    graph_values = graph_state.graph_values(session, message_dicts)
    graph_values.update(
        {
            "draft": draft_copy,
            "image_plan": stored_plan,
            "image_format": fmt,
            "image_url": primary_url,
            "revision": rev,
            "approval_token": token,
            "mode": MODE_PREVIEW,
            "need_image": True,
            "reviewer_passed": True,
            "pending_confirm": False,
        }
    )
    # ADR 0064: the image-plan vertex is gone — re-seat through session_agent
    # with agent_next so the whitelist router re-parks at executor_image_gen.
    await graph.aupdate_state(
        config,
        {**graph_values, "agent_next": "executor_image_gen"},
        as_node="session_agent",
    )

    return {
        "revision": rev,
        "approval_token": token,
        "copy": draft_copy,
        "image_url": resolve_stored_url(primary_url),
        "image_plan": stored_plan,
        "image_format": fmt,
        "media": media,
        "platform": platform,
        "mode": MODE_PREVIEW,
        "source_signals": await previews.resolve_source_signals(db, signal_ids),
    }


async def update_session_image_plan(
    *,
    session_id: uuid.UUID,
    image_id: uuid.UUID,
    plan: dict[str, Any],
) -> dict[str, Any]:
    """Edit plan. A direction/format change stages a new script and parks for Execute."""
    entry = await _begin_image_op(session_id)
    try:
        async with open_session() as db:
            snap = await _read_image_op_state(db, session_id, image_id)
            fmt = image_format_from_plan(plan, fallback=snap.old_format)
            old_fmt = image_format_from_plan(snap.old_plan, fallback=snap.old_format)
            new_plan = adapt_plan_to_format(dict(plan), fmt, previous_format=old_fmt)
            fmt = image_format_from_plan(new_plan, fallback=fmt)
            direction_changed = plan_direction_changed(snap.old_plan, new_plan)
            bundle = (
                await resolve.load_company_llm_bundle(db, snap.company_id)
                if direction_changed and snap.company_id is not None
                else None
            )

        copy: dict[str, Any] | None = None
        pre_state: dict[str, Any] = {}
        pre_mode = snap.session_mode
        if direction_changed:
            note = (
                f"創作方向變咗。新圖格式係 {fmt}。"
                f"畫面：{str(new_plan.get('prompt') or '')[:300]}。"
                "請改寫 caption、hashtags、cta 去配合呢個畫面同格式。"
            )
            copy = await _rewrite_copy_for_direction(
                bundle,
                draft=snap.draft_copy,
                plan=new_plan,
                note=note,
                voice_pack=snap.session_state.get("voice_pack") or {},
            )
            pre_state, pre_mode = _discard_anchor(snap.session_state, snap.session_mode)

        async with open_session() as db:
            session, existing = await _lock_and_verify_image_op(
                db,
                session_id,
                image_id=image_id,
                expected_revision=snap.expected_revision,
            )
            if direction_changed:
                staged = await _stage_pending_image_draft(
                    db,
                    session,
                    copy=copy or {},
                    image_plan=new_plan,
                    source_signal_ids=snap.source_signal_ids,
                )
                if staged is None:
                    raise ValueError("Could not stage the new image version")
                _apply_pending_image_state(
                    session, staged, pre_state=pre_state, pre_mode=pre_mode
                )
                await db.commit()
                events = [
                    {"type": "draft.copy_updated", "data": staged["copy"]},
                    {
                        "type": "preview.updated",
                        "data": previews.preview_updated_payload(
                            revision=int(staged["revision"]),
                            approval_token=str(staged["approval_token"]),
                            image_url=staged.get("image_url"),
                            copy=staged["copy"],
                            platform=staged.get("platform"),
                            media=staged.get("media") or [],
                            source_signals=staged.get("source_signals"),
                        ),
                    },
                    {"type": "draft.awaiting_image_ok", "data": {"awaiting": True}},
                ]
                await session_event_bus.publish_many(session.id, events)
                return {**staged, "awaiting_image_ok": True, "events": events}

            return await _swap_image_and_bump(
                db,
                session,
                image_id=image_id,
                media_ids=list(existing.media_ids or []),
                spec=_ImageRowSpec(
                    url=snap.old_url,
                    plan=new_plan,
                    fmt=fmt,
                    role=snap.old_role,
                    seq=snap.old_seq,
                    status=snap.old_status if snap.old_url else "pending",
                ),
            )
    finally:
        await session_leases.clear(None, session_id, entry=entry)


def _load_regen_imports() -> tuple[object, ...]:
    from internal.llm.router import (
        generate_image,
        has_llm_credentials,
        resolve_image_model,
    )
    from internal.media.storage import (
        delete_key,
        media_object_key,
        persist_generated_image,
    )
    from internal.session.image_format import compose_generation_prompt

    return (
        generate_image,
        has_llm_credentials,
        resolve_image_model,
        delete_key,
        media_object_key,
        persist_generated_image,
        compose_generation_prompt,
    )


async def _render_locked_plan(
    session_id: uuid.UUID,
    snap: _ImageOpSnapshot,
    plan: dict[str, Any],
    fmt: str,
    bundle: CompanyLlmBundle | None,
) -> tuple[str, str | None]:
    from internal.llm.router import (
        generate_image,
        has_llm_credentials,
        resolve_image_model,
    )
    from internal.media.storage import media_object_key, persist_generated_image
    from internal.session.image_format import compose_generation_prompt

    prompt = compose_generation_prompt(plan)
    if not prompt:
        prompt = f"Clean modern social media image for Hong Kong brand, format={fmt}"
    stored_key: str | None = None
    with llm_bundle_scope(bundle):
        image_model = resolve_image_model()
        if not has_llm_credentials() or (
            image_model and image_model.lower() == "placeholder"
        ):
            url = f"placeholder://local/{session_id}/regen-{secrets.token_hex(4)}.png"
        elif not image_model:
            raise LlmProviderError(
                "No image model configured (set LLM_IMAGE_MODEL).",
                kind="unsupported",
            )
        else:
            raw_ref = await generate_image(prompt=prompt)
            stored_key = media_object_key(
                session_id=str(session_id), revision=snap.expected_revision + 1
            )
            url = await persist_generated_image(raw_ref, key=stored_key)
    return url, stored_key


async def _swap_ready_image(
    session_id: uuid.UUID,
    image_id: uuid.UUID,
    snap: _ImageOpSnapshot,
    spec: _ImageRowSpec,
) -> dict[str, Any]:
    async with open_session() as db:
        session, existing = await _lock_and_verify_image_op(
            db,
            session_id,
            image_id=image_id,
            expected_revision=snap.expected_revision,
        )
        return await _swap_image_and_bump(
            db,
            session,
            image_id=image_id,
            media_ids=list(existing.media_ids or []),
            spec=spec,
        )


async def _delete_orphan(key: str | None, message: str) -> None:
    if key is None:
        return
    from internal.media.storage import delete_key

    try:
        await delete_key(key)
    except Exception:
        logger.warning(message, key, exc_info=True)


async def regen_session_image(
    *,
    session_id: uuid.UUID,
    image_id: uuid.UUID,
) -> dict[str, Any]:
    """Re-sample the current locked plan. Refuses a pending direction change."""
    _load_regen_imports()
    entry = await _begin_image_op(session_id)
    try:
        async with open_session() as db:
            snap = await _read_image_op_state(db, session_id, image_id)
            if snap.session_state.get("awaiting_image_ok"):
                raise ValueError(
                    "This version is waiting to generate. Execute or discard before resampling."
                )
            # Same locked plan only — do not rewrite format or prompt (ADR 0036).
            plan = dict(snap.old_plan)
            fmt = image_format_from_plan(plan, fallback=snap.old_format)
            plan["format"] = fmt
            bundle = (
                await resolve.load_company_llm_bundle(db, snap.company_id)
                if snap.company_id is not None
                else None
            )
        url, stored_key = await _render_locked_plan(session_id, snap, plan, fmt, bundle)
        try:
            return await _swap_ready_image(
                session_id,
                image_id,
                snap,
                _ImageRowSpec(
                    url=url,
                    plan=plan,
                    fmt=fmt,
                    role=snap.old_role,
                    seq=snap.old_seq,
                    status="ready",
                ),
            )
        except Exception:
            await _delete_orphan(stored_key, "orphaned regen object cleanup failed: %s")
            raise
    finally:
        await session_leases.clear(None, session_id, entry=entry)


async def add_session_image(
    db: AsyncSession,
    session: Session,
    *,
    format: str = "single",
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add a new image slot (pending plan) → new image row + new draft."""
    if session.mode != MODE_PREVIEW:
        raise ValueError("Session is not in PREVIEW mode")
    if await session_leases.is_busy(session.id, db=db):
        raise ValueError("Session turn already in progress")
    await repos.lock_session_for_update(db, session.id)
    existing = await repos.get_latest_preview_draft(db, session.id)
    if not existing:
        raise ValueError("No preview draft yet")
    media_ids = list(existing.media_ids or [])
    fmt = image_format_from_plan(plan, fallback=format)
    new_plan = adapt_plan_to_format(dict(plan or {}), fmt)
    fmt = image_format_from_plan(new_plan, fallback=fmt)
    seq = len(media_ids)
    row = await repos.insert_preview_image(
        db,
        session_id=session.id,
        url=None,
        plan=new_plan,
        format=fmt,
        role="primary" if seq == 0 else "extra",
        seq=seq,
        status="pending",
    )
    new_ids = [*media_ids, row.id]
    rows = await repos.get_preview_images_by_ids(db, new_ids)
    media, primary_url, primary_plan = previews._payloads_from_image_rows(rows)
    return await previews._bump_preview_revision(
        db,
        session,
        media_ids=new_ids,
        media=media,
        primary_url=primary_url,
        primary_plan=primary_plan,
    )


_UPLOAD_MAX_BYTES = 10 * 1024 * 1024


async def remove_session_image(
    db: AsyncSession,
    session: Session,
    *,
    image_id: uuid.UUID,
) -> dict[str, Any]:
    """Remove image id from current draft media_ids → new draft (orphan row OK)."""
    if session.mode != MODE_PREVIEW:
        raise ValueError("Session is not in PREVIEW mode")
    if await session_leases.is_busy(session.id, db=db):
        raise ValueError("Session turn already in progress")
    await repos.lock_session_for_update(db, session.id)
    existing = await repos.get_latest_preview_draft(db, session.id)
    if not existing:
        raise ValueError("No preview draft yet")
    media_ids = list(existing.media_ids or [])
    if image_id not in media_ids:
        raise ValueError("Image is not part of the current draft")
    if len(media_ids) <= 1:
        raise ValueError("Cannot remove the last remaining image")
    new_ids = [i for i in media_ids if i != image_id]
    rows = await repos.get_preview_images_by_ids(db, new_ids)
    media, primary_url, primary_plan = previews._payloads_from_image_rows(rows)
    return await previews._bump_preview_revision(
        db,
        session,
        media_ids=new_ids,
        media=media,
        primary_url=primary_url,
        primary_plan=primary_plan,
    )


def _load_upload_imports() -> tuple[object, ...]:
    from internal.media.storage import (
        MediaStorageError,
        delete_key,
        media_object_key,
        put_bytes,
    )

    return (MediaStorageError, delete_key, media_object_key, put_bytes)


def _checked_upload(data: bytes) -> tuple[str, str]:
    if not data:
        raise ValueError("Empty upload")
    if len(data) > _UPLOAD_MAX_BYTES:
        raise ValueError("Image too large (max 10MB)")
    sniffed = sniff_image_bytes(data)
    if not sniffed:
        raise ValueError("File must be an image (jpeg, png, webp, or gif)")
    return sniffed


async def _put_upload(key: str, data: bytes, content_type: str) -> None:
    from internal.media.storage import MediaStorageError, put_bytes

    try:
        await put_bytes(key=key, data=data, content_type=content_type)
    except MediaStorageError as exc:
        raise MediaStorageError(str(exc)) from exc


async def upload_session_image(
    *,
    session_id: uuid.UUID,
    image_id: uuid.UUID,
    data: bytes,
    content_type: str,
) -> dict[str, Any]:
    """Upload user image → new preview_images row + replace slot in draft."""
    from internal.media.storage import media_object_key

    _load_upload_imports()
    entry = await _begin_image_op(session_id)
    try:
        async with open_session() as db:
            snap = await _read_image_op_state(db, session_id, image_id)
            plan = dict(snap.old_plan)
            fmt = image_format_from_plan(plan, fallback=snap.old_format)
            plan["format"] = fmt
        ct, ext = _checked_upload(data)
        key = media_object_key(
            session_id=str(session_id), revision=snap.expected_revision + 1, ext=ext
        )
        await _put_upload(key, data, ct)
        try:
            return await _swap_ready_image(
                session_id,
                image_id,
                snap,
                _ImageRowSpec(
                    url=key,
                    plan=plan,
                    fmt=fmt,
                    role=snap.old_role,
                    seq=snap.old_seq,
                    status="ready",
                ),
            )
        except Exception:
            await _delete_orphan(key, "orphaned upload object cleanup failed: %s")
            raise
    finally:
        await session_leases.clear(None, session_id, entry=entry)
