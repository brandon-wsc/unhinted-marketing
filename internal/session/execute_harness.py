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
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, Literal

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

HumorOutcome = Literal[
    "compressed",
    "post_compress_fallback",
    "compress_miss_fallback",
    "straight_skip",
    "straight_all_culled",
    "single_pass_fallback",
]


@dataclass(frozen=True, slots=True)
class HumorCullRecord:
    device: ComedyDevice
    voice_hits: tuple[str, ...] = ()
    cringe_hits: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HumorPipelineTrace:
    roast_level: int
    devices: tuple[ComedyDevice, ...]
    generated_devices: tuple[ComedyDevice, ...]
    skipped_devices: tuple[ComedyDevice, ...]
    culled: tuple[HumorCullRecord, ...]
    surviving_comedy: tuple[ComedyDevice, ...]
    outcome: HumorOutcome
    selected_device: ComedyDevice | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_humor_trace_sink: ContextVar[list[HumorPipelineTrace] | None] = ContextVar(
    "_humor_trace_sink", default=None
)


@contextmanager
def capture_humor_traces() -> Generator[list[HumorPipelineTrace]]:
    """Opt-in context manager capturing HumorPipelineTrace records in this task."""
    buf: list[HumorPipelineTrace] = []
    token = _humor_trace_sink.set(buf)
    try:
        yield buf
    finally:
        _humor_trace_sink.reset(token)


def _record_humor_trace(trace: HumorPipelineTrace) -> None:
    logger.info(
        "humor_pipeline: roast=%d outcome=%s selected=%s devices=%s generated=%d skipped=%d culled=%d surviving=%d",
        trace.roast_level,
        trace.outcome,
        trace.selected_device or "none",
        ",".join(trace.devices),
        len(trace.generated_devices),
        len(trace.skipped_devices),
        len(trace.culled),
        len(trace.surviving_comedy),
    )
    sink = _humor_trace_sink.get()
    if sink is not None:
        sink.append(trace)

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


_SERIOUS_NOTICE_MARKERS: tuple[str, ...] = (
    "零玩笑",
    "唔好講笑",
    "唔好搞笑",
    "嚴肅通知",
    "正式通知",
    "正式公告",
    "客戶通知",
    "維護通知",
    "例行維護",
)


def _is_explicit_no_joke_request(payload: dict[str, Any]) -> bool:
    req = str(payload.get("user_request") or "")
    return any(marker in req for marker in _SERIOUS_NOTICE_MARKERS)


def devices_for_roast_level(roast_level: int) -> tuple[ComedyDevice, ...]:
    """Select independent parallel writer lanes for a company's roast level."""
    if roast_level >= 2:
        return (
            "blunt_translation",
            "sharp_insight",
            "direct_pain_fix",
            "humble_editor",
            "straight",
        )
    return ("direct_pain_fix", "humble_editor", "straight")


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


def _audit_candidate(
    cand: HumorCandidate,
    *,
    company_forbidden: Sequence[str],
) -> tuple[bool, HumorCullRecord | None]:
    draft_dict = {
        "caption": cand.caption,
        "hashtags": cand.hashtags,
        "cta": cand.cta,
    }
    voice_res = scan_draft_voice(draft_dict, company_forbidden=company_forbidden)
    cringe_res = scan_anti_cringe(draft_dict, device=cand.device)
    if not voice_res.hard_hits and cringe_res.passed:
        return True, None
    return False, HumorCullRecord(
        device=cand.device,
        voice_hits=tuple(h.rule_id for h in voice_res.hard_hits),
        cringe_hits=tuple(h.kind for h in cringe_res.hits),
    )


