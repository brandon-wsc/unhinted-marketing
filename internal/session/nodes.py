"""Session LangGraph nodes — DB + LiteLLM with heuristic fallbacks."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, TypeVar

from langgraph.graph import END
from pydantic import BaseModel

from internal.llm.recorder import mark_last_call
from internal.llm.router import (
    LlmProviderError,
    ModelTier,
    complete_json,
    complete_text,
    generate_image,
    has_llm_credentials,
    resolve_image_model,
    resolve_model,
)
from internal.media.storage import media_object_key, persist_generated_image
from internal.memory.knowledge_seed import ensure_default_personas
from internal.memory.product_retrieve import (
    ProductHit,
    hit_to_payload,
    pick_primary,
    search_products_for_member,
)
from internal.memory.repos import (
    get_company,
    get_signals_by_ids,
    list_personas,
    list_top_signals,
    upsert_signal,
)
from internal.perception.tavily import search_tavily
from internal.session import agent as SA
from internal.session import execute_harness as EH
from internal.session import ingest as ingest_mod
from internal.session import prompts
from internal.session import research_harness as RH
from internal.session.context import get_db
from internal.session.events import session_event_bus
from internal.session.fast_rules import (
    QUERY_SOURCE_FALLBACK,
    QUERY_SOURCE_LLM,
    QUERY_SOURCE_NORMALIZE,
    fallback_search_queries,
    normalize_search_query,
    polish_search_queries,
    research_rule_pass,
)
from internal.session.harness import ChatDeps, stream_chat_reply
from internal.session.image_format import (
    COMIC_COMPOSITION,
    COMIC_STYLE,
    DEFAULT_COMIC_PANELS,
    DEFAULT_IMAGE_FORMAT,
    IMAGE_FORMAT_OPTIONS,
    SINGLE_COMPOSITION,
    SINGLE_STYLE,
    compose_generation_prompt,
    default_avoid,
    image_format_from_text,
    image_still_pending,
    lock_brief_to_format,
    merge_default_avoid,
    normalize_image_format,
    wants_image_change,
)
from internal.session.io import (
    BriefOut,
    DraftOut,
    EditOut,
    ImagePlanOut,
    IntentRoute,
    QueryGenOut,
    ResearchFlags,
    ReviewOut,
    TrendRank,
    offered_angles,
    omit_nulls,
)
from internal.session.state import MODE_AGENT, MODE_CHAT, MODE_PREVIEW, SessionState
from internal.session.tiers import NODE_MODEL_TIERS
from internal.session.trace import record_node_step
from internal.session.voice import (
    audience_catalog_from_entities,
    pick_active_persona,
    voice_pack,
)

logger = logging.getLogger(__name__)

MAX_REVIEW_RETRIES = 2
T = TypeVar("T", bound=BaseModel)

REVIEWER_PARSE_MISS_FEEDBACK = "Review could not be completed — tighten grounding and craft."


def _last_user_text(state: SessionState) -> str:
    messages = state.get("messages") or []
    for m in reversed(messages):
        if m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def _trim_thread(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """User/assistant turns only, non-empty, content capped at 400 chars."""
    out: list[dict[str, str]] = []
    for m in messages:
        role = str(m.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        out.append({"role": role, "content": content[:400]})
    return out


def _recent_thread(state: SessionState, *, limit: int = 6) -> list[dict[str, str]]:
    """Trimmed user/assistant turns for follow-up routing and query rewrite."""
    return _trim_thread((state.get("messages") or [])[-limit:])


def _is_follow_up(state: SessionState) -> bool:
    return sum(1 for m in (state.get("messages") or []) if m.get("role") == "user") >= 2


def _slim_company(state: SessionState) -> dict[str, Any]:
    """Identity-only company slice for LLM payloads (K1/K2)."""
    ctx = state.get("company_context") or {}
    out: dict[str, Any] = {}
    for key in ("company_id", "name", "slug"):
        if ctx.get(key) is not None:
            out[key] = ctx[key]
    notes = state.get("trend_notes") or ctx.get("trend_notes")
    if notes:
        out["trend_notes"] = notes
    return out


def _voice_pack(state: SessionState) -> dict[str, Any]:
    return dict(state.get("voice_pack") or voice_pack(None))


def _audience_catalog(state: SessionState) -> list[dict[str, Any]]:
    return list(state.get("audience_catalog") or [])


def _ranked_signals(state: SessionState) -> list[dict[str, Any]]:
    """Prefer top-level K2 field; fall back to legacy company_context copy."""
    top = state.get("ranked_signals")
    if top is not None:
        return list(top)
    ctx = state.get("company_context") or {}
    return list(ctx.get("ranked_signals") or [])


def _append_assistant(state: SessionState, content: str) -> list[dict[str, Any]]:
    messages = list(state.get("messages") or [])
    messages.append({"role": "assistant", "content": content})
    return messages


def _heuristic_intent(state: SessionState) -> str:
    mode = state.get("mode", MODE_CHAT)
    lower = _last_user_text(state).lower()
    if mode == MODE_PREVIEW and any(
        k in lower for k in ("可以出", "confirm", "publish", "發佈", "发布")
    ):
        return "confirm_intent"
    if mode == MODE_PREVIEW:
        return "revise"
    if any(
        k in lower
        for k in ("開始", "开始", "start", "做帖", "post", "推薦", "推荐", "草稿", "寫帖", "写帖")
    ):
        return "start"
    if mode == MODE_AGENT and not (state.get("draft") or {}).get("caption"):
        return "start"
    return "chat"


def _signals_trusted(state: SessionState) -> bool | None:
    """Consumer bit from research_ingest; None if research never marked trust."""
    research = state.get("research") or {}
    if "signals_trusted" not in research:
        return None
    return bool(research.get("signals_trusted"))


def offered_personas(catalog: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Audience-catalog rows for the bundled persona select (ADR 0029)."""
    out: list[dict[str, str]] = []
    for row in catalog or []:
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug") or "").strip()
        if not slug:
            continue
        label = str(row.get("label") or slug).strip() or slug
        hook = str(row.get("hook") or "").strip()
        out.append({"slug": slug, "label": label, "hook": hook})
    return out


def recommended_persona_slug(state: SessionState | dict[str, Any]) -> str | None:
    """Sticky chosen_persona, else brief.persona, else the first catalog row."""
    personas = offered_personas(state.get("audience_catalog"))
    slugs = {p["slug"] for p in personas}
    sticky = str(state.get("chosen_persona") or "").strip()
    if sticky in slugs:
        return sticky
    rec = str(((state.get("brief") or {}).get("persona")) or "").strip()
    if rec in slugs:
        return rec
    return personas[0]["slug"] if personas else None


def recommended_angle_index(state: SessionState | dict[str, Any]) -> int | None:
    """ADR 0051 §10 — brief's 0-based strongest-angle index; out of range = None."""
    brief = state.get("brief") or {}
    idx = brief.get("recommended_angle_index")
    offered = offered_angles(brief)
    if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(offered):
        return idx
    return None


def recommended_image_format(state: SessionState | dict[str, Any]) -> str:
    """Sticky chosen_image_format, else state.image_format, else single."""
    sticky = str(state.get("chosen_image_format") or "").strip()
    if sticky in IMAGE_FORMAT_OPTIONS:
        return sticky
    current = str(state.get("image_format") or "").strip()
    if current in IMAGE_FORMAT_OPTIONS:
        return current
    return DEFAULT_IMAGE_FORMAT


def angle_pick_payload(state: SessionState | dict[str, Any]) -> dict[str, Any]:
    """SSE / hydrate payload for ``draft.awaiting_angle_pick`` (ADR 0030)."""
    return {
        "awaiting": True,
        "angles": offered_angles(state.get("brief")),
        "personas": offered_personas(state.get("audience_catalog")),
        "recommended_persona": recommended_persona_slug(state),
        "recommended_angle_index": recommended_angle_index(state),
        "image_format_options": list(IMAGE_FORMAT_OPTIONS),
        "recommended_image_format": recommended_image_format(state),
    }


