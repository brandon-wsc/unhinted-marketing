from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.tools import tool

from internal.llm import recorder
from internal.llm.router import ModelTier, resolve_model
from internal.session import harness as H
from internal.session import prompts
from internal.session import research_harness as RH
from internal.session.anti_cringe import scan_anti_cringe
from internal.session.events import session_event_bus
from internal.session.image_format import (
    image_format_from_text,
    image_still_pending,
    wants_image_change,
)
from internal.session.io import offered_angles
from internal.session.state import MODE_AGENT
from internal.session.tiers import NODE_MODEL_TIERS
from internal.session.voice import normalize_roast_level, scan_draft_voice

logger = logging.getLogger(__name__)

MAX_DRAFT_GATE_RETRIES = 2

_tool_trace_sink: ContextVar[list[str] | None] = ContextVar("_tool_trace_sink", default=None)


def bind_tool_trace(sink: list[str] | None) -> Token[list[str] | None]:
    return _tool_trace_sink.set(sink)


def reset_tool_trace(token: Token[list[str] | None]) -> None:
    _tool_trace_sink.reset(token)


def _record_tool(deps: SessionAgentDeps, name: str) -> None:
    deps.tools_called.append(name)
    sink = _tool_trace_sink.get()
    if sink is not None:
        sink.append(name)


INTENT_VERTICES = {
    "start": "angle_gate",
    "confirm_intent": "ack_confirm",
    "to_preview": "persist_preview",
}
HANDOFF_VERTICES = frozenset(
    {*INTENT_VERTICES.values(), "grounding_check", "executor_image_gen"}
)

_model_override: BaseChatModel | None = None


@dataclass
class SessionAgentDeps(H.ChatDeps):
    intent: str = "chat"
    next: str | None = None
    research_allowed: bool = False
    research_in: dict[str, Any] = field(default_factory=dict)
    research_out: dict[str, Any] | None = None
    draft_in: dict[str, Any] = field(default_factory=dict)
    draft_out: dict[str, Any] | None = None
    write_out: dict[str, Any] | None = None
    image_out: dict[str, Any] | None = None
    draft_gate_retries: int = 0
    tools_called: list[str] = field(default_factory=list)


def set_agent_model_override(model: BaseChatModel | None) -> None:
    global _model_override
    _model_override = model


def _agent_ctx(deps: SessionAgentDeps) -> dict[str, Any]:
    return {**deps.draft_in, **(deps.draft_out or {})}


async def _emit_tool_progress(deps: SessionAgentDeps, name: str, tier_key: str) -> None:
    if not deps.session_id:
        return
    tier = NODE_MODEL_TIERS.get(tier_key)
    payload = {
        "node": tier_key,
        "model_tier": tier.value if tier else None,
        "model": resolve_model(tier) if tier else None,
    }
    session_event_bus.record_turn_progress(deps.session_id, "agent.progress", payload)
    try:
        await session_event_bus.publish(deps.session_id, "agent.progress", payload)
    except Exception:
        # audit-allow(ERR-03): the progress bus is a best-effort side channel —
        # a publish failure must not fail the tool call in flight.
        logger.exception("failed to publish agent.progress (%s)", name)


def _reviewer_pending(ctx: dict[str, Any]) -> bool:
    return bool(
        ctx.get("draft") and ctx.get("reviewer_feedback") and not ctx.get("reviewer_passed")
    )


def _draft_gate_violations(
    candidate: dict[str, Any], ctx: dict[str, Any]
) -> list[str]:
    pack = ctx.get("voice_pack") or {}
    roast_level = normalize_roast_level(pack.get("roast_level"))
    forbidden = pack.get("forbidden_phrases") or ()
    voice_res = scan_draft_voice(candidate, company_forbidden=forbidden)
    cringe_res = scan_anti_cringe(
        candidate,
        device="straight" if roast_level <= 0 else "direct_pain_fix",
    )
    violations = [f"voice:{h.field}:{h.phrase}" for h in voice_res.hard_hits]
    violations.extend(f"{h.kind}:{h.detail}" for h in cringe_res.hits)
    return violations