def _cull_humor_candidates_with_audit(
    batch: HumorCandidatesOut,
    *,
    company_forbidden: Sequence[str] = (),
) -> tuple[list[HumorCandidate], HumorCandidate | None, tuple[HumorCullRecord, ...]]:
    nonempty = [c for c in batch.candidates if (c.caption or "").strip()]
    straight_cands = [c for c in nonempty if c.device == "straight"]
    clean_straight = next(
        (c for c in straight_cands if _audit_candidate(c, company_forbidden=company_forbidden)[0]),
        None,
    )
    surviving_comedy: list[HumorCandidate] = []
    culled: list[HumorCullRecord] = []
    for cand in nonempty:
        if cand.device == "straight":
            continue
        clean, cull_rec = _audit_candidate(cand, company_forbidden=company_forbidden)
        if clean:
            surviving_comedy.append(cand)
        elif cull_rec is not None:
            culled.append(cull_rec)
    fallback_straight = straight_cands[0] if straight_cands else None
    return surviving_comedy, clean_straight or fallback_straight, tuple(culled)


def cull_humor_candidates(
    batch: HumorCandidatesOut,
    *,
    company_forbidden: Sequence[str] = (),
) -> tuple[list[HumorCandidate], HumorCandidate | None]:
    """Run deterministic anti-cringe + voice-lint gates over divergent candidates.

    Returns ``(surviving_comedy, best_straight)``. Comedy candidates that hit
    any anti-cringe or hard voice-lint rule are culled before selection.
    """
    surviving_comedy, straight, _culled = _cull_humor_candidates_with_audit(
        batch, company_forbidden=company_forbidden
    )
    return surviving_comedy, straight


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


async def _run_serious_notice_bypass(
    user_prompt: str,
    *,
    roast_level: int,
    forbidden: Sequence[str],
) -> DraftOut | None:
    straight_out = await _run_diverge_device("straight", user_prompt)
    if straight_out is not None and (straight_out.caption or "").strip():
        straight_draft = _candidate_to_draft(
            HumorCandidate(
                device="straight",
                angle_note=straight_out.angle_note,
                caption=straight_out.caption,
                hashtags=list(straight_out.hashtags),
                cta=straight_out.cta,
                source_signal_ids=list(straight_out.source_signal_ids),
            )
        )
        if _draft_passes_gates(
            straight_draft,
            company_forbidden=forbidden,
            device="straight",
        ):
            _record_humor_trace(
                HumorPipelineTrace(
                    roast_level=roast_level,
                    devices=("straight",),
                    generated_devices=("straight",),
                    skipped_devices=(),
                    culled=(),
                    surviving_comedy=(),
                    outcome="straight_skip",
                    selected_device="straight",
                )
            )
            return straight_draft
    _record_humor_trace(
        HumorPipelineTrace(
            roast_level=roast_level,
            devices=("straight",),
            generated_devices=(),
            skipped_devices=(),
            culled=(),
            surviving_comedy=(),
            outcome="single_pass_fallback",
            selected_device=None,
        )
    )
    return await _run_single_pass_executor(user_prompt)


def _assemble_diverge_results(
    devices: tuple[ComedyDevice, ...],
    results: Sequence[HumorCandidateOut | None],
) -> tuple[list[HumorCandidate], tuple[ComedyDevice, ...], bool]:
    candidates: list[HumorCandidate] = []
    skipped_devices: list[ComedyDevice] = []
    comedy_devices = 0
    for device, out in zip(devices, results, strict=True):
        if device != "straight":
            comedy_devices += 1
        if out is None:
            continue
        if device != "straight" and out.skip_humor:
            skipped_devices.append(device)
            continue
        if not (out.caption or "").strip():
            continue
        candidates.append(
            HumorCandidate(
                device=device,
                angle_note=out.angle_note,
                caption=out.caption,
                hashtags=list(out.hashtags),
                cta=out.cta,
                source_signal_ids=list(out.source_signal_ids),
            )
        )
    all_skipped = comedy_devices > 0 and len(skipped_devices) == comedy_devices
    return candidates, tuple(skipped_devices), all_skipped


async def _run_compress_stage(
    payload: dict[str, Any],
    pool: Sequence[HumorCandidate],
) -> DraftOut | None:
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
        chat, label = _compress_model_override, H.model_label(_compress_model_override)
    else:
        chat, label = H.live_lc_model(NODE_MODEL_TIERS["executor_post"] or ModelTier.MEDIUM)
    return await H.run_typed_lc_agent(
        chat=chat,
        label=label,
        tier=NODE_MODEL_TIERS["executor_post"],
        system=prompts.EXECUTOR_POST_COMPRESS,
        user_prompt=json.dumps(compress_payload, ensure_ascii=False),
        tools=[],
        out_type=DraftOut,
        is_valid=_caption_ok,
        log_tag="executor_post_compress",
    )