_CJK_NUMERAL_INDEX = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4}


def _angle_index_from_pick(text: str) -> int | None:
    """1-based human index picks: '2', '#2', '第二個', '二'."""
    m = re.fullmatch(r"#?(\d+)", text)
    if m:
        return int(m.group(1)) - 1
    m = re.fullmatch(r"第?\s*([一二三四五])\s*[個个款條]?", text)
    if m:
        return _CJK_NUMERAL_INDEX[m.group(1)]
    return None


def resolve_angle_pick(pick: str, angles: list[str]) -> str | None:
    """Map a choose-angle pick to an offered angle; None = re-brief feedback."""
    text = " ".join((pick or "").split()).strip().lower()
    offered = [a for a in angles if isinstance(a, str) and a.strip()]
    if not text or not offered:
        return None
    lowered = [a.strip().lower() for a in offered]
    if text in lowered:
        return offered[lowered.index(text)]
    idx = _angle_index_from_pick(text)
    if idx is not None:
        return offered[idx] if 0 <= idx < len(offered) else None
    for i, angle in enumerate(lowered):
        if text in angle or angle in text:
            return offered[i]
    return None


async def _parse_llm_json(tier: ModelTier, system: str, user: str, model: type[T]) -> T | None:
    if not has_llm_credentials():
        return None
    try:
        raw = await complete_json(tier=tier, system=system, user=user)
        parsed = model.model_validate(omit_nulls(json.loads(raw)))
    except LlmProviderError:
        # Provider/transport/auth/model failures must surface to the UI — do not
        # silently fall back while credentials are configured. The record already
        # carries status=provider_error; no heuristic takes over, so no fallback mark.
        raise
    except Exception:
        # ADR 0005: validation failed and heuristics take over — the fine-tuning signal.
        mark_last_call(parse_ok=False, fallback_used=True)
        logger.exception("LLM JSON node failed (%s)", model.__name__)
        return None
    mark_last_call(parse_ok=True)
    return parsed


def _llm_failure_reply(exc: LlmProviderError, *, chinese: bool) -> str:
    if chinese:
        return (
            f"AI 服務暫時唔可用（{exc.kind}"
            + (f" · {exc.model}" if exc.model else "")
            + f"）：{exc.message}"
        )
    return (
        f"AI service unavailable ({exc.kind}"
        + (f" · {exc.model}" if exc.model else "")
        + f"): {exc.message}"
    )


def _thread_uuid(state: SessionState) -> uuid.UUID | None:
    thread_id = state.get("thread_id")
    if not thread_id:
        return None
    try:
        return uuid.UUID(str(thread_id))
    except ValueError:
        return None


def _agent_progress_payload(node: str) -> dict[str, Any]:
    tier = NODE_MODEL_TIERS.get(node)
    if node == "executor_image_gen":
        return {
            "node": node,
            "model_tier": None,
            "model": resolve_image_model(),
        }
    return {
        "node": node,
        "model_tier": tier.value if tier else None,
        "model": resolve_model(tier) if tier else None,
    }


async def publish_agent_progress(state: SessionState, node: str) -> None:
    """Fan out agent.progress the moment a node starts (not post-turn)."""
    payload = _agent_progress_payload(node)
    session_id = _thread_uuid(state)
    if not session_id:
        return
    session_event_bus.record_turn_progress(session_id, "agent.progress", payload)
    try:
        await session_event_bus.publish(session_id, "agent.progress", payload)
    except Exception:
        logger.exception("failed to publish agent.progress (%s)", node)


NodeFn = Callable[[SessionState], Awaitable[dict[str, Any]]]


def agent_progress(node: str) -> Callable[[NodeFn], NodeFn]:
    """Decorate a graph node to announce itself over SSE before it runs."""

    def decorator(fn: NodeFn) -> NodeFn:
        @wraps(fn)
        async def wrapped(state: SessionState) -> dict[str, Any]:
            await publish_agent_progress(state, node)
            # Let SSE flush before CPU-bound FastEmbed / LLM work.
            await asyncio.sleep(0)
            out = await fn(state)
            record_node_step(node, dict(state), out)
            return out

        return wrapped

    return decorator


def _heuristic_research() -> dict[str, Any]:
    """Offline / parse-fail fallback — no facts path without a real classifier."""
    return ResearchFlags().model_dump()


def _should_research(state: SessionState) -> bool:
    """Research is not blocked by ambiguity — search best-effort; clarify only gates act."""
    if not state.get("research_rule_pass", False):
        return False
    research = state.get("research") or {}
    return bool(research.get("need_facts"))


@agent_progress("fast_rule_checker")
async def fast_rule_checker(state: SessionState) -> dict[str, Any]:
    text = _last_user_text(state)
    from internal.session.fast_rules import confirm_adjacent, research_pass_for_route
    from internal.session.semantic_gate import classify_semantic_route

    route = await asyncio.to_thread(classify_semantic_route, text)
    return {
        "research_rule_pass": research_pass_for_route(route, text),
        "research": {
            **(state.get("research") or {}),
            "semantic_route": route,
        },
        # ADR 0062 — pre-agent confirm intercept; only the agent topology's
        # conditional edge reads this (legacy routes confirm via route_intent).
        "confirm_intent": confirm_adjacent(text, state.get("mode", MODE_CHAT)),
    }


def route_after_fast_rules(state: SessionState) -> str:
    """ADR 0062: deterministic confirm intercept — ack_confirm before the agent."""
    return "ack_confirm" if state.get("confirm_intent") else "thread_recap"


# ADR 0057 — rolling recap of messages older than the raw window.
# Invariant: thread_summary + the live window = the whole transcript.
RECAP_RAW_TAIL = 8
RECAP_MIN_NEW = 8
RECAP_MAX_FOLD = 40
RECAP_MSG_CHARS = 400


def _recap_due(state: SessionState) -> tuple[int, int]:
    """(prefix_len, summary_upto) — an LLM call is due once the gap hits RECAP_MIN_NEW."""
    messages = state.get("messages") or []
    prefix_len = max(0, len(messages) - RECAP_RAW_TAIL)
    upto = state.get("summary_upto") or 0
    if not isinstance(upto, int) or upto < 0:
        upto = 0
    return prefix_len, min(upto, prefix_len)


def _live_messages(state: SessionState) -> list[dict]:
    """The unsummarized tail ``messages[summary_upto:]`` — the consumers' raw window.

    Capped at RECAP_RAW_TAIL + RECAP_MIN_NEW - 1 so a recap that keeps failing
    degrades to a fixed window instead of growing with the transcript.
    """
    messages = state.get("messages") or []
    _, upto = _recap_due(state)
    return list(messages[max(upto, len(messages) - (RECAP_RAW_TAIL + RECAP_MIN_NEW - 1)) :])


def _live_thread(state: SessionState) -> list[dict[str, str]]:
    """Trimmed live window for route_intent / query_generator payloads."""
    return _trim_thread(_live_messages(state))


def _thread_summary(state: SessionState) -> str:
    return str(state.get("thread_summary") or "")


