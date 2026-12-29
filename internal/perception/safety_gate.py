"""Deterministic Brand Safety Gate (ADR 0078).

Fail-closed keyword rules that route fatality, casualty, and disaster items to
``safety_incidents`` instead of ``raw_news_events``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from schemas.perception import SafetyScope

TERRITORY_WIDE_TERMS: tuple[str, ...] = (
    "三級火警",
    "四級火警",
    "五級火警",
    "嚴重水浸",
    "山泥傾瀉傷亡",
    "重大傷亡",
    "多人死傷",
    "全港停電",
    "災難",
)

LOCALIZED_TERMS: tuple[str, ...] = (
    "死亡",
    "身亡",
    "奪命",
    "不治",
    "傷亡",
    "墮樓",
    "自殺",
    "輕生",
    "兇殺",
    "謀殺",
    "斬人",
    "嚴重車禍",
    "致命交通意外",
    "命案",
)


@dataclass(frozen=True)
class SafetyVerdict:
    blocked: bool
    scope: SafetyScope
    reason: str | None = None


def evaluate_brand_safety(title: str, text: str = "") -> SafetyVerdict:
    """Classify text against fail-closed HK brand-safety rules."""
    combined = f"{title} {text}".strip()
    for term in TERRITORY_WIDE_TERMS:
        if term in combined:
            return SafetyVerdict(blocked=True, scope="territory_wide", reason=term)
    for term in LOCALIZED_TERMS:
        if term in combined:
            return SafetyVerdict(blocked=True, scope="localized", reason=term)
    return SafetyVerdict(blocked=False, scope="localized", reason=None)
