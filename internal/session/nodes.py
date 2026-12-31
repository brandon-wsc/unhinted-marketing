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
from internal.memory.repos import (
    get_signals_by_ids,
    list_active_safety_incidents,
)
from internal.session import agent as SA
from internal.session import prompts
from internal.session.anti_cringe import anti_cringe_feedback, scan_anti_cringe
from internal.session.context import short_db
from internal.session.events import session_event_bus
from internal.session.image_format import (
    DEFAULT_IMAGE_FORMAT,
    IMAGE_FORMAT_OPTIONS,
    ImageFormat,
    compose_generation_prompt,
    normalize_image_format,
)
from internal.session.io import (
    ReviewOut,
    offered_angles,
    omit_nulls,
)
from internal.session.state import MODE_CHAT, MODE_PREVIEW, SessionState
from internal.session.tiers import NODE_MODEL_TIERS
from internal.session.trace import record_node_step
from internal.session.voice import (
    pick_active_persona,
    scan_draft_voice,
    voice_lint_feedback,
    voice_pack,
    voice_warning_payload,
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

def _transcript_turns(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Non-empty user/assistant turns as (role, raw content)."""
    turns: list[tuple[str, str]] = []
    for m in messages:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        if role in ("user", "assistant") and content.strip():
            turns.append((role, content))
    return turns

def _trim_thread(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """User/assistant turns only, non-empty, content capped at 400 chars."""
    return [
        {"role": role, "content": content.strip()[:400]}
        for role, content in _transcript_turns(messages)
    ]

def _recent_thread(state: SessionState, *, limit: int = 6) -> list[dict[str, str]]:
    """Trimmed user/assistant turns for the research follow-up hint."""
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

def _signals_trusted(state: SessionState) -> bool | None:
    """Consumer bit from the research tool; None if research never marked trust."""
    research = state.get("research") or {}
    if "signals_trusted" not in research:
        return None
    return bool(research.get("signals_trusted"))

def offered_personas(catalog: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Audience-catalog rows for the bundled persona select (ADR 0029)."""
    out: list[dict[str, str]] = []
    for row in catalog or []:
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

def recommended_image_format(state: SessionState | dict[str, Any]) -> ImageFormat:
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
    offered = [a for a in angles if a.strip()]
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
        # ADR 0062 — pre-agent confirm intercept, read by the
        # fast_rule_checker conditional edge.
        "confirm_intent": confirm_adjacent(text, state.get("mode", MODE_CHAT)),
    }

def route_after_fast_rules(state: SessionState) -> str:
    """ADR 0062: deterministic confirm intercept — ack_confirm before the agent."""
    return "ack_confirm" if state.get("confirm_intent") else "thread_recap"

RECAP_RAW_TAIL = 24
RECAP_MIN_NEW = 12
RECAP_MAX_FOLD = 60
RECAP_MSG_CHARS = 1200

def _recap_due(state: SessionState) -> tuple[int, int]:
    """(prefix_len, summary_upto) — an LLM call is due once the gap hits RECAP_MIN_NEW."""
    messages = state.get("messages") or []
    prefix_len = max(0, len(messages) - RECAP_RAW_TAIL)
    upto = state.get("summary_upto") or 0
    if upto < 0:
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
    """Trimmed live window for the research query payload."""
    return _trim_thread(_live_messages(state))

def _agent_history(state: SessionState) -> list[dict[str, str]]:
    """Native-history rows for the session agent: live tail minus the current ask."""
    rows = [
        {"role": role, "content": content}
        for role, content in _transcript_turns(_live_messages(state))
    ]
    if rows and rows[-1]["role"] == "user" and rows[-1]["content"] == _last_user_text(state):
        rows.pop()
    return rows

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
        {"role": role, "content": content[:RECAP_MSG_CHARS]}
        for role, content in _transcript_turns(
            messages[max(upto, prefix_len - RECAP_MAX_FOLD) : prefix_len]
        )
    ]
    if not new_msgs:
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
            tier=NODE_MODEL_TIERS["thread_recap"] or ModelTier.MEDIUM,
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

# ADR 0047 §5 — digest-only whitelist for the chat payload; raw doc_profile
# or chunk text must never reach the prompt.
_CHAT_ATTACHMENT_FIELDS = ("id", "filename", "title", "kind_guess", "status", "partial")
# ADR 0075 §3 — digest-only whitelist for active Knowledge Sources; raw MCP
# tool descriptions, endpoints, and secrets must never reach the prompt.
_CHAT_KNOWLEDGE_SOURCE_FIELDS = (
    "source_slug",
    "name",
    "usage_hint",
    "grant_status",
    "approved_tools",
)


