"""Lazy on-read C2 Live Question fast path for breaking Official Signals (ADR 0078)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from internal.llm import recorder
from internal.llm.recorder import mark_last_call
from internal.llm.resolve import (
    CompanyLlmBundle,
    company_llm_scope,
    current_bundle,
    llm_bundle_scope,
)
from internal.llm.router import (
    LlmProviderError,
    ModelTier,
    complete_json,
    has_llm_credentials,
)
from internal.memory.database import open_session
from internal.memory.repos import (
    get_live_questions_map,
    list_active_breaking_signals,
    list_personas,
    list_products,
    upsert_live_questions,
)
from internal.perception.question_graph import prompts
from internal.perception.question_graph.nodes import (
    match_products_for_signal,
    signal_to_dict,
)
from internal.session.voice import audience_catalog_from_entities, voice_pack
from schemas.perception import RecommendedQuestionItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from internal.memory.models import Entity, RawNewsEvent

logger = logging.getLogger(__name__)

LIVE_QUESTIONS_LIMIT = 2
LIVE_QUESTION_FALLBACK_TTL = timedelta(hours=6)
LIVE_QUESTION_INLINE_TIMEOUT_SECONDS = 3.0
LIVE_QUESTION_BG_TIMEOUT_SECONDS = 25.0

_LiveCacheKey = tuple[uuid.UUID, str, str]
_inflight_tasks: dict[_LiveCacheKey, asyncio.Task[dict[str, Any] | None]] = {}
_bg_persisters: dict[_LiveCacheKey, asyncio.Task[None]] = {}


@dataclass(frozen=True)
class _CompanyLiveContext:
    company: Entity
    voice: dict[str, Any]
    audience: list[dict[str, str]]
    products: list[Any]


@dataclass(frozen=True)
class _ComposeSpec:
    company_id: uuid.UUID
    signal_id: str
    state_hash: str
    expires_at: datetime
    system: str
    user: str
    valid_personas: frozenset[str]
    bundle: CompanyLlmBundle | None


def clear_inflight_live_questions() -> None:
    """Cancel and clear tracked in-flight Live Question tasks (tests / shutdown)."""
    for registry in (_inflight_tasks, _bg_persisters):
        for task in list(registry.values()):
            if not task.done():
                task.cancel()
        registry.clear()


def build_live_question_payload(
    *,
    company_name: str,
    company_slug: str,
    signal: dict[str, Any],
    matched_products: list[str],
    audience: list[dict[str, str]],
) -> str:
    """Pure prompt payload for the 1-call FAST-tier Live Question composer."""
    signal_block: dict[str, Any] = {
        "signal_id": signal["signal_id"],
        "source": signal["source"],
        "title": signal["title"],
        "fact_summary": (signal.get("fact_summary") or signal.get("excerpt") or "")[:400],
        "implied_public_mood": str(signal.get("implied_public_mood") or "")[:200],
    }
    if signal.get("trigger_window"):
        signal_block["trigger_window"] = str(signal["trigger_window"])[:100]
    if matched_products:
        signal_block["matched_products"] = matched_products

    return "\n\n".join(
        [
            f"Company: {company_name} ({company_slug})",
            f"Audience: {json.dumps(audience[:6], ensure_ascii=False)}",
            "Breaking Official Signal:",
            json.dumps(signal_block, ensure_ascii=False, indent=2),
        ]
    )


def _parse_live_question_item(
    raw: str,
    *,
    signal_id: str,
    state_hash: str,
    valid_personas: set[str],
) -> dict[str, Any] | None:
    payload = json.loads(raw)
    q = payload.get("question") if isinstance(payload, dict) else None
    if not isinstance(q, dict):
        return None
    text = str(q.get("text") or "").strip()
    if not text:
        return None
    rationale = str(q["rationale"]).strip() or None if q.get("rationale") else None
    persona_raw = str(q.get("persona_slug") or "").strip() or None
    persona_slug = persona_raw if (persona_raw and persona_raw in valid_personas) else None
    suffix = state_hash[:8] if state_hash else "live"
    return {
        "id": f"live:{signal_id}:{suffix}",
        "text": text,
        "rationale": rationale,
        "source_signal_ids": [signal_id],
        "persona_slug": persona_slug,
    }


def _build_compose_spec(
    ctx: _CompanyLiveContext,
    signal: RawNewsEvent,
    *,
    now: datetime,
    bundle: CompanyLlmBundle | None,
) -> _ComposeSpec:
    sig_dict = signal_to_dict(signal)
    matched_products = match_products_for_signal(ctx.products, sig_dict)
    system = prompts.COMPOSE_LIVE_QUESTION.format(voice_block=prompts.voice_block(ctx.voice))
    user = build_live_question_payload(
        company_name=ctx.company.name,
        company_slug=ctx.company.slug,
        signal=sig_dict,
        matched_products=matched_products,
        audience=ctx.audience,
    )
    valid_personas = frozenset(
        str(a.get("slug") or "") for a in ctx.audience if a.get("slug")
    )
    return _ComposeSpec(
        company_id=ctx.company.id,
        signal_id=signal.signal_id,
        state_hash=signal.state_hash or "",
        expires_at=signal.expires_at or (now + LIVE_QUESTION_FALLBACK_TTL),
        system=system,
        user=user,
        valid_personas=valid_personas,
        bundle=bundle,
    )


async def _compose_spec_task(spec: _ComposeSpec) -> dict[str, Any] | None:
    with (
        llm_bundle_scope(spec.bundle),
        recorder.call_context(
            caller="node:live_question",
            node="live_question",
            company_id=str(spec.company_id),
        ),
    ):
        try:
            raw = await asyncio.wait_for(
                complete_json(tier=ModelTier.CHEAP, system=spec.system, user=spec.user),
                timeout=LIVE_QUESTION_BG_TIMEOUT_SECONDS,
            )
            item = _parse_live_question_item(
                raw,
                signal_id=spec.signal_id,
                state_hash=spec.state_hash,
                valid_personas=set(spec.valid_personas),
            )
            mark_last_call(parse_ok=item is not None)
        except TimeoutError:
            logger.warning(
                "live_question timed out after %.1fs for company=%s signal=%s",
                LIVE_QUESTION_BG_TIMEOUT_SECONDS,
                spec.company_id,
                spec.signal_id,
            )
            return None
        except LlmProviderError:
            mark_last_call(fallback_used=True)
            logger.warning(
                "live_question LLM provider error for company=%s signal=%s",
                spec.company_id,
                spec.signal_id,
                exc_info=True,
            )
            return None
        except Exception:
            mark_last_call(parse_ok=False, fallback_used=True)
            logger.warning(
                "live_question failed for company=%s signal=%s",
                spec.company_id,
                spec.signal_id,
                exc_info=True,
            )
            return None
        return item


def _cache_key(spec: _ComposeSpec) -> _LiveCacheKey:
    return (spec.company_id, spec.signal_id, spec.state_hash)


def _get_or_start_task(spec: _ComposeSpec) -> asyncio.Task[dict[str, Any] | None]:
    key = _cache_key(spec)
    existing = _inflight_tasks.get(key)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(_compose_spec_task(spec))
    _inflight_tasks[key] = task
    task.add_done_callback(
        lambda t, k=key: _inflight_tasks.pop(k, None) if _inflight_tasks.get(k) is t else None
    )
    return task


async def _persist_when_ready(
    spec: _ComposeSpec,
    task: asyncio.Task[dict[str, Any] | None],
) -> None:
    try:
        item = await task
    except asyncio.CancelledError:
        return
    except Exception:
        logger.warning(
            "live_question background task failed for company=%s signal=%s",
            spec.company_id,
            spec.signal_id,
            exc_info=True,
        )
        return
    if item is None:
        return
    try:
        async with open_session() as bg_db:
            await upsert_live_questions(
                bg_db,
                company_id=spec.company_id,
                signal_id=spec.signal_id,
                state_hash=spec.state_hash,
                questions=[item],
                expires_at=spec.expires_at,
            )
            await bg_db.commit()
    except Exception:
        logger.warning(
            "live_question background cache write failed for company=%s signal=%s",
            spec.company_id,
            spec.signal_id,
            exc_info=True,
        )


def _schedule_bg_persist(
    spec: _ComposeSpec,
    task: asyncio.Task[dict[str, Any] | None],
) -> None:
    key = _cache_key(spec)
    existing = _bg_persisters.get(key)
    if existing is not None and not existing.done():
        return
    persister = asyncio.create_task(_persist_when_ready(spec, task))
    _bg_persisters[key] = persister
    persister.add_done_callback(
        lambda t, k=key: _bg_persisters.pop(k, None) if _bg_persisters.get(k) is t else None
    )


def _task_item_or_none(task: asyncio.Task[dict[str, Any] | None]) -> dict[str, Any] | None:
    if task.cancelled() or task.exception() is not None:
        return None
    return task.result()


def _cached_items_for_order(
    active: list[RawNewsEvent],
    items_by_key: dict[tuple[str, str], list[dict[str, Any]]],
) -> list[RecommendedQuestionItem]:
    out: list[RecommendedQuestionItem] = []
    for sig in active:
        key = (sig.signal_id, sig.state_hash or "")
        for raw_item in items_by_key.get(key) or []:
            if not raw_item.get("text"):
                continue
            out.append(RecommendedQuestionItem(**raw_item))
            if len(out) >= LIVE_QUESTIONS_LIMIT:
                return out
    return out


async def _fill_missing_live_questions(
    db: AsyncSession,
    ctx: _CompanyLiveContext,
    missing: list[RawNewsEvent],
    *,
    now: datetime,
    timeout_seconds: float,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    composed: dict[tuple[str, str], list[dict[str, Any]]] = {}
    async with company_llm_scope(db, ctx.company.id):
        if not has_llm_credentials():
            return composed
        bundle = current_bundle()
        await db.commit()

    specs = [_build_compose_spec(ctx, sig, now=now, bundle=bundle) for sig in missing]
    pairs = [(spec, _get_or_start_task(spec)) for spec in specs]
    _done, pending = await asyncio.wait(
        [task for _, task in pairs],
        timeout=timeout_seconds,
    )
    for spec, task in pairs:
        if task in pending:
            logger.warning(
                "live_question exceeded %.1fs inline budget; continuing in background for company=%s signal=%s",
                timeout_seconds,
                spec.company_id,
                spec.signal_id,
            )
            _schedule_bg_persist(spec, task)
            continue
        item = _task_item_or_none(task)
        if item is None:
            continue
        await upsert_live_questions(
            db,
            company_id=spec.company_id,
            signal_id=spec.signal_id,
            state_hash=spec.state_hash,
            questions=[item],
            expires_at=spec.expires_at,
        )
        composed[(spec.signal_id, spec.state_hash)] = [item]
    if composed:
        await db.commit()
    return composed


async def resolve_live_questions(
    db: AsyncSession,
    company: Entity,
    *,
    timeout_seconds: float = LIVE_QUESTION_INLINE_TIMEOUT_SECONDS,
) -> list[RecommendedQuestionItem]:
    """Return up to 2 cached or freshly composed Live Questions for active breaking signals."""
    now = datetime.now(UTC)
    active = await list_active_breaking_signals(db, now=now, limit=LIVE_QUESTIONS_LIMIT)
    if not active:
        return []

    keys = [(s.signal_id, s.state_hash or "") for s in active]
    cached_map = await get_live_questions_map(db, company.id, keys, now=now)
    missing = [s for s in active if (s.signal_id, s.state_hash or "") not in cached_map]
    if not missing:
        return _cached_items_for_order(active, cached_map)

    ctx = _CompanyLiveContext(
        company=company,
        voice=voice_pack(company.profile),
        audience=audience_catalog_from_entities(await list_personas(db)),
        products=await list_products(db, company_id=company.id, owner_scope="org"),
    )
    filled = await _fill_missing_live_questions(
        db, ctx, missing, now=now, timeout_seconds=timeout_seconds
    )
    cached_map.update(filled)
    return _cached_items_for_order(active, cached_map)