def research_tool(deps: SessionAgentDeps):
    @tool
    async def research(focus: str = "") -> str:
        """Research Hong Kong market signals for this turn (web search + stored signals).

        Generates atomic queries, searches the web via Tavily, merges with
        recent stored signals, and returns signal slices (id, title, excerpt,
        query). Call this BEFORE submit_angles when fresh trends or facts would
        help the draft, or when the user asks about current market topics.
        Fails closed when research_rule_pass is false.
        """
        if not deps.research_allowed:
            return json.dumps({"error": "research_not_allowed"})
        _record_tool(deps, "research")
        await _emit_tool_progress(deps, "research", "query_generator")
        with recorder.call_context(caller="tool:research"):
            result = await RH.run_research_tool(
                {**deps.research_in, "focus": (focus or "").strip()[:200]}
            )
        deps.research_out = result.state_update
        return result.reply

    return research


def submit_angles_tool(deps: SessionAgentDeps):
    @tool
    async def submit_angles(
        angles: list[str],
        summary: str,
        recommended_angle_index: int = 0,
        can_do: list[str] | None = None,
        cannot_do: list[str] | None = None,
    ) -> str:
        """Propose 2-3 distinct post angles and park for the user to pick one.

        Use for new post requests or when angle_feedback asks for fresh angles.
        The pipeline automatically parks at the angle-pick UI card.
        """
        ctx = _agent_ctx(deps)
        existing_brief = ctx.get("brief") or {}
        if (
            existing_brief.get("summary")
            and not offered_angles(existing_brief)
            and not ctx.get("angle_feedback")
            and not (ctx.get("draft") or {}).get("caption")
        ):
            return json.dumps({"error": "brief_already_ready", "hint": "call save_draft directly"})
        clean_angles = [str(a).strip() for a in (angles or []) if str(a).strip()][:4]
        if not clean_angles:
            return json.dumps({"error": "angles_required"})
        idx = max(0, min(int(recommended_angle_index or 0), len(clean_angles) - 1))
        brief = {
            "angles": clean_angles,
            "summary": str(summary or "").strip(),
            "recommended_angle_index": idx,
            "can_do": list(can_do or []),
            "cannot_do": list(cannot_do or []),
        }
        _record_tool(deps, "submit_angles")
        await _emit_tool_progress(deps, "submit_angles", "brainstormer")
        deps.draft_out = {
            "mode": MODE_AGENT,
            "brief": brief,
            "angle_feedback": None,
        }
        deps.intent = "start"
        deps.next = INTENT_VERTICES["start"]
        return json.dumps({"parked": "angle_gate", "angles": clean_angles}, ensure_ascii=False)

    return submit_angles


def save_draft_tool(deps: SessionAgentDeps):
    @tool
    async def save_draft(
        caption: str,
        hashtags: list[str],
        cta: str = "",
        source_signal_ids: list[str] | None = None,
        *,
        need_image: bool = True,
    ) -> str:
        """Save a new or revised social post draft; outer grounding & review run automatically.

        Runs a deterministic voice and 30-word anti-cringe gate before committing.
        If saved=false is returned with violations, tighten the caption and call
        save_draft again.
        """
        ctx = _agent_ctx(deps)
        has_existing = bool((ctx.get("draft") or {}).get("caption"))
        if not has_existing and not ctx.get("chosen_angle") and offered_angles(ctx.get("brief")):
            return json.dumps({"error": "angles_unpicked"})
        cap = str(caption or "").strip()
        if not cap:
            return json.dumps({"error": "caption_empty"})
        tags = [str(t).strip() for t in (hashtags or []) if str(t).strip()][:5]
        candidate = {"caption": cap, "hashtags": tags, "cta": str(cta or "").strip()}
        violations = _draft_gate_violations(candidate, ctx)
        if violations and deps.draft_gate_retries < MAX_DRAFT_GATE_RETRIES:
            deps.draft_gate_retries += 1
            _record_tool(deps, "save_draft_rejected")
            return json.dumps(
                {
                    "saved": False,
                    "violations": violations,
                    "retry": deps.draft_gate_retries,
                    "max_retries": MAX_DRAFT_GATE_RETRIES,
                    "hint": "Fix every violation (e.g. cut to <=30 words and <=2 lines, remove banned tone/phrases) and call save_draft again.",
                },
                ensure_ascii=False,
            )
        base_ids = [str(s) for s in (ctx.get("source_signal_ids") or [])]
        ranked_ids = [
            str(s["signal_id"])
            for s in (ctx.get("ranked_signals") or [])[:8]
            if isinstance(s, dict) and s.get("signal_id")
        ]
        allowed = set(dict.fromkeys([*base_ids, *ranked_ids]))
        cited = [str(s) for s in (source_signal_ids or []) if str(s) in allowed] if allowed else []
        user = str(ctx.get("user_request") or "")
        fmt = image_format_from_text(user)
        effective_need_image = (
            bool(need_image or wants_image_change(user) or image_still_pending(ctx))
            if has_existing
            else bool(need_image)
        )
        _record_tool(deps, "save_draft_revise" if has_existing else "save_draft_new")
        await _emit_tool_progress(
            deps, "save_draft", "edit_copy" if has_existing else "executor_post"
        )
        write_out: dict[str, Any] = {
            "draft": candidate,
            "source_signal_ids": cited,
            "need_image": True if fmt else effective_need_image,
            "grounding_ok": True,
            "chosen_angle": None,
            "chosen_persona": None,
            "chosen_image_format": None,
            "reviewer_feedback": None,
        }
        if fmt:
            write_out["image_format"] = fmt
        deps.write_out = write_out
        return json.dumps({"saved": True, "next": "grounding_check"})

    return save_draft