def _chat_attachment_digests(state: SessionState) -> list[dict[str, Any]]:
    """Whitelist ``state["attachments"]`` digests for the agent prompt (§5/§13)."""
    out: list[dict[str, Any]] = []
    for digest in state.get("attachments") or []:
        out.append({key: digest.get(key) for key in _CHAT_ATTACHMENT_FIELDS})
    return out


def _chat_knowledge_source_digests(state: SessionState) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for digest in state.get("knowledge_sources") or []:
        if digest.get("source_slug"):
            out.append({key: digest.get(key) for key in _CHAT_KNOWLEDGE_SOURCE_FIELDS})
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
    research = state.get("research") or {}
    payload: dict[str, Any] = {
        "latest": user,
        "thread_summary": _thread_summary(state),
        "mode": state.get("mode", MODE_CHAT),
        "company": _slim_company(state),
        "has_draft": bool((state.get("draft") or {}).get("caption")),
        "research_rule_pass": bool(state.get("research_rule_pass")),
        "research_signals": (state.get("research_signals") or [])[:8],
        "ranked_signals": _ranked_signals(state)[:8],
        "allowed_signal_ids": list(state.get("source_signal_ids") or []),
        "signals_trusted": _signals_trusted(state),
        "entity_surface": str(research.get("entity_surface") or "").strip(),
        "need_facts": bool(research.get("need_facts")),
        "voice_pack": {
            "roast_level": pack.get("roast_level"),
            "locale": pack.get("locale"),
            "exemplar_captions": pack.get("exemplar_captions") or [],
        },
        "product_clarify": bool(state.get("product_clarify")),
        "product_candidates": (state.get("product_candidates") or [])[:3],
        "primary_product": state.get("primary_product"),
        "related_products": (state.get("related_products") or [])[:2],
        "brief": state.get("brief") or {},
        "offered_angles": offered_angles(state.get("brief")),
        "chosen_angle": state.get("chosen_angle"),
        "angle_feedback": state.get("angle_feedback"),
        "draft": state.get("draft") or {},
        "reviewer_feedback": state.get("reviewer_feedback"),
        "review_attempts": int(state.get("review_attempts") or 0),
        "need_image": bool(state.get("need_image")),
        "image_format": recommended_image_format(state),
        "image_plan": state.get("image_plan"),
        "attachments": _chat_attachment_digests(state),
    }
    ks_digests = _chat_knowledge_source_digests(state)
    if ks_digests:
        payload["knowledge_sources"] = ks_digests
    return json.dumps(payload, ensure_ascii=False)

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
        knowledge_slices=list(state.get("knowledge_slices") or []),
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
                history=_agent_history(state),
            )
        except LlmProviderError as exc:
            logger.warning("session_agent LLM stream failed: %s", exc.message)
            llm_error = exc.message
            reply = _llm_failure_reply(exc, chinese=chinese)
        except Exception:
            # audit-allow(ERR-03): an unexpected failure degrades to the
            # generic fallback reply, never a half-run turn.
            # audit-allow(ERR-01): the degraded reply is deliberate — it keeps the
            # turn coherent while logger.exception records the failure.
            logger.exception("session_agent LLM stream failed")
    out = _session_agent_out(state, deps, reply, chinese=chinese)
    if deps.tools_called:
        out["_eval_tools_called"] = list(deps.tools_called)
    if llm_error:
        out["error"] = llm_error
    return out

def _agent_next(deps: Any) -> str | None:
    if (deps.write_out or {}).get("draft"):
        return "grounding_check"
    if (deps.image_out or {}).get("image_plan"):
        return "executor_image_gen"
    return deps.next


def _merge_agent_outputs(out: dict[str, Any], deps: Any) -> None:
    for slice_ in (deps.research_out, deps.draft_out, deps.write_out, deps.image_out):
        if slice_:
            out.update(slice_)
    if deps.knowledge_slices:
        out["knowledge_slices"] = list(deps.knowledge_slices)
    if deps.knowledge_auth_required:
        out["knowledge_auth_required"] = list(deps.knowledge_auth_required)
    if deps.next:
        out["intent"] = deps.intent


def _idle_agent_reply(*, chinese: bool) -> str:
    if chinese:
        return (
            "我可以幫你睇香港熱話同草擬社交貼文。想開始嘅話，揀一條推薦問題，"
            "或者直接講你想做咩內容。"
        )
    return (
        "I can help with HK trends and draft social posts. "
        "Pick a recommended question or tell me what you want to create."
    )


def _session_agent_out(
    state: SessionState, deps: Any, reply: str | None, *, chinese: bool
) -> dict[str, Any]:
    """Assemble the node result — deterministic post-conditions first.

    A draft written this call routes to ``grounding_check``; an image plan
    routes to the ``executor_image_gen`` park. Handoff markers only apply
    when neither fired, so the model cannot route around the outer edges.
    """
    nxt = _agent_next(deps)
    out: dict[str, Any] = {"agent_next": nxt}
    _merge_agent_outputs(out, deps)
    if reply:
        out["messages"] = _append_assistant(state, reply)
    if nxt:
        return out
    if not reply:
        out["messages"] = _append_assistant(state, _idle_agent_reply(chinese=chinese))
    out["mode"] = MODE_CHAT
    return out

