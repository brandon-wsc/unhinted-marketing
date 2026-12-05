"""Tavily ∪ PostgreSQL ingest — shared by research_ingest and the research agent tool."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.database import open_session
from internal.memory.repos import upsert_signal
from internal.perception.tavily import TavilySearchError, search_tavily
from internal.session.context import get_db_or_none

logger = logging.getLogger(__name__)

MAX_QUERIES = 3
MAX_HITS_PER_QUERY = 5

SearchFn = Callable[..., Awaitable[list[dict[str, Any]]]]
UpsertFn = Callable[..., Awaitable[Any]]


def normalize_tavily_topic(topic: str | None) -> str:
    value = str(topic or "news")
    return value if value in ("general", "news", "finance") else "news"


def normalize_tavily_time_range(time_range: str | None) -> str:
    value = time_range or "week"
    return value if value in ("day", "week", "month", "year") else "week"


def signal_slices(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool return: ids + short fields, never full pages."""
    slices: list[dict[str, Any]] = []
    for item in items:
        metrics = item.get("metrics") or {}
        excerpt = item.get("excerpt")
        if isinstance(excerpt, str) and len(excerpt) > 400:
            excerpt = excerpt[:397] + "…"
        slices.append(
            {
                "signal_id": item.get("signal_id"),
                "title": item.get("title"),
                "excerpt": excerpt,
                "metrics": {"query": metrics.get("query")},
            }
        )
    return slices


async def _collect_tavily_hits(
    capped: list[str],
    search_fn: SearchFn,
    errors: list[str],
    *,
    max_results: int,
    topic_s: str,
    range_s: str,
) -> list[dict[str, Any]]:
    tavily_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for query in capped:
        try:
            batch = await search_fn(
                query,
                max_results=max_results,
                topic=topic_s,
                time_range=range_s,
            )
        except TavilySearchError:
            logger.exception("Tavily search failed for query=%r", query[:80])
            errors.append(query)
            continue
        for item in batch:
            sid = item.get("signal_id")
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            metrics = dict(item.get("metrics") or {})
            metrics["query"] = query[:200]
            tavily_items.append({**item, "metrics": metrics})
    return tavily_items


async def _upsert_tavily_items(
    db: AsyncSession, items: list[dict[str, Any]], upsert_fn: UpsertFn
) -> None:
    for item in items:
        try:
            await upsert_fn(
                db,
                signal_id=item["signal_id"],
                source=item["source"],
                title=item["title"],
                url=item.get("url"),
                excerpt=item.get("excerpt"),
                metrics=item.get("metrics") or {},
            )
        except Exception:
            logger.exception(
                "failed to upsert Tavily signal %s", item.get("signal_id")
            )
            item["metrics"]["upsert_failed"] = True
    await db.flush()


async def _commit_tavily_upserts(
    items: list[dict[str, Any]], upsert_fn: UpsertFn
) -> None:
    bound = get_db_or_none()
    if bound is not None:
        await _upsert_tavily_items(bound, items, upsert_fn)
        return
    try:
        async with open_session() as db:
            await _upsert_tavily_items(db, items, upsert_fn)
            await db.commit()
    except Exception:
        logger.exception("Tavily signal upsert transaction failed")
        for item in items:
            item["metrics"]["upsert_failed"] = True


async def fetch_and_upsert_tavily(
    queries: list[str],
    *,
    topic: str = "news",
    time_range: str = "week",
    max_results: int = MAX_HITS_PER_QUERY,
    search: SearchFn | None = None,
    upsert: UpsertFn | None = None,
    errors: list[str],
) -> list[dict[str, Any]]:
    """Run each atomic query via Tavily and upsert into ``raw_news_events``.

    A failed query is skipped, not faked: ``errors`` collects the query
    strings whose search raised ``TavilySearchError``, so callers can tell
    "no hits" apart from "search failed". An item that fails to upsert is
    still returned — the fetched content stays usable — with
    ``metrics.upsert_failed`` set so it is never mistaken for a stored row.

    ADR 0066 — searches run with no DB session; ``raw_news_events`` upserts
    commit on their own short session (signals are knowledge-plane facts,
    not turn-scoped — they must survive a Discard). A bound ``session_db``
    (tests) is used as-is without committing — the binder owns the txn.
    """
    search_fn = search or search_tavily
    upsert_fn = upsert or upsert_signal
    topic_s = normalize_tavily_topic(topic)
    range_s = normalize_tavily_time_range(time_range)
    capped = [
        q.strip()[:200]
        for q in queries[:MAX_QUERIES]
        if q.strip()
    ]
    tavily_items = await _collect_tavily_hits(
        capped,
        search_fn,
        errors,
        max_results=max_results,
        topic_s=topic_s,
        range_s=range_s,
    )
    if not tavily_items:
        return tavily_items
    await _commit_tavily_upserts(tavily_items, upsert_fn)
    return tavily_items


def signal_row_dicts(signals: list) -> list[dict[str, Any]]:
    """PG signal rows → merge-ready dicts (full metrics, unlike ``signal_slices``)."""
    return [
        {
            "signal_id": s.signal_id,
            "source": s.source,
            "title": s.title,
            "excerpt": s.excerpt,
            "metrics": s.metrics or {},
        }
        for s in signals
    ]


def merge_pg_and_tavily(
    tavily_items: list[dict[str, Any]],
    pg_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Prefer freshly ingested Tavily rows, then fill from PostgreSQL."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in tavily_items:
        sid = item.get("signal_id")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        merged.append(
            {
                "signal_id": sid,
                "source": item["source"],
                "title": item["title"],
                "excerpt": item.get("excerpt"),
                "metrics": item.get("metrics") or {},
            }
        )
    for row in pg_rows:
        sid = row.get("signal_id")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        merged.append(row)
    return merged
