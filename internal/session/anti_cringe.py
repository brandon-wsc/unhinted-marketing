"""Deterministic anti-cringe gates for HK social humor candidates.

Pure Python heuristics run before candidate selection — zero LLM calls,
zero latency. Catches predictable AI-comedy crutches, bloated pacing, and
deadpan tone leaks (yelling with ``!``, self-laughing, emoji stacking).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

AntiCringeKind = Literal["cringe_phrase", "explain_joke", "bloat", "deadpan_lock"]

MAX_CAPTION_LINES = 5
MAX_CAPTION_CHARS = 180
MAX_DEADPAN_EMOJIS = 1

# 套路句式 / AI 幽默拐杖 / 硬銷電視購物腔
_CRINGE_PHRASES: tuple[str, ...] = (
    "當你以為",
    "想像一下",
    "呢個就係點解",
    "這就是為什麼",
    "說到底",
    "總而言之",
    "總括嚟講",
    "其實說白了",
    "明白你唔想",
    "錯過就冇啦",
    "開啟你嘅智慧",
    "開啟智慧新生活",
    "即刻令你愛上返工",
    "真・職場贏家",
    "各位打工仔 BB 們",
)

# 括號內解釋笑點 / 補白，例如「（因為每次改少少即係由頭做過）」
_PAREN_EXPLAIN_RE = re.compile(
    r"[（(][^）)]{2,40}(?:因為|即係|意思係|笑點係|其實係|換句話說)[^）)]*[）)]"
)

# 尾段「經驗話我知：…因為…」式解畫
_INLINE_EXPLAIN_RE = re.compile(r"經驗話我知[：:].{0,30}因為")

# Deadpan 路線禁自嗨笑聲 / 表情
_SELF_LAUGH_RE = re.compile(r"哈哈|haha|lol|😂|🤣|😏|😆|😜", re.IGNORECASE)

# Broad emoji range (pictographs, emoticons, symbols) for stacking checks
_EMOJI_RE = re.compile(
    "["
    "\U0001f300-\U0001faff"
    "\U00002600-\U000027bf"
    "]"
)


@dataclass(frozen=True, slots=True)
class AntiCringeHit:
    kind: AntiCringeKind
    detail: str


@dataclass(frozen=True, slots=True)
class AntiCringeResult:
    hits: tuple[AntiCringeHit, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.hits


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def scan_anti_cringe(
    draft: Mapping[str, Any] | None,
    *,
    device: str | None = None,
    max_lines: int = MAX_CAPTION_LINES,
    max_chars: int = MAX_CAPTION_CHARS,
) -> AntiCringeResult:
    """Run deterministic anti-cringe checks over a draft caption (and optional CTA)."""
    if not isinstance(draft, Mapping):
        return AntiCringeResult()
    caption = str(draft.get("caption") or "").strip()
    cta = str(draft.get("cta") or "").strip()
    if not caption:
        return AntiCringeResult((AntiCringeHit("bloat", "empty caption"),))

    hits: list[AntiCringeHit] = []
    combined = f"{caption}\n{cta}".strip()
    folded = _fold(combined)

    for phrase in _CRINGE_PHRASES:
        if _fold(phrase) in folded:
            hits.append(AntiCringeHit("cringe_phrase", f"banned crutch phrase: {phrase}"))

    if _PAREN_EXPLAIN_RE.search(caption):
        hits.append(AntiCringeHit("explain_joke", "parenthetical joke explanation"))
    if _INLINE_EXPLAIN_RE.search(caption):
        hits.append(AntiCringeHit("explain_joke", "inline joke explanation"))

    lines = [ln.strip() for ln in caption.splitlines() if ln.strip()]
    if len(lines) > max_lines:
        hits.append(AntiCringeHit("bloat", f"{len(lines)} lines > max {max_lines}"))
    compact_len = len(re.sub(r"\s+", "", caption))
    if compact_len > max_chars:
        hits.append(AntiCringeHit("bloat", f"{compact_len} chars > max {max_chars}"))

    if device == "deadpan":
        if "!" in caption or "！" in caption:
            hits.append(AntiCringeHit("deadpan_lock", "exclamation mark in deadpan"))
        if _SELF_LAUGH_RE.search(caption):
            hits.append(AntiCringeHit("deadpan_lock", "self-laughing token/emoji in deadpan"))
        emoji_count = len(_EMOJI_RE.findall(caption))
        if emoji_count > MAX_DEADPAN_EMOJIS:
            hits.append(
                AntiCringeHit(
                    "deadpan_lock",
                    f"{emoji_count} emojis > max {MAX_DEADPAN_EMOJIS} in deadpan",
                )
            )

    return AntiCringeResult(tuple(hits))


def anti_cringe_feedback(hits: Sequence[AntiCringeHit]) -> str:
    """Format deterministic anti-cringe hits into actionable feedback."""
    details = "；".join(hit.detail for hit in hits)
    return (
        f"Copy check failed: {details}。"
        "刪走套路句式同解畫尾句，停喺笑點就夠。"
    )
