"""Execute inner loop for executor_post and edit_copy — ``create_agent`` (ADR 0061).

Narrow agents: typed DraftOut / EditOut. Publish-class tools are never registered.
Graph vertices stay unchanged; Confirm remains HTTP. DraftOut/EditOut ride
the loop via ``ToolStrategy`` — the model finishes by "calling" one in the
same model call.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.language_models import BaseChatModel

from internal.llm.router import ModelTier
from internal.session import harness as H
from internal.session import prompts
from internal.session.anti_cringe import scan_anti_cringe
from internal.session.io import (
    ComedyDevice,
    DraftOut,
    EditOut,
    HumorCandidate,
    HumorCandidateOut,
    HumorCandidatesOut,
)
from internal.session.tiers import NODE_MODEL_TIERS
from internal.session.voice import normalize_roast_level, scan_draft_voice

logger = logging.getLogger(__name__)

EXECUTE_TOOL_NAMES = frozenset({"query_market_trends"})

_model_override: BaseChatModel | None = None
_diverge_model_override: BaseChatModel | Mapping[str, BaseChatModel] | None = None
_compress_model_override: BaseChatModel | None = None
_edit_model_override: BaseChatModel | None = None


def set_execute_model_override(model: BaseChatModel | None) -> None:
    """Test hook: inject a scripted chat model. Pass None to restore live."""
    global _model_override
    _model_override = model


def set_humor_pipeline_overrides(
    *,
    diverge: BaseChatModel | Mapping[str, BaseChatModel] | None = None,
    compress: BaseChatModel | None = None,
) -> None:
    """Test hook: inject scripted chat models for the 3-stage humor harness."""
    global _diverge_model_override, _compress_model_override
    _diverge_model_override = diverge
    _compress_model_override = compress


def set_edit_model_override(model: BaseChatModel | None) -> None:
    """Test hook for edit_copy. Pass None to restore live."""
    global _edit_model_override
    _edit_model_override = model


def execute_tools(extra_tools: Sequence[Any] = ()) -> list[Any]:
    """LangChain tools on the execute/edit loops — publish-class names never registered."""
    return H.with_extra_tools([H.query_market_trends], extra_tools)


def _caption_ok(parsed: Any) -> bool:
    return bool((parsed.caption or "").strip())


def _candidate_out_ok(parsed: Any) -> bool:
    return bool((parsed.caption or "").strip()) or bool(parsed.skip_humor)


def devices_for_roast_level(roast_level: int) -> tuple[ComedyDevice, ...]:
    """Select independent parallel writer lanes for a company's roast level."""
    if roast_level >= 2:
        return ("deadpan", "understatement", "absurd_escalation", "straight")
    return ("deadpan", "understatement", "straight")


def _parse_payload(user_prompt: str) -> dict[str, Any]:
    try:
        data = json.loads(user_prompt)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _payload_roast_level(payload: dict[str, Any]) -> int:
    vp = payload.get("voice_pack")
    if isinstance(vp, dict) and "roast_level" in vp:
        return normalize_roast_level(vp.get("roast_level"))
    company = payload.get("company") or payload.get("company_context") or {}
    if isinstance(company, dict):
        voice = company.get("voice") or company.get("profile") or {}
        if isinstance(voice, dict) and "roast_level" in voice:
            return normalize_roast_level(voice.get("roast_level"))
    return 1


def _payload_forbidden_phrases(payload: dict[str, Any]) -> list[str]:
    vp = payload.get("voice_pack")
    if isinstance(vp, dict) and isinstance(vp.get("forbidden_phrases"), list):
        return [str(p) for p in vp["forbidden_phrases"] if str(p).strip()]
    return []


def _candidate_to_draft(cand: HumorCandidate) -> DraftOut:
    return DraftOut(
        caption=cand.caption.strip(),
        hashtags=list(cand.hashtags),
        cta=(cand.cta or "").strip(),
        source_signal_ids=list(cand.source_signal_ids),
    )


def _blind_candidate_payload(cand: HumorCandidate) -> dict[str, Any]:
    return {
        "device": cand.device,
        "caption": cand.caption.strip(),
        "hashtags": list(cand.hashtags),
        "cta": (cand.cta or "").strip(),
        "source_signal_ids": list(cand.source_signal_ids),
    }