@agent_progress("thread_recap")
async def thread_recap(state: SessionState) -> dict[str, Any]:
    """Fold aged-out transcript turns into thread_summary (ADR 0057).

    Deterministic trigger: no LLM call until RECAP_MIN_NEW messages have aged
    past the raw window since summary_upto. Recap failures degrade to a no-op
    — it is context enhancement, never a turn blocker.
    """
    messages = state.get("messages") or []
    prefix_len, upto = _recap_due(state)
    if prefix_len - upto < RECAP_MIN_NEW or not has_llm_credentials():
        return {}
    new_msgs = [
        {
            "role": str(m.get("role") or ""),
            "content": str(m.get("content") or "")[:RECAP_MSG_CHARS],
        }
        # First fold on an old session caps at RECAP_MAX_FOLD — the overflow
        # before that is dropped, not summarized; summary_upto still advances.
        for m in messages[max(upto, prefix_len - RECAP_MAX_FOLD) : prefix_len]
        if str(m.get("role") or "") in ("user", "assistant") and str(m.get("content") or "").strip()
    ]
    if not new_msgs:
        # Degenerate content — still mark the fold point so the same empty
        # slice is not retried every turn.
        return {"summary_upto": prefix_len}
    payload = json.dumps(
        {
            "prior_summary": _thread_summary(state),
            "new_messages": new_msgs,
        },
        ensure_ascii=False,
    )
    try:
        summary = await complete_text(
            tier=NODE_MODEL_TIERS["thread_recap"] or ModelTier.CHEAP,
            system=prompts.THREAD_RECAP,
            user=payload,
        )
    except Exception:
        logger.warning("thread_recap failed — keeping prior summary", exc_info=True)
        return {}
    summary = (summary or "").strip()
    if not summary:
        return {}
    return {"thread_summary": summary, "summary_upto": prefix_len}


@agent_progress("route_intent")
async def route_intent(state: SessionState) -> dict[str, Any]:
    rule_pass = state.get("research_rule_pass")
    if rule_pass is None:
        rule_pass = research_rule_pass(_last_user_text(state))
    payload = {
        "mode": state.get("mode", MODE_CHAT),
        "has_draft": bool((state.get("draft") or {}).get("caption")),
        "last_user_message": _last_user_text(state),
        "recent_thread": _live_thread(state),
        "thread_summary": _thread_summary(state),
        "research_rule_pass": bool(rule_pass),
    }
    parsed = await _parse_llm_json(
        NODE_MODEL_TIERS["route_intent"] or ModelTier.CHEAP,
        prompts.ROUTE_INTENT,
        json.dumps(payload, ensure_ascii=False),
        IntentRoute,
    )
    intent = parsed.intent if parsed else _heuristic_intent(state)
    research = parsed.research.model_dump() if parsed else _heuristic_research()
    if not rule_pass:
        research = {**research, "need_facts": False}
    prior = state.get("research") or {}
    if prior.get("semantic_route") and "semantic_route" not in research:
        research = {**research, "semantic_route": prior["semantic_route"]}
    mode = state.get("mode", MODE_CHAT)
    if intent == "revise" and mode != MODE_PREVIEW:
        intent = "start" if _heuristic_intent(state) == "start" else "chat"
    if intent == "confirm_intent" and mode != MODE_PREVIEW:
        intent = "chat"
    # Ambiguity gates act: clarify in chat before start/revise on a guessed sense.
    if (research.get("ask_clarify") or research.get("ambiguous")) and intent in (
        "start",
        "revise",
    ):
        intent = "chat"
    return {
        "intent": intent,
        "research": research,
        "research_rule_pass": bool(rule_pass),
    }


@agent_progress("query_generator")
async def query_generator(state: SessionState) -> dict[str, Any]:
    user = _last_user_text(state)
    research = state.get("research") or {}
    entity = str(research.get("entity_surface") or "").strip()

    # Cheap path only when the *user* line is already keyword-like AND this is
    # the first user turn. Follow-ups like "Chiikawa" must not become
    # "Chiikawa Hong Kong" via normalize — rewrite from recent_thread.
    normalized = normalize_search_query(user)
    if normalized and not _is_follow_up(state):
        return {
            "search_query": normalized,
            "research": {
                **research,
                "search_queries": [normalized],
                "query_source": QUERY_SOURCE_NORMALIZE,
            },
        }

    payload = {
        "last_user_message": user,
        "recent_thread": _live_thread(state),
        "thread_summary": _thread_summary(state),
        "research": research,
        "entity_surface": entity,
        "company": _slim_company(state).get("name"),
    }
    parsed: QueryGenOut | None = None
    deps = RH.ResearchDeps()
    if has_llm_credentials():
        parsed = await RH.run_query_generator_agent(
            json.dumps(payload, ensure_ascii=False),
            deps,
        )
    if parsed:
        queries = polish_search_queries(parsed.atomic_queries())
        if queries:
            via_agent = bool(deps.queries_run)
            extra: dict[str, Any] = {}
            if via_agent:
                extra["ingest_via_agent"] = True
                extra["tavily_items"] = list(deps.ingested)
            return {
                "search_query": queries[0],
                "research": {
                    **research,
                    "search_queries": queries,
                    "tavily_topic": parsed.topic,
                    "tavily_time_range": parsed.time_range,
                    "query_source": QUERY_SOURCE_LLM,
                    **extra,
                },
            }
    # Fallback: gloss entity/user — never paste mixed-script entity_surface
    hint = user
    if _is_follow_up(state):
        prior_users = [m["content"] for m in _recent_thread(state) if m["role"] == "user"]
        hint = " ".join(prior_users) or user
    queries = fallback_search_queries(entity, hint)
    return {
        "search_query": queries[0],
        "research": {
            **research,
            "search_queries": queries,
            "query_source": QUERY_SOURCE_FALLBACK,
        },
    }


@agent_progress("research_ingest")
async def research_ingest(state: SessionState) -> dict[str, Any]:
    """PG ∪ Tavily: always load PG; run each atomic search_query via Tavily upsert."""
    db = get_db()
    research = dict(state.get("research") or {})
    queries = [
        q.strip()
        for q in (research.get("search_queries") or [])
        if isinstance(q, str) and q.strip()
    ]
    primary = (state.get("search_query") or "").strip()
    if primary and primary not in queries:
        queries.insert(0, primary)
    queries = queries[: ingest_mod.MAX_QUERIES]

    topic_s = ingest_mod.normalize_tavily_topic(str(research.get("tavily_topic") or "news"))
    time_range = ingest_mod.normalize_tavily_time_range(research.get("tavily_time_range"))

    tavily_errors: list[str] = []
    if research.get("ingest_via_agent"):
        tavily_items = [
            item
            for item in (research.get("tavily_items") or [])
            if isinstance(item, dict) and item.get("signal_id")
        ]
    else:
        tavily_items = await ingest_mod.fetch_and_upsert_tavily(
            db,
            queries,
            topic=topic_s,
            time_range=time_range,
            max_results=ingest_mod.MAX_HITS_PER_QUERY,
            search=search_tavily,
            upsert=upsert_signal,
            errors=tavily_errors,
        )

    pg_signals = await list_top_signals(db, limit=20, region="HK")
    pg_rows = ingest_mod.signal_row_dicts(pg_signals)
    merged = ingest_mod.merge_pg_and_tavily(tavily_items, pg_rows)

    query_source = str(research.get("query_source") or "")
    signals_trusted = query_source != QUERY_SOURCE_FALLBACK and bool(tavily_items)
    research_out = {k: v for k, v in research.items() if k != "tavily_items"}
    if tavily_errors:
        research_out["tavily_failed_queries"] = tavily_errors
    return {
        "research_signals": merged[:20],
        "search_query": queries[0] if queries else primary,
        "source_signal_ids": [r["signal_id"] for r in merged[:8]],
        "research": {
            **research_out,
            "search_queries": queries,
            "signals_trusted": signals_trusted,
        },
    }


@agent_progress("load_context")
async def load_context(state: SessionState) -> dict[str, Any]:
    db = get_db()
    company_id = state.get("company_id")
    slim: dict[str, Any] = {"company_id": company_id} if company_id else {}
    pack = voice_pack(None)
    if company_id:
        company = await get_company(db, uuid.UUID(company_id))
        if company:
            slim = {
                "company_id": str(company.id),
                "name": company.name,
                "slug": company.slug,
            }
            pack = voice_pack(company.profile)

    await ensure_default_personas(db)
    personas = await list_personas(db)
    catalog = audience_catalog_from_entities(personas)

    return {
        "mode": MODE_AGENT,
        "company_context": slim,
        "voice_pack": pack,
        "audience_catalog": catalog,
    }


