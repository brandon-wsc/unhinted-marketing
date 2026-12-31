# pyright: reportArgumentType=false, reportInvalidTypeForm=false, reportOptionalMemberAccess=false, reportReturnType=false
"""Session LangGraph nodes with mocked LLM / repos — no live API, no Postgres."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from internal.session import execute_harness as EH
from internal.session import nodes as N
from internal.session import research_harness as RH
from internal.session.context import session_db
from internal.session.io import ReviewOut
from internal.session.state import MODE_CHAT, MODE_PREVIEW
from internal.session.trace import get_node_trace
from tests.unit.session_fakes import fake_signal


@pytest.fixture(autouse=True)
def _clear_harness_model_overrides() -> None:
    RH.set_research_model_override(None)
    EH.set_execute_model_override(None)
    EH.set_edit_model_override(None)
    yield
    RH.set_research_model_override(None)
    EH.set_execute_model_override(None)
    EH.set_edit_model_override(None)


@pytest.fixture
def no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: False)


@pytest.fixture
def mock_db(monkeypatch: pytest.MonkeyPatch):
    """Provide session_db context + stub repo helpers used by DB-backed nodes."""
    db = AsyncMock()
    monkeypatch.setattr(N, "get_signals_by_ids", AsyncMock(return_value=[]))
    return db


def _base_state(**extra):
    state = {
        "mode": MODE_CHAT,
        "messages": [{"role": "user", "content": "幫我做帖"}],
        "company_id": "11111111-1111-1111-1111-111111111111",
        "draft": {},
        "source_signal_ids": [],
    }
    state.update(extra)
    return state


@pytest.mark.asyncio
async def test_fast_rule_checker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "internal.session.semantic_gate.classify_semantic_route",
        lambda _t: "chitchat",
    )
    out = await N.fast_rule_checker(
        _base_state(messages=[{"role": "user", "content": "你好"}])
    )
    assert out["research_rule_pass"] is False
    assert out["research"]["semantic_route"] == "chitchat"
    assert out["confirm_intent"] is False


@pytest.mark.asyncio
async def test_fast_rule_checker_confirm_intercept(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 0062 — PREVIEW confirm-adjacent wording flagged before the agent."""
    monkeypatch.setattr(
        "internal.session.semantic_gate.classify_semantic_route",
        lambda _t: "chitchat",
    )
    out = await N.fast_rule_checker(
        _base_state(
            mode="PREVIEW",
            messages=[{"role": "user", "content": "可以出"}],
        )
    )
    assert out["confirm_intent"] is True
    # Mode-gated: the same wording in CHAT is not an intercept.
    out = await N.fast_rule_checker(
        _base_state(messages=[{"role": "user", "content": "可以出"}])
    )
    assert out["confirm_intent"] is False


@pytest.mark.asyncio
async def test_ack_confirm_never_publishes(no_llm: None) -> None:
    out = await N.ack_confirm(
        _base_state(
            mode=MODE_PREVIEW,
            messages=[{"role": "user", "content": "可以出"}],
        )
    )
    assert out["pending_confirm"] is True
    text = out["messages"][-1]["content"]
    assert "Confirm" in text or "確認" in text or "發佈" in text


@pytest.mark.asyncio
async def test_grounding_check_ok(mock_db, monkeypatch: pytest.MonkeyPatch) -> None:
    sig = fake_signal("sig_a")
    monkeypatch.setattr(N, "get_signals_by_ids", AsyncMock(return_value=[sig]))
    with session_db(mock_db):
        out = await N.grounding_check(_base_state(source_signal_ids=["sig_a"]))
    assert out["grounding_ok"] is True
    assert out["source_signal_ids"] == ["sig_a"]


