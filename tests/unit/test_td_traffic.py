"""Unit tests for Transport Department Special Traffic News parser (ADR 0078)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime

import pytest

from internal.perception.td_traffic import parse_td_traffic_xml

NOW = datetime(2026, 9, 15, 8, 30, tzinfo=UTC)


def test_drops_routine_roadworks_and_single_lane_closures() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <body>
      <message>
        <msgID>m1</msgID>
        <ChinShort>道路工程</ChinShort>
        <ChinText>因水管爆裂，彌敦道北行慢線現已封閉，駕駛人士只可使用餘下行車線。</ChinText>
      </message>
    </body>"""
    trends, incidents = parse_td_traffic_xml(xml, NOW)
    assert trends == []
    assert incidents == []


def test_keeps_mtr_and_cross_harbour_full_closures() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <body>
      <message>
        <msgID>m-mtr</msgID>
        <ChinShort>港鐵觀塘綫信號故障</ChinShort>
        <ChinText>港鐵觀塘綫因信號故障，列車服務延誤約15分鐘。</ChinText>
      </message>
      <message>
        <msgID>m-tunnel</msgID>
        <ChinShort>紅磡海底隧道全線封閉</ChinShort>
        <ChinText>因突發事故，紅磡海底隧道往港島方向全線封閉。</ChinText>
      </message>
    </body>"""
    trends, incidents = parse_td_traffic_xml(xml, NOW)
    assert incidents == []
    assert len(trends) == 2
    assert {t.source for t in trends} == {"td_traffic"}
    assert all(t.track == "breaking" and t.status == "active" for t in trends)
    assert any("港鐵" in t.title for t in trends)
    assert any("過海隧道" in t.title for t in trends)


def test_fatal_traffic_accident_routes_only_to_safety_incident() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <body>
      <message>
        <msgID>m-fatal</msgID>
        <ChinShort>屯門公路致命交通意外</ChinShort>
        <ChinText>屯門公路往九龍方向發生致命交通意外，全線封閉，一人當場死亡。</ChinText>
      </message>
    </body>"""
    trends, incidents = parse_td_traffic_xml(xml, NOW)
    assert trends == []
    assert len(incidents) == 1
    assert incidents[0].source == "td_traffic"
    assert incidents[0].scope == "localized"


def test_malformed_xml_raises_parse_error_instead_of_empty() -> None:
    with pytest.raises(ET.ParseError):
        parse_td_traffic_xml("<html><body>Under Maintenance</body>", NOW)
