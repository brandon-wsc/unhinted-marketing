import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SignalStatus = Literal["potential", "active", "expired"]
SignalTrack = Literal["breaking", "calendar", "rss", "tavily"]
SafetyScope = Literal["localized", "territory_wide"]


class TrendObject(BaseModel):
    signal_id: str
    source: str
    track: SignalTrack
    status: SignalStatus
    title: str
    fact_summary: str
    implied_public_mood: str
    trigger_window: str | None = None
    expires_at: datetime | None = None
    url: str | None = None
    state_hash: str


class SafetyIncidentDraft(BaseModel):
    incident_key: str
    source: str
    title: str
    summary: str
    scope: SafetyScope
    expires_at: datetime


class SignalMetrics(BaseModel):
    rank: int | None = None
    keyword: str | None = None
    published_at: str | None = None


class SignalResponse(BaseModel):
    signal_id: str
    source: str
    title: str
    url: str | None = None
    excerpt: str | None = None
    region: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    status: SignalStatus = "active"
    track: SignalTrack = "rss"
    expires_at: datetime | None = None
    ingested_at: datetime


class TopSignalsResponse(BaseModel):
    region: str
    count: int
    signals: list[SignalResponse]


class RecommendedQuestionItem(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str
    text: str
    rationale: str | None = None
    source_signal_ids: list[str] = Field(default_factory=list)
    persona_slug: str | None = None


class RecommendedQuestionsResponse(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    company_id: uuid.UUID
    questions: list[RecommendedQuestionItem]
    source_signal_ids: list[str]
    generated_at: datetime
    expires_at: datetime
    is_stale: bool = False
    # Present when a run is in-flight or just failed; landing ignores this if a
    # cache row exists (scheduler / CLI refresh). SPA polls GET only on miss.
    run_status: Literal["idle", "running", "failed"] = "idle"


class RecommendedQuestionsGenerating(BaseModel):
    """202 body for the ADR 0018 fill contract — SPA polls GET with backoff."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    company_id: uuid.UUID
    run_id: uuid.UUID | None = None  # null while the fill job is still queued (ADR 0039)
    status: str = "running"  # running | failed (queued or in-flight fills are "running")
    retry_after_seconds: int = 3
