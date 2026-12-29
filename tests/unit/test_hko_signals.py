"""Unit tests for HKO official signal parsers and breaking ingest lifecycle (ADR 0078)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from internal.perception import hko, official_ingest

NOW = datetime(2026, 9, 15, 8, 0, tzinfo=UTC)


def test_warnsum_drops_non_holiday_warnings() -> None:
    warnsum = {
        "WTCSGNL": {"code": "TC1", "name": "一號戒備信號", "actionCode": "ISSUE"},
        "WRAIN": {"code": "WRAINA", "name": "黃色暴雨警告信號", "actionCode": "ISSUE"},
        "WCOLD": {"code": "WCOLD", "name": "寒冷天氣警告", "actionCode": "ISSUE"},
        "WHOT": {"code": "WHOT", "name": "酷熱天氣警告", "actionCode": "ISSUE"},
    }
    trends, incidents = hko.parse_hko_warnings(warnsum, NOW)
    assert trends == []
    assert incidents == []

    t3_red = {
        "WTCSGNL": {"code": "TC3", "name": "三號強風信號", "actionCode": "ISSUE"},
        "WRAIN": {"code": "WRAINR", "name": "紅色暴雨警告信號", "actionCode": "ISSUE"},
    }
    trends, incidents = hko.parse_hko_warnings(t3_red, NOW)
    assert trends == []
    assert incidents == []


def test_warnsum_keeps_t8_plus_and_black_rain_and_drops_cancel() -> None:
    warnsum = {
        "WTCSGNL": {
            "code": "TC8NE",
            "name": "八號東北烈風或暴風信號",
            "actionCode": "ISSUE",
            "updateTime": "2026-09-15T16:00:00+08:00",
        },
        "WRAIN": {
            "code": "WRAINB",
            "name": "黑色暴雨警告信號",
            "actionCode": "ISSUE",
            "updateTime": "2026-09-15T16:05:00+08:00",
        },
        "OLD": {
            "code": "TC9",
            "name": "九號烈風或暴風風力增強信號",
            "actionCode": "CANCEL",
        },
    }
    trends, incidents = hko.parse_hko_warnings(warnsum, NOW)
    assert incidents == []
    by_id = {t.signal_id: t for t in trends}
    assert set(by_id) == {"hko_warning:TC8NE", "hko_warning:WRAINB"}
    assert by_id["hko_warning:TC8NE"].status == "active"
    assert by_id["hko_warning:TC8NE"].track == "breaking"
    assert by_id["hko_warning:TC8NE"].implied_public_mood
    assert by_id["hko_warning:WRAINB"].status == "active"


def test_swt_emits_potential_t8_and_routes_disaster_to_safety_incident() -> None:
    swt = {
        "swt": [
            {
                "desc": "天文台會考慮在今日下午四時至六時之間改發八號烈風或暴風信號。",
                "updateTime": "2026-09-15T13:00:00+08:00",
            },
            {
                "desc": "新界北區出現嚴重水浸，市民應留在安全地方。",
                "updateTime": "2026-09-15T13:10:00+08:00",
            },
            {
                "desc": "局部地區驟雨及雷暴。",
                "updateTime": "2026-09-15T13:15:00+08:00",
            },
        ]
    }
    trends, incidents = hko.parse_hko_swt(swt, NOW)
    assert len(trends) == 1
    assert trends[0].signal_id == "hko_swt:potential_t8"
    assert trends[0].status == "potential"
    assert len(incidents) == 1
    assert incidents[0].scope == "territory_wide"


def test_forecast_detects_approaching_tropical_cyclone() -> None:
    fnd = {
        "generalSituation": "位於呂宋以東的熱帶氣旋會在未來兩三日靠近廣東沿岸。",
        "updateTime": "2026-09-15T11:30:00+08:00",
        "weatherForecast": [
            {"forecastDate": "20260918", "forecastWeather": "有狂風大驟雨", "forecastWind": "離岸及高地間中吹烈風"}
        ],
    }
    trends, incidents = hko.parse_hko_forecast(fnd, NOW)
    assert incidents == []
    assert len(trends) == 1
    assert trends[0].signal_id == "hko_forecast:tropical_cyclone_9d"
    assert trends[0].status == "potential"
    assert trends[0].trigger_window == "next_9d"

    calm_fnd = {
        "generalSituation": "高空反氣旋正為華南帶來大致晴朗的天氣。",
        "weatherForecast": [{"forecastWeather": "大致天晴", "forecastWind": "微風2級"}],
    }
    assert hko.parse_hko_forecast(calm_fnd, NOW) == ([], [])


@pytest.mark.asyncio
async def test_ingest_official_breaking_state_diff_and_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upserted: list[dict] = []
    expired_calls: list[dict] = []

    async def fake_upsert(db, **kwargs):
        upserted.append(kwargs)

    async def fake_expire(db, *, sources, active_signal_ids, now):
        expired_calls.append({"sources": tuple(sources), "active": set(active_signal_ids)})
        return 1 if not active_signal_ids else 0

    monkeypatch.setattr(official_ingest, "upsert_signal", fake_upsert)
    monkeypatch.setattr(official_ingest, "expire_missing_official_signals", fake_expire)
    monkeypatch.setattr(
        official_ingest,
        "fetch_hko_warnsum",
        AsyncMock(
            return_value={
                "WTCSGNL": {
                    "code": "TC8NE",
                    "name": "八號東北烈風或暴風信號",
                    "actionCode": "ISSUE",
                    "updateTime": "2026-09-15T16:00:00+08:00",
                }
            }
        ),
    )
    monkeypatch.setattr(official_ingest, "fetch_hko_swt", AsyncMock(return_value={"swt": []}))
    monkeypatch.setattr(official_ingest, "fetch_hko_fnd", AsyncMock(return_value={}))
    monkeypatch.setattr(official_ingest, "fetch_td_traffic_xml", AsyncMock(return_value="<body/>"))

    db = AsyncMock()
    counts = await official_ingest.ingest_official_breaking(db)
    assert counts["hko_warning"] == 1
    assert counts["errors"] == 0
    assert upserted[0]["preserve_ingested_at_if_unchanged"] is True
    assert upserted[0]["state_hash"]
    assert {"sources": ("hko_warning",), "active": {"hko_warning:TC8NE"}} in expired_calls
    assert {"sources": ("hko_swt",), "active": set()} in expired_calls
    db.commit.assert_awaited_once()
