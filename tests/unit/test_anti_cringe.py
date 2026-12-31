"""Deterministic anti-cringe gate unit tests."""

from __future__ import annotations

import pytest

from internal.session.anti_cringe import caption_word_count, scan_anti_cringe


@pytest.mark.parametrize(
    "caption",
    [
        "重大宣布聽日 10 號。",
        "好簡單改少少 即係準備 OT",
        "對好多人嚟講 AI 違反緊自然法則 因為喺佢哋過咗 35 歲先出現",
        "跌咗鎖匙俾女朋友鬧 用 KeylessHK 智能門鎖 指紋一撳就入得",
        "老細：「好簡單啫，改少少。」\n聽完就知，準備 OT。",
    ],
)
def test_golden_positives_pass_30_word_comedy_gate(caption: str) -> None:
    assert caption_word_count(caption) <= 30
    res = scan_anti_cringe({"caption": caption}, device="sharp_insight")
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


def test_30_word_and_2_line_limits_for_comedy_vs_straight() -> None:
    too_many_lines = "第一行\n第二行\n第三行"
    res_lines = scan_anti_cringe({"caption": too_many_lines}, device="sharp_insight")
    assert any(h.kind == "bloat" for h in res_lines.hits)

    over_30_words = (
        "星期一下午三點會議室老細話五分鐘點知我靈魂好有禮貌咁出去唞咗陣飲一啖冷萃佢先坐返低"
    )
    assert caption_word_count(over_30_words) > 30
    res_words = scan_anti_cringe({"caption": over_30_words}, device="sharp_insight")
    assert any(h.kind == "bloat" for h in res_words.hits)

    # Straight formal notice is allowed up to 4 lines / 60 words.
    notice = (
        "【維護通知】\n今晚 02:00–04:00 轉賬服務暫停維護。\n"
        "急住轉錢請於兩點前完成，四點後恢復正常。"
    )
    res_straight = scan_anti_cringe({"caption": notice}, device="straight")
    assert res_straight.passed, res_straight.hits


@pytest.mark.parametrize(
    "device",
    ["blunt_translation", "sharp_insight", "direct_pain_fix", "humble_editor"],
)
def test_comedy_devices_ban_bangs_ellipsis_self_laugh_and_emoji_stack(
    device: str,
) -> None:
    bang = scan_anti_cringe({"caption": "聽完就知準備 OT！"}, device=device)
    assert any(h.kind == "tone_lock" for h in bang.hits)

    ellipsis = scan_anti_cringe({"caption": "冇帶鎖匙係一種……戶外活動"}, device=device)
    assert any(h.kind == "tone_lock" for h in ellipsis.hits)

    laugh = scan_anti_cringe({"caption": "老細話改少少 哈哈"}, device=device)
    assert any(h.kind == "self_laugh" for h in laugh.hits)

    emojis = scan_anti_cringe({"caption": "聽完就知準備 OT 🔥⚡"}, device=device)
    assert any(h.kind == "emoji_spam" for h in emojis.hits)


def test_emoji_spam_caught_on_straight_over_2() -> None:
    res = scan_anti_cringe({"caption": "呢款產品真係好正 🔥🛒✨"}, device="straight")
    assert not res.passed
    assert any(h.kind == "emoji_spam" for h in res.hits)

    ok = scan_anti_cringe({"caption": "今晚早啲收工 ☕️✨"}, device="straight")
    assert ok.passed
