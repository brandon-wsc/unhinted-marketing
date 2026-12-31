# pyright: reportInvalidTypeForm=false, reportReturnType=false
"""Execute harness (ADR 0060) — scripted chat models, allowlist, DraftOut/EditOut, recorder.

``bind_tools`` + output-as-tool loop: the model finishes by "calling"
``DraftOut`` / ``EditOut``, so scripted replies emit a tool_call naming
the schema.
"""

from __future__ import annotations

import uuid

import pytest
from langchain_core.messages import AIMessage

from internal.session import execute_harness as EH
from internal.session import harness as H
from tests.unit.lc_fakes import _ScriptedChat, out_call


@pytest.fixture(autouse=True)
def _clear_execute_model_override() -> None:
    EH.set_execute_model_override(None)
    EH.set_humor_pipeline_overrides(diverge=None, compress=None)
    EH.set_edit_model_override(None)
    yield
    EH.set_execute_model_override(None)
    EH.set_humor_pipeline_overrides(diverge=None, compress=None)
    EH.set_edit_model_override(None)


def test_execute_lc_tool_allowlist_excludes_publish() -> None:
    names = {t.name for t in EH.execute_tools()}
    assert names == EH.EXECUTE_TOOL_NAMES
    assert names.isdisjoint(H.PUBLISH_TOOL_NAMES)
    assert "publish_social_post" not in names


@pytest.mark.asyncio
async def test_executor_post_agent_parses_draftout() -> None:
    EH.set_execute_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "DraftOut",
                        {
                            "caption": "Hello HK",
                            "hashtags": ["#HK"],
                            "cta": "了解更多",
                            "source_signal_ids": ["sig_a"],
                        },
                    )
                ]
            )
        )
    )
    parsed = await EH.run_executor_post_agent("draft me")
    assert parsed is not None
    assert parsed.caption == "Hello HK"
    assert parsed.source_signal_ids == ["sig_a"]


@pytest.mark.asyncio
async def test_execute_agent_can_call_query_market_trends() -> None:
    EH.set_execute_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "query_market_trends",
                                "args": {"region": "HK"},
                                "id": "t1",
                            }
                        ],
                    ),
                    out_call("DraftOut", {"caption": "Hello HK"}),
                ]
            )
        )
    )
    parsed = await EH.run_executor_post_agent("draft me")
    assert parsed is not None
    assert parsed.caption == "Hello HK"


@pytest.mark.asyncio
async def test_run_executor_post_records_chat_json(monkeypatch: pytest.MonkeyPatch) -> None:
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)
    EH.set_execute_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "DraftOut",
                        {"caption": "Hello HK", "hashtags": ["#HK"]},
                        usage={"input_tokens": 9, "output_tokens": 8, "total_tokens": 17},
                    )
                ]
            )
        )
    )
    sid = uuid.uuid4()
    with recorder.call_context(
        caller="node:executor_post",
        node="executor_post",
        session_id=str(sid),
    ):
        parsed = await EH.run_executor_post_agent("draft me")
    assert parsed is not None
    assert len(sent) == 1
    rec = sent[0]
    assert rec.kind == "chat_json"
    assert rec.status == "ok"
    assert rec.caller == "node:executor_post"
    assert rec.node == "executor_post"
    assert rec.session_id == sid
    assert rec.user_prompt == "draft me"
    assert rec.system_prompt
    assert rec.response_text
    assert rec.prompt_tokens is not None
    assert rec.completion_tokens is not None


def _cand_chat(payload: dict) -> _ScriptedChat:
    return _ScriptedChat(messages=iter([out_call("HumorCandidateOut", payload)]))


