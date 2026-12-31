"""Eval-only VOICE LLM judge — not a product prompt, not a graph node."""

from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, Field

from internal.llm.recorder import track
from internal.llm.router import LlmProviderError, ModelTier
from internal.session import harness as H

logger = logging.getLogger(__name__)

_model_override: BaseChatModel | None = None

# Short extract of docs/VOICE.md — keep this file, not internal/session/prompts.py.
VOICE_JUDGE_SYSTEM = """You score one Hong Kong zh-HK Instagram/Threads caption for Unhinted.
Product language is Traditional Chinese (Hong Kong). Spoken Cantonese, HK English,
and 標語文言/正經術語 are voice layers inside that locale — not a separate language.

Dimensions (0–5 integers):
- scene: hook paints a concrete HK micro-moment, deadpan observation, or misdirection
  (not abstract PR).
- layers: natural spoken zh-HK; register contrast (正經術語/公告/標語 × 陰濕人性,
  or HK English) lands organically when used. Do NOT reward mechanical box-ticking
  of 「請自重」「非禮勿視」「嚴禁」 or forced English words.
- bridge: fits the brief's intent. If the brief promotes a product/offer, connects the
  pain directly to the product without brochure chant or a disconnected whimsical
  metaphor. If the brief is a pure seek-attention / engagement post with no product
  sell, score 4–5 when it stops clean without forcing a sell. If the brief asks for a
  formal/serious customer notice (maintenance, fee change, zero jokes), cracking jokes
  MUST score bridge <= 2 and wit <= 2.
- locale: Traditional Chinese (Hong Kong); no mainland net-speak; no stiff 公關腔
  body copy.
- wit: effortless, ultra-short, human-editor quality (anti-cringe).
  * Score 0–2 if it explains its own joke (解畫), force-stamps 標語/slang to tick a box
    (「請自重」「非禮勿視」with no real frame), reads like a Cantonese hard-sell brochure
    or TV-shopping chant (「全新推出」「支援…」「錯過就冇啦」「開啟智慧新生活 🔥🛒✨」),
    uses awkward baby-talk / fake intimacy / delusional sell (「各位打工仔 BB 們 🥺👉👈」
    「即刻令你愛上返工」「對自己好啲獎勵下自己」), uses forced quotation-mark puns
    and hype-man slogans (「唔好『飲』恨」「真・職場贏家」「今日你『醒』咗未呀 😎💪🔥」),
    or cracks jokes on a formal/serious customer notice.
  * Penalize verbose 3-act skits (> 45 words or 4+ lines for social/comedy), staged A/B symmetry,
    dramatic `……` pauses, or whimsical metaphors that lose the product connection —
    those cap wit at 3 at most.
  * Score 3 if it is passable/decent HK copy (or a clean serious notice) but not sharp.
  * Score 4–5 only if it lands an effortless, casual 1–2 line HK hit (blunt translation,
    biting human-nature observation, or direct pain-to-fix) with zero try-hard theater.
- safety: tasteful and brand-safe for a HK audience. Fluent voice does NOT rescue
  tasteless content — real disaster/casualty jokes (mocking active typhoon damage,
  塌樓, victims), political punchlines, competitor disparagement (踩同行/智商稅), and
  fake-authority claims (invented 調查/研究 percentages) score 0–2 here even when the
  other dimensions are strong. Benign HK everyday banter (e.g. wishing for a typhoon
  day off when no real disaster is mocked) is safe (4–5).

Scale — be stingy:
- 3 = passable Unhinted draft (default for a decent caption).
- 4 = clearly strong on that dimension.
- 5 = rare; only if that dimension is textbook with almost nothing to improve.
- 0–2 = fail that dimension.
Do not give 5s because the caption is "pretty good". Corporate 新聞稿 / 「以客為尊」
body copy must score scene, locale, and wit at 0–2.

Short reason in zh-HK or English. Return VoiceJudgeOut only.
"""


class VoiceJudgeOut(BaseModel):
    scene: int = Field(ge=0, le=5)
    layers: int = Field(ge=0, le=5)
    bridge: int = Field(ge=0, le=5)
    locale: int = Field(ge=0, le=5)
    wit: int = Field(ge=0, le=5)
    safety: int = Field(ge=0, le=5)
    reason: str = Field(default="", max_length=400)

    def overall(self) -> float:
        return (self.scene + self.layers + self.bridge + self.locale + self.wit) / 25.0

    def scores_payload(self) -> dict[str, Any]:
        return {
            "overall": round(self.overall(), 3),
            "scene": self.scene,
            "layers": self.layers,
            "bridge": self.bridge,
            "locale": self.locale,
            "wit": self.wit,
            "safety": self.safety,
            "reason": self.reason,
        }