def _draft_passes_gates(
    draft: DraftOut,
    *,
    company_forbidden: Sequence[str] = (),
    device: str | None = None,
) -> bool:
    draft_dict = {
        "caption": draft.caption,
        "hashtags": draft.hashtags,
        "cta": draft.cta,
    }
    voice_res = scan_draft_voice(draft_dict, company_forbidden=company_forbidden)
    if voice_res.hard_hits:
        return False
    cringe_res = scan_anti_cringe(draft_dict, device=device)
    return cringe_res.passed


def cull_humor_candidates(
    batch: HumorCandidatesOut,
    *,
    company_forbidden: Sequence[str] = (),
) -> tuple[list[HumorCandidate], HumorCandidate | None]:
    """Run deterministic anti-cringe + voice-lint gates over divergent candidates.

    Returns ``(surviving_comedy, best_straight)``. Comedy candidates that hit
    any anti-cringe or hard voice-lint rule are culled before selection.
    """
    surviving_comedy: list[HumorCandidate] = []
    clean_straight: HumorCandidate | None = None
    fallback_straight: HumorCandidate | None = None

    for cand in batch.candidates:
        if not (cand.caption or "").strip():
            continue
        draft_dict = {
            "caption": cand.caption,
            "hashtags": cand.hashtags,
            "cta": cand.cta,
        }
        voice_res = scan_draft_voice(draft_dict, company_forbidden=company_forbidden)
        cringe_res = scan_anti_cringe(draft_dict, device=cand.device)
        clean = (not voice_res.hard_hits) and cringe_res.passed

        if cand.device == "straight":
            if fallback_straight is None:
                fallback_straight = cand
            if clean and clean_straight is None:
                clean_straight = cand
            continue

        if clean:
            surviving_comedy.append(cand)

    return surviving_comedy, clean_straight or fallback_straight


async def _run_single_pass_executor(user_prompt: str) -> DraftOut | None:
    if _model_override is not None:
        chat, label = _model_override, H.model_label(_model_override)
    else:
        chat, label = H.live_lc_model(NODE_MODEL_TIERS["executor_post"] or ModelTier.MEDIUM)
    return await H.run_typed_lc_agent(
        chat=chat,
        label=label,
        tier=NODE_MODEL_TIERS["executor_post"],
        system=prompts.EXECUTOR_POST,
        user_prompt=user_prompt,
        tools=execute_tools(),
        out_type=DraftOut,
        is_valid=_caption_ok,
        log_tag="executor_post",
    )


def _resolve_diverge_chat(device: ComedyDevice) -> tuple[BaseChatModel, str]:
    override = _diverge_model_override
    if isinstance(override, Mapping):
        chat = override.get(device)
        if chat is not None:
            return chat, H.model_label(chat)
    elif override is not None:
        return override, H.model_label(override)
    return H.live_lc_model(NODE_MODEL_TIERS["executor_post"] or ModelTier.MEDIUM)


async def _run_diverge_device(
    device: ComedyDevice,
    user_prompt: str,
) -> HumorCandidateOut | None:
    chat, label = _resolve_diverge_chat(device)
    return await H.run_typed_lc_agent(
        chat=chat,
        label=label,
        tier=NODE_MODEL_TIERS["executor_post"],
        system=prompts.humor_diverge_prompt(device),
        user_prompt=user_prompt,
        tools=execute_tools(),
        out_type=HumorCandidateOut,
        is_valid=_candidate_out_ok,
        log_tag=f"executor_post_diverge:{device}",
    )


