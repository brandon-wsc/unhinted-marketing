"""Deterministic anti-cringe gate unit tests."""

from __future__ import annotations

import pytest

from internal.session.anti_cringe import scan_anti_cringe


@pytest.mark.parametrize(
    "caption",
    [
        "重大宣布聽日 10 號。",
        "好多人都無師自通咁理解咗「鋸齒式智能」：\n就係 AI 嘅能力已經夠取代黑人憎嘅同事，但取代唔到自己。",
        "老細：「好簡單啫，改少少。」\n聽完就知，準備 OT。",
        "瞓咗落床先發現廳盞燈未熄。\n望住張被三秒，決定今晚當屋企有鬼算。\n裝返個智能燈掣啦，唔使次次同自己鬥氣。",
        "世界上最遙遠嘅距離，係張床同房門開關嘅距離。\n裝返個智能燈掣啦，唔使次次同自己鬥氣。",
    ],
)
def test_golden_positives_pass_deadpan_gate(caption: str) -> None:
    res = scan_anti_cringe({"caption": caption}, device="deadpan")
    assert res.passed, res.hits


@pytest.mark.parametrize(
    "caption",
    [
        "當你以為準時收工，點知老細又改口。",
        "想像一下返到屋企唔使落床熄燈。",
        "呢個就係點解打工仔都要用自動化工具。",
        "今個月限時 7 折，錯過就冇啦。",
    ],
)
def test_cringe_crutch_phrases_caught(caption: str) -> None:
    res = scan_anti_cringe({"caption": caption})
    assert not res.passed
    assert any(h.kind == "cringe_phrase" for h in res.hits)


def test_parenthetical_joke_explanation_caught() -> None:
    res = scan_anti_cringe(
        {"caption": "老細話改少少（因為每次改少少即係由頭做過）。"}
    )
    assert not res.passed
    assert any(h.kind == "explain_joke" for h in res.hits)


def test_bloat_line_and_char_limits() -> None:
    too_many_lines = "\n".join(f"第 {i} 行" for i in range(6))
    res_lines = scan_anti_cringe({"caption": too_many_lines})
    assert any(h.kind == "bloat" for h in res_lines.hits)

    too_long = "返工" * 100
    res_chars = scan_anti_cringe({"caption": too_long})
    assert any(h.kind == "bloat" for h in res_chars.hits)


def test_deadpan_lock_bans_bangs_self_laugh_and_emoji_stack() -> None:
    bang = scan_anti_cringe({"caption": "聽完就知準備 OT！"}, device="deadpan")
    assert any(h.kind == "deadpan_lock" for h in bang.hits)

    laugh = scan_anti_cringe({"caption": "聽完就知準備 OT 😂"}, device="deadpan")
    assert any(h.kind == "deadpan_lock" for h in laugh.hits)

    emojis = scan_anti_cringe({"caption": "聽完就知準備 OT 🔥⚡"}, device="deadpan")
    assert any(h.kind == "deadpan_lock" for h in emojis.hits)

    # Non-deadpan device is allowed to use an exclamation mark.
    non_deadpan = scan_anti_cringe({"caption": "聽完就知準備 OT！"}, device="absurd_escalation")
    assert non_deadpan.passed