def _finalize_compress_output(
    selected: DraftOut | None,
    *,
    pool: Sequence[HumorCandidate],
    surviving_comedy: Sequence[HumorCandidate],
    forbidden: Sequence[str],
) -> tuple[DraftOut, HumorOutcome, ComedyDevice | None]:
    if selected is None:
        return _candidate_to_draft(surviving_comedy[0]), "compress_miss_fallback", surviving_comedy[0].device
    matched: ComedyDevice | None = selected.selected_device or next(
        (c.device for c in pool if c.caption.strip() == selected.caption.strip()),
        None,
    )
    check_device: str | None = matched if matched is not None else surviving_comedy[0].device
    if _draft_passes_gates(selected, company_forbidden=forbidden, device=check_device):
        return selected, "compressed", matched
    logger.warning(
        "humor compress output tripped post-compress gate; falling back to clean survivor"
    )
    return _candidate_to_draft(surviving_comedy[0]), "post_compress_fallback", surviving_comedy[0].device


async def run_humor_draft_pipeline(user_prompt: str) -> DraftOut | None:
    """3-stage humor harness: Parallel Diverge -> 30-Word Anti-Cringe Gate -> Blind Compress."""
    payload = _parse_payload(user_prompt)
    roast_level = _payload_roast_level(payload)
    forbidden = _payload_forbidden_phrases(payload)

    if _is_explicit_no_joke_request(payload):
        return await _run_serious_notice_bypass(
            user_prompt, roast_level=roast_level, forbidden=forbidden
        )

    devices = devices_for_roast_level(roast_level)
    results = await asyncio.gather(
        *(_run_diverge_device(device, user_prompt) for device in devices)
    )
    candidates, skipped_tuple, all_skipped = _assemble_diverge_results(devices, results)
    generated_devices: tuple[ComedyDevice, ...] = tuple(c.device for c in candidates)

    if not candidates:
        _record_humor_trace(
            HumorPipelineTrace(
                roast_level=roast_level,
                devices=devices,
                generated_devices=(),
                skipped_devices=skipped_tuple,
                culled=(),
                surviving_comedy=(),
                outcome="single_pass_fallback",
                selected_device=None,
            )
        )
        return await _run_single_pass_executor(user_prompt)

    batch = HumorCandidatesOut(candidates=candidates, skip_humor=all_skipped)
    surviving_comedy, straight, culled = _cull_humor_candidates_with_audit(
        batch, company_forbidden=forbidden
    )
    surviving_devices: tuple[ComedyDevice, ...] = tuple(c.device for c in surviving_comedy)

    if batch.skip_humor or not surviving_comedy:
        outcome: HumorOutcome = "straight_skip" if batch.skip_humor else "straight_all_culled"
        chosen = straight or next(
            (c for c in batch.candidates if (c.caption or "").strip()), None
        )
        _record_humor_trace(
            HumorPipelineTrace(
                roast_level=roast_level,
                devices=devices,
                generated_devices=generated_devices,
                skipped_devices=skipped_tuple,
                culled=culled,
                surviving_comedy=surviving_devices,
                outcome=outcome,
                selected_device=chosen.device if chosen else None,
            )
        )
        return _candidate_to_draft(chosen) if chosen else None

    pool = [*surviving_comedy, straight] if straight is not None else list(surviving_comedy)
    selected = await _run_compress_stage(payload, pool)
    draft, final_outcome, selected_device = _finalize_compress_output(
        selected, pool=pool, surviving_comedy=surviving_comedy, forbidden=forbidden
    )
    _record_humor_trace(
        HumorPipelineTrace(
            roast_level=roast_level,
            devices=devices,
            generated_devices=generated_devices,
            skipped_devices=skipped_tuple,
            culled=culled,
            surviving_comedy=surviving_devices,
            outcome=final_outcome,
            selected_device=selected_device,
        )
    )
    return draft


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
