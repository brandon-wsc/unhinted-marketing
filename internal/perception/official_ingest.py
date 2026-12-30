"""Official HK Signal ingestion orchestrators (ADR 0078)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from internal.memory.repos import (
    expire_missing_official_signals,
    upsert_safety_incident,
    upsert_signal,
)
from internal.perception.hk_calendar import (
    FESTIVAL_SOURCE,
    HOLIDAY_SOURCE,
    build_calendar_signals,
    fetch_1823_holidays_json,
)
from internal.perception.hko import (
    HKO_SOURCE_FORECAST,
    HKO_SOURCE_SWT,
    HKO_SOURCE_WARNING,
    fetch_hko_fnd,
    fetch_hko_swt,
    fetch_hko_warnsum,
    parse_hko_forecast,
    parse_hko_swt,
    parse_hko_warnings,
)
from internal.perception.td_traffic import (
    TD_SOURCE,
    fetch_td_traffic_xml,
    parse_td_traffic_xml,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from schemas.perception import SafetyIncidentDraft, TrendObject

logger = logging.getLogger(__name__)
HK_TZ = ZoneInfo("Asia/Hong_Kong")


async def _upsert_trend(db: AsyncSession, trend: TrendObject, *, now: datetime) -> None:
    await upsert_signal(
        db,
        signal_id=trend.signal_id,
        source=trend.source,
        title=trend.title,
        url=trend.url,
        excerpt=trend.fact_summary[:500],
        metrics={
            "fact_summary": trend.fact_summary,
            "implied_public_mood": trend.implied_public_mood,
            "trigger_window": trend.trigger_window,
        },
        ingested_at=now,
        status=trend.status,
        track=trend.track,
        state_hash=trend.state_hash,
        expires_at=trend.expires_at,
        preserve_ingested_at_if_unchanged=True,
    )


async def _upsert_incident(db: AsyncSession, draft: SafetyIncidentDraft) -> None:
    await upsert_safety_incident(
        db,
        incident_key=draft.incident_key,
        source=draft.source,
        title=draft.title,
        summary=draft.summary,
        scope=draft.scope,
        expires_at=draft.expires_at,
    )


async def _persist_breaking_source(
    db: AsyncSession,
    batch: tuple[str, list[TrendObject], list[SafetyIncidentDraft]],
    *,
    now: datetime,
    counts: dict[str, int],
) -> None:
    source, trends, incidents = batch
    active_ids: set[str] = set()
    for trend in trends:
        await _upsert_trend(db, trend, now=now)
        active_ids.add(trend.signal_id)
        counts[source] += 1
    for incident in incidents:
        await _upsert_incident(db, incident)
        counts["incidents"] += 1
    counts["expired"] += await expire_missing_official_signals(
        db,
        sources=(source,),
        active_signal_ids=active_ids,
        now=now,
    )


async def _fetch_parse_warnsum(
    now: datetime,
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    return parse_hko_warnings(await fetch_hko_warnsum(), now)


async def _fetch_parse_swt(
    now: datetime,
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    return parse_hko_swt(await fetch_hko_swt(), now)


async def _fetch_parse_fnd(
    now: datetime,
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    return parse_hko_forecast(await fetch_hko_fnd(), now)


async def _fetch_parse_td(
    now: datetime,
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    return parse_td_traffic_xml(await fetch_td_traffic_xml(), now)


async def _fetch_breaking_sources(
    now: datetime,
) -> tuple[list[tuple[str, list[TrendObject], list[SafetyIncidentDraft]]], int]:
    sources: tuple[
        tuple[str, Callable[[], Awaitable[tuple[list[TrendObject], list[SafetyIncidentDraft]]]]],
        ...,
    ] = (
        (HKO_SOURCE_WARNING, lambda: _fetch_parse_warnsum(now)),
        (HKO_SOURCE_SWT, lambda: _fetch_parse_swt(now)),
        (HKO_SOURCE_FORECAST, lambda: _fetch_parse_fnd(now)),
        (TD_SOURCE, lambda: _fetch_parse_td(now)),
    )
    fetched: list[tuple[str, list[TrendObject], list[SafetyIncidentDraft]]] = []
    errors = 0
    for source, fetcher in sources:
        try:
            trends, incidents = await fetcher()
            fetched.append((source, trends, incidents))
        # audit-allow(ERR-03): isolate per-source fetch failures so other official feeds still ingest
        except Exception:
            logger.exception("Official breaking source failed: %s", source)
            errors += 1
    return fetched, errors


async def ingest_official_breaking(db: AsyncSession) -> dict[str, int]:
    """Fetch HKO + TD traffic breaking signals with isolated error handling and expiry."""
    now = datetime.now(UTC)
    fetched, errors = await _fetch_breaking_sources(now)
    counts: dict[str, int] = {
        HKO_SOURCE_WARNING: 0,
        HKO_SOURCE_SWT: 0,
        HKO_SOURCE_FORECAST: 0,
        TD_SOURCE: 0,
        "expired": 0,
        "incidents": 0,
        "errors": errors,
    }
    for batch in fetched:
        await _persist_breaking_source(db, batch, now=now, counts=counts)
    await db.commit()
    return counts


async def _fetch_1823_holidays() -> tuple[dict[str, object], bool]:
    try:
        return await fetch_1823_holidays_json(), True
    # audit-allow(ERR-01): 1823 fetch failure falls back to local lunar/western festival rules
    except Exception:
        logger.exception("1823 holidays fetch failed; continuing with local festival rules")
        return {}, False


async def ingest_official_calendar(db: AsyncSession) -> dict[str, int]:
    """Fetch 1823 holidays + compute lunar/western lookahead signals."""
    now = datetime.now(UTC)
    today_hk = now.astimezone(HK_TZ).date()
    holidays_json, holidays_ok = await _fetch_1823_holidays()
    counts: dict[str, int] = {
        HOLIDAY_SOURCE: 0,
        FESTIVAL_SOURCE: 0,
        "expired": 0,
        "errors": 0 if holidays_ok else 1,
    }

    trends = build_calendar_signals(holidays_json, today_hk)
    active_ids: set[str] = set()
    for trend in trends:
        await _upsert_trend(db, trend, now=now)
        active_ids.add(trend.signal_id)
        counts[trend.source] += 1

    expire_sources = (HOLIDAY_SOURCE, FESTIVAL_SOURCE) if holidays_ok else (FESTIVAL_SOURCE,)
    counts["expired"] = await expire_missing_official_signals(
        db,
        sources=expire_sources,
        active_signal_ids=active_ids,
        now=now,
    )
    await db.commit()
    return counts
