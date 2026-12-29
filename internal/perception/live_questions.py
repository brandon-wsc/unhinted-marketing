"""Lazy on-read C2 Live Question fast path for breaking Official Signals (ADR 0078)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from internal.llm import recorder
from internal.llm.recorder import mark_last_call
from internal.llm.resolve import company_llm_scope
from internal.llm.router import (
    LlmProviderError,
    ModelTier,
    complete_json,
    has_llm_credentials,
)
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


@dataclass(frozen=True)
class _CompanyLiveContext:
    company: Entity
    voice: dict[str, Any]
    audience: list[dict[str, str]]
    products: list[Any]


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


async def _compose_one_live_question(
    ctx: _CompanyLiveContext,
    signal: RawNewsEvent,
    *,
    timeout_seconds: float,
) -> dict[str, Any] | None:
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
    valid_personas = {str(a.get("slug") or "") for a in ctx.audience if a.get("slug")}

    with recorder.call_context(
        caller="node:live_question",
        node="live_question",
        company_id=str(ctx.company.id),
    ):
        try:
            raw = await asyncio.wait_for(
                complete_json(tier=ModelTier.CHEAP, system=system, user=user),
                timeout=timeout_seconds,
            )
            item = _parse_live_question_item(
                raw,
                signal_id=signal.signal_id,
                state_hash=signal.state_hash or "",
                valid_personas=valid_personas,
            )
            mark_last_call(parse_ok=item is not None)
        except TimeoutError:
            logger.warning(
                "live_question timed out after %.1fs for company=%s signal=%s",
                timeout_seconds,
                ctx.company.id,
                signal.signal_id,
            )
            return None
        except LlmProviderError:
            mark_last_call(fallback_used=True)
            logger.warning(
                "live_question LLM provider error for company=%s signal=%s",
                ctx.company.id,
                signal.signal_id,
                exc_info=True,
            )
            return None
        except Exception:
            mark_last_call(parse_ok=False, fallback_used=True)
            logger.warning(
                "live_question failed for company=%s signal=%s",
                ctx.company.id,
                signal.signal_id,
                exc_info=True,
            )
            return None
        return item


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
        await db.commit()
        results = await asyncio.gather(
            *[
                _compose_one_live_question(ctx, sig, timeout_seconds=timeout_seconds)
                for sig in missing
            ]
        )
    for sig, item in zip(missing, results, strict=True):
        if item is None:
            continue
        expires_at = sig.expires_at or (now + LIVE_QUESTION_FALLBACK_TTL)
        key = (sig.signal_id, sig.state_hash or "")
        await upsert_live_questions(
            db,
            company_id=ctx.company.id,
            signal_id=sig.signal_id,
            state_hash=sig.state_hash or "",
            questions=[item],
            expires_at=expires_at,
        )
        composed[key] = [item]
    if composed:
        await db.commit()
    return composed


async def resolve_live_questions(
    db: AsyncSession,
    company: Entity,
    *,
    timeout_seconds: float = 3.0,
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
