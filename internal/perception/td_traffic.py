"""Transport Department Special Traffic News parser & fetcher (ADR 0078)."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from internal.perception.safety_gate import evaluate_brand_safety
from schemas.perception import SafetyIncidentDraft, TrendObject

TD_TRAFFIC_URL = "https://resource.data.one.gov.hk/td/tc/specialtrafficnews.xml"
TD_SOURCE = "td_traffic"
USER_AGENT = "unhinted-marketing/0.1 (+td-traffic)"

TD_SIGNAL_TTL = timedelta(hours=4)
TD_INCIDENT_TTL = timedelta(hours=48)


@dataclass(frozen=True)
class _TrafficRule:
    category: str
    entities: tuple[str, ...]
    disruptions: tuple[str, ...]
    title_prefix: str
    mood: str


_TRAFFIC_RULES: tuple[_TrafficRule, ...] = (
    _TrafficRule(
        category="mtr",
        entities=("港鐵",),
        disruptions=("暫停", "受阻", "延誤", "服務調整", "信號故障"),
        title_prefix="港鐵服務受阻",
        mood="全港打工仔迫爆月台、改搭地面交通、趕返工放工崩潰",
    ),
    _TrafficRule(
        category="tunnel",
        entities=("紅磡海底隧道", "紅隧", "東區海底隧道", "東隧", "西區海底隧道", "西隧"),
        disruptions=("全線封閉",),
        title_prefix="過海隧道全線封閉",
        mood="過海交通大塞車、打工仔改乘港鐵或延後出行",
    ),
    _TrafficRule(
        category="expressway",
        entities=("屯門公路", "吐露港公路", "青馬大橋", "龍翔道"),
        disruptions=("全線封閉",),
        title_prefix="主要幹道全線封閉",
        mood="跨區交通癱瘓、車龍嚴重擠塞、返工放工大受影響",
    ),
    _TrafficRule(
        category="ferry_airport",
        entities=("渡輪停航", "機場航班受影響", "停飛"),
        disruptions=(),
        title_prefix="渡輪或機場航班受影響",
        mood="離島及外遊行程受阻、旅客關注改期及最新交通安排",
    ),
)


@dataclass(frozen=True)
class _RawTrafficItem:
    key: str
    title: str
    body: str
    url: str | None


def _child_text(elem: ET.Element, *tags: str) -> str:
    for tag in tags:
        found = elem.find(tag)
        if found is not None and found.text and found.text.strip():
            return found.text.strip()
    return ""


def _extract_message_items(root: ET.Element) -> list[_RawTrafficItem]:
    items: list[_RawTrafficItem] = []
    for msg in root.findall(".//message"):
        body = _child_text(msg, "ChinText", "ChinShort")
        if not body:
            continue
        title = _child_text(msg, "ChinShort") or body[:80]
        key = _child_text(msg, "msgID") or body[:80]
        items.append(_RawTrafficItem(key=key, title=title, body=body, url=TD_TRAFFIC_URL))
    return items


def _extract_rss_items(root: ET.Element) -> list[_RawTrafficItem]:
    items: list[_RawTrafficItem] = []
    for entry in root.findall(".//item"):
        title = _child_text(entry, "title")
        body = _child_text(entry, "description") or title
        if not body:
            continue
        key = _child_text(entry, "guid", "link") or title or body[:80]
        link = _child_text(entry, "link") or TD_TRAFFIC_URL
        items.append(_RawTrafficItem(key=key, title=title or body[:80], body=body, url=link))
    return items


def _extract_xml_items(xml: str) -> list[_RawTrafficItem]:
    if not xml.strip():
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    return _extract_message_items(root) or _extract_rss_items(root)


def _match_traffic_rule(text: str) -> _TrafficRule | None:
    for rule in _TRAFFIC_RULES:
        if not any(entity in text for entity in rule.entities):
            continue
        if not rule.disruptions or any(marker in text for marker in rule.disruptions):
            return rule
    return None


def _digest(value: str, length: int = 16) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:length]


def parse_td_traffic_xml(
    xml: str, now: datetime
) -> tuple[list[TrendObject], list[SafetyIncidentDraft]]:
    """Parse TD Special Traffic News XML with fail-closed safety gate and allowlist."""
    trends: list[TrendObject] = []
    incidents: list[SafetyIncidentDraft] = []
    for item in _extract_xml_items(xml):
        verdict = evaluate_brand_safety(item.title, item.body)
        if verdict.blocked:
            incidents.append(
                SafetyIncidentDraft(
                    incident_key=f"{TD_SOURCE}:{_digest(item.key)}",
                    source=TD_SOURCE,
                    title=item.title[:200],
                    summary=item.body[:500],
                    scope=verdict.scope,
                    expires_at=now + TD_INCIDENT_TTL,
                )
            )
            continue
        rule = _match_traffic_rule(f"{item.title} {item.body}")
        if rule is None:
            continue
        sig_id = f"{TD_SOURCE}:{rule.category}:{_digest(item.key)}"
        trends.append(
            TrendObject(
                signal_id=sig_id,
                source=TD_SOURCE,
                track="breaking",
                status="active",
                title=f"{rule.title_prefix}：{item.title[:120]}",
                fact_summary=item.body[:400],
                implied_public_mood=rule.mood,
                trigger_window="now",
                expires_at=now + TD_SIGNAL_TTL,
                url=item.url,
                state_hash=_digest(f"{sig_id}|{item.body}", length=32),
            )
        )
    return trends, incidents


async def fetch_td_traffic_xml() -> str:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        resp = await client.get(TD_TRAFFIC_URL)
        resp.raise_for_status()
    return resp.text
