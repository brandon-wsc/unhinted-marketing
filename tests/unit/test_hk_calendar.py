"""Unit tests for HK 1823 holidays, leave-bridging, and lunar/western calendar engine."""

from __future__ import annotations

from datetime import UTC, date, datetime

from internal.perception.hk_calendar import build_calendar_signals

NOW = datetime(2026, 4, 1, 1, 0, tzinfo=UTC)


def test_1823_holiday_lookahead_and_leave_bridging() -> None:
    # 2026-04-07 is Tuesday (Ching Ming / Easter substitute). Taking Monday 2026-04-06
    # bridges Sat 4/4 + Sun 4/5 + Mon 4/6 (leave) + Tue 4/7 (holiday) -> 請 1 放 4.
    holidays_json = {
        "vcalendar": [
            {
                "vevent": [
                    {
                        "dtstart": ["20260407", {"value": "DATE"}],
                        "summary": "清明節翌日",
                    }
                ]
            }
        ]
    }
    trends = build_calendar_signals(holidays_json, date(2026, 4, 1), NOW)
    holiday_trends = [t for t in trends if t.source == "hk_holiday"]
    assert len(holiday_trends) == 1
    assert holiday_trends[0].signal_id == "hk_holiday:2026-04-07"
    assert holiday_trends[0].trigger_window == "T-7d"
    assert "請 1 放 4" in holiday_trends[0].title

    # At T-3d (2026-04-04), window transitions to T-3d and state_hash changes.
    trends_t3 = build_calendar_signals(holidays_json, date(2026, 4, 4), NOW)
    holiday_t3 = next(t for t in trends_t3 if t.source == "hk_holiday")
    assert holiday_t3.trigger_window == "T-3d"
    assert holiday_t3.state_hash != holiday_trends[0].state_hash


def test_lunar_festivals_winter_solstice_mid_autumn_and_nian28() -> None:
    # 2026-12-22 is 冬至
    dec_trends = build_calendar_signals({}, date(2026, 12, 18), NOW)
    assert any("冬至" in t.title for t in dec_trends)

    # 2026-09-25 is 中秋正日 (Lunar 8/15)
    sep_trends = build_calendar_signals({}, date(2026, 9, 20), NOW)
    assert any("中秋正日" in t.title for t in sep_trends)

    # 2026-02-15 is 年廿八 (Lunar 12/28) and 2026-02-16 is 除夕 (Lunar 12/29)
    feb_trends = build_calendar_signals({}, date(2026, 2, 12), NOW)
    titles = [t.title for t in feb_trends]
    assert any("年廿八" in title for title in titles)
    assert any("團年" in title for title in titles)


def test_western_weekday_retail_festivals() -> None:
    may_trends = build_calendar_signals({}, date(2026, 5, 5), NOW)
    assert any("母親節" in t.title for t in may_trends)

    jun_trends = build_calendar_signals({}, date(2026, 6, 16), NOW)
    assert any("父親節" in t.title for t in jun_trends)

    nov_trends = build_calendar_signals({}, date(2026, 11, 22), NOW)
    assert any("Black Friday" in t.title for t in nov_trends)

    nov_2024 = build_calendar_signals({}, date(2024, 11, 22), NOW)
    bf_2024 = [t for t in nov_2024 if "Black Friday" in t.title]
    assert len(bf_2024) == 1
    assert "2024-11-29" in bf_2024[0].title
