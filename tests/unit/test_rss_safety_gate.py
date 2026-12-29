"""Unit tests for Brand-Safety-gated RSS ingestion (ADR 0078)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from internal.perception import rss_news


@pytest.mark.asyncio
async def test_rss_routes_blocked_items_to_safety_incidents_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals_written: list[dict] = []
    incidents_written: list[dict] = []

    async def fake_upsert_signal(db, **kwargs):
        signals_written.append(kwargs)

    async def fake_upsert_incident(db, **kwargs):
        incidents_written.append(kwargs)

    async def fake_fetch_feed(url: str):
        if "google" in url:
            return [
                {
                    "key": "safe-1",
                    "title": "香港咖啡節周末開鑼",
                    "url": "https://example.com/coffee",
                    "excerpt": "大批市民排隊試飲手沖咖啡",
                },
                {
                    "key": "blocked-1",
                    "title": "大埔公路嚴重車禍司機身亡",
                    "url": "https://example.com/crash",
                    "excerpt": "警方正調查意外成因",
                },
            ]
        return []

    monkeypatch.setattr(rss_news, "fetch_feed", fake_fetch_feed)
    monkeypatch.setattr(rss_news, "upsert_signal", fake_upsert_signal)
    monkeypatch.setattr(rss_news, "upsert_safety_incident", fake_upsert_incident)

    db = AsyncMock()
    counts = await rss_news.ingest_rss_news(db)

    assert counts["google_news_hk"] == 1
    assert counts["blocked"] == 1
    assert counts["errors"] == 0
    assert len(signals_written) == 1
    assert signals_written[0]["title"] == "香港咖啡節周末開鑼"
    assert signals_written[0]["track"] == "rss"
    assert signals_written[0]["status"] == "active"

    assert len(incidents_written) == 1
    assert incidents_written[0]["title"] == "大埔公路嚴重車禍司機身亡"
    assert incidents_written[0]["scope"] == "localized"
    db.commit.assert_awaited_once()