async def angle_gate(state: SessionState) -> dict[str, Any]:
    """ADR 0030 park anchor — runs only on a choose-angle resume.

    A pick matching an offered ``brief.angles`` entry (exact / 1-based index /
    CJK numeral / substring) locks ``chosen_angle`` for the agent's
    ``draft_post`` tool and resolves ``active_persona`` from ``chosen_persona``
    (else ``brief.persona``). A submitted ``chosen_image_format`` locks
    ``image_format``; omitting it leaves the current format untouched.
    Non-matching free text becomes ``angle_feedback`` so the agent re-briefs
    options instead of drafting on a guessed direction. Submitted persona /
    format slugs are left untouched so they survive the re-brief cycle.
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

@agent_progress("grounding_check")
async def grounding_check(state: SessionState) -> dict[str, Any]:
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

    async with short_db() as db:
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
    slice_text = " ".join(
        str(item.get("text") or "") for item in (state.get("knowledge_slices") or [])
    )
    grounded = set(re.findall(r"\d+(?:\.\d+)?", f"{doc} {slice_text}"))
    invented = sorted(claimed - grounded)
    if invented:
        return (
            False,
            f"Caption has numbers not in primary product row: {invented}",
        )
    return True, ""

async def _load_active_safety_incidents() -> list[dict[str, str]]:
    try:
        async with short_db() as db:
            rows = await list_active_safety_incidents(db, limit=10)
    except Exception:
        # audit-allow(ERR-01): fail-soft so transient DB errors do not block drafting turns
        logger.warning("reviewer: active safety incident lookup failed", exc_info=True)
        return []
    return [
        {"title": row.title, "summary": row.summary, "scope": row.scope}
        for row in rows
    ]


def _blind_review_brief(brief: Any) -> dict[str, Any]:
    review_brief = dict(brief or {})
    review_brief.pop("angle_ideas", None)
    return review_brief


def _reviewer_payload(
    state: SessionState,
    pack: dict[str, Any],
    voice_warnings: list[dict[str, Any]],
    incidents: list[dict[str, str]],
) -> dict[str, Any]:
    review_pack = dict(pack)
    review_pack.pop("forbidden_phrases", None)
    payload: dict[str, Any] = {
        "draft": state.get("draft") or {},
        "brief": _blind_review_brief(state.get("brief")),
        "company": _slim_company(state),
        "voice_pack": review_pack,
        "primary_product": state.get("primary_product"),
        "source_signal_ids": state.get("source_signal_ids") or [],
        "signals_trusted": _signals_trusted(state),
        "grounding_ok": state.get("grounding_ok", True),
        "mode": state.get("mode"),
    }
    if voice_warnings:
        payload["voice_warnings"] = voice_warnings
    if incidents:
        payload["active_safety_incidents"] = incidents
    return payload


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

    pack = _voice_pack(state)
    draft = state.get("draft") or {}
    voice = scan_draft_voice(
        draft,
        company_forbidden=pack.get("forbidden_phrases") or [],
    )
    if voice.hard_hits:
        return {
            "reviewer_passed": False,
            "reviewer_feedback": voice_lint_feedback(voice.hard_hits),
            "review_attempts": attempts,
        }

    cringe = scan_anti_cringe(draft)
    hard_cringe = [
        h for h in cringe.hits if h.kind in ("cringe_phrase", "explain_joke")
    ]
    if hard_cringe:
        return {
            "reviewer_passed": False,
            "reviewer_feedback": anti_cringe_feedback(hard_cringe),
            "review_attempts": attempts,
        }

    incidents = await _load_active_safety_incidents()
    payload = _reviewer_payload(
        state, pack, voice_warning_payload(voice.warnings), incidents
    )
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

def route_after_session_agent(state: SessionState) -> str:
    """ADR 0062: follow the agent's handoff marker; END when it replied inline.

    Whitelist only — an unknown marker never routes. The research gate moved
    inside the ``research`` tool itself (``research_allowed`` mirrors
    ``research_rule_pass``), so a disallowed search fails closed and the agent
    answers or hands off without fresh signals. A ``start`` handoff lands on
    the angle park; the 0-angle bypass lives in the tools themselves — the
    ``handoff`` tool rejects a start with no offered angles, and
    ``draft_post`` drafts them directly (the pre-cutover
    0-angle rule, preserved in the tool). A draft written this call routes to ``grounding_check``.
    """
    nxt = str(state.get("agent_next") or "")
    return nxt if nxt in SA.HANDOFF_VERTICES else END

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
