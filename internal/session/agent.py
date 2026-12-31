"""Session main agent — hybrid primitive tools + deterministic save_draft gate.

Keeps ``research`` as a sub-agent (context isolation + query-gen precision)
and collapses the remaining workflow sub-agents into direct primitive tools:
- submit_angles(angles, summary, ...) — direct brief + auto-park at angle_gate
- save_draft(caption, hashtags, cta, ...) — direct write/revise with an
  in-tool deterministic anti-cringe + voice gate that triggers ReAct retry
- submit_image_plan(format, prompt, ...) — direct plan + auto-park
- handoff(confirm_intent | to_preview) — non-artifact outer transitions only

Outer graph guarantees (angle_gate, grounding_check, reviewer, executor_image_gen,
persist_preview, HTTP Confirm) stay untouched.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence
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
from internal.session.io import offered_angles
from internal.session.state import MODE_AGENT
from internal.session.tiers import NODE_MODEL_TIERS
from internal.session.voice import scan_draft_voice

logger = logging.getLogger(__name__)

MAX_DRAFT_GATE_RETRIES = 2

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
    draft_ready: bool = False
    write_out: dict[str, Any] | None = None
    image_out: dict[str, Any] | None = None
    draft_gate_retries: int = 0
    tools_called: list[str] = field(default_factory=list)


def set_agent_model_override(model: BaseChatModel | None) -> None:
    """Test hook: inject a scripted chat model. Pass None to restore live."""
    global _model_override
    _model_override = model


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
    """Deterministic voice + anti-cringe gate checked before committing a draft."""
    pack = ctx.get("voice_pack") or {}
    raw_roast = pack.get("roast_level")
    roast_level = int(raw_roast) if raw_roast is not None else 1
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
    """Build the ``research`` tool — sub-agent + deterministic ingest (ADR 0062)."""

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
        deps.tools_called.append("research")
        await _emit_tool_progress(deps, "research", "query_generator")
        with recorder.call_context(caller="tool:research"):
            result = await RH.run_research_tool(
                {**deps.research_in, "focus": (focus or "").strip()[:200]}
            )
        deps.research_out = result.state_update
        return result.reply

    return research


def submit_angles_tool(deps: SessionAgentDeps):
    """Primitive brief/angles commit — auto-parks at angle_gate (no sub-agent, no handoff)."""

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
        ctx: dict[str, Any] = {**deps.draft_in, **(deps.draft_out or {})}
        existing_brief = ctx.get("brief") or {}
        if (
            existing_brief.get("summary")
            and not offered_angles(existing_brief)
            and not ctx.get("angle_feedback")
            and not (ctx.get("draft") or {}).get("caption")
        ):
            return "error: brief_already_ready — call save_draft directly"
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
        deps.tools_called.append("submit_angles")
        await _emit_tool_progress(deps, "submit_angles", "brainstormer")
        deps.draft_out = {
            "mode": MODE_AGENT,
            "brief": brief,
            "angle_feedback": None,
        }
        deps.draft_ready = True
        deps.intent = "start"
        deps.next = INTENT_VERTICES["start"]
        return json.dumps({"parked": "angle_gate", "angles": clean_angles}, ensure_ascii=False)

    return submit_angles


def save_draft_tool(deps: SessionAgentDeps):
    """Primitive draft write/revise with deterministic anti-cringe + voice gate."""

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
        ctx: dict[str, Any] = {**deps.draft_in, **(deps.draft_out or {})}
        has_existing = bool((ctx.get("draft") or {}).get("caption"))
        if not has_existing and not ctx.get("chosen_angle") and offered_angles(ctx.get("brief")):
            return "error: angles unpicked — wait for user angle pick"
        cap = str(caption or "").strip()
        if not cap:
            return "error: caption_empty"
        tags = [str(t).strip() for t in (hashtags or []) if str(t).strip()][:5]
        candidate = {"caption": cap, "hashtags": tags, "cta": str(cta or "").strip()}
        violations = _draft_gate_violations(candidate, ctx)
        if violations and deps.draft_gate_retries < MAX_DRAFT_GATE_RETRIES:
            deps.draft_gate_retries += 1
            deps.tools_called.append("save_draft_rejected")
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
        allowed = {str(s) for s in (ctx.get("source_signal_ids") or [])}
        cited = [str(s) for s in (source_signal_ids or []) if str(s) in allowed] if allowed else []
        deps.tools_called.append("save_draft_revise" if has_existing else "save_draft_new")
        await _emit_tool_progress(
            deps, "save_draft", "edit_copy" if has_existing else "executor_post"
        )
        deps.write_out = {
            "draft": candidate,
            "source_signal_ids": cited,
            "need_image": bool(need_image),
            "grounding_ok": True,
            "chosen_angle": None,
            "reviewer_feedback": None,
        }
        return json.dumps({"saved": True, "next": "grounding_check"})

    return save_draft


def submit_image_plan_tool(deps: SessionAgentDeps):
    """Primitive image plan commit — replaces plan_image sub-agent."""

    @tool
    async def submit_image_plan(
        format: Literal["single", "comic_4panel"] = "single",
        prompt: str = "",
        negative_prompt: str = "",
        aspect_ratio: str = "1:1",
    ) -> str:
        """Submit an image generation plan for an approved draft (parks at Execute)."""
        if (deps.write_out or {}).get("draft"):
            return "error: draft_changed — the new draft must pass review first"
        ctx: dict[str, Any] = {**deps.draft_in, **(deps.draft_out or {})}
        if _reviewer_pending(ctx):
            return "error: reviewer_pending — save_draft against the feedback first"
        if not ctx.get("need_image"):
            return "error: no_image_needed — the pipeline did not flag this draft"
        if not ctx.get("draft"):
            return "error: no_draft — nothing to plan an image for"
        deps.tools_called.append("submit_image_plan")
        await _emit_tool_progress(deps, "submit_image_plan", "executor_image_plan")
        deps.image_out = {
            "image_plan": {
                "format": format,
                "prompt": str(prompt or "").strip(),
                "negative_prompt": str(negative_prompt or "").strip(),
                "aspect_ratio": aspect_ratio,
            },
            "image_format": format,
        }
        return json.dumps({"planned": True, "format": format})

    return submit_image_plan


def handoff_tool(deps: SessionAgentDeps):
    """Non-artifact outer transitions only (confirm_intent, to_preview)."""

    @tool
    async def handoff(
        intent: Literal["confirm_intent", "to_preview"],
    ) -> str:
        """Hand control to the pipeline for confirm_intent or skipping image to_preview."""
        if intent == "to_preview":
            if deps.draft_in.get("hold_image_park"):
                return "error: image park is awaiting — call submit_image_plan"
            if _reviewer_pending(deps.draft_in):
                return "error: reviewer_pending — save_draft against feedback first"
            if not deps.draft_in.get("need_image"):
                return "error: nothing awaiting a preview"
            deps.image_out = {"need_image": False}
        deps.tools_called.append(f"handoff:{intent}")
        deps.intent = intent
        deps.next = INTENT_VERTICES[intent]
        return f"handoff:{deps.next}"

    return handoff


def session_agent_tools(deps: SessionAgentDeps, extra_tools: Sequence[Any] = ()) -> list[Any]:
    """Hybrid tools on the main agent — publish-class names never registered."""
    return H.with_extra_tools(
        [
            H.query_market_trends,
            H.read_attachment_tool(deps),
            H.query_knowledge_source_tool(deps),
            research_tool(deps),
            submit_angles_tool(deps),
            save_draft_tool(deps),
            submit_image_plan_tool(deps),
            handoff_tool(deps),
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
    """Run the main agent, fan out message.delta, return the final text."""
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
        extra_tools=[
            research_tool(deps),
            submit_angles_tool(deps),
            save_draft_tool(deps),
            submit_image_plan_tool(deps),
            handoff_tool(deps),
            *extra_tools,
        ],
        system=prompts.SESSION_AGENT,
    )