@agent_progress("trend_searcher")
async def trend_searcher(state: SessionState) -> dict[str, Any]:
    db = get_db()
    company = _slim_company(state)
    # Prefer PG∪Tavily merge from research_ingest when present (ADR 0009).
    prior = list(state.get("research_signals") or [])
    if prior:
        signals_payload = prior[:20]
        ranked_ids = [s["signal_id"] for s in signals_payload if s.get("signal_id")][:8]
        payload = {
            "company": company,
            "user_request": _last_user_text(state),
            "signals": signals_payload,
            "signals_trusted": _signals_trusted(state),
        }
        parsed = await _parse_llm_json(
            NODE_MODEL_TIERS["trend_searcher"] or ModelTier.CHEAP,
            prompts.TREND_SEARCH,
            json.dumps(payload, ensure_ascii=False),
            TrendRank,
        )
        valid = {s["signal_id"] for s in signals_payload if s.get("signal_id")}
        if parsed and parsed.ranked_signal_ids:
            ranked_ids = [sid for sid in parsed.ranked_signal_ids if sid in valid][:8]
        order = {sid: i for i, sid in enumerate(ranked_ids)}
        ranked = sorted(
            [s for s in signals_payload if s.get("signal_id") in order],
            key=lambda s: order[str(s["signal_id"])],
        )
        out: dict[str, Any] = {
            "source_signal_ids": ranked_ids,
            "ranked_signals": ranked,
        }
        if parsed and parsed.notes:
            out["trend_notes"] = parsed.notes
        return out

    signals = await list_top_signals(db, limit=20, region="HK")
    handoff_ids = [str(sid) for sid in (state.get("handoff_signal_ids") or []) if sid]
    if handoff_ids:
        handoff = await get_signals_by_ids(db, handoff_ids)
        if handoff:
            signals = handoff + [s for s in signals if s.signal_id not in set(handoff_ids)]
    if not signals:
        return {"source_signal_ids": [], "ranked_signals": [], "trend_notes": ""}

    payload = {
        "company": company,
        "user_request": _last_user_text(state),
        "signals": ingest_mod.signal_row_dicts(signals),
        "signals_trusted": _signals_trusted(state),
    }
    parsed = await _parse_llm_json(
        NODE_MODEL_TIERS["trend_searcher"] or ModelTier.CHEAP,
        prompts.TREND_SEARCH,
        json.dumps(payload, ensure_ascii=False),
        TrendRank,
    )
    valid = {s.signal_id for s in signals}
    if parsed and parsed.ranked_signal_ids:
        ranked_ids = [sid for sid in parsed.ranked_signal_ids if sid in valid][:8]
    else:
        ranked_ids = [s.signal_id for s in signals[:5]]

    order = {sid: i for i, sid in enumerate(ranked_ids)}
    ranked = sorted(
        [s for s in signals if s.signal_id in order],
        key=lambda s: order[s.signal_id],
    )
    out = {
        "source_signal_ids": ranked_ids,
        "ranked_signals": ingest_mod.signal_row_dicts(ranked),
    }
    if parsed and parsed.notes:
        out["trend_notes"] = parsed.notes
    return out


# ADR 0047 §5 — digest-only whitelist for the chat payload; raw doc_profile
# or chunk text must never reach the prompt.
_CHAT_ATTACHMENT_FIELDS = ("id", "filename", "title", "kind_guess", "status", "partial")


def _chat_attachment_digests(state: SessionState) -> list[dict[str, Any]]:
    """Whitelist ``state["attachments"]`` digests for the chat prompt (§5/§13)."""
    out: list[dict[str, Any]] = []
    for digest in state.get("attachments") or []:
        if isinstance(digest, dict):
            out.append({key: digest.get(key) for key in _CHAT_ATTACHMENT_FIELDS})
    return out


async def _chat_stream(state: SessionState, user: str) -> str | None:
    """Stream the chat reply via the create_agent inner harness (ADR 0061)."""
    history = _live_messages(state)
    research = state.get("research") or {}
    pack = _voice_pack(state)
    payload = json.dumps(
        {
            "history": history,
            "latest": user,
            "thread_summary": _thread_summary(state),
            "ask_clarify": bool(research.get("ask_clarify") or research.get("ambiguous")),
            "entity_surface": research.get("entity_surface") or "",
            "research_signals": (state.get("research_signals") or [])[:8],
            "signals_trusted": _signals_trusted(state),
            "voice_pack": {
                "roast_level": pack.get("roast_level"),
                "locale": pack.get("locale"),
            },
            "product_clarify": bool(state.get("product_clarify")),
            "product_candidates": (state.get("product_candidates") or [])[:3],
            "primary_product": state.get("primary_product"),
            "attachments": _chat_attachment_digests(state),
        },
        ensure_ascii=False,
    )
    company_id: uuid.UUID | None = None
    raw_company = state.get("company_id")
    if raw_company:
        try:
            company_id = uuid.UUID(str(raw_company))
        except ValueError:
            company_id = None
    user_id: uuid.UUID | None = None
    raw_user = state.get("user_id")
    if raw_user:
        try:
            user_id = uuid.UUID(str(raw_user))
        except ValueError:
            user_id = None
    return await stream_chat_reply(
        user_prompt=payload,
        session_id=_thread_uuid(state),
        deps=ChatDeps(company_id=company_id, user_id=user_id),
    )


async def chat(state: SessionState) -> dict[str, Any]:
    user = _last_user_text(state)
    reply: str | None = None
    chinese = any("\u4e00" <= c <= "\u9fff" for c in user)
    llm_error: str | None = None
    if has_llm_credentials():
        try:
            reply = await _chat_stream(state, user)
        except LlmProviderError as exc:
            logger.warning("chat LLM stream failed: %s", exc.message)
            llm_error = exc.message
            reply = _llm_failure_reply(exc, chinese=chinese)
        except Exception:
            logger.exception("chat LLM stream failed — retrying without stream")
            try:
                history = _live_messages(state)
                research = state.get("research") or {}
                pack = _voice_pack(state)
                reply = await complete_text(
                    tier=NODE_MODEL_TIERS["chat"] or ModelTier.CHEAP,
                    system=prompts.CHAT,
                    user=json.dumps(
                        {
                            "history": history,
                            "latest": user,
                            "thread_summary": _thread_summary(state),
                            "ask_clarify": bool(
                                research.get("ask_clarify") or research.get("ambiguous")
                            ),
                            "entity_surface": research.get("entity_surface") or "",
                            "research_signals": (state.get("research_signals") or [])[:8],
                            "signals_trusted": _signals_trusted(state),
                            "voice_pack": {
                                "roast_level": pack.get("roast_level"),
                                "locale": pack.get("locale"),
                            },
                            "attachments": _chat_attachment_digests(state),
                        },
                        ensure_ascii=False,
                    ),
                )
            except LlmProviderError as exc:
                logger.warning("chat LLM failed: %s", exc.message)
                llm_error = exc.message
                reply = _llm_failure_reply(exc, chinese=chinese)
            except Exception:
                logger.exception("chat LLM failed")
    if not reply:
        reply = (
            "我可以幫你睇香港熱話同草擬社交貼文。想開始嘅話，揀一條推薦問題，"
            "或者直接講你想做咩內容。"
            if chinese
            else (
                "I can help with HK trends and draft social posts. "
                "Pick a recommended question or tell me what you want to create."
            )
        )
    out: dict[str, Any] = {"messages": _append_assistant(state, reply), "mode": MODE_CHAT}
    if llm_error:
        out["error"] = llm_error
    record_node_step("chat", dict(state), out)
    return out


def _session_agent_ids(state: SessionState) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    def _parse(raw: Any) -> uuid.UUID | None:
        try:
            return uuid.UUID(str(raw)) if raw else None
        except ValueError:
            return None

    return _parse(state.get("company_id")), _parse(state.get("user_id"))


