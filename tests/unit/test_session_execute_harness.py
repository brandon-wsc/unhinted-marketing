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


@pytest.mark.asyncio
async def test_humor_pipeline_culls_cringe_and_compresses_survivor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "HumorCandidatesOut",
                    {
                        "candidates": [
                            {
                                "device": "deadpan",
                                "observation": "老細話改少少",
                                "expected_frame": "五分鐘搞掂",
                                "twist": "其實要 OT",
                                "caption": "當你以為五分鐘搞掂！其實要 OT 😂",
                                "hashtags": ["#OT"],
                                "cta": "",
                            },
                            {
                                "device": "understatement",
                                "observation": "老細話改少少",
                                "expected_frame": "細改動",
                                "twist": "聽完就知準備 OT",
                                "caption": "老細：「好簡單啫，改少少。」\n聽完就知，準備 OT。",
                                "hashtags": ["#職場生存", "#OT"],
                                "cta": "",
                            },
                            {
                                "device": "straight",
                                "observation": "重複改稿",
                                "expected_frame": "人手改",
                                "twist": "",
                                "caption": "重複改稿最花時間，用自動化工具慳返啲功夫。",
                                "hashtags": ["#自動化"],
                                "cta": "了解更多",
                            },
                        ],
                        "skip_humor": False,
                    },
                )
            ]
        )
    )
    compress = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "DraftOut",
                    {
                        "caption": "老細：「好簡單啫，改少少。」\n聽完就知，準備 OT。",
                        "hashtags": ["#職場生存", "#OT"],
                        "cta": "",
                        "source_signal_ids": [],
                    },
                )
            ]
        )
    )
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps(
        {"voice_pack": {"roast_level": 2}, "user_request": "寫個職場 OT post"},
        ensure_ascii=False,
    )
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "準備 OT" in parsed.caption
    assert parsed.cta == ""
    assert len(sent) == 2
    compress_input = sent[1].user_prompt
    assert "當你以為" not in compress_input
    assert "understatement" in compress_input


@pytest.mark.asyncio
async def test_humor_pipeline_skip_humor_exits_to_straight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "HumorCandidatesOut",
                    {
                        "candidates": [
                            {
                                "device": "deadpan",
                                "observation": "系統維護",
                                "expected_frame": "照常運作",
                                "twist": "硬抽",
                                "caption": "系統維護大家放假。",
                                "hashtags": ["#公告"],
                            },
                            {
                                "device": "straight",
                                "observation": "系統維護",
                                "expected_frame": "通知用戶",
                                "twist": "",
                                "caption": "聽晚十一點至凌晨兩點系統維護，記得提早備份。",
                                "hashtags": ["#系統維護"],
                                "cta": "",
                            },
                        ],
                        "skip_humor": True,
                        "skip_reason": "maintenance notice needs no forced joke",
                    },
                )
            ]
        )
    )
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 2}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "系統維護" in parsed.caption
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_humor_pipeline_all_comedy_culled_falls_back_to_straight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "HumorCandidatesOut",
                    {
                        "candidates": [
                            {
                                "device": "deadpan",
                                "observation": "熄燈",
                                "expected_frame": "起身",
                                "twist": "太遠",
                                "caption": "想像一下唔使落床熄燈！😂",
                                "hashtags": ["#智能家居"],
                            },
                            {
                                "device": "straight",
                                "observation": "熄燈",
                                "expected_frame": "起身",
                                "twist": "",
                                "caption": "裝返個智能燈掣，瞓落床都熄到燈。",
                                "hashtags": ["#智能家居"],
                                "cta": "",
                            },
                        ],
                        "skip_humor": False,
                    },
                )
            ]
        )
    )
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 1}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert parsed.caption == "裝返個智能燈掣，瞓落床都熄到燈。"
    assert len(sent) == 1


