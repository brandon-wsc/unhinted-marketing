"""Deterministic anti-cringe gates for HK social humor candidates.

Pure Python heuristics run before and after candidate selection — zero LLM
calls, zero latency. Enforces the 30-word cap for sharp HK social copy,
bans AI comedy crutches, joke explanations, self-laughing, and theatrical
padding.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

AntiCringeKind = Literal[
    "cringe_phrase",
    "explain_joke",
    "bloat",
    "tone_lock",
    "self_laugh",
    "emoji_spam",
]

MAX_CAPTION_LINES = 2
MAX_CAPTION_WORDS = 30
MAX_STRAIGHT_LINES = 4
MAX_STRAIGHT_WORDS = 60
MAX_COMEDY_EMOJIS = 1
MAX_STRAIGHT_EMOJIS = 2

_COMEDY_DEVICES = frozenset(
    {"blunt_translation", "sharp_insight", "direct_pain_fix", "humble_editor"}
)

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

_PAREN_EXPLAIN_RE = re.compile(
    r"[（(][^）)]{2,40}(?:因為|即係|意思係|笑點係|其實係|換句話說)[^）)]*[）)]"
)

_INLINE_EXPLAIN_RE = re.compile(r"經驗話我知[：:].{0,30}因為")

_SELF_LAUGH_RE = re.compile(r"哈哈|haha|lol|😂|🤣|😏|😆|😜", re.IGNORECASE)

_THEATRICAL_ELLIPSIS_RE = re.compile(r"……|\.{3,}")

_EMOJI_RE = re.compile(
    "["
    "\U0001f300-\U0001faff"
    "\U00002600-\U000027bf"
    "]"
)

_WORD_UNIT_RE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf]|[A-Za-z0-9]+(?:[.%:/-][A-Za-z0-9]+)*"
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


def caption_word_count(text: str) -> int:
    """Count HK social copy length: 1 per CJK char, 1 per English/number token."""
    return len(_WORD_UNIT_RE.findall(text))


def _phrase_and_explain_hits(caption: str, cta: str) -> list[AntiCringeHit]:
    folded = _fold(f"{caption}\n{cta}".strip())
    hits = [
        AntiCringeHit("cringe_phrase", f"banned crutch phrase: {phrase}")
        for phrase in _CRINGE_PHRASES
        if _fold(phrase) in folded
    ]
    if _PAREN_EXPLAIN_RE.search(caption):
        hits.append(AntiCringeHit("explain_joke", "parenthetical joke explanation"))
    if _INLINE_EXPLAIN_RE.search(caption):
        hits.append(AntiCringeHit("explain_joke", "inline joke explanation"))
    return hits


def _size_and_tone_hits(
    caption: str,
    *,
    device: str | None,
    line_limit: int,
    word_limit: int,
    emoji_limit: int,
) -> list[AntiCringeHit]:
    hits: list[AntiCringeHit] = []
    lines = [ln.strip() for ln in caption.splitlines() if ln.strip()]
    if len(lines) > line_limit:
        hits.append(AntiCringeHit("bloat", f"{len(lines)} lines > max {line_limit}"))
    words = caption_word_count(caption)
    if words > word_limit:
        hits.append(AntiCringeHit("bloat", f"{words} words > max {word_limit}"))
    emoji_count = len(_EMOJI_RE.findall(caption))
    if emoji_count > emoji_limit:
        hits.append(
            AntiCringeHit("emoji_spam", f"{emoji_count} emojis > max {emoji_limit}")
        )
    if device in _COMEDY_DEVICES:
        hits.extend(_comedy_tone_hits(caption, device))
    return hits


def _comedy_tone_hits(caption: str, device: str) -> list[AntiCringeHit]:
    hits: list[AntiCringeHit] = []
    if _SELF_LAUGH_RE.search(caption):
        hits.append(AntiCringeHit("self_laugh", f"self-laughing token/emoji in {device}"))
    if "!" in caption or "！" in caption:
        hits.append(AntiCringeHit("tone_lock", f"exclamation mark in {device}"))
    if _THEATRICAL_ELLIPSIS_RE.search(caption):
        hits.append(AntiCringeHit("tone_lock", f"theatrical ellipsis in {device}"))
    return hits


def scan_anti_cringe(
    draft: Mapping[str, Any] | None,
    *,
    device: str | None = None,
    max_lines: int | None = None,
    max_words: int | None = None,
) -> AntiCringeResult:
    """Run deterministic anti-cringe checks over a draft caption (and optional CTA)."""
    if not isinstance(draft, Mapping):
        return AntiCringeResult()
    caption = str(draft.get("caption") or "").strip()
    cta = str(draft.get("cta") or "").strip()
    if not caption:
        return AntiCringeResult((AntiCringeHit("bloat", "empty caption"),))

    is_straight = device == "straight"
    line_limit = (
        max_lines
        if max_lines is not None
        else (MAX_STRAIGHT_LINES if is_straight else MAX_CAPTION_LINES)
    )
    word_limit = (
        max_words
        if max_words is not None
        else (MAX_STRAIGHT_WORDS if is_straight else MAX_CAPTION_WORDS)
    )
    emoji_limit = MAX_STRAIGHT_EMOJIS if is_straight else MAX_COMEDY_EMOJIS

    hits = _phrase_and_explain_hits(caption, cta)
    hits.extend(
        _size_and_tone_hits(
            caption,
            device=device,
            line_limit=line_limit,
            word_limit=word_limit,
            emoji_limit=emoji_limit,
        )
    )
    return AntiCringeResult(tuple(hits))


def anti_cringe_feedback(hits: Sequence[AntiCringeHit]) -> str:
    """Format deterministic anti-cringe hits into actionable feedback."""
    details = "；".join(hit.detail for hit in hits)
    return (
        f"Copy check failed: {details}。"
        "刪走套路句式同解畫尾句，保持 30 字內一句直出。"
    )