@pytest.mark.asyncio
async def test_grounding_check_missing_ids(mock_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(N, "get_signals_by_ids", AsyncMock(return_value=[]))
    with session_db(mock_db):
        out = await N.grounding_check(_base_state(source_signal_ids=["missing"]))
    assert out["grounding_ok"] is False
    assert out["source_signal_ids"] == []


@pytest.mark.asyncio
async def test_grounding_check_empty_ids_when_signals_exist(
    mock_db,
) -> None:
    """Empty refs are honest "no market sources used" — not a citation fail."""
    with session_db(mock_db):
        out = await N.grounding_check(_base_state(source_signal_ids=[]))
    assert out["grounding_ok"] is True
    assert out["source_signal_ids"] == []


@pytest.mark.asyncio
async def test_grounding_check_empty_ids_still_catches_invented_product_numbers(
    mock_db,
) -> None:
    with session_db(mock_db):
        out = await N.grounding_check(
            _base_state(
                source_signal_ids=[],
                draft={"caption": "只需 $999 入手燕麥拿鐵"},
                primary_product={
                    "product_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "search_document": "燕麥拿鐵 | DRK-OL-12 | 48",
                },
            )
        )
    assert out["grounding_ok"] is False
    assert "999" in out["reviewer_feedback"]


@pytest.mark.asyncio
async def test_reviewer_fails_when_grounding_bad(no_llm: None) -> None:
    out = await N.reviewer(
        _base_state(
            grounding_ok=False,
            reviewer_feedback="bad cites",
            draft={"caption": "x"},
        )
    )
    assert out["reviewer_passed"] is False
    assert "bad cites" in out["reviewer_feedback"]


@pytest.mark.asyncio
async def test_reviewer_mock_llm_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)

    async def fake_complete_json(**_kwargs):
        return ReviewOut(passed=True, feedback="", confidence=0.9).model_dump_json()

    monkeypatch.setattr(N, "complete_json", fake_complete_json)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            draft={"caption": "ok", "hashtags": [], "cta": ""},
        )
    )
    assert out["reviewer_passed"] is True


@pytest.mark.asyncio
async def test_reviewer_parse_miss_fails_closed(no_llm: None) -> None:
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            draft={"caption": "ok", "hashtags": [], "cta": ""},
        )
    )
    assert out["reviewer_passed"] is False
    assert "JSON" not in out["reviewer_feedback"]
    assert "parse" not in out["reviewer_feedback"].lower()
    assert out["reviewer_feedback"] == N.REVIEWER_PARSE_MISS_FEEDBACK


def _capture_reviewer_llm(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []

    async def fake_complete_json(**kwargs):
        calls.append(kwargs)
        return ReviewOut(passed=True, feedback="", confidence=0.9).model_dump_json()

    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "complete_json", fake_complete_json)
    return calls


@pytest.mark.asyncio
async def test_reviewer_hard_banned_phrase_skips_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            review_attempts=1,
            draft={
                "caption": "幫品牌衝流量，種草破圈",
                "hashtags": ["#曝光"],
                "cta": "留言講吓",
            },
        )
    )
    assert calls == []
    assert out["reviewer_passed"] is False
    assert out["review_attempts"] == 1
    assert set(out) == {"reviewer_passed", "reviewer_feedback", "review_attempts"}
    assert "衝流量" in out["reviewer_feedback"]
    assert "種草" in out["reviewer_feedback"]
    assert "破圈" in out["reviewer_feedback"]
    lowered = out["reviewer_feedback"].lower()
    assert "lint" not in lowered
    assert "reviewer" not in lowered


@pytest.mark.asyncio
async def test_reviewer_company_forbidden_phrase_skips_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            review_attempts=0,
            voice_pack={"forbidden_phrases": ["獨家優惠"]},
            draft={"caption": "今期獨家優惠", "hashtags": [], "cta": "撳 link"},
        )
    )
    assert calls == []
    assert out["reviewer_passed"] is False
    assert out["review_attempts"] == 0
    assert "獨家優惠" in out["reviewer_feedback"]


@pytest.mark.asyncio
async def test_reviewer_bare_traffic_warning_still_calls_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            draft={"caption": "用好多流量先睇到條片", "hashtags": [], "cta": ""},
        )
    )
    assert len(calls) == 1
    payload = json.loads(calls[0]["user"])
    warnings = payload["voice_warnings"]
    assert any(item["term"] == "流量" and item["field"] == "caption" for item in warnings)
    assert out["reviewer_passed"] is True


@pytest.mark.asyncio
async def test_reviewer_crowd_does_not_warn_on_bare_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    await N.reviewer(
        _base_state(
            grounding_ok=True,
            draft={"caption": "出面人流好密", "hashtags": ["#人流量"], "cta": "嚟睇吓"},
        )
    )
    assert len(calls) == 1
    payload = json.loads(calls[0]["user"])
    assert "voice_warnings" not in payload


