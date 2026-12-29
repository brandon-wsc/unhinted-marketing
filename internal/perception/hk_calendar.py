"""Hong Kong 1823 public holiday + lunar/western festival lookahead engine (ADR 0078)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import httpx
from lunar_python import Solar

from schemas.perception import TrendObject

if TYPE_CHECKING:
    from collections.abc import Mapping

GOVHK_1823_HOLIDAYS_URL = "https://www.1823.gov.hk/common/ical/tc.json"
HOLIDAY_SOURCE = "hk_holiday"
FESTIVAL_SOURCE = "hk_festival"
USER_AGENT = "unhinted-marketing/0.1 (+hk-calendar)"

LOOKAHEAD_DAYS = 7
MAX_BRIDGE_WORKDAYS = 3
MIN_BRIDGE_BREAK_DAYS = 4
HK_TZ = ZoneInfo("Asia/Hong_Kong")


@dataclass(frozen=True)
class _FestivalSpec:
    slug: str
    name: str
    mood: str


@dataclass(frozen=True)
class _LeaveBridge:
    leave_days: int
    total_days_off: int


_FIXED_WESTERN_FESTIVALS: dict[tuple[int, int], _FestivalSpec] = {
    (2, 14): _FestivalSpec("valentines", "情人節", "情侶訂位買花送禮、單身打工仔自嘲與送禮靈感"),
    (9, 1): _FestivalSpec("back_to_school", "開學日", "學生與家長準備開學用品、全港路面交通回歸繁忙"),
    (10, 31): _FestivalSpec("halloween", "萬聖節", "扮鬼扮馬派對、蘭桂坊同主題樂園打卡、節日限定造型"),
    (11, 11): _FestivalSpec("double_11", "雙11", "網購格價掃貨、限時優惠與購物車清倉"),
    (12, 24): _FestivalSpec("christmas_eve", "平安夜", "交換禮物、聖誕大餐訂位、倒數同出街睇燈飾"),
    (12, 31): _FestivalSpec("new_years_eve", "除夕", "年終回顧、除夕倒數派對、迎接新年新目標"),
}

_LUNAR_BY_MONTH_DAY: dict[tuple[int, int], _FestivalSpec] = {
    (12, 28): _FestivalSpec("nian28", "年廿八", "大掃除、執屋洗邋遢、準備辦年貨迎新春"),
    (1, 15): _FestivalSpec("yuanxiao", "元宵節", "賞花燈、食湯圓、中式情人節約會與家庭聚會"),
    (7, 7): _FestivalSpec("qixi", "七夕", "情侶約會、送禮與浪漫話題"),
    (7, 14): _FestivalSpec(
        "yulan",
        "盂蘭節",
        "農曆七月十四盂蘭節，避開輕佻鬼怪抽水，宜以生活貼士或溫和話題為主",
    ),
    (8, 15): _FestivalSpec("mid_autumn", "中秋正日", "一家團圓做節食飯、玩燈籠賞月、月餅送禮最後衝刺"),
}

_LUNAR_EVE_SPEC = _FestivalSpec("lunar_eve", "團年／年三十", "一家人食團年飯、行花市、收爐準備過年")
_WINTER_SOLSTICE_SPEC = _FestivalSpec(
    "winter_solstice", "冬至", "冬大過年、打工仔關注早放做冬、訂盆菜同屋企人食飯"
)
_MOTHERS_DAY_SPEC = _FestivalSpec("mothers_day", "母親節", "訂枱食飯、買花揀禮物孝敬媽媽、家庭聚會")
_FATHERS_DAY_SPEC = _FestivalSpec("fathers_day", "父親節", "揀實用禮物、請爸爸食飯、家庭溫馨話題")
_BLACK_FRIDAY_SPEC = _FestivalSpec("black_friday", "Black Friday", "年度大減價掃貨、海外網購與限時折扣")


def _state_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def _trigger_window(days_until: int) -> str:
    return "T-3d" if days_until <= 3 else "T-7d"


def _parse_ical_date(raw: object) -> date | None:
    text = str(raw[0]) if isinstance(raw, list) and raw else str(raw or "")
    digits = text.strip()[:8]
    if len(digits) != 8 or not digits.isdigit():
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    except ValueError:
        return None


def _iter_1823_events(holidays_json: Mapping[str, object]) -> list[dict[str, object]]:
    cals = holidays_json.get("vcalendar")
    if not isinstance(cals, list):
        return []
    events: list[dict[str, object]] = []
    for cal in cals:
        raw = cal.get("vevent") if isinstance(cal, dict) else None
        if isinstance(raw, list):
            events.extend(ev for ev in raw if isinstance(ev, dict))
    return events


def _extract_1823_holidays(holidays_json: Mapping[str, object]) -> dict[date, str]:
    out: dict[date, str] = {}
    for ev in _iter_1823_events(holidays_json):
        dt = _parse_ical_date(ev.get("dtstart"))
        name = str(ev.get("summary") or "").strip()
        if dt is not None and name:
            out[dt] = name
    return out


def _is_off_day(day: date, holidays: set[date]) -> bool:
    return day.weekday() >= 5 or day in holidays


def _expand_off_block(anchor: date, holidays: set[date]) -> tuple[date, date]:
    start = anchor
    while _is_off_day(start - timedelta(days=1), holidays):
        start -= timedelta(days=1)
    end = anchor
    while _is_off_day(end + timedelta(days=1), holidays):
        end += timedelta(days=1)
    return start, end


def _detect_leave_bridge(holiday: date, holidays: set[date]) -> _LeaveBridge | None:
    block_start, block_end = _expand_off_block(holiday, holidays)
    best: _LeaveBridge | None = None
    for direction in (-1, 1):
        cursor = block_start - timedelta(days=1) if direction < 0 else block_end + timedelta(days=1)
        workdays: set[date] = set()
        for take in range(1, MAX_BRIDGE_WORKDAYS + 1):
            if _is_off_day(cursor, holidays):
                break
            workdays.add(cursor)
            next_day = cursor + timedelta(days=direction)
            if _is_off_day(next_day, holidays):
                merged_start, merged_end = _expand_off_block(holiday, holidays | workdays)
                total = (merged_end - merged_start).days + 1
                if total >= MIN_BRIDGE_BREAK_DAYS and (
                    best is None
                    or take < best.leave_days
                    or (take == best.leave_days and total > best.total_days_off)
                ):
                    best = _LeaveBridge(leave_days=take, total_days_off=total)
            cursor = next_day
    return best


def _holiday_trend(
    day: date, name: str, holidays: set[date], today: date
) -> TrendObject:
    days_until = (day - today).days
    window = _trigger_window(days_until)
    bridge = _detect_leave_bridge(day, holidays)
    if bridge is not None:
        take, total = bridge.leave_days, bridge.total_days_off
        title = f"{name}（{day.isoformat()}，請 {take} 放 {total}）"
        fact = f"香港公眾假期：{name}（{day.isoformat()}），打工仔請 {take} 日假即可連放 {total} 日。"
        mood = f"打工仔部署請 {take} 放 {total} 長假期、規劃快閃旅行、聚餐同消費"
    else:
        title = f"{name}（{day.isoformat()}）"
        fact = f"香港公眾假期：{name}（{day.isoformat()}），距今 {days_until} 日。"
        mood = "打工仔期待假期充電、約朋友聚餐、staycation 或出街消費"
    sig_id = f"{HOLIDAY_SOURCE}:{day.isoformat()}"
    expires_at = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=HK_TZ).astimezone(UTC)
    return TrendObject(
        signal_id=sig_id,
        source=HOLIDAY_SOURCE,
        track="calendar",
        status="active",
        title=title,
        fact_summary=fact,
        implied_public_mood=mood,
        trigger_window=window,
        expires_at=expires_at,
        url=GOVHK_1823_HOLIDAYS_URL,
        state_hash=_state_hash(sig_id, window, title),
    )


def _weekday_western_festival(day: date) -> _FestivalSpec | None:
    if day.month == 5 and day.weekday() == 6 and 8 <= day.day <= 14:
        return _MOTHERS_DAY_SPEC
    if day.month == 6 and day.weekday() == 6 and 15 <= day.day <= 21:
        return _FATHERS_DAY_SPEC
    if day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29:
        return _BLACK_FRIDAY_SPEC
    return None


def _festivals_for_date(day: date) -> list[_FestivalSpec]:
    specs: list[_FestivalSpec] = []
    lunar = Solar.fromYmd(day.year, day.month, day.day).getLunar()
    month_day_spec = _LUNAR_BY_MONTH_DAY.get((lunar.getMonth(), lunar.getDay()))
    if month_day_spec is not None:
        specs.append(month_day_spec)
    if "除夕" in lunar.getFestivals():
        specs.append(_LUNAR_EVE_SPEC)
    if lunar.getJieQi() == "冬至":
        specs.append(_WINTER_SOLSTICE_SPEC)
    fixed = _FIXED_WESTERN_FESTIVALS.get((day.month, day.day))
    if fixed is not None:
        specs.append(fixed)
    weekday_spec = _weekday_western_festival(day)
    if weekday_spec is not None:
        specs.append(weekday_spec)
    return specs


def _festival_trend(day: date, spec: _FestivalSpec, today: date) -> TrendObject:
    days_until = (day - today).days
    window = _trigger_window(days_until)
    sig_id = f"{FESTIVAL_SOURCE}:{spec.slug}:{day.isoformat()}"
    expires_at = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=HK_TZ).astimezone(UTC)
    return TrendObject(
        signal_id=sig_id,
        source=FESTIVAL_SOURCE,
        track="calendar",
        status="active",
        title=f"{spec.name}（{day.isoformat()}）",
        fact_summary=f"即將迎來{spec.name}（{day.isoformat()}，距今 {days_until} 日）。",
        implied_public_mood=spec.mood,
        trigger_window=window,
        expires_at=expires_at,
        url=None,
        state_hash=_state_hash(sig_id, window),
    )


def build_calendar_signals(
    holidays_json: Mapping[str, object], today: date
) -> list[TrendObject]:
    """Compute upcoming HK public holidays (with leave-bridging) and local festivals."""
    trends: list[TrendObject] = []
    holiday_map = _extract_1823_holidays(holidays_json)
    holiday_dates = set(holiday_map)
    for offset in range(LOOKAHEAD_DAYS + 1):
        day = today + timedelta(days=offset)
        holiday_name = holiday_map.get(day)
        if holiday_name is not None:
            trends.append(_holiday_trend(day, holiday_name, holiday_dates, today))
        trends.extend(_festival_trend(day, spec, today) for spec in _festivals_for_date(day))
    return trends


async def fetch_1823_holidays_json() -> dict[str, object]:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        resp = await client.get(GOVHK_1823_HOLIDAYS_URL)
        resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}