def _session_agent_payload(state: SessionState, user: str) -> str:
    pack = _voice_pack(state)
    return json.dumps(
        {
            "history": _live_messages(state),
            "latest": user,
            "thread_summary": _thread_summary(state),
            "mode": state.get("mode", MODE_CHAT),
            "has_draft": bool((state.get("draft") or {}).get("caption")),
            "research_rule_pass": bool(state.get("research_rule_pass")),
            "research_signals": (state.get("research_signals") or [])[:8],
            "signals_trusted": _signals_trusted(state),
            "voice_pack": {
                "roast_level": pack.get("roast_level"),
                "locale": pack.get("locale"),
            },
            "product_clarify": bool(state.get("product_clarify")),
            "product_candidates": (state.get("product_candidates") or [])[:3],
            "primary_product": state.get("primary_product"),
            "offered_angles": offered_angles(state.get("brief")),
            "chosen_angle": state.get("chosen_angle"),
            "angle_feedback": state.get("angle_feedback"),
            "draft": state.get("draft") or {},
            "reviewer_feedback": state.get("reviewer_feedback"),
            "review_attempts": int(state.get("review_attempts") or 0),
            "need_image": bool(state.get("need_image")),
            "image_plan": state.get("image_plan"),
            "attachments": _chat_attachment_digests(state),
        },
        ensure_ascii=False,
    )


def _draft_in_payload(state: SessionState, user: str) -> dict[str, Any]:
    """Context payload for the agent's draft tools (propose/draft/revise)."""
    return {
        "user_request": user,
        "company_id": state.get("company_id"),
        "user_id": state.get("user_id"),
        "research": state.get("research") or {},
        "research_signals": (state.get("research_signals") or [])[:20],
        "source_signal_ids": state.get("source_signal_ids") or [],
        "signals_trusted": _signals_trusted(state),
        "handoff_signal_ids": state.get("handoff_signal_ids") or [],
        "prior_brief": state.get("brief") or {},
        "brief": state.get("brief") or {},
        "angle_feedback": state.get("angle_feedback"),
        "image_format": recommended_image_format(state),
        "chosen_image_format": state.get("chosen_image_format"),
        "current_image_format": state.get("image_format"),
        # draft_post / revise_draft context (post-park or revise turns).
        "draft": state.get("draft") or {},
        "ranked_signals": _ranked_signals(state)[:20],
        "active_persona": state.get("active_persona"),
        "chosen_angle": state.get("chosen_angle"),
        "chosen_persona": state.get("chosen_persona"),
        "reviewer_feedback": state.get("reviewer_feedback"),
        "reviewer_passed": bool(state.get("reviewer_passed")),
        "need_image": bool(state.get("need_image")),
        "hold_image_park": bool(state.get("hold_image_park")),
        "image_plan": state.get("image_plan") or {},
        "primary_product": state.get("primary_product"),
        "related_products": state.get("related_products") or [],
        "company": _slim_company(state),
        "voice_pack": _voice_pack(state),
    }


def _research_in_payload(state: SessionState, user: str) -> dict[str, Any]:
    """Query-generator payload pieces for the agent's ``research`` tool."""
    research = state.get("research") or {}
    hint = user
    if _is_follow_up(state):
        prior_users = [m["content"] for m in _recent_thread(state) if m["role"] == "user"]
        hint = " ".join(prior_users) or user
    return {
        "last_user_message": user,
        "recent_thread": _live_thread(state),
        "thread_summary": _thread_summary(state),
        "research": research,
        "entity_surface": str(research.get("entity_surface") or "").strip(),
        "company": _slim_company(state).get("name"),
        "fallback_hint": hint,
    }


@agent_progress("session_agent")
async def session_agent(state: SessionState) -> dict[str, Any]:
    """ADR 0062 main agent — replies directly, researches inline, or hands off."""
    user = _last_user_text(state)
    chinese = any("\u4e00" <= c <= "\u9fff" for c in user)
    company_id, user_id = _session_agent_ids(state)
    deps = SA.SessionAgentDeps(
        company_id=company_id,
        user_id=user_id,
        session_id=_thread_uuid(state),
        research_allowed=bool(state.get("research_rule_pass")),
        research_in=_research_in_payload(state, user),
        draft_in=_draft_in_payload(state, user),
    )
    reply: str | None = None
    llm_error: str | None = None
    if has_llm_credentials():
        try:
            reply = await SA.stream_session_agent(
                user_prompt=_session_agent_payload(state, user),
                session_id=_thread_uuid(state),
                deps=deps,
            )
        except LlmProviderError as exc:
            logger.warning("session_agent LLM stream failed: %s", exc.message)
            llm_error = exc.message
            reply = _llm_failure_reply(exc, chinese=chinese)
        except Exception:
            # audit-allow(ERR-03): same contract as _chat_stream — an unexpected
            # failure degrades to the generic fallback reply, never a half-run turn.
            # audit-allow(ERR-01): the degraded reply is deliberate — it keeps the
            # turn coherent while logger.exception records the failure.
            logger.exception("session_agent LLM stream failed")
    out = _session_agent_out(state, deps, reply, chinese=chinese)
    if llm_error:
        out["error"] = llm_error
    record_node_step("session_agent", dict(state), out)
    return out


def _session_agent_out(
    state: SessionState, deps: Any, reply: str | None, *, chinese: bool
) -> dict[str, Any]:
    """Assemble the node result — deterministic post-conditions first.

    A draft written this call routes to ``grounding_check``; an image plan
    routes to the ``executor_image_gen`` park. Handoff markers only apply
    when neither fired, so the model cannot route around the outer edges.
    """
    drafted = bool((deps.write_out or {}).get("draft"))
    planned = bool((deps.image_out or {}).get("image_plan"))
    if drafted:
        nxt = "grounding_check"
    elif planned:
        nxt = "executor_image_gen"
    else:
        nxt = deps.next
    out: dict[str, Any] = {"agent_next": nxt}
    for slice_ in (deps.research_out, deps.draft_out, deps.write_out, deps.image_out):
        if slice_:
            out.update(slice_)
    if deps.next:
        out["intent"] = deps.intent
    if nxt:
        # ADR 0063: the pipeline is still running — the reply streams live via
        # message.delta but never persists; only an END reply lands in messages.
        return out
    if not reply:
        reply = (
            "我可以幫你睇香港熱話同草擬社交貼文。想開始嘅話，揀一條推薦問題，"
            "或者直接講你想做咩內容。"
            if chinese
            else (
                "I can help with HK trends and draft social posts. "
                "Pick a recommended question or tell me what you want to create."
            )
        )
    out["messages"] = _append_assistant(state, reply)
    out["mode"] = MODE_CHAT
    return out


def _product_queries(state: SessionState) -> list[str]:
    research = state.get("research") or {}
    queries: list[str] = []
    surface = str(research.get("product_surface") or "").strip()
    if surface:
        queries.append(surface)
    entity = str(research.get("entity_surface") or "").strip()
    if entity and entity not in queries:
        queries.append(entity)
    user = _last_user_text(state).strip()
    if user and user not in queries:
        queries.append(user[:200])
    return queries


def _should_match_product(state: SessionState) -> bool:
    research = state.get("research") or {}
    if research.get("need_product"):
        return True
    sell = str(research.get("sell_intent") or "none")
    if sell in ("explicit", "implicit"):
        return True
    # Heuristic: start path with a concrete product_surface
    return (state.get("intent") or "") == "start" and bool(
        str(research.get("product_surface") or "").strip()
    )


def _signal_product_queries(state: SessionState) -> list[str]:
    """Top-2 ranked signal titles as catalog queries (ADR 0040)."""
    queries: list[str] = []
    for s in _ranked_signals(state):
        title = str(s.get("title") or "").strip()
        if title and title not in queries:
            queries.append(title[:200])
        if len(queries) >= 2:
            break
    return queries


def _related_payloads(
    user_hits: list[ProductHit],
    signal_hits: list[ProductHit],
    *,
    exclude: set[uuid.UUID],
) -> list[dict[str, Any]]:
    """Org-scope related products (ADR 0040): user-pool leftovers first, then
    signal-keyed suggestions. Deduped by product id, capped at 2."""
    out: list[dict[str, Any]] = []
    seen = set(exclude)
    for hit in (*user_hits, *signal_hits):
        if hit.product.owner_scope != "org":
            continue
        if hit.product.id in seen:
            continue
        seen.add(hit.product.id)
        out.append(hit_to_payload(hit))
        if len(out) >= 2:
            break
    return out


