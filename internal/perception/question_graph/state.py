"""State for the recommended-questions worker graph (ADR 0018).

Company-scoped, plain-data only — no checkpointer in v1, but keep the state
serializable so step I/O records stay inspectable.
"""

from __future__ import annotations

from typing import Any, Required, TypedDict


class QuestionGraphState(TypedDict, total=False):
    run_id: Required[str]
    company_id: Required[str]
    trigger: str  # get_miss | refresh | scheduler

    # Preloaded by the runner before invoke
    company_name: str
    company_slug: str
    profile: dict[str, Any]
    voice: dict[str, Any]  # voice_pack output
    audience: list[dict[str, str]]  # audience_catalog rows
    product_names: list[str]  # org catalog product names (fingerprint + prompts)
    recent_texts: list[str]  # question texts served in the dedupe window
    recent_signal_ids: list[str]  # source_signal_ids served in the dedupe window

    # 3-step pipeline data (ADR 0018 + ADR 0078)
    selected: list[dict[str, Any]]  # select_signals survivors (calendar-first)
    matched: list[dict[str, Any]]  # product_match adds matched_products
    questions: list[dict[str, Any]]  # compose_questions output
    used_signal_ids: list[str]  # real refs bound by compose_questions

    quality_flags: list[str]
