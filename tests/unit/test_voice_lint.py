"""Deterministic draft voice scan — no LLM, no graph."""

from __future__ import annotations

import pytest

from internal.session.voice import scan_draft_voice, voice_lint_feedback, voice_warning_payload


def _fields(result, *, hard: bool) -> list[tuple[str, str, str]]:
    hits = result.hard_hits if hard else result.warnings
    return [(hit.field, hit.phrase, hit.matched_variant) for hit in hits]


def test_hard_terms_match_each_canonical_surface() -> None:
    result = scan_draft_voice(
        {
            "caption": "幫品牌衝流量",
            "hashtags": ["#種草", 12, None],
            "cta": "驚喜登場",
        }
    )
    assert ("caption", "衝流量", "衝流量") in _fields(result, hard=True)
    assert ("hashtags", "種草", "種草") in _fields(result, hard=True)
    assert ("cta", "驚喜登場", "驚喜登場") in _fields(result, hard=True)
    assert result.warnings == ()


def test_simplified_hard_variant_is_hard() -> None:
    result = scan_draft_voice({"caption": "帮品牌冲流量，种草破圈"})
    matched = {hit.matched_variant for hit in result.hard_hits}
    assert "冲流量" in matched
    assert "种草" in matched
    assert result.warnings == ()


def test_simplified_pr_openings_are_hard() -> None:
    result = scan_draft_voice({"caption": "惊喜登场，大家准备好未"})
    phrases = {hit.phrase for hit in result.hard_hits}
    assert "驚喜登場" in phrases
    assert "大家準備好未" in phrases


def test_company_hard_hit_survives_overlap_with_platform_hits() -> None:
    warning_overlap = scan_draft_voice(
        {"caption": "吸粉絲團"},
        company_forbidden=["粉絲團"],
    )
    assert any(hit.source == "company" and hit.phrase == "粉絲團" for hit in warning_overlap.hard_hits)

    hard_overlap = scan_draft_voice(
        {"caption": "種草"},
        company_forbidden=["種"],
    )
    assert any(hit.source == "company" and hit.phrase == "種" for hit in hard_overlap.hard_hits)


def test_company_phrase_is_not_truncated() -> None:
    phrase = "很長嘅品牌禁用句" + "乜" * 90
    prefix_result = scan_draft_voice({"caption": phrase[:40]}, company_forbidden=[phrase])
    assert prefix_result.hard_hits == ()
    exact_result = scan_draft_voice({"caption": phrase}, company_forbidden=[phrase])
    assert len(exact_result.hard_hits) == 1


def test_company_forbidden_phrase_is_hard_and_casefolded() -> None:
    result = scan_draft_voice(
        {"caption": "限時 SALE 開賣"},
        company_forbidden=["  ", "sale", "sale"],
    )
    assert len(result.hard_hits) == 1
    hit = result.hard_hits[0]
    assert hit.source == "company"
    assert hit.phrase == "sale"
    assert hit.field == "caption"
    assert hit.matched_variant.casefold() == "sale"


def test_company_latin_phrase_does_not_match_inside_a_word() -> None:
    wholesale = scan_draft_voice({"caption": "wholesale only"}, company_forbidden=["sale"])
    assert wholesale.hard_hits == ()
    direct = scan_draft_voice({"caption": "sale!"}, company_forbidden=["sale"])
    assert len(direct.hard_hits) == 1


def test_bare_traffic_warns_but_crowd_does_not() -> None:
    warned = scan_draft_voice({"caption": "用好多流量"})
    assert _fields(warned, hard=False) == [("caption", "流量", "流量")]
    shielded = scan_draft_voice(
        {"caption": "人流好密", "hashtags": ["人流量"], "cta": "嚟睇人流"}
    )
    assert shielded.hard_hits == ()
    assert shielded.warnings == ()


def test_specific_hard_hit_suppresses_overlapping_bare_warning() -> None:
    result = scan_draft_voice({"caption": "今次想衝流量"})
    assert [hit.phrase for hit in result.hard_hits] == ["衝流量"]
    assert result.warnings == ()


def test_repeated_hard_hit_still_suppresses_overlapping_warning() -> None:
    result = scan_draft_voice({"caption": "衝流量，衝流量"})
    assert len(result.hard_hits) == 1
    assert result.warnings == ()


def test_noncanonical_and_malformed_fields_are_ignored() -> None:
    result = scan_draft_voice(
        {
            "caption": None,
            "hashtags": "種草",
            "cta": 3,
            "strategy_thought": "衝流量",
            "brief": "種草",
        }
    )
    assert result.hard_hits == ()
    assert result.warnings == ()
    assert scan_draft_voice(None).hard_hits == ()


def test_mainland_luggage_and_capacity_terms_caught() -> None:
    hard = scan_draft_voice({"caption": "個拉桿箱冇得擴容"})
    hard_phrases = {hit.phrase for hit in hard.hard_hits}
    assert "擴容" in hard_phrases
    assert "拉桿箱" in hard_phrases

    warned = scan_draft_voice({"caption": "係個箱裝唔落"})
    assert warned.hard_hits == ()
    assert any(hit.phrase == "個箱" for hit in warned.warnings)


def test_malformed_company_entries_are_safe() -> None:
    result = scan_draft_voice(
        {"caption": "abc!"},
        company_forbidden=["abc", None, 12],
    )
    assert len(result.hard_hits) == 1
    singleton = scan_draft_voice({"caption": "abc!"}, company_forbidden="abc")
    assert len(singleton.hard_hits) == 1


def test_warning_payload_names_matched_variant() -> None:
    result = scan_draft_voice({"caption": "呢啲粉丝好支持"})
    payload = voice_warning_payload(result.warnings)
    assert any(item["term"] == "粉丝" for item in payload)


def test_warning_terms_do_not_hard_fail() -> None:
    result = scan_draft_voice(
        {"caption": "這是我們的沉浸式人設，沒有吸粉。"}
    )
    assert result.hard_hits == ()
    phrases = {hit.phrase for hit in result.warnings}
    assert {"這", "我們", "的", "沉浸式", "人設", "沒有", "吸粉"} <= phrases


def test_feedback_names_terms_and_hides_internal_jargon() -> None:
    result = scan_draft_voice(
        {"caption": "種草", "hashtags": ["#衝流量"]},
        company_forbidden=["獨家"],
    )
    branded = scan_draft_voice({"cta": "獨家"}, company_forbidden=["獨家"])
    text = voice_lint_feedback((*result.hard_hits, *branded.hard_hits))
    assert "種草" in text
    assert "衝流量" in text
    assert "獨家" in text
    assert "caption" in text
    assert "hashtags" in text
    assert "cta" in text
    lowered = text.lower()
    assert "lint" not in lowered
    assert "reviewer" not in lowered


def test_feedback_requires_hits() -> None:
    with pytest.raises(ValueError):
        voice_lint_feedback(())