@agent_progress("product_matcher")
async def product_matcher(state: SessionState) -> dict[str, Any]:
    """SQL catalog match — no LLM. Org covers user on SKU clash.

    ADR 0040: ranked signal titles query the catalog as a *separate* pool that
    feeds ``related_products`` only — never primary, never clarify candidates.
    """
    empty = {
        "primary_product": None,
        "related_products": [],
        "product_clarify": False,
        "product_context_ids": [],
        "product_candidates": [],
    }
    signal_queries = _signal_product_queries(state)
    if not _should_match_product(state) and not signal_queries:
        return empty

    company_id = state.get("company_id")
    user_id = state.get("user_id")
    if not company_id or not user_id:
        return empty

    db = get_db()
    cid = uuid.UUID(company_id)
    uid = uuid.UUID(user_id)
    queries = _product_queries(state)
    hits: list[ProductHit] = []
    if queries:
        hits = await search_products_for_member(
            db, company_id=cid, user_id=uid, queries=queries, limit=5
        )

    signal_hits: list[ProductHit] = []
    if signal_queries:
        signal_hits = await search_products_for_member(
            db, company_id=cid, user_id=uid, queries=signal_queries, limit=4
        )

    if not hits:
        return {
            **empty,
            "related_products": _related_payloads([], signal_hits, exclude=set()),
        }

    primary, clarify = pick_primary(hits)
    candidates = [hit_to_payload(h) for h in hits[:3]]
    if clarify or primary is None:
        return {
            "primary_product": None,
            "related_products": [],
            "product_clarify": True,
            "product_context_ids": [],
            "product_candidates": candidates,
        }

    primary_payload = hit_to_payload(primary)
    return {
        "primary_product": primary_payload,
        "related_products": _related_payloads(hits[1:], signal_hits, exclude={primary.product.id}),
        "product_clarify": False,
        "product_context_ids": [primary_payload["product_id"]],
        "product_candidates": [],
    }


@agent_progress("brainstormer")
async def brainstormer(state: SessionState) -> dict[str, Any]:
    catalog = _audience_catalog(state)
    signals = _ranked_signals(state)[:8]
    fmt = recommended_image_format(state)
    payload = {
        "company": _slim_company(state),
        "voice_pack": _voice_pack(state),
        "audience_catalog": catalog,
        "user_request": _last_user_text(state),
        "signals": signals,
        "signals_trusted": _signals_trusted(state),
        "source_signal_ids": state.get("source_signal_ids") or [],
        "primary_product": state.get("primary_product"),
        "related_products": (state.get("related_products") or [])[:2],
        "prior_brief": state.get("brief") or {},
        "angle_feedback": state.get("angle_feedback"),
        "image_format": fmt,
    }
    parsed = await _parse_llm_json(
        NODE_MODEL_TIERS["brainstormer"] or ModelTier.MEDIUM,
        prompts.BRAINSTORM,
        json.dumps(payload, ensure_ascii=False),
        BriefOut,
    )
    if parsed:
        brief = parsed.model_dump()
        # ADR 0051 §10 — index is validated here; out of range reads as null.
        idx = brief.get("recommended_angle_index")
        if (
            not isinstance(idx, int)
            or isinstance(idx, bool)
            or not (0 <= idx < len(offered_angles(brief)))
        ):
            brief["recommended_angle_index"] = None
    else:
        titles = [s.get("title") for s in signals[:3] if s.get("title")]
        topic = titles[0] if titles else "香港熱話"
        brief = {
            "can_do": [f"圍繞「{topic}」寫一則社交貼文", "加入品牌語氣同 CTA"],
            "cannot_do": ["未按 Confirm 前唔可以真正發佈", "唔好捏造未有 signal 支撐嘅數據"],
            "angles": [f"用「{topic}」連結品牌價值", "短片/靜態圖配合熱搜節奏"],
            "recommended_angle_index": 0,
            "persona": catalog[0].get("slug") if catalog else None,
            "summary": f"基於近期 HK signals，建議做一則同「{topic}」相關嘅 grounded post。",
        }
    sticky = str(state.get("chosen_image_format") or "").strip()
    current = str(state.get("image_format") or "").strip()
    if sticky in IMAGE_FORMAT_OPTIONS or current in IMAGE_FORMAT_OPTIONS:
        brief = lock_brief_to_format(brief, fmt)
    active = pick_active_persona(catalog, brief.get("persona"))
    return {
        "mode": MODE_AGENT,
        "brief": brief,
        "active_persona": active,
        "angle_feedback": None,
    }


async def angle_gate(state: SessionState) -> dict[str, Any]:
    """ADR 0030 park anchor — runs only on a choose-angle resume.

    A pick matching an offered ``brief.angles`` entry (exact / 1-based index /
    CJK numeral / substring) locks ``chosen_angle`` for ``executor_post`` and
    resolves ``active_persona`` from ``chosen_persona`` (else ``brief.persona``).
    A submitted ``chosen_image_format`` locks ``image_format``; omitting it
    leaves the current format untouched. Non-matching free text becomes
    ``angle_feedback`` so ``brainstormer`` regenerates options instead of
    drafting on a guessed direction. Submitted persona / format slugs are
    left untouched so they survive the re-brief cycle.
    """
    chosen = str(state.get("chosen_angle") or "").strip()
    if not chosen:
        return {}
    matched = resolve_angle_pick(chosen, offered_angles(state.get("brief")))
    if matched is None:
        return {"chosen_angle": None, "angle_feedback": chosen}
    catalog = list(state.get("audience_catalog") or [])
    slug = str(state.get("chosen_persona") or "").strip() or None
    if not slug:
        brief_slug = (state.get("brief") or {}).get("persona")
        slug = str(brief_slug).strip() if brief_slug else None
    out: dict[str, Any] = {
        "chosen_angle": matched,
        "active_persona": pick_active_persona(catalog, slug),
    }
    raw_fmt = str(state.get("chosen_image_format") or "").strip()
    if raw_fmt:
        out["image_format"] = normalize_image_format(raw_fmt)
        out["chosen_image_format"] = None
    return out


@agent_progress("executor_post")
async def executor_post(state: SessionState) -> dict[str, Any]:
    signal_ids = list(state.get("source_signal_ids") or [])
    signals = _ranked_signals(state)[:8]
    payload = {
        "company": _slim_company(state),
        "voice_pack": _voice_pack(state),
        "active_persona": state.get("active_persona"),
        "brief": state.get("brief") or {},
        "signals": signals,
        "signals_trusted": _signals_trusted(state),
        "allowed_signal_ids": signal_ids,
        "user_request": _last_user_text(state),
        "primary_product": state.get("primary_product"),
        "related_products": (state.get("related_products") or [])[:2],
        "chosen_angle": state.get("chosen_angle"),
        "image_format": recommended_image_format(state),
    }
    parsed: DraftOut | None = None
    if has_llm_credentials():
        parsed = await EH.run_executor_post_agent(
            json.dumps(payload, ensure_ascii=False),
        )
    allowed = set(signal_ids)
    if parsed:
        # Only ids the draft actually relied on — an empty list is an honest
        # "no market sources used", not a reason to attach unrelated signals.
        refs = [sid for sid in parsed.source_signal_ids if sid in allowed]
        draft = {
            "caption": parsed.caption,
            "hashtags": parsed.hashtags or ["#HongKong", "#Marketing"],
            "cta": parsed.cta or "了解更多",
        }
    else:
        title = signals[0].get("title") if signals else "香港熱話"
        company_name = _slim_company(state).get("name") or "我哋"
        draft = {
            "caption": (
                f"最近成日聽到「{title}」？"
                f"「{company_name}」都睇住——嚟緊有啲貼地內容，留言話我哋知你最想知邊方面。"
            ),
            "hashtags": ["#HongKong", "#熱話"],
            "cta": "留言話我哋知",
        }
        # The fallback caption references only the top ranked signal.
        refs = signal_ids[:1]

    return {
        "draft": draft,
        "source_signal_ids": refs,
        "need_image": True,
        "grounding_ok": True,
        "chosen_angle": None,
        "chosen_persona": None,
        "chosen_image_format": None,
    }