async def run_humor_draft_pipeline(user_prompt: str) -> DraftOut | None:
    """3-stage humor harness: Parallel Diverge -> Anti-Cringe Gate -> Blind Compress."""
    payload = _parse_payload(user_prompt)
    roast_level = _payload_roast_level(payload)
    forbidden = _payload_forbidden_phrases(payload)
    devices = devices_for_roast_level(roast_level)

    results = await asyncio.gather(
        *(_run_diverge_device(device, user_prompt) for device in devices)
    )

    candidates: list[HumorCandidate] = []
    skipped_devices = 0
    comedy_devices = 0
    for device, out in zip(devices, results):
        if device != "straight":
            comedy_devices += 1
        if out is None:
            continue
        if device != "straight" and out.skip_humor:
            skipped_devices += 1
            continue
        if not (out.caption or "").strip():
            continue
        candidates.append(
            HumorCandidate(
                device=device,
                observation=out.observation,
                expected_frame=out.expected_frame,
                twist=out.twist,
                caption=out.caption,
                hashtags=list(out.hashtags),
                cta=out.cta,
                source_signal_ids=list(out.source_signal_ids),
            )
        )

    if not candidates:
        logger.warning(
            "humor parallel diverge returned no candidates; falling back to single-pass executor"
        )
        return await _run_single_pass_executor(user_prompt)

    batch = HumorCandidatesOut(
        candidates=candidates,
        skip_humor=(comedy_devices > 0 and skipped_devices == comedy_devices),
    )

    surviving_comedy, straight = cull_humor_candidates(
        batch, company_forbidden=forbidden
    )
    logger.info(
        "humor_pipeline: roast=%d devices=%s generated=%d surviving_comedy=%d skipped=%d has_straight=%s",
        roast_level,
        ",".join(devices),
        len(candidates),
        len(surviving_comedy),
        skipped_devices,
        straight is not None,
    )

    if batch.skip_humor or not surviving_comedy:
        if straight is not None:
            return _candidate_to_draft(straight)
        first_nonempty = next(
            (c for c in batch.candidates if (c.caption or "").strip()), None
        )
        return _candidate_to_draft(first_nonempty) if first_nonempty else None

    pool = list(surviving_comedy)
    if straight is not None:
        pool.append(straight)

    compress_payload = {
        "company": payload.get("company") or payload.get("company_context"),
        "user_request": payload.get("user_request"),
        "chosen_angle": payload.get("chosen_angle"),
        "image_format": payload.get("image_format"),
        "voice_pack": payload.get("voice_pack"),
        "primary_product": payload.get("primary_product"),
        "signals_trusted": payload.get("signals_trusted"),
        "allowed_signal_ids": payload.get("allowed_signal_ids") or [],
        "candidates": [_blind_candidate_payload(c) for c in pool],
    }

    if _compress_model_override is not None:
        compress_chat, compress_label = (
            _compress_model_override,
            H.model_label(_compress_model_override),
        )
    else:
        compress_chat, compress_label = H.live_lc_model(
            NODE_MODEL_TIERS["executor_post"] or ModelTier.MEDIUM
        )

    selected = await H.run_typed_lc_agent(
        chat=compress_chat,
        label=compress_label,
        tier=NODE_MODEL_TIERS["executor_post"],
        system=prompts.EXECUTOR_POST_COMPRESS,
        user_prompt=json.dumps(compress_payload, ensure_ascii=False),
        tools=[],
        out_type=DraftOut,
        is_valid=_caption_ok,
        log_tag="executor_post_compress",
    )
    if selected is not None:
        straight_caption = (straight.caption or "").strip() if straight else ""
        check_device = (
            "deadpan"
            if all(c.device == "deadpan" for c in surviving_comedy)
            and selected.caption.strip() != straight_caption
            else None
        )
        if _draft_passes_gates(
            selected,
            company_forbidden=forbidden,
            device=check_device,
        ):
            return selected
        logger.warning(
            "humor compress output tripped post-compress gate; falling back to clean survivor"
        )
    return _candidate_to_draft(surviving_comedy[0])


async def run_executor_post_agent(
    user_prompt: str,
) -> DraftOut | None:
    """Run the execute agent; routes roast_level >= 1 through the 3-stage humor harness."""
    if _diverge_model_override is not None:
        return await run_humor_draft_pipeline(user_prompt)
    if _model_override is not None:
        return await _run_single_pass_executor(user_prompt)
    payload = _parse_payload(user_prompt)
    if _payload_roast_level(payload) >= 1:
        return await run_humor_draft_pipeline(user_prompt)
    return await _run_single_pass_executor(user_prompt)


async def run_edit_copy_agent(
    user_prompt: str,
) -> EditOut | None:
    """Run the edit agent; return EditOut or None on parse miss."""
    if _edit_model_override is not None:
        chat, label = _edit_model_override, H.model_label(_edit_model_override)
    else:
        chat, label = H.live_lc_model(NODE_MODEL_TIERS["edit_copy"] or ModelTier.MEDIUM)
    return await H.run_typed_lc_agent(
        chat=chat,
        label=label,
        tier=NODE_MODEL_TIERS["edit_copy"],
        system=prompts.EDIT_COPY,
        user_prompt=user_prompt,
        tools=execute_tools(),
        out_type=EditOut,
        is_valid=_caption_ok,
        log_tag="edit_copy",
    )