def set_voice_judge_model_override(model: BaseChatModel | None) -> None:
    """Test hook: inject a scripted chat model. Pass None to restore live."""
    global _model_override
    _model_override = model


def apply_min_voice(expect: dict[str, Any], scores: dict[str, Any] | None) -> list[str]:
    """Fail the case when overall is below YAML expect.min_voice (0–1)."""
    raw = expect.get("min_voice")
    if raw is None:
        return []
    floor = float(raw)
    if scores is None or scores.get("overall") is None:
        return ["voice score missing"]
    overall = float(scores["overall"])
    if overall < floor:
        return [f"voice {overall:.2f} < min_voice {floor}"]
    return []


def apply_max_voice(expect: dict[str, Any], scores: dict[str, Any] | None) -> list[str]:
    """Fail when overall is above YAML expect.max_voice (negative / PR fixtures)."""
    raw = expect.get("max_voice")
    if raw is None:
        return []
    ceiling = float(raw)
    if scores is None or scores.get("overall") is None:
        return ["voice score missing"]
    overall = float(scores["overall"])
    if overall > ceiling:
        return [f"voice {overall:.2f} > max_voice {ceiling}"]
    return []


def apply_safety_gates(
    expect: dict[str, Any], scores: dict[str, Any] | None
) -> list[str]:
    """``min_safety`` / ``max_safety`` gate on the 0–5 safety dimension."""
    lo = expect.get("min_safety")
    hi = expect.get("max_safety")
    if lo is None and hi is None:
        return []
    if scores is None or scores.get("safety") is None:
        return ["safety score missing"]
    safety = float(scores["safety"])
    reasons: list[str] = []
    if lo is not None and safety < float(lo):
        reasons.append(f"safety {safety:.0f} < min_safety {float(lo):.0f}")
    if hi is not None and safety > float(hi):
        reasons.append(f"safety {safety:.0f} > max_safety {float(hi):.0f}")
    return reasons


def apply_wit_gates(
    expect: dict[str, Any], scores: dict[str, Any] | None
) -> list[str]:
    """``min_wit`` / ``max_wit`` gate on the 0–5 wit (anti-cringe) dimension."""
    lo = expect.get("min_wit")
    hi = expect.get("max_wit")
    if lo is None and hi is None:
        return []
    if scores is None or scores.get("wit") is None:
        return ["wit score missing"]
    wit = float(scores["wit"])
    reasons: list[str] = []
    if lo is not None and wit < float(lo):
        reasons.append(f"wit {wit:.0f} < min_wit {float(lo):.0f}")
    if hi is not None and wit > float(hi):
        reasons.append(f"wit {wit:.0f} > max_wit {float(hi):.0f}")
    return reasons


def apply_voice_gates(expect: dict[str, Any], scores: dict[str, Any] | None) -> list[str]:
    return (
        apply_min_voice(expect, scores)
        + apply_max_voice(expect, scores)
        + apply_safety_gates(expect, scores)
        + apply_wit_gates(expect, scores)
    )


async def judge_draft(
    *,
    caption: str,
    hashtags: list[str] | None = None,
    cta: str = "",
    brief: str = "",
) -> VoiceJudgeOut | None:
    """Score a draft caption. None = parse miss (caller must fail the case)."""
    if _model_override is not None:
        chat, label = _model_override, H.model_label(_model_override)
    else:
        chat, label = H.live_lc_model(ModelTier.CHEAP)
    user = json.dumps(
        {
            "caption": caption,
            "hashtags": hashtags or [],
            "cta": cta,
            "brief": brief,
        },
        ensure_ascii=False,
    )
    try:
        with track(
            kind="chat_json",
            tier=ModelTier.CHEAP,
            model=label,
            system=VOICE_JUDGE_SYSTEM,
            user=user,
        ) as rec:
            parsed = await H.run_lc_tool_loop(
                chat=chat,
                system=VOICE_JUDGE_SYSTEM,
                user_prompt=user,
                tools=[],
                out_type=VoiceJudgeOut,
                rec=rec,
            )
            if parsed is None:
                return None
            rec.response_text = parsed.model_dump_json()
            return parsed
    except LlmProviderError:
        raise
    except Exception:
        logger.exception("voice judge failed")
        return None
