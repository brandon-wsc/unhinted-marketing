"""Ingest HK news RSS feeds as signals (ADR 0018 + ADR 0078).

Feeds are public RSS: no API keys. Each feed is isolated — one dead feed
never fails the cycle. Items pass through the deterministic Brand Safety
Gate before entering ``raw_news_events``.
"""

import hashlib
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from internal.llm.ssrf import guarded_request
from internal.memory.repos import upsert_safety_incident, upsert_signal
from internal.perception.safety_gate import evaluate_brand_safety

logger = logging.getLogger(__name__)

USER_AGENT = "unhinted-marketing/0.1 (+rss-ingest)"
MAX_ITEMS_PER_FEED = 30

FEEDS: list[dict[str, str]] = [
    {
        "source": "google_news_hk",
        "url": "https://news.google.com/rss?hl=zh-HK&gl=HK&ceid=HK:zh-Hant",
    },
    {
        "source": "yahoo_news_hk",
        "url": "https://hk.news.yahoo.com/rss/",
    },
]


def _signal_id(source: str, key: str) -> str:
    digest = hashlib.sha256(f"{source}:{key}".encode()).hexdigest()[:16]
    return f"{source}:{digest}"


async def fetch_feed(url: str) -> list[dict]:
    try:
        import feedparser
    except ImportError as exc:
        raise RuntimeError("feedparser is not installed") from exc

    resp = await guarded_request(
        "GET",
        url,
        headers={"User-Agent": USER_AGENT},
        timeout=20.0,
    )
    resp.raise_for_status()

    parsed = feedparser.parse(resp.text)
    return _entries_from_parsed(parsed)


def _entries_from_parsed(parsed: object) -> list[dict]:
    items: list[dict] = []
    for entry in getattr(parsed, "entries", [])[:MAX_ITEMS_PER_FEED]:
        title = (entry.get("title") or "").strip()
        if not title:
            continue
        link = (entry.get("link") or "").strip() or None
        key = entry.get("id") or link or title
        summary = (entry.get("summary") or "").strip()
        items.append(
            {"key": str(key), "title": title, "url": link, "excerpt": summary[:500] or None}
        )
    return items


def parse_feed_xml(xml: str) -> list[dict]:
    """Parse RSS/Atom XML without a network fetch (tests + fetch_feed)."""
    import feedparser

    return _entries_from_parsed(feedparser.parse(xml))


RSS_INCIDENT_TTL = timedelta(hours=48)


async def _ingest_rss_item(
    db: AsyncSession,
    *,
    source: str,
    item: dict,
    now: datetime,
    counts: dict[str, int],
) -> None:
    sig_id = _signal_id(source, item["key"])
    verdict = evaluate_brand_safety(item["title"], item.get("excerpt") or "")
    if verdict.blocked:
        await upsert_safety_incident(
            db,
            incident_key=sig_id,
            source=source,
            title=item["title"][:500],
            summary=(item.get("excerpt") or item["title"])[:500],
            scope=verdict.scope,
            expires_at=now + RSS_INCIDENT_TTL,
        )
        counts["blocked"] += 1
        return
    await upsert_signal(
        db,
        signal_id=sig_id,
        source=source,
        title=item["title"],
        url=item.get("url"),
        excerpt=item.get("excerpt"),
        metrics={"feed": source},
        ingested_at=now,
        status="active",
        track="rss",
    )
    counts[source] += 1


async def _fetch_all_feeds() -> tuple[list[tuple[str, list[dict]]], int]:
    fetched: list[tuple[str, list[dict]]] = []
    errors = 0
    for feed in FEEDS:
        source = feed["source"]
        try:
            items = await fetch_feed(feed["url"])
            fetched.append((source, items))
        # audit-allow(ERR-03): isolate per-feed fetch failures so other RSS feeds still ingest
        except Exception:
            logger.exception("RSS feed fetch failed: %s", source)
            errors += 1
    return fetched, errors


async def ingest_rss_news(db: AsyncSession) -> dict[str, int]:
    """Fetch configured RSS feeds, apply brand-safety gate, and upsert."""
    counts: dict[str, int] = {feed["source"]: 0 for feed in FEEDS}
    counts["blocked"] = 0
    fetched, errors = await _fetch_all_feeds()
    counts["errors"] = errors
    now = datetime.now(UTC)

    for source, items in fetched:
        for item in items:
            await _ingest_rss_item(db, source=source, item=item, now=now, counts=counts)

    await db.commit()
    return counts