@agent_progress("grounding_check")
async def grounding_check(state: SessionState) -> dict[str, Any]:
    db = get_db()
    ids = list(state.get("source_signal_ids") or [])
    if not ids:
        # Empty refs are honest: the draft leaned on no market signal, so
        # there is nothing to cite. Whether its claims still need citations
        # is the reviewer's judgement — this check only enforces that any
        # ids the draft did claim resolve, and that product numbers match.
        product_ok, product_feedback = _product_claim_ok(state)
        if not product_ok:
            return {
                "source_signal_ids": [],
                "grounding_ok": False,
                "reviewer_feedback": product_feedback,
            }
        return {"source_signal_ids": [], "grounding_ok": True, "reviewer_feedback": ""}

    found = await get_signals_by_ids(db, ids)
    found_ids = {s.signal_id for s in found}
    missing = [sid for sid in ids if sid not in found_ids]
    kept = [sid for sid in ids if sid in found_ids]
    if missing:
        return {
            "source_signal_ids": kept,
            "grounding_ok": False,
            "reviewer_feedback": f"Missing or invalid source_signal_ids: {missing}",
        }
    product_ok, product_feedback = _product_claim_ok(state)
    if not product_ok:
        return {
            "source_signal_ids": kept,
            "grounding_ok": False,
            "reviewer_feedback": product_feedback,
        }
    return {"source_signal_ids": kept, "grounding_ok": True, "reviewer_feedback": ""}


def _product_claim_ok(state: SessionState) -> tuple[bool, str]:
    """If primary_product is set, numeric claims in caption must appear in search_document."""
    primary = state.get("primary_product")
    if not isinstance(primary, dict) or not primary.get("product_id"):
        return True, ""
    caption = str((state.get("draft") or {}).get("caption") or "")
    doc = str(primary.get("search_document") or "")
    if not caption:
        return True, ""
    claimed = set(re.findall(r"\d+(?:\.\d+)?", caption))
    if not claimed:
        return True, ""
    grounded = set(re.findall(r"\d+(?:\.\d+)?", doc))
    invented = sorted(claimed - grounded)
    if invented:
        return (
            False,
            f"Caption has numbers not in primary product row: {invented}",
        )
    return True, ""


@agent_progress("reviewer")
async def reviewer(state: SessionState) -> dict[str, Any]:
    attempts = int(state.get("review_attempts") or 0)
    if state.get("grounding_ok") is False:
        return {
            "reviewer_passed": False,
            "reviewer_feedback": state.get("reviewer_feedback")
            or "Grounding check failed — fix citations",
            "review_attempts": attempts,
        }

    payload = {
        "draft": state.get("draft") or {},
        "brief": state.get("brief") or {},
        "company": _slim_company(state),
        "voice_pack": _voice_pack(state),
        "primary_product": state.get("primary_product"),
        "source_signal_ids": state.get("source_signal_ids") or [],
        "signals_trusted": _signals_trusted(state),
        "grounding_ok": state.get("grounding_ok", True),
        "mode": state.get("mode"),
    }
    parsed = await _parse_llm_json(
        NODE_MODEL_TIERS["reviewer"] or ModelTier.STRONG,
        prompts.REVIEWER,
        json.dumps(payload, ensure_ascii=False),
        ReviewOut,
    )
    if parsed:
        return {
            "reviewer_passed": parsed.passed,
            "reviewer_feedback": parsed.feedback if not parsed.passed else "",
            "review_attempts": attempts,
        }

    return {
        "reviewer_passed": False,
        "reviewer_feedback": REVIEWER_PARSE_MISS_FEEDBACK,
        "review_attempts": attempts,
    }


@agent_progress("edit_copy")
async def edit_copy(state: SessionState) -> dict[str, Any]:
    user = _last_user_text(state)
    feedback = state.get("reviewer_feedback") or ""
    signal_ids = list(state.get("source_signal_ids") or [])
    # The cited set may legitimately be empty; a reviewer ask for a citation
    # can only be satisfied from the ranked pool, so allow that pool too.
    ranked_ids = [str(s["signal_id"]) for s in _ranked_signals(state)[:8] if s.get("signal_id")]
    allowed_ids = list(dict.fromkeys([*signal_ids, *ranked_ids]))
    payload = {
        "draft": state.get("draft") or {},
        "company": _slim_company(state),
        "user_feedback": user,
        "reviewer_feedback": feedback,
        "voice_pack": _voice_pack(state),
        "signals": _ranked_signals(state)[:8],
        "allowed_signal_ids": allowed_ids,
    }
    parsed: EditOut | None = None
    if has_llm_credentials():
        parsed = await EH.run_edit_copy_agent(
            json.dumps(payload, ensure_ascii=False),
        )
    allowed = set(allowed_ids)
    if parsed:
        refs = [sid for sid in parsed.source_signal_ids if sid in allowed] or signal_ids
        out: dict[str, Any] = {
            "draft": {
                "caption": parsed.caption,
                "hashtags": parsed.hashtags,
                "cta": parsed.cta,
            },
            "source_signal_ids": refs,
            "need_image": parsed.need_image
            or wants_image_change(user)
            or image_still_pending(dict(state)),
            "grounding_ok": True,
        }
        fmt = image_format_from_text(user)
        if fmt:
            out["image_format"] = fmt
            out["need_image"] = True
        return out

    draft = dict(state.get("draft") or {})
    note = feedback or user
    caption = draft.get("caption") or "（修訂草稿）"
    if note:
        caption = f"{caption}\n\n（修訂：{note[:200]}）"
    draft["caption"] = caption
    out: dict[str, Any] = {
        "draft": draft,
        "need_image": wants_image_change(user) or image_still_pending(dict(state)),
        "grounding_ok": True,
    }
    fmt = image_format_from_text(user)
    if fmt:
        out["image_format"] = fmt
        out["need_image"] = True
    return out


@agent_progress("executor_image_plan")
async def executor_image_plan(state: SessionState) -> dict[str, Any]:
    fmt = recommended_image_format(state)
    payload = {
        "draft": state.get("draft") or {},
        "brief": state.get("brief") or {},
        "company": _slim_company(state),
        "voice_pack": {
            k: v for k, v in _voice_pack(state).items() if k in ("roast_level", "locale")
        },
        "image_format": fmt,
    }
    parsed = await _parse_llm_json(
        NODE_MODEL_TIERS["executor_image_plan"] or ModelTier.MEDIUM,
        prompts.IMAGE_PLAN,
        json.dumps(payload, ensure_ascii=False),
        ImagePlanOut,
    )
    if parsed:
        plan = merge_default_avoid(parsed.model_dump())
        plan["format"] = normalize_image_format(plan.get("format") or fmt)
        if plan["format"] != "comic_4panel":
            plan["panels"] = []
        return {"image_plan": plan, "image_format": plan["format"]}

    company = _slim_company(state).get("name") or "brand"
    caption = ((state.get("draft") or {}).get("caption") or "")[:120]
    seed = caption or "market trends"
    if fmt == "comic_4panel":
        plan = {
            "format": "comic_4panel",
            "prompt": (
                f"4-panel clean-line comic strip for {company}, Hong Kong everyday scenes "
                f"inspired by: {seed}, clear gutters, natural daylight, "
                "in panel 4 a character holds the product in hand, "
                "no logos, no unreadable text"
            ),
            "composition": COMIC_COMPOSITION,
            "style": COMIC_STYLE,
            "avoid": default_avoid(COMIC_STYLE),
            "panels": [dict(p) for p in DEFAULT_COMIC_PANELS],
        }
    else:
        plan = {
            "format": "single",
            "prompt": (
                f"Clean-line contemporary Hong Kong comic illustration for {company}, "
                f"single vertical 4:5 panel, inspired by: {seed}, "
                "a character clearly holds the product in hand, natural daylight, "
                "flat natural colors, no logos, no unreadable text"
            ),
            "composition": SINGLE_COMPOSITION,
            "style": SINGLE_STYLE,
            "avoid": default_avoid(SINGLE_STYLE),
            "panels": [],
        }
    return {"image_plan": plan, "image_format": fmt}