@pytest.mark.asyncio
async def test_humor_pipeline_parallel_diverge_culls_cringe_and_compresses_survivor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = {
        "blunt_translation": _cand_chat(
            {
                "device": "blunt_translation",
                "angle_note": "老細話改少少",
                "caption": "當你以為五分鐘搞掂！其實要 OT 😂",
                "hashtags": ["#OT"],
                "cta": "",
            }
        ),
        "sharp_insight": _cand_chat(
            {
                "device": "sharp_insight",
                "angle_note": "改少少潛台詞",
                "caption": "好簡單改少少 即係準備 OT",
                "hashtags": ["#職場生存", "#OT"],
                "cta": "",
            }
        ),
        "direct_pain_fix": _cand_chat(
            {
                "device": "direct_pain_fix",
                "skip_humor": True,
                "skip_reason": "pure seek-attention post without product",
                "caption": "",
            }
        ),
        "humble_editor": _cand_chat(
            {
                "device": "humble_editor",
                "angle_note": "小編自己都想放工",
                "caption": "老細叫我寫好啲 但我都想放工",
                "hashtags": ["#職場生存"],
                "cta": "",
            }
        ),
        "straight": _cand_chat(
            {
                "device": "straight",
                "angle_note": "重複改稿",
                "caption": "重複改稿最花時間，用自動化工具慳返啲功夫。",
                "hashtags": ["#自動化"],
                "cta": "了解更多",
            }
        ),
    }
    compress = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "DraftOut",
                    {
                        "caption": "好簡單改少少 即係準備 OT",
                        "hashtags": ["#職場生存", "#OT"],
                        "cta": "",
                        "source_signal_ids": [],
                        "selected_device": "sharp_insight",
                    },
                )
            ]
        )
    )
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps(
        {
            "company": {"name": "Unhinted"},
            "image_format": "comic_4panel",
            "signals_trusted": False,
            "voice_pack": {"roast_level": 2},
            "user_request": "寫個職場 OT post",
        },
        ensure_ascii=False,
    )
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "準備 OT" in parsed.caption
    assert parsed.cta == ""
    # 5 independent parallel diverge calls (roast_level=2) + 1 blind compress call
    assert len(sent) == 6
    diverge_prompts = [rec.system_prompt for rec in sent[:5]]
    assert any("`blunt_translation`" in p for p in diverge_prompts)
    assert any("`sharp_insight`" in p for p in diverge_prompts)
    assert any("`direct_pain_fix`" in p for p in diverge_prompts)
    assert any("`humble_editor`" in p for p in diverge_prompts)
    assert any("`straight`" in p for p in diverge_prompts)
    compress_input = json.loads(sent[-1].user_prompt)
    assert compress_input["company"] == {"name": "Unhinted"}
    assert compress_input["image_format"] == "comic_4panel"
    assert compress_input["signals_trusted"] is False
    cand_dump = json.dumps(compress_input["candidates"], ensure_ascii=False)
    assert "當你以為" not in cand_dump
    assert "sharp_insight" in cand_dump
    assert "direct_pain_fix" not in cand_dump
    for item in compress_input["candidates"]:
        assert "angle_note" not in item


@pytest.mark.asyncio
async def test_humor_pipeline_skip_humor_exits_to_straight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = {
        "blunt_translation": _cand_chat(
            {"device": "blunt_translation", "skip_humor": True, "skip_reason": "serious"}
        ),
        "sharp_insight": _cand_chat(
            {"device": "sharp_insight", "skip_humor": True, "skip_reason": "serious"}
        ),
        "direct_pain_fix": _cand_chat(
            {"device": "direct_pain_fix", "skip_humor": True, "skip_reason": "serious"}
        ),
        "humble_editor": _cand_chat(
            {"device": "humble_editor", "skip_humor": True, "skip_reason": "serious"}
        ),
        "straight": _cand_chat(
            {
                "device": "straight",
                "caption": "聽晚十一點至凌晨兩點系統維護，記得提早備份。",
                "hashtags": ["#系統維護"],
                "cta": "",
            }
        ),
    }
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 2}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "系統維護" in parsed.caption
    assert len(sent) == 5


