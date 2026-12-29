"""State for the recommended-questions worker graph (ADR 0018).

Company-scoped, plain-data only — no checkpointer in v1, but keep the state
serializable so step I/O records stay inspectable.
"""

from __future__ import annotations

from typing import Any, Required, TypedDict


class QuestionGraphState(TypedDict, total=False):
    run_id: Required[str]
    company_id: Required[str]
    trigger: str

    company_name: str
    company_slug: str
    profile: dict[str, Any]
    voice: dict[str, Any]
    audience: list[dict[str, str]]
    product_names: list[str]
    recent_texts: list[str]
    recent_signal_ids: list[str]

    selected: list[dict[str, Any]]
    matched: list[dict[str, Any]]
    questions: list[dict[str, Any]]
    used_signal_ids: list[str]

    quality_flags: list[str]
