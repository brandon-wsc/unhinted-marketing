"""Hong Kong Observatory (HKO) Open Data official signal parsers & fetchers (ADR 0078)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from internal.perception.safety_gate import evaluate_brand_safety
from schemas.perception import SafetyIncidentDraft, TrendObject

if TYPE_CHECKING:
    from collections.abc import Mapping

HKO_API_BASE = "https://data.weather.gov.hk/weatherAPI/opendata/weather.php"
HKO_WARNING_PAGE = "https://www.hko.gov.hk/tc/wxinfo/dailywx/wxwarntoday.htm"
HKO_FORECAST_PAGE = "https://www.hko.gov.hk/tc/wxinfo/currwx/fnd.htm"
USER_AGENT = "unhinted-marketing/0.1 (+hko-official)"

HKO_SOURCE_WARNING = "hko_warning"
HKO_SOURCE_SWT = "hko_swt"
HKO_SOURCE_FORECAST = "hko_forecast"

HKO_WARNING_TTL = timedelta(hours=6)
HKO_SWT_TTL = timedelta(hours=6)
HKO_FORECAST_TTL = timedelta(hours=24)
HKO_INCIDENT_TTL = timedelta(hours=72)

_ACTIVE_WARNING_SPEC: dict[str, tuple[str, str]] = {
    "TC8NE": ("八號東北烈風或暴風信號生效", "打工仔關注落波時間、外賣暫停、留家避風與囤糧"),
    "TC8NW": ("八號西北烈風或暴風信號生效", "打工仔關注落波時間、外賣暫停、留家避風與囤糧"),
    "TC8SE": ("八號東南烈風或暴風信號生效", "打工仔關注落波時間、外賣暫停、留家避風與囤糧"),
    "TC8SW": ("八號西南烈風或暴風信號生效", "打工仔關注落波時間、外賣暫停、留家避風與囤糧"),
    "TC9": ("九號烈風或暴風風力增強信號生效", "全城高度戒備、留家避風、關注停電與窗戶安全"),
    "TC10": ("十號颶風信號生效", "全城極端戒備、留家避風、高度關注安全與善後"),
    "WRAINB": ("黑色暴雨警告信號生效", "全港出行嚴重受阻、關注停課及安全上班安排、鞋襪濕透崩潰"),
}

_SWT_T8_MARKERS: tuple[str, ...] = (
    "考慮改發八號",
    "改發八號",
    "八號烈風",
    "八號暴風",
    "八號信號",
)
_SWT_BLACK_RAIN_MARKERS: tuple[str, ...] = ("黑色暴雨", "黑雨")
_CYCLONE_MARKERS: tuple[str, ...] = ("熱帶氣旋", "颱風")
_GALE_MARKERS: tuple[str, ...] = ("烈風", "暴風", "八號")


def _state_hash(*parts: str) -> str:
    joined = "|".join(parts)
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


def _warning_entry_to_trend(entry: object, now: datetime) -> TrendObject | None:
    if not isinstance(entry, dict):
        return None
    code = str(entry.get("code") or "").strip()
    action = str(entry.get("actionCode") or "").strip().upper()
    spec = _ACTIVE_WARNING_SPEC.get(code)
    if spec is None or action == "CANCEL":
        return None
    title, mood = spec
    update_time = str(entry.get("updateTime") or entry.get("issueTime") or "").strip()
    name = str(entry.get("name") or title).strip()
    fact = f"{name}（更新時間：{update_time}）" if update_time else name
    return TrendObject(
        signal_id=f"{HKO_SOURCE_WARNING}:{code}",
        source=HKO_SOURCE_WARNING,
        track="breaking",
        status="active",
        title=title,
        fact_summary=fact,
        implied_public_mood=mood,
        trigger_window="now",
        expires_at=now + HKO_WARNING_TTL,
        url=HKO_WARNING_PAGE,
        state_hash=_state_hash(code, "active", action),
    )


def parse_hko_warnings(
    warnsum: Mapping[str, object], now: datetime
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    """Parse HKO ``warnsum`` JSON, retaining only T8+ and Black Rain warnings."""
    trends: list[TrendObject] = []
    for entry in warnsum.values():
        trend = _warning_entry_to_trend(entry, now)
        if trend is not None:
            trends.append(trend)
    return trends, []


def _classify_swt_desc(desc: str) -> tuple[str, str, str] | None:
    if any(m in desc for m in _SWT_T8_MARKERS):
        return (
            f"{HKO_SOURCE_SWT}:potential_t8",
            "天文台預告可能改發八號信號",
            "打工仔趕收工買糧、全城緊盯天文台幾點掛波、安排翌日日程",
        )
    if any(m in desc for m in _SWT_BLACK_RAIN_MARKERS):
        return (
            f"{HKO_SOURCE_SWT}:potential_black_rain",
            "天文台特別天氣提示：大暴雨／黑雨風險",
            "關注突發暴雨與水浸、預早安排返放工交通與雨具",
        )
    return None


def _parse_swt_item(
    item: object, now: datetime
) -> tuple[TrendObject | None, SafetyIncidentDraft | None]:
    if not isinstance(item, dict):
        return None, None
    desc = str(item.get("desc") or "").strip()
    if not desc:
        return None, None
    verdict = evaluate_brand_safety(desc)
    if verdict.blocked:
        incident = SafetyIncidentDraft(
            incident_key=f"{HKO_SOURCE_SWT}:{_state_hash(desc)[:16]}",
            source=HKO_SOURCE_SWT,
            title="天文台特別天氣提示（安全警示）",
            summary=desc[:500],
            scope="territory_wide",
            expires_at=now + HKO_INCIDENT_TTL,
        )
        return None, incident
    classified = _classify_swt_desc(desc)
    if classified is None:
        return None, None
    signal_id, title, mood = classified
    trend = TrendObject(
        signal_id=signal_id,
        source=HKO_SOURCE_SWT,
        track="breaking",
        status="potential",
        title=title,
        fact_summary=desc[:400],
        implied_public_mood=mood,
        trigger_window="imminent",
        expires_at=now + HKO_SWT_TTL,
        url=HKO_WARNING_PAGE,
        state_hash=_state_hash(signal_id, "potential"),
    )
    return trend, None


def parse_hko_swt(
    swt: Mapping[str, object], now: datetime
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    """Parse HKO ``swt`` JSON for potential T8 / Black Rain tips and disaster incidents."""
    raw_items = swt.get("swt")
    if not isinstance(raw_items, list):
        return [], []
    trends: list[TrendObject] = []
    incidents: list[SafetyIncidentDraft] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        trend, incident = _parse_swt_item(item, now)
        if incident is not None:
            incidents.append(incident)
        if trend is not None and trend.signal_id not in seen_ids:
            seen_ids.add(trend.signal_id)
            trends.append(trend)
    return trends, incidents


def _forecast_text_blob(fnd: Mapping[str, object]) -> str:
    parts: list[str] = []
    general = str(fnd.get("generalSituation") or "").strip()
    if general:
        parts.append(general)
    days = fnd.get("weatherForecast")
    if isinstance(days, list):
        for day in days:
            if not isinstance(day, dict):
                continue
            parts.append(str(day.get("forecastWeather") or ""))
            parts.append(str(day.get("forecastWind") or ""))
    return " ".join(p for p in parts if p).strip()


def parse_hko_forecast(
    fnd: Mapping[str, object], now: datetime
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    """Scan HKO 9-day forecast for an approaching tropical cyclone with gale/storm winds."""
    blob = _forecast_text_blob(fnd)
    verdict = evaluate_brand_safety(blob)
    if verdict.blocked:
        incident = SafetyIncidentDraft(
            incident_key=f"{HKO_SOURCE_FORECAST}:{_state_hash(blob)[:16]}",
            source=HKO_SOURCE_FORECAST,
            title="天文台九天天氣預報（安全警示）",
            summary=blob[:500],
            scope="territory_wide",
            expires_at=now + HKO_INCIDENT_TTL,
        )
        return [], [incident]
    has_cyclone = any(m in blob for m in _CYCLONE_MARKERS)
    has_gale = any(m in blob for m in _GALE_MARKERS)
    if not (has_cyclone and has_gale):
        return [], []
    summary = str(fnd.get("generalSituation") or blob).strip()[:400]
    trend = TrendObject(
        signal_id=f"{HKO_SOURCE_FORECAST}:tropical_cyclone_9d",
        source=HKO_SOURCE_FORECAST,
        track="breaking",
        status="potential",
        title="未來九日熱帶氣旋逼近香港",
        fact_summary=summary,
        implied_public_mood="市民提早留意打風動向、計劃周末行程與防風準備",
        trigger_window="next_9d",
        expires_at=now + HKO_FORECAST_TTL,
        url=HKO_FORECAST_PAGE,
        state_hash=_state_hash("tropical_cyclone_9d", "potential"),
    )
    return [trend], []


async def _fetch_hko_json(data_type: str) -> dict[str, object]:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        resp = await client.get(HKO_API_BASE, params={"dataType": data_type, "lang": "tc"})
        resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


async def fetch_hko_warnsum() -> dict[str, object]:
    return await _fetch_hko_json("warnsum")


async def fetch_hko_swt() -> dict[str, object]:
    return await _fetch_hko_json("swt")


async def fetch_hko_fnd() -> dict[str, object]:
    return await _fetch_hko_json("fnd")