@pytest.mark.asyncio
async def test_reviewer_boost_traffic_is_one_hard_hit_without_bare_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            draft={"caption": "今次想衝流量", "hashtags": [], "cta": ""},
        )
    )
    assert calls == []
    assert out["reviewer_feedback"].count("衝流量") == 1
    assert "禁用字詞「流量」" not in out["reviewer_feedback"]


@pytest.mark.asyncio
async def test_reviewer_ignores_banned_text_outside_canonical_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            brief={"summary": "種草破圈"},
            draft={
                "caption": "茶餐廳收碟",
                "hashtags": ["#打工仔"],
                "cta": "留言講吓",
                "strategy_thought": "幫品牌衝流量",
                "image_prompt": "種草",
            },
        )
    )
    assert len(calls) == 1
    assert out["reviewer_passed"] is True
    assert "voice_warnings" not in json.loads(calls[0]["user"])


@pytest.mark.asyncio
async def test_reviewer_canonical_surfaces_all_hard_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            draft={
                "caption": "茶餐廳收碟",
                "hashtags": ["#衝流量"],
                "cta": "即刻種草",
            },
        )
    )
    assert calls == []
    assert out["reviewer_passed"] is False
    assert "衝流量" in out["reviewer_feedback"]
    assert "種草" in out["reviewer_feedback"]


@pytest.mark.asyncio
async def test_reviewer_clean_draft_payload_omits_voice_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            voice_pack={"forbidden_phrases": ["獨家優惠"], "roast_level": 1},
            draft={"caption": "茶餐廳收碟", "hashtags": ["#打工仔"], "cta": "留言講吓"},
        )
    )
    assert len(calls) == 1
    payload = json.loads(calls[0]["user"])
    assert "voice_warnings" not in payload
    assert "forbidden_phrases" not in payload["voice_pack"]
    assert payload["voice_pack"]["roast_level"] == 1
    assert "draft" in payload
    assert out["reviewer_passed"] is True
    assert out["review_attempts"] == 0


@pytest.mark.asyncio
async def test_reviewer_includes_active_safety_incidents_in_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    from types import SimpleNamespace

    from internal.session.context import session_db

    fake_incident = SimpleNamespace(
        title="佐敦三級火警",
        summary="現場發生三級火警，消防正全力撲救。",
        scope="territory_wide",
    )
    monkeypatch.setattr(
        N, "list_active_safety_incidents", AsyncMock(return_value=[fake_incident])
    )

    with session_db(AsyncMock()):
        out = await N.reviewer(
            _base_state(
                grounding_ok=True,
                draft={"caption": "茶餐廳收碟", "hashtags": ["#打工仔"], "cta": "留言講吓"},
            )
        )

    assert out["reviewer_passed"] is True
    payload = json.loads(calls[0]["user"])
    assert payload["active_safety_incidents"] == [
        {
            "title": "佐敦三級火警",
            "summary": "現場發生三級火警，消防正全力撲救。",
            "scope": "territory_wide",
        }
    ]


@pytest.mark.asyncio
async def test_executor_image_gen_placeholder_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: False)
    out = await N.executor_image_gen(
        _base_state(thread_id="22222222-2222-2222-2222-222222222222", revision=2)
    )
    assert out["image_url"].startswith("placeholder://")
    assert "r3.png" in out["image_url"]


@pytest.mark.asyncio
async def test_executor_image_gen_errors_when_image_model_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal.llm.router import LlmProviderError

    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "resolve_image_model", lambda: None)
    with pytest.raises(LlmProviderError) as ei:
        await N.executor_image_gen(_base_state(revision=0, image_plan={"prompt": "x"}))
    assert ei.value.kind == "unsupported"
    assert "LLM_IMAGE_MODEL" in ei.value.message


@pytest.mark.asyncio
async def test_executor_image_gen_explicit_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "placeholder")
    out = await N.executor_image_gen(
        _base_state(thread_id="22222222-2222-2222-2222-222222222222", revision=0)
    )
    assert out["image_url"].startswith("placeholder://")