async def hold_locked_plan(state: SessionState) -> dict[str, Any]:
    """Caption-only while image-parked: keep the locked plan and re-park.

    ADR 0036: a caption edit does not write a new image plan and does not
    accept the pending version. The next edge is ``executor_image_gen``, so
    the graph pauses on the same Discard | Execute card.
    """
    plan = state.get("image_plan") if isinstance(state.get("image_plan"), dict) else {}
    out = {
        "image_plan": plan,
        "need_image": False,
        "hold_image_park": False,
    }
    record_node_step("hold_locked_plan", dict(state), out)
    return out


@agent_progress("executor_image_gen")
async def executor_image_gen(state: SessionState) -> dict[str, Any]:
    """Render via LLM_IMAGE_MODEL (LiteLLM). Wrong/chat-only models must error.

    - No credentials (CI / offline): placeholder URL for UI mock.
    - ``LLM_IMAGE_MODEL=placeholder``: explicit mock even with credentials.
    - Credentials + unset image model: ``LlmProviderError`` (do not silently succeed).
    - Credentials + real model: ``aimage_generation``; provider failures surface as
      ``LlmProviderError`` → ``llm.failed`` in the session turn.
    """
    revision = int(state.get("revision") or 0) + 1
    thread = state.get("thread_id") or "session"
    placeholder = f"placeholder://local/{thread}/r{revision}.png"

    image_model = resolve_image_model()
    if not has_llm_credentials():
        return {"image_url": placeholder}
    if image_model and image_model.lower() == "placeholder":
        return {"image_url": placeholder}
    if not image_model:
        raise LlmProviderError(
            "No image model configured (set LLM_IMAGE_MODEL, e.g. dall-e-3). "
            "Chat-only models (DeepSeek, gpt-4o-mini, …) cannot generate images.",
            kind="unsupported",
        )

    plan = state.get("image_plan") or {}
    prompt = compose_generation_prompt(plan)
    if not prompt:
        company = _slim_company(state).get("name") or "brand"
        prompt = f"Clean modern social media image for {company}, Hong Kong urban mood"

    # Size is provider-specific; LiteLLM drop_params handles unsupported keys.
    raw_ref = await generate_image(prompt=prompt)
    key = media_object_key(session_id=str(thread), revision=revision)
    url = await persist_generated_image(raw_ref, key=key)
    return {"image_url": url}


async def ack_confirm(state: SessionState) -> dict[str, Any]:
    user = _last_user_text(state)
    reply: str | None = None
    if has_llm_credentials():
        try:
            reply = await complete_text(
                tier=NODE_MODEL_TIERS["ack_confirm"] or ModelTier.CHEAP,
                system=prompts.ACK_CONFIRM,
                user=user or "可以出",
                temperature=0.3,
            )
        except Exception:
            logger.exception("ack_confirm LLM failed")
    if not reply:
        chinese = any("\u4e00" <= c <= "\u9fff" for c in user) or not user
        reply = (
            "收到！內容已經準備好。請喺介面撳 Confirm 掣先會真正發佈——聊天入面講「可以出」唔等於發佈。"
            if chinese
            else (
                "Got it — your draft is ready. Tap Confirm in the UI to publish. "
                "Saying so in chat does not publish."
            )
        )
    out = {
        "messages": _append_assistant(state, reply),
        "pending_confirm": True,
    }
    record_node_step("ack_confirm", dict(state), out)
    return out


async def persist_preview(state: SessionState) -> dict[str, Any]:
    revision = int(state.get("revision") or 0) + 1
    token = secrets.token_urlsafe(24)
    out = {
        "mode": MODE_PREVIEW,
        "revision": revision,
        "approval_token": token,
        "need_image": False,
        "pending_confirm": False,
    }
    record_node_step("persist_preview", dict(state), out)
    return out


def route_after_intent(state: SessionState) -> str:
    if _should_research(state):
        return "query_generator"
    intent = state.get("intent") or "chat"
    if intent == "start":
        return "load_context"
    if intent == "revise":
        return "edit_copy"
    if intent == "confirm_intent":
        return "ack_confirm"
    return "chat"


def route_after_session_agent(state: SessionState) -> str:
    """ADR 0062: follow the agent's handoff marker; END when it replied inline.

    Whitelist only — an unknown marker never routes. The research gate moved
    inside the ``research`` tool itself (``research_allowed`` mirrors
    ``research_rule_pass``), so a disallowed search fails closed and the agent
    answers or hands off without fresh signals. A ``start`` handoff lands on
    the angle park; the 0-angle bypass lives in the tools themselves — the
    ``handoff`` tool rejects a start with no offered angles, and
    ``draft_post`` drafts them directly (``route_after_brainstormer`` rule,
    preserved). A draft written this call routes to ``grounding_check``.
    """
    nxt = str(state.get("agent_next") or "")
    return nxt if nxt in SA.HANDOFF_VERTICES else END


def route_after_product_matcher(state: SessionState) -> str:
    if state.get("product_clarify"):
        return "chat"
    return "brainstormer"


def route_after_brainstormer(state: SessionState) -> str:
    """ADR 0030: park whenever ≥1 angle is offered so the user can confirm.

    A lone angle still needs confirm (angle + persona + format). Only a
    0-angle brief drafts immediately. Always park when there is a real
    choice — including when ``chosen_angle`` is already set. Resume
    ``aupdate_state`` is attributed to this node; short-circuiting on a
    non-empty pick skipped the gate and drafted Other/feedback text as a
    locked angle.
    """
    if len(offered_angles(state.get("brief"))) >= 1:
        return "angle_gate"
    return "executor_post"


def route_after_angle_gate(state: SessionState) -> str:
    if str(state.get("chosen_angle") or "").strip():
        return "executor_post"
    return "brainstormer"


def route_after_research(state: SessionState) -> str:
    """After PG∪Tavily ingest — continue to act/chat; search failure already soft."""
    intent = state.get("intent") or "chat"
    if intent == "start":
        return "load_context"
    if intent == "revise":
        return "edit_copy"
    if intent == "confirm_intent":
        return "ack_confirm"
    return "chat"


def route_after_reviewer(state: SessionState) -> str:
    if not state.get("reviewer_passed", False):
        attempts = int(state.get("review_attempts") or 0) + 1
        if attempts > MAX_REVIEW_RETRIES:
            return "review_exhausted"
        return "edit_copy"
    if state.get("need_image", False):
        return "executor_image_plan"
    # Image-park caption edit stays pending. A direction change took the plan
    # branch above and writes a new plan instead.
    if state.get("hold_image_park"):
        return "hold_locked_plan"
    return "persist_preview"


def bump_review_attempt(state: SessionState) -> dict[str, Any]:
    return {"review_attempts": int(state.get("review_attempts") or 0) + 1}


def review_exhausted(state: SessionState) -> dict[str, Any]:
    feedback = state.get("reviewer_feedback") or "Reviewer rejected the draft"
    messages = _append_assistant(
        state,
        f"草稿未能通過審核（已重試 {MAX_REVIEW_RETRIES} 次）：{feedback}",
    )
    out = {
        "messages": messages,
        "error": f"Reviewer failed after {MAX_REVIEW_RETRIES} retries",
        "review_attempts": int(state.get("review_attempts") or 0) + 1,
    }
    record_node_step("review_exhausted", dict(state), out)
    return out