def submit_image_plan_tool(deps: SessionAgentDeps):
    @tool
    async def submit_image_plan(
        format: Literal["single", "comic_4panel"] = "single",
        prompt: str = "",
        composition: str = "",
        style: str = "",
        avoid: list[str] | None = None,
    ) -> str:
        """Submit an image generation plan for an approved draft (parks at Execute)."""
        if (deps.write_out or {}).get("draft"):
            return json.dumps({"error": "draft_changed"})
        ctx = _agent_ctx(deps)
        if _reviewer_pending(ctx):
            return json.dumps({"error": "reviewer_pending"})
        if not ctx.get("need_image"):
            return json.dumps({"error": "no_image_needed"})
        if not ctx.get("draft"):
            return json.dumps({"error": "no_draft"})
        _record_tool(deps, "submit_image_plan")
        await _emit_tool_progress(deps, "submit_image_plan", "executor_image_plan")
        deps.image_out = {
            "image_plan": {
                "format": format,
                "prompt": str(prompt or "").strip(),
                "composition": str(composition or "").strip(),
                "style": str(style or "").strip(),
                "avoid": [str(a).strip() for a in (avoid or []) if str(a).strip()],
            },
            "image_format": format,
        }
        return json.dumps({"planned": True, "format": format})

    return submit_image_plan


def handoff_tool(deps: SessionAgentDeps):
    @tool
    async def handoff(
        intent: Literal["confirm_intent", "to_preview"],
    ) -> str:
        """Hand control to the pipeline for confirm_intent or skipping image to_preview."""
        if intent == "to_preview":
            if deps.draft_in.get("hold_image_park"):
                return json.dumps({"error": "image_park_awaiting"})
            if _reviewer_pending(deps.draft_in):
                return json.dumps({"error": "reviewer_pending"})
            if not deps.draft_in.get("need_image"):
                return json.dumps({"error": "nothing_awaiting_preview"})
            deps.image_out = {"need_image": False}
        _record_tool(deps, f"handoff:{intent}")
        deps.intent = intent
        deps.next = INTENT_VERTICES[intent]
        return f"handoff:{deps.next}"

    return handoff


def _agent_extra_tools(deps: SessionAgentDeps) -> list[Any]:
    return [
        research_tool(deps),
        submit_angles_tool(deps),
        save_draft_tool(deps),
        submit_image_plan_tool(deps),
        handoff_tool(deps),
    ]


def session_agent_tools(deps: SessionAgentDeps, extra_tools: Sequence[Any] = ()) -> list[Any]:
    return H.with_extra_tools(
        [
            H.query_market_trends,
            H.read_attachment_tool(deps),
            H.query_knowledge_source_tool(deps),
            *_agent_extra_tools(deps),
        ],
        extra_tools,
    )


async def stream_session_agent(
    *,
    user_prompt: str,
    session_id: uuid.UUID | None,
    deps: SessionAgentDeps,
    history: Sequence[dict[str, Any]] = (),
    extra_tools: Sequence[Any] = (),
) -> str | None:
    if _model_override is not None:
        chat, label = _model_override, H.model_label(_model_override)
    else:
        chat, label = H.live_lc_model(NODE_MODEL_TIERS["session_agent"] or ModelTier.CHEAP)
    return await H._stream_chat_reply_lc(
        chat=chat,
        label=label,
        user_prompt=user_prompt,
        session_id=session_id,
        deps=deps,
        history=H.to_lc_history(history),
        extra_tools=[*_agent_extra_tools(deps), *extra_tools],
        system=prompts.SESSION_AGENT,
    )
