"""Structured I/O for session LLM nodes."""

from typing import Any, Literal

from pydantic import BaseModel, Field


def omit_nulls(value: Any) -> Any:
    """Drop JSON nulls so Pydantic field defaults apply.

    LLM optional fields often arrive as ``null`` (or null list items). Parse
    adapters should run this before ``model_validate``; semantic mismatches
    (wrong enum, missing required fields) still fail validation.
    """
    if isinstance(value, dict):
        return {k: omit_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [omit_nulls(item) for item in value if item is not None]
    return value


class QueryGenOut(BaseModel):
    """Atomic web queries — prefer search_queries; search_query kept for single-query compat."""

    search_query: str = Field(default="", max_length=200)
    search_queries: list[str] = Field(default_factory=list, max_length=3)
    topic: Literal["general", "news", "finance"] = "news"
    time_range: Literal["day", "week", "month", "year"] | None = "week"

    def atomic_queries(self) -> list[str]:
        qs = [q.strip() for q in self.search_queries if q.strip()]
        if not qs and self.search_query.strip():
            qs = [self.search_query.strip()]
        # Dedupe, cap length
        out: list[str] = []
        seen: set[str] = set()
        for q in qs[:3]:
            q = q[:200]
            key = q.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(q)
        return out


class TrendRank(BaseModel):
    ranked_signal_ids: list[str] = Field(default_factory=list)
    notes: str = ""


ComedyDevice = Literal[
    "deadpan",
    "understatement",
    "absurd_escalation",
    "self_deprecation",
    "straight",
]


class AngleIdea(BaseModel):
    """Structured comedy idea — forces concrete observation + frame-shift before copy."""

    device: ComedyDevice = "deadpan"
    observation: str = ""
    expected_frame: str = ""
    twist: str = ""
    angle: str = ""


class BriefOut(BaseModel):
    can_do: list[str] = Field(default_factory=list)
    cannot_do: list[str] = Field(default_factory=list)
    angles: list[str] = Field(default_factory=list)
    angle_ideas: list[AngleIdea] = Field(default_factory=list)
    # ADR 0051 §10 — 0-based index of the strongest angle; out of range = null.
    recommended_angle_index: int | None = None
    persona: str | None = None
    summary: str = ""


def offered_angles(brief: dict[str, Any] | None) -> list[str]:
    """Non-empty angle strings from a brief — the ADR 0029 pick options."""
    raw = [a for a in ((brief or {}).get("angles") or []) if isinstance(a, str) and a.strip()]
    if raw:
        return raw
    ideas = (brief or {}).get("angle_ideas") or []
    return [
        str(item.get("angle") or "").strip()
        for item in ideas
        if isinstance(item, dict) and str(item.get("angle") or "").strip()
    ]


class HumorCandidate(BaseModel):
    """One device-assigned candidate with explicit Frame-shifting structure."""

    device: ComedyDevice = "deadpan"
    observation: str = ""
    expected_frame: str = ""
    twist: str = ""
    caption: str = ""
    hashtags: list[str] = Field(default_factory=list)
    cta: str = ""
    source_signal_ids: list[str] = Field(default_factory=list)


class HumorCandidateOut(HumorCandidate):
    """Single-device output from one independent parallel diverge call."""

    skip_humor: bool = False
    skip_reason: str = ""


class HumorCandidatesOut(BaseModel):
    """Assembled divergent batch — multiple comedy devices plus an explicit SKIP exit."""

    candidates: list[HumorCandidate] = Field(default_factory=list)
    skip_humor: bool = False
    skip_reason: str = ""


class DraftOut(BaseModel):
    caption: str
    hashtags: list[str] = Field(default_factory=list)
    cta: str = ""
    source_signal_ids: list[str] = Field(default_factory=list)


class ReviewOut(BaseModel):
    passed: bool
    feedback: str = ""
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class ImagePlanPanel(BaseModel):
    """One beat in a multi-panel comic (folded into a single image prompt)."""

    index: int = Field(ge=1, le=4)
    beat: str = Field(min_length=1, max_length=400)


class ImagePlanOut(BaseModel):
    prompt: str
    format: Literal["single", "comic_4panel"] = "single"
    composition: str = ""
    style: str = ""
    avoid: list[str] = Field(default_factory=list)
    panels: list[ImagePlanPanel] = Field(default_factory=list)


class EditOut(BaseModel):
    caption: str
    hashtags: list[str] = Field(default_factory=list)
    cta: str = ""
    need_image: bool = False
    source_signal_ids: list[str] = Field(default_factory=list)