def test_brief_out_angle_ideas_populates_offered_angles() -> None:
    from internal.session.io import AngleIdea, BriefOut, offered_angles

    brief = BriefOut(
        angle_ideas=[
            AngleIdea(
                device="deadpan",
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
async def test_humor_pipeline_culls_cringe_and_compresses_survivor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "HumorCandidatesOut",
                    {
                        "candidates": [
                            {
                                "device": "deadpan",
                                "observation": "老細話改少少",
                                "expected_frame": "五分鐘搞掂",
                                "twist": "其實要 OT",
                                "caption": "當你以為五分鐘搞掂！其實要 OT 😂",
                                "hashtags": ["#OT"],
                                "cta": "",
                            },
                            {
                                "device": "understatement",
                                "observation": "老細話改少少",
                                "expected_frame": "細改動",
                                "twist": "聽完就知準備 OT",
                                "caption": "老細：「好簡單啫，改少少。」\n聽完就知，準備 OT。",
                                "hashtags": ["#職場生存", "#OT"],
                                "cta": "",
                            },
                            {
                                "device": "straight",
                                "observation": "重複改稿",
                                "expected_frame": "人手改",
                                "twist": "",
                                "caption": "重複改稿最花時間，用自動化工具慳返啲功夫。",
                                "hashtags": ["#自動化"],
                                "cta": "了解更多",
                            },
                        ],
                        "skip_humor": False,
                    },
                )
            ]
        )
    )
    compress = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "DraftOut",
                    {
                        "caption": "老細：「好簡單啫，改少少。」\n聽完就知，準備 OT。",
                        "hashtags": ["#職場生存", "#OT"],
                        "cta": "",
                        "source_signal_ids": [],
                    },
                )
            ]
        )
    )
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps(
        {"voice_pack": {"roast_level": 2}, "user_request": "寫個職場 OT post"},
        ensure_ascii=False,
    )
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "準備 OT" in parsed.caption
    assert parsed.cta == ""
    assert len(sent) == 2
    compress_input = sent[1].user_prompt
    assert "當你以為" not in compress_input
    assert "understatement" in compress_input


@pytest.mark.asyncio
async def test_humor_pipeline_skip_humor_exits_to_straight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "HumorCandidatesOut",
                    {
                        "candidates": [
                            {
                                "device": "deadpan",
                                "observation": "系統維護",
                                "expected_frame": "照常運作",
                                "twist": "硬抽",
                                "caption": "系統維護大家放假。",
                                "hashtags": ["#公告"],
                            },
                            {
                                "device": "straight",
                                "observation": "系統維護",
                                "expected_frame": "通知用戶",
                                "twist": "",
                                "caption": "聽晚十一點至凌晨兩點系統維護，記得提早備份。",
                                "hashtags": ["#系統維護"],
                                "cta": "",
                            },
                        ],
                        "skip_humor": True,
                        "skip_reason": "maintenance notice needs no forced joke",
                    },
                )
            ]
        )
    )
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 2}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert "系統維護" in parsed.caption
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_humor_pipeline_all_comedy_culled_falls_back_to_straight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from internal.llm import recorder

    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)

    diverge = _ScriptedChat(
        messages=iter(
            [
                out_call(
                    "HumorCandidatesOut",
                    {
                        "candidates": [
                            {
                                "device": "deadpan",
                                "observation": "熄燈",
                                "expected_frame": "起身",
                                "twist": "太遠",
                                "caption": "想像一下唔使落床熄燈！😂",
                                "hashtags": ["#智能家居"],
                            },
                            {
                                "device": "straight",
                                "observation": "熄燈",
                                "expected_frame": "起身",
                                "twist": "",
                                "caption": "裝返個智能燈掣，瞓落床都熄到燈。",
                                "hashtags": ["#智能家居"],
                                "cta": "",
                            },
                        ],
                        "skip_humor": False,
                    },
                )
            ]
        )
    )
    compress = _ScriptedChat(messages=iter([]))
    EH.set_humor_pipeline_overrides(diverge=diverge, compress=compress)
    payload = json.dumps({"voice_pack": {"roast_level": 1}}, ensure_ascii=False)
    parsed = await EH.run_executor_post_agent(payload)
    assert parsed is not None
    assert parsed.caption == "裝返個智能燈掣，瞓落床都熄到燈。"
    assert len(sent) == 1


def test_brief_out_angle_ideas_populates_offered_angles() -> None:
    from internal.session.io import AngleIdea, BriefOut, offered_angles

    brief = BriefOut(
        angle_ideas=[
            AngleIdea(
                device="deadpan",
                observation="聽日 10 號",
                expected_frame="以為掛十號風球",
                twist="只係日曆 10 號",
                angle="重大宣布聽日 10 號（冷面誤導）",
            )
        ]
    ).model_dump()
    assert offered_angles(brief) == ["重大宣布聽日 10 號（冷面誤導）"]
