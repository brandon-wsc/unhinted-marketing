"""Unit tests for deterministic HK Brand Safety Gate (ADR 0078)."""

from __future__ import annotations

import pytest

from internal.perception.safety_gate import evaluate_brand_safety


@pytest.mark.parametrize(
    ("title", "expected_scope"),
    [
        ("佐敦華豐大廈發生三級火警", "territory_wide"),
        ("粉嶺貨倉四級火警濃煙密佈", "territory_wide"),
        ("全港多區嚴重水浸交通受阻", "territory_wide"),
        ("山泥傾瀉傷亡事故緊急救援", "territory_wide"),
        ("重大傷亡意外引發社會關注", "territory_wide"),
        ("九龍東全港停電事故", "territory_wide"),
    ],
)
def test_territory_wide_disasters_blocked(title: str, expected_scope: str) -> None:
    verdict = evaluate_brand_safety(title)
    assert verdict.blocked is True
    assert verdict.scope == expected_scope
    assert verdict.reason is not None


@pytest.mark.parametrize(
    "title",
    [
        "屯門公路嚴重車禍司機不治",
        "旺角發生致命交通意外一人身亡",
        "男子墮樓當場死亡",
        "尖沙咀斬人案傷者送院",
        "大埔命案警方拘捕疑犯",
    ],
)
def test_localized_casualties_blocked(title: str) -> None:
    verdict = evaluate_brand_safety(title)
    assert verdict.blocked is True
    assert verdict.scope == "localized"
    assert verdict.reason is not None


def test_text_body_also_triggers_gate() -> None:
    verdict = evaluate_brand_safety("交通消息", "現場發生奪命車禍，警員封路調查")
    assert verdict.blocked is True
    assert verdict.scope == "localized"
    assert verdict.reason == "奪命"


def test_normal_commercial_and_weather_topics_pass() -> None:
    for title in (
        "香港咖啡節周末開鑼",
        "八號東北烈風或暴風信號生效",
        "中秋節維園綵燈會吸引大批市民",
        "港鐵觀塘綫信號故障列車服務受阻",
    ):
        verdict = evaluate_brand_safety(title)
        assert verdict.blocked is False
        assert verdict.reason is None