@pytest.mark.asyncio
async def test_humor_pipeline_explicit_serious_notice_bypasses_comedy_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = {
        "straight": _cand_chat(
            {
                "device": "straight",
                "caption": "下月一號起海外簽賬手續費調整至 2.1%，詳情見網站。",
                "hashtags": ["#ClearPayHK"],
                "cta": "",
            }
        ),
    }
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps(
        {
            "voice_pack": {"roast_level": 3},
            "user_request": "出個清楚穩陣、零玩笑嘅正式客戶通知 post。",
        },
        ensure_ascii=False,
    )
    with EH.capture_humor_traces() as traces:
        parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "2.1%" in parsed.caption
    assert len(sent) == 1
    assert traces[-1].outcome == "straight_skip"
    assert traces[-1].selected_device == "straight"


@pytest.mark.asyncio
async def test_humor_pipeline_all_comedy_culled_falls_back_to_straight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = {
        "direct_pain_fix": _cand_chat(
            {
                "device": "direct_pain_fix",
                "caption": "想像一下唔使落床熄燈！😂",
                "hashtags": ["#智能家居"],
            }
        ),
        "humble_editor": _cand_chat(
            {
                "device": "humble_editor",
                "caption": "當你以為起身熄燈好簡單",
                "hashtags": ["#智能家居"],
            }
        ),
        "straight": _cand_chat(
            {
                "device": "straight",
                "caption": "裝返個智能燈掣，瞓落床都熄到燈。",
                "hashtags": ["#智能家居"],
                "cta": "",
            }
        ),
    }
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 1}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert parsed.caption == "裝返個智能燈掣，瞓落床都熄到燈。"
    # roast_level=1 runs 3 independent lanes (direct_pain_fix, humble_editor, straight)
    assert len(sent) == 3


def test_brief_out_angle_ideas_populates_offered_angles() -> None:
    from internal.session.io import AngleIdea, BriefOut, offered_angles

    brief = BriefOut(
        angle_ideas=[
            AngleIdea(
                device="sharp_insight",
                observation="聽日 10 號",
                expected_frame="以為掛十號風球",
                twist="只係日曆 10 號",
                angle="重大宣布聽日 10 號（冷面誤導）",
            )
        ]
    ).model_dump()
    assert offered_angles(brief) == ["重大宣布聽日 10 號（冷面誤導）"]


@pytest.mark.asyncio
async def test_edit_copy_agent_parses_editout() -> None:
    EH.set_edit_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "EditOut",
                        {
                            "caption": "短啲 caption",
                            "hashtags": ["#a"],
                            "cta": "go",
                            "need_image": True,
                            "source_signal_ids": ["sig_a"],
                        },
                    )
                ]
            )
        )
    )
    parsed = await EH.run_edit_copy_agent("shorten")
    assert parsed is not None
    assert parsed.caption == "短啲 caption"
    assert parsed.need_image is True
    assert parsed.source_signal_ids == ["sig_a"]


@pytest.mark.asyncio
async def test_edit_copy_empty_caption_is_parse_miss() -> None:
    """Empty caption trips the validity check — same contract as the PA path."""
    EH.set_edit_model_override(
        _ScriptedChat(
            messages=iter([out_call("EditOut", {"caption": "   ", "hashtags": []})])
        )
    )
    parsed = await EH.run_edit_copy_agent("shorten")
    assert parsed is None


@pytest.mark.asyncio
async def test_run_edit_copy_records_chat_json(monkeypatch: pytest.MonkeyPatch) -> None:
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)
    EH.set_edit_model_override(
        _ScriptedChat(
            messages=iter(
                [
                    out_call(
                        "EditOut",
                        {"caption": "短啲 caption", "need_image": False},
                        usage={"input_tokens": 7, "output_tokens": 6, "total_tokens": 13},
                    )
                ]
            )
        )
    )
    sid = uuid.uuid4()
    with recorder.call_context(
        caller="node:edit_copy",
        node="edit_copy",
        session_id=str(sid),
    ):
        parsed = await EH.run_edit_copy_agent("shorten")
    assert parsed is not None
    assert len(sent) == 1
    rec = sent[0]
    assert rec.kind == "chat_json"
    assert rec.status == "ok"
    assert rec.caller == "node:edit_copy"
    assert rec.node == "edit_copy"
    assert rec.session_id == sid
    assert rec.user_prompt == "shorten"
    assert rec.system_prompt
    assert rec.response_text
    assert rec.prompt_tokens is not None
    assert rec.completion_tokens is not None