@pytest.mark.asyncio
async def test_executor_image_gen_surfaces_unsupported_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal.llm.router import LlmProviderError

    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "deepseek-v4-flash")

    async def boom(*, prompt: str, size: str = "1024x1024") -> str:
        raise LlmProviderError(
            "Model deepseek-v4-flash cannot generate images (wrong or chat-only model). "
            "Set LLM_IMAGE_MODEL to an image-capable id (e.g. dall-e-3).",
            model="deepseek-v4-flash",
            kind="unsupported",
        )

    monkeypatch.setattr(N, "generate_image", boom)
    with pytest.raises(LlmProviderError) as ei:
        await N.executor_image_gen(
            _base_state(image_plan={"prompt": "HK skyline editorial"})
        )
    assert ei.value.kind == "unsupported"
    assert "deepseek" in ei.value.message.lower()


@pytest.mark.asyncio
async def test_executor_image_gen_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    monkeypatch.setattr(N, "resolve_image_model", lambda: "dall-e-3")
    monkeypatch.setattr(
        N,
        "generate_image",
        AsyncMock(return_value="https://cdn.example/img.png"),
    )
    # ADR 0043 §2 — persist fetches provider refs into the store; mock the
    # boundary so the node test stays hermetic (storage covered in test_media_storage).
    persist = AsyncMock(return_value="sessions/s1/r1-deadbeef.png")
    monkeypatch.setattr(N, "persist_generated_image", persist)
    out = await N.executor_image_gen(
        _base_state(image_plan={"prompt": "bright HK cafe"})
    )
    assert out["image_url"] == "sessions/s1/r1-deadbeef.png"
    persist.assert_awaited_once()
    assert persist.await_args.args[0] == "https://cdn.example/img.png"


@pytest.mark.asyncio
async def test_persist_preview_mints_token() -> None:
    out = await N.persist_preview(_base_state(revision=0))
    assert out["mode"] == MODE_PREVIEW
    assert out["revision"] == 1
    assert len(out["approval_token"]) >= 8


@pytest.mark.asyncio
async def test_review_exhausted_sets_error(no_llm: None) -> None:
    out = N.review_exhausted(
        _base_state(reviewer_feedback="too salesy", review_attempts=2)
    )
    assert "error" in out
    assert "too salesy" in out["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_trace_inactive_by_default(no_llm: None) -> None:
    N.review_exhausted(_base_state(reviewer_feedback="x"))
    assert get_node_trace() == []


@pytest.mark.asyncio
async def test_grounding_rejects_invented_product_price(
    monkeypatch: pytest.MonkeyPatch, mock_db
) -> None:
    monkeypatch.setattr(
        N,
        "get_signals_by_ids",
        AsyncMock(return_value=[fake_signal("sig_a")]),
    )
    with session_db(mock_db):
        out = await N.grounding_check(
            _base_state(
                source_signal_ids=["sig_a"],
                draft={"caption": "只需 $999 入手燕麥拿鐵"},
                primary_product={
                    "product_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "search_document": "燕麥拿鐵 | DRK-OL-12 | 48",
                },
            )
        )
    assert out["grounding_ok"] is False
    assert "999" in out["reviewer_feedback"]


@pytest.mark.asyncio
async def test_reviewer_anti_cringe_skips_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_reviewer_llm(monkeypatch)
    out = await N.reviewer(
        _base_state(
            grounding_ok=True,
            review_attempts=1,
            draft={
                "caption": "老細話改少少（因為每次改少少其實即係由頭做過）",
                "hashtags": ["#OT"],
                "cta": "",
            },
        )
    )
    assert calls == []
    assert out["reviewer_passed"] is False
    assert out["review_attempts"] == 1
    assert "explanation" in out["reviewer_feedback"]


def test_reviewer_payload_strips_angle_ideas_blueprint() -> None:
    state = _base_state(
        draft={"caption": "重大宣布聽日 10 號。", "hashtags": ["#十號"], "cta": ""},
        brief={
            "summary": "冷面誤導互動 post",
            "angles": ["重大宣布聽日 10 號"],
            "angle_ideas": [
                {
                    "device": "sharp_insight",
                    "observation": "聽日係 10 號",
                    "expected_frame": "以為打十號風球",
                    "twist": "其實只係日曆 10 號",
                    "angle": "重大宣布聽日 10 號",
                }
            ],
        },
    )
    payload = N._reviewer_payload(state, {"roast_level": 2}, [], [])
    assert "angle_ideas" not in payload["brief"]
    assert payload["brief"]["summary"] == "冷面誤導互動 post"
    # Original state brief stays untouched.
    assert "angle_ideas" in state["brief"]
