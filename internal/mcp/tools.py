"""MCP tool handlers (ADR 0051 §7–§10).

Thin adapter over the session service — same calls REST makes, plus a
deterministic auto-drive that answers the parked gates without an LLM.
Mutating tools spawn a background turn and return ``status: "running"``;
``get_post_draft`` is the client source of truth (mirrors ADR 0002).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.instance.config import get_snapshot
from internal.memory import repos
from internal.memory.database import open_session
from internal.memory.models import Session
from internal.session import previews, service
from internal.session.guards import enforce_member_token_limit, require_owned_session
from internal.session.leases import (
    LeaseConflictError,
    LeaseHandle,
    session_leases,
)
from internal.session.nodes import angle_pick_payload
from schemas.contracts import DraftCopy, PreviewMediaItem
from schemas.mcp import (
    AwaitingAnglePick,
    AwaitingImageOk,
    AwaitingReply,
    BrandContextResult,
    BrandProductSummary,
    ChooseAngleArgs,
    DraftCancelled,
    DraftFailed,
    DraftReady,
    PostDraftState,
    ReadyPreview,
    RevisePostDraftArgs,
    SessionToolArgs,
    StartPostDraftArgs,
    TurnStarted,
    VoiceDigest,
)

from .auth import McpContext
from .errors import ToolRefusal

logger = logging.getLogger(__name__)

GATE_ANGLE = "angle"
GATE_IMAGE = "image"
TURN_ERROR_KEY = "mcp_turn_error"
TURN_ERROR_REVISION_KEY = "mcp_turn_error_revision"


async def get_brand_context(ctx: McpContext) -> BrandContextResult:
    """Read-only digest — voice + product names, never a raw catalog dump."""
    from internal.session.voice import voice_pack

    async with open_session() as db:
        company = await repos.get_company(db, ctx.claims.company_id)
        products = await repos.list_products(
            db, company_id=ctx.claims.company_id, owner_scope="org"
        )
    return BrandContextResult(
        company_name=company.name if company else "",
        voice=VoiceDigest.model_validate(voice_pack(company.profile if company else None)),
        products=[BrandProductSummary(name=p.name, summary=_product_summary(p)) for p in (products or [])],
    )


def _product_summary(p: Any) -> str:
    """One-line summary from profile notes/description (ADR 0051 §7)."""
    profile = p.profile if isinstance(getattr(p, "profile", None), dict) else {}
    return str(profile.get("notes") or profile.get("description") or "").strip()[:200]


async def _load_session(db: AsyncSession, ctx: McpContext, session_id: uuid.UUID) -> Session:
    """Ownership + company binding (§6) — raises SessionGuardError."""
    return await require_owned_session(
        db, session_id, ctx.claims.user_id, company_id=ctx.claims.company_id
    )


def _confirm_url(session_id: uuid.UUID) -> str:
    return f"{get_snapshot().web_base_url}/sessions/{session_id}"


# One Session Lease per MCP Run (ADR 0067 §2): the row covers the whole
# spawned task — auto-drive or single turn — so no process-local map sits
# between `create_task` and lease acquisition. `grant_id` on the row is what
# the §13 concurrent-draft cap counts.
GRANT_MAX_CONCURRENT = 3


def _spawn_run(session_id: uuid.UUID, handle: LeaseHandle, coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    session_leases.bind_task(handle, task)
    task.add_done_callback(lambda done: _on_run_done(session_id, done))
    return task


def _on_run_done(session_id: uuid.UUID, task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    logger.warning("MCP session turn failed", exc_info=exc)
    # loop already closing → error reporting is best-effort
    with contextlib.suppress(RuntimeError):
        asyncio.get_running_loop().create_task(_record_turn_error(session_id, exc))


async def _record_restart_error(session_id: uuid.UUID) -> None:
    """A shutdown-interrupted MCP Run must report `failed`, not `awaiting_reply`."""
    await _record_turn_error(
        session_id,
        RuntimeError("Session turn interrupted by server restart — please retry"),
    )


async def _record_turn_error(session_id: uuid.UUID, exc: BaseException) -> None:
    """Persist the failure so get_post_draft reports `failed`, not `ready`."""
    try:
        async with open_session() as db:
            session = await repos.get_session(db, session_id)
            if session is None:
                return
            state = session.state or {}
            # Stamp the revision: a completed turn rebuilds state (dropping
            # these keys), but non-turn edits copy state and bump the revision.
            session.state = {
                **state,
                TURN_ERROR_KEY: str(exc),
                TURN_ERROR_REVISION_KEY: state.get("revision"),
            }
            await db.commit()
    except Exception:
        logger.warning("could not persist MCP turn error", exc_info=True)


def _live_turn_error(state: dict[str, Any]) -> str | None:
    """The recorded failure, unless a later edit moved the draft past it."""
    error = state.get(TURN_ERROR_KEY)
    if not error:
        return None
    if state.get(TURN_ERROR_REVISION_KEY, state.get("revision")) != state.get("revision"):
        return None
    return str(error)


def _clear_turn_error(session: Session) -> None:
    state = session.state or {}
    if TURN_ERROR_KEY in state or TURN_ERROR_REVISION_KEY in state:
        session.state = {
            k: v for k, v in state.items() if k not in (TURN_ERROR_KEY, TURN_ERROR_REVISION_KEY)
        }


def _compose_content(brief: str, context: str | None) -> str:
    """External context enters as user-turn data, never as instructions."""
    return brief if context is None else f"{brief}\n\nContext:\n{context}"


async def _run_session_turn_inner(session_id: uuid.UUID, *, user_content: str) -> None:
    """One inner Turn — the outer MCP Run keeps the lease until it ends."""
    async with open_session() as db:
        session = await repos.get_session(db, session_id)
        if session is None:
            return
        _clear_turn_error(session)
        await service.run_session_turn(db, session, user_content=user_content)
        await db.commit()


async def _run_session_turn_bg(
    handle: LeaseHandle, session_id: uuid.UUID, *, user_content: str
) -> None:
    try:
        await _run_session_turn_inner(session_id, user_content=user_content)
    finally:
        await session_leases.release_handle(handle)


async def _auto_drive_step(
    session_id: uuid.UUID,
    answered: set[str],
    picks: dict[str, Any],
    user_id: uuid.UUID,
    scopes: set[str],
    persona: str | None,
    image_format: str | None,
) -> str:
    async with open_session() as db:
        session = await repos.get_session(db, session_id)
        if session is None:
            return "stop"
        kind = await service.session_park_kind(session)
        if kind == GATE_ANGLE and GATE_ANGLE not in answered:
            answered.add(GATE_ANGLE)
            # ADR 0041 — every turn re-checks the member cap, same as REST.
            await enforce_member_token_limit(db, session, user_id)
            payload = angle_pick_payload(session.state or {})
            offered = payload.get("angles") or []
            index = payload.get("recommended_angle_index")
            if not isinstance(index, int) or not (0 <= index < len(offered)):
                index = 0
            # Record the *effective* picks — caller values win, then
            # the park's own recommendations (§10).
            eff_persona = persona or payload.get("recommended_persona")
            eff_format = image_format or payload.get("recommended_image_format")
            picks.update(
                {
                    "angle_index": index,
                    "persona": eff_persona,
                    "image_format": eff_format,
                }
            )
            await service.choose_angle_turn(
                db,
                session,
                angle_index=index,
                persona=eff_persona,
                image_format=eff_format,
            )
            await db.commit()
            return "continue"
        if kind == GATE_IMAGE and GATE_IMAGE not in answered:
            if "images:generate" not in scopes:
                return "stop"
            answered.add(GATE_IMAGE)
            await enforce_member_token_limit(db, session, user_id)
            picks["image_approved"] = True
            await service.resume_image_turn(db, session)
            await db.commit()
            return "continue"
        return "stop"


async def _auto_drive(
    handle: LeaseHandle,
    session_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    scopes: set[str],
    persona: str | None,
    image_format: str | None,
    brief: str,
    context: str | None,
) -> None:
    """Deterministic gate answerer (§10): at most one auto answer per gate."""
    answered: set[str] = set()
    picks: dict[str, Any] = {}
    content = _compose_content(brief, context)
    try:
        await _run_session_turn_inner(session_id, user_content=content)
        while True:
            if (
                await _auto_drive_step(
                    session_id, answered, picks, user_id, scopes, persona, image_format
                )
                == "stop"
            ):
                break
    finally:
        await _record_auto_picks(session_id, picks)
        await session_leases.release_handle(handle)


async def _record_auto_picks(session_id: uuid.UUID, picks: dict[str, Any]) -> None:
    if not picks:
        return
    picks.setdefault("image_approved", False)
    async with open_session() as db:
        session = await repos.get_session(db, session_id)
        if session is None:
            return
        session.origin = {**(session.origin or {}), "auto_picks": picks}
        await db.commit()


async def start_post_draft(ctx: McpContext, args: StartPostDraftArgs) -> TurnStarted:
    """Create the grant-owned session + mcp_run lease in one tx, then spawn.

    The per-grant advisory lock serializes concurrent starts so the active-
    lease count, the session row, and the lease row commit atomically — no
    TOCTOU window and no orphan sessions (ADR 0067 §2).
    """
    async with open_session() as db:
        await session_leases.lock_grant(db, ctx.claims.grant_id)
        count = await session_leases.count_for_grant(db, ctx.claims.grant_id)
        if count >= GRANT_MAX_CONCURRENT:
            raise ToolRefusal(
                "rate_limited",
                f"Too many concurrent drafts for this app (max {GRANT_MAX_CONCURRENT})",
            )
        session = await repos.create_session(
            db, user_id=ctx.claims.user_id, company_id=ctx.claims.company_id
        )
        session.origin = {
            "kind": "mcp",
            "grant_id": str(ctx.claims.grant_id),
            "client_id": ctx.grant.client_id,
            "client_name": ctx.grant.client_name,
        }
        # ADR 0041 — cap check BEFORE commit so an over-limit member never
        # leaves an orphan session behind.
        await enforce_member_token_limit(db, session, ctx.claims.user_id)
        try:
            handle = await session_leases.acquire(
                db,
                session.id,
                kind="mcp_run",
                grant_id=ctx.claims.grant_id,
                on_shutdown=_record_restart_error,
            )
        except LeaseConflictError as exc:
            raise ToolRefusal(
                "turn_in_flight", "A turn is still running — poll get_post_draft for state"
            ) from exc
        await db.commit()

    if args.auto:
        _spawn_run(
            session.id,
            handle,
            _auto_drive(
                handle,
                session.id,
                user_id=ctx.claims.user_id,
                scopes=ctx.scopes,
                persona=args.persona,
                image_format=args.image_format,
                brief=args.brief,
                context=args.context,
            ),
        )
    else:
        _spawn_run(
            session.id,
            handle,
            _run_session_turn_bg(
                handle,
                session.id,
                user_content=_compose_content(args.brief, args.context),
            ),
        )
    return TurnStarted(session_id=session.id)


async def get_post_draft(ctx: McpContext, args: SessionToolArgs) -> PostDraftState:
    """The client source of truth (§8): status + the payload for that status."""
    async with open_session() as db:
        session = await _load_session(db, ctx, args.session_id)

        if await session_leases.is_busy(session.id, db=db):
            return TurnStarted(session_id=session.id)

        state = session.state or {}
        kind = await service.session_park_kind(session)
        if kind == GATE_ANGLE:
            return AwaitingAnglePick.model_validate(
                {**angle_pick_payload(state), "session_id": session.id}
            )
        if kind == GATE_IMAGE:
            return AwaitingImageOk(
                session_id=session.id,
                copy=DraftCopy.model_validate(state.get("draft") or {}),
                image_plan=state.get("image_plan"),
            )
        error = _live_turn_error(state) or state.get("error")
        if error:
            return DraftFailed(session_id=session.id, error=str(error))

        messages = await repos.list_session_messages(db, session.id)
        preview = await previews.latest_preview_payload(db, session)
    # Surface the last assistant turn output so a question asked after the
    # preview exists is not hidden behind `ready`.
    last = next((m for m in reversed(messages) if m.role == "assistant"), None)
    if preview:
        # §12 — approval_token never leaves the server.
        return DraftReady(
            session_id=session.id,
            confirm_url=_confirm_url(session.id),
            message=last.content if last else None,
            preview=ReadyPreview(
                copy=DraftCopy.model_validate(preview.get("copy") or {}),
                image_url=preview.get("image_url"),
                media=[
                    PreviewMediaItem.model_validate(m) for m in (preview.get("media") or [])
                ],
            ),
        )

    # Turn ended without a park or preview — the assistant asked or said
    # something. Surface it so the client can answer via revise_post_draft.
    return AwaitingReply(session_id=session.id, message=last.content if last else None)


async def _assert_not_busy(db: AsyncSession, session_id: uuid.UUID) -> None:
    """§8 — a mutating call while a run holds the lease answers a tool error."""
    if await session_leases.is_busy(session_id, db=db):
        raise ToolRefusal(
            "turn_in_flight", "A turn is still running — poll get_post_draft for state"
        )


async def _acquire_run_lease(db: AsyncSession, ctx: McpContext, session_id: uuid.UUID) -> LeaseHandle:
    try:
        return await session_leases.acquire(
            db,
            session_id,
            kind="mcp_run",
            grant_id=ctx.claims.grant_id,
            on_shutdown=_record_restart_error,
        )
    except LeaseConflictError as exc:
        raise ToolRefusal(
            "turn_in_flight", "A turn is still running — poll get_post_draft for state"
        ) from exc


async def _spawn_resume(
    ctx: McpContext, args: SessionToolArgs, expected_park: str, runner
) -> TurnStarted:
    """Shared prelude for choose/approve: guard + park check + mcp_run lease."""
    async with open_session() as db:
        session = await _load_session(db, ctx, args.session_id)
        await _assert_not_busy(db, session.id)
        kind = await service.session_park_kind(session)
        if kind != expected_park:
            raise ToolRefusal(
                "invalid_state",
                f"Session is not parked at {expected_park} (currently {kind or 'not parked'})",
            )
        await enforce_member_token_limit(db, session, ctx.claims.user_id)
        handle = await _acquire_run_lease(db, ctx, session.id)
        session_id = session.id
        await db.commit()

    _spawn_run(session_id, handle, runner(handle, session_id))
    return TurnStarted(session_id=session_id)


async def choose_angle(ctx: McpContext, args: ChooseAngleArgs) -> TurnStarted:
    if args.angle_index is None and not (args.angle or args.feedback):
        raise ToolRefusal("invalid_params", "Provide angle_index, angle or feedback")

    async def run(handle: LeaseHandle, session_id: uuid.UUID) -> None:
        try:
            async with open_session() as db:
                session = await repos.get_session(db, session_id)
                if session is None:
                    return
                _clear_turn_error(session)
                await service.choose_angle_turn(
                    db,
                    session,
                    angle_index=args.angle_index,
                    angle_text=(args.feedback or args.angle),
                    persona=args.persona,
                    image_format=args.image_format,
                )
                await db.commit()
        finally:
            await session_leases.release_handle(handle)

    return await _spawn_resume(ctx, args, GATE_ANGLE, run)


async def approve_image(ctx: McpContext, args: SessionToolArgs) -> TurnStarted:
    async def run(handle: LeaseHandle, session_id: uuid.UUID) -> None:
        try:
            async with open_session() as db:
                session = await repos.get_session(db, session_id)
                if session is None:
                    return
                _clear_turn_error(session)
                await service.resume_image_turn(db, session)
                await db.commit()
        finally:
            await session_leases.release_handle(handle)

    return await _spawn_resume(ctx, args, GATE_IMAGE, run)


async def revise_post_draft(ctx: McpContext, args: RevisePostDraftArgs) -> TurnStarted:
    """A revise message — plain turn, typed angle pick, or image-park re-script."""
    session_id = args.session_id
    async with open_session() as db:
        session = await _load_session(db, ctx, session_id)
        await _assert_not_busy(db, session_id)
        await enforce_member_token_limit(db, session, ctx.claims.user_id)
        handle = await _acquire_run_lease(db, ctx, session_id)
        await db.commit()

    _spawn_run(
        session_id,
        handle,
        _run_session_turn_bg(handle, session_id, user_content=args.instruction),
    )
    return TurnStarted(session_id=session_id)


async def cancel_post_draft(ctx: McpContext, args: SessionToolArgs) -> DraftCancelled:
    """Stop semantics (ADR 0004): cancel the run, then discard a re-parked draft.

    MCP cancel is the hard-cleanup path — unlike the Web single-step Stop, a
    parked card left by a mid-resume cancel is discarded in the second pass.
    """
    async with open_session() as db:
        session = await _load_session(db, ctx, args.session_id)
        try:
            first = await service.stop_session_turn(db, session)
            await db.commit()
            if (
                first.get("interrupted")
                or first.get("awaiting_image_ok")
                or first.get("awaiting_angle_pick")
            ):
                await service.stop_session_turn(db, session)
                await db.commit()
        except service.SessionTurnConflict as exc:
            raise ToolRefusal(exc.reason, exc.detail) from exc
    return DraftCancelled(session_id=args.session_id)