@pytest.mark.asyncio
async def test_humor_pipeline_post_compress_gate_rejects_cringe_and_falls_back() -> None:
    import json

    diverge = {
        "blunt_translation": _cand_chat(
            {"device": "blunt_translation", "skip_humor": True, "skip_reason": "skip"}
        ),
        "sharp_insight": _cand_chat(
            {
                "device": "sharp_insight",
                "caption": "好簡單改少少 即係準備 OT",
                "hashtags": ["#OT"],
                "cta": "",
            }
        ),
        "direct_pain_fix": _cand_chat(
            {"device": "direct_pain_fix", "skip_humor": True, "skip_reason": "skip"}
        ),
        "humble_editor": _cand_chat(
            {"device": "humble_editor", "skip_humor": True, "skip_reason": "skip"}
        ),
        "straight": _cand_chat(
            {
                "device": "straight",
                "caption": "改稿太花時間，用工具慳返啲功夫。",
                "hashtags": ["#效率"],
                "cta": "",
            }
        ),
    }
    compress = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "DraftOut",
                    {
                        "caption": "當你以為改少少好快搞掂（因為其實即係由頭做過）",
                        "hashtags": ["#OT"],
                        "cta": "",
                        "selected_device": "sharp_insight",
                    },
                )
            ]
        )
    )
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 2}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert parsed.caption == "好簡單改少少 即係準備 OT"


@pytest.mark.asyncio
async def test_humor_pipeline_post_compress_gate_enforces_30_word_and_tone_lock() -> None:
    import json

    diverge = {
        "blunt_translation": _cand_chat(
            {
                "device": "blunt_translation",
                "caption": "重大宣布聽日 10 號。",
                "hashtags": ["#十號"],
                "cta": "",
            }
        ),
        "sharp_insight": _cand_chat(
            {"device": "sharp_insight", "skip_humor": True, "skip_reason": "skip"}
        ),
        "direct_pain_fix": _cand_chat(
            {"device": "direct_pain_fix", "skip_humor": True, "skip_reason": "skip"}
        ),
        "humble_editor": _cand_chat(
            {"device": "humble_editor", "skip_humor": True, "skip_reason": "skip"}
        ),
        "straight": _cand_chat(
            {"device": "straight", "caption": "聽日十號，記得留意天氣。", "hashtags": ["#天氣"]}
        ),
    }
    compress = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "DraftOut",
                    {
                        "caption": "重大宣布聽日 10 號！😂",
                        "hashtags": ["#十號"],
                        "cta": "",
                        "selected_device": "blunt_translation",
                    },
                )
            ]
        )
    )
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 2}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert parsed.caption == "重大宣布聽日 10 號。"


def test_humor_prompts_share_executor_constraints_and_few_shots() -> None:
    from internal.session import prompts

    for device in (
        "blunt_translation",
        "sharp_insight",
        "direct_pain_fix",
        "humble_editor",
        "straight",
    ):
        prompt = prompts.humor_diverge_prompt(device)
        assert f"`{device}`" in prompt
        for token in (
            "chosen_angle",
            "image_format",
            "comic_4panel",
            "company.name",
            "signals_trusted",
        ):
            assert token in prompt
        assert "Few-shot Examples" in prompt
    for token in ("chosen_angle", "image_format", "comic_4panel", "company.name", "signals_trusted"):
        assert token in prompts.EXECUTOR_POST_COMPRESS
    assert "30 字" in prompts.EXECUTOR_POST_COMPRESS
