from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, cast

import pytest
from langchain_core.messages import AIMessage

from internal.session import agent as SA
from internal.session import nodes as N
from internal.session import research_harness as RH
from internal.session.graph import build_session_graph
from internal.session.state import MODE_AGENT, MODE_CHAT, MODE_PREVIEW, SessionState
from tests.unit.lc_fakes import _ScriptedChat


@pytest.fixture(autouse=True)
def _clear_agent_model_override() -> Iterator[None]:
    SA.set_agent_model_override(None)
    yield
    SA.set_agent_model_override(None)


def _base_state(**extra: Any) -> SessionState:
    state: dict[str, Any] = {
        "mode": MODE_CHAT,
        "messages": [{"role": "user", "content": "幫我做帖"}],
        "company_id": "11111111-1111-1111-1111-111111111111",
        "draft": {},
        "source_signal_ids": [],
    }
    state.update(extra)
    return cast("SessionState", state)


def _scripted(*msgs: AIMessage | str) -> _ScriptedChat:
    return _ScriptedChat(
        messages=iter([AIMessage(content=m) if isinstance(m, str) else m for m in msgs])
    )


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id}],
    )


def _handoff_call(intent: str) -> AIMessage:
    return _tool_call("handoff", {"intent": intent}, "h1")


def _research_call(focus: str = "") -> AIMessage:
    return _tool_call("research", {"focus": focus}, "r1")


def _submit_angles_call(
    angles: list[str] | None = None,
    summary: str = "s",
) -> AIMessage:
    return _tool_call(
        "submit_angles",
        {"angles": angles if angles is not None else ["角度甲", "角度乙"], "summary": summary},
        "p1",
    )


def _save_draft_call(
    caption: str = "新 caption",
    hashtags: list[str] | None = None,
    cta: str = "x",
    source_signal_ids: list[str] | None = None,
    call_id: str = "d1",
) -> AIMessage:
    return _tool_call(
        "save_draft",
        {
            "caption": caption,
            "hashtags": hashtags if hashtags is not None else ["#香港"],
            "cta": cta,
            "source_signal_ids": source_signal_ids or [],
        },
        call_id,
    )


def _plan_call(prompt: str = "p") -> AIMessage:
    return _tool_call("submit_image_plan", {"format": "single", "prompt": prompt}, "i1")


def _to_preview_call() -> AIMessage:
    return _tool_call("handoff", {"intent": "to_preview"}, "tp1")


@pytest.mark.asyncio
async def test_agent_replies_inline_when_no_handoff(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted("好呀，最近美心個 campaign 幾好笑。"))
    out = await N.session_agent(_base_state())
    assert out["agent_next"] is None
    assert out["mode"] == MODE_CHAT
    assert out["messages"][-1]["content"].startswith("好呀")
    assert "intent" not in out


@pytest.mark.asyncio
async def test_agent_submit_angles_routes_to_angle_gate(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_submit_angles_call(), "俾你揀角度先。"))
    out = await N.session_agent(_base_state())
    assert out["agent_next"] == "angle_gate"
    assert out["intent"] == "start"
    assert out["brief"]["angles"] == ["角度甲", "角度乙"]
    assert out["mode"] == MODE_AGENT
    assert out["messages"][-1]["content"] == "俾你揀角度先。"


@pytest.mark.asyncio
async def test_submit_angles_refuses_when_brief_summary_already_ready() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={"brief": {"summary": "已有 brief"}, "draft": {}, "angle_feedback": None}
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "submit_angles")
    out = await tool.ainvoke({"angles": ["a", "b"], "summary": "new"})
    assert "brief_already_ready" in out
    assert deps.next is None


@pytest.mark.asyncio
async def test_agent_save_draft_routes_to_grounding(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(
        _scripted(
            _save_draft_call(caption="OT 到收工，開一罐頂住先", source_signal_ids=["s1"]),
            "寫緊個稿…",
        )
    )
    out = await N.session_agent(
        _base_state(
            mode=MODE_AGENT,
            chosen_angle="角度甲",
            brief={"angles": ["角度甲", "角度乙"]},
            source_signal_ids=["s1"],
        )
    )
    assert out["agent_next"] == "grounding_check"
    assert out["draft"]["caption"] == "OT 到收工，開一罐頂住先"
    assert out["source_signal_ids"] == ["s1"]
    assert out["chosen_angle"] is None
    assert out["messages"][-1]["content"] == "寫緊個稿…"


@pytest.mark.asyncio
async def test_save_draft_gate_rejects_bloat_then_accepts_react_retry(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    long_caption = "呢句超過三十字嘅測試文案應該要被擋低再叫個模型收緊佢先至可以過關架嘛仲有好多多餘字眼"
    short_caption = "OT 到收工，開一罐頂住先"
    SA.set_agent_model_override(
        _scripted(
            _save_draft_call(caption=long_caption, call_id="d1"),
            _save_draft_call(caption=short_caption, call_id="d2"),
            "幫你收緊咗個稿。",
        )
    )
    tools: list[str] = []
    tok = SA.bind_tool_trace(tools)
    try:
        out = await N.session_agent(
            _base_state(
                mode=MODE_AGENT,
                brief={"summary": "OT 能量飲"},
                company_context={"voice": {"roast_level": 2}},
            )
        )
    finally:
        SA.reset_tool_trace(tok)
    assert out["agent_next"] == "grounding_check"
    assert out["draft"]["caption"] == short_caption
    assert "save_draft_rejected" in tools


@pytest.mark.asyncio
async def test_save_draft_gate_caps_retries() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={"brief": {"summary": "s"}, "voice_pack": {"roast_level": 2}}
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "save_draft")
    long_caption = "呢句超過三十字嘅測試文案應該要被擋低再叫個模型收緊佢先至可以過關架嘛仲有好多多餘字眼"
    for expected_retry in range(1, SA.MAX_DRAFT_GATE_RETRIES + 1):
        res = json.loads(await tool.ainvoke({"caption": long_caption, "hashtags": ["#香港"]}))
        assert res["saved"] is False
        assert res["retry"] == expected_retry
        assert deps.write_out is None
    final_res = json.loads(await tool.ainvoke({"caption": long_caption, "hashtags": ["#香港"]}))
    assert final_res["saved"] is True
    assert deps.write_out is not None


@pytest.mark.asyncio
async def test_save_draft_clears_persona_and_preserves_pending_image() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={
            "draft": {"caption": "old"},
            "user_request": "改短少少",
            "need_image": True,
            "hold_image_park": False,
            "ranked_signals": [{"signal_id": "s_ranked"}],
            "source_signal_ids": [],
        }
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "save_draft")
    res = json.loads(
        await tool.ainvoke(
            {
                "caption": "改短咗嘅新文案",
                "hashtags": ["#香港"],
                "source_signal_ids": ["s_ranked"],
                "need_image": False,
            }
        )
    )
    assert res["saved"] is True
    assert deps.write_out is not None
    assert deps.write_out["source_signal_ids"] == ["s_ranked"]
    assert deps.write_out["need_image"] is True
    assert deps.write_out["chosen_persona"] is None
    assert deps.write_out["chosen_image_format"] is None


@pytest.mark.asyncio
async def test_save_draft_caption_only_edit_keeps_locked_image_park() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={
            "draft": {"caption": "old"},
            "user_request": "改短少少",
            "need_image": False,
            "hold_image_park": True,
            "image_plan": {"format": "single", "prompt": "locked"},
        }
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "save_draft")
    res = json.loads(
        await tool.ainvoke(
            {
                "caption": "改短咗嘅新文案",
                "hashtags": ["#香港"],
                "need_image": False,
            }
        )
    )
    assert res["saved"] is True
    assert deps.write_out is not None
    assert deps.write_out["need_image"] is False


@pytest.mark.asyncio
async def test_agent_continuation_reply_persists_when_parked(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_plan_call(), "整緊個圖 plan…"))
    out = await N.session_agent(
        _base_state(mode=MODE_PREVIEW, draft={"caption": "cap"}, need_image=True)
    )
    assert out["agent_next"] == "executor_image_gen"
    assert out["messages"][-1]["content"] == "整緊個圖 plan…"


@pytest.mark.asyncio
async def test_agent_revise_via_save_draft_routes_to_grounding(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_save_draft_call(caption="改咗 caption"), ""))
    out = await N.session_agent(
        _base_state(mode=MODE_PREVIEW, draft={"caption": "old"})
    )
    assert out["agent_next"] == "grounding_check"
    assert out["draft"]["caption"] == "改咗 caption"
    assert "intent" not in out
    assert "messages" not in out


@pytest.mark.asyncio
async def test_agent_handoff_confirm_routes_to_ack_confirm(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_handoff_call("confirm_intent"), ""))
    out = await N.session_agent(_base_state(mode=MODE_PREVIEW, draft={"caption": "x"}))
    assert out["agent_next"] == "ack_confirm"
    assert out["intent"] == "confirm_intent"


@pytest.mark.asyncio
async def test_agent_research_tool_writes_state_then_submit_angles(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    seen: list[dict] = []

    async def fake_research(payload: dict) -> RH.ResearchToolResult:
        seen.append(payload)
        return RH.ResearchToolResult(
            reply=json.dumps({"queries": ["hk trends"], "signals": []}),
            state_update={
                "research_signals": [{"signal_id": "s1"}],
                "search_query": "hk trends",
                "source_signal_ids": ["s1"],
                "research": {"search_queries": ["hk trends"], "query_source": "llm"},
            },
        )

    monkeypatch.setattr(RH, "run_research_tool", fake_research)
    SA.set_agent_model_override(
        _scripted(
            _research_call("skincare"),
            _submit_angles_call(),
            "搵到料，草擬中。",
        )
    )
    out = await N.session_agent(_base_state(research_rule_pass=True))
    assert seen and seen[0]["focus"] == "skincare"
    assert seen[0]["last_user_message"] == "幫我做帖"
    assert out["agent_next"] == "angle_gate"
    assert out["intent"] == "start"
    assert out["search_query"] == "hk trends"
    assert out["source_signal_ids"] == ["s1"]
    assert out["research"]["query_source"] == "llm"
    assert out["research_signals"] == [{"signal_id": "s1"}]
    assert out["brief"]["angles"]


@pytest.mark.asyncio
async def test_research_tool_fails_closed_when_rule_blocks(monkeypatch) -> None:
    called = False

    async def fake_research(payload: dict) -> RH.ResearchToolResult:
        nonlocal called
        called = True
        return RH.ResearchToolResult(reply="{}")

    monkeypatch.setattr(RH, "run_research_tool", fake_research)
    deps = SA.SessionAgentDeps(research_allowed=False, research_in={"x": 1})
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "research")
    out = json.loads(await tool.ainvoke({"focus": "hk"}))
    assert out == {"error": "research_not_allowed"}
    assert called is False
    assert deps.research_out is None


@pytest.mark.asyncio
async def test_route_after_session_agent_no_marker_goes_end() -> None:
    assert N.route_after_session_agent(_base_state(agent_next=None)) == "__end__"
    assert N.route_after_session_agent(_base_state()) == "__end__"


def test_route_after_session_agent_follows_marker() -> None:
    briefed = _base_state(agent_next="angle_gate", brief={"angles": ["a"]})
    assert N.route_after_session_agent(briefed) == "angle_gate"
    assert N.route_after_session_agent(_base_state(agent_next="grounding_check")) == (
        "grounding_check"
    )
    assert N.route_after_session_agent(_base_state(agent_next="ack_confirm")) == (
        "ack_confirm"
    )


@pytest.mark.asyncio
async def test_save_draft_refuses_unpicked_angles() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={"brief": {"angles": ["a", "b"]}, "chosen_angle": None}
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "save_draft")
    out = await tool.ainvoke({"caption": "x", "hashtags": ["#香港"]})
    assert "unpicked" in out
    assert deps.write_out is None


@pytest.mark.asyncio
async def test_save_draft_allows_zero_angle_brief() -> None:
    deps = SA.SessionAgentDeps(draft_in={"brief": {"angles": []}})
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "save_draft")
    await tool.ainvoke({"caption": "x", "hashtags": ["#香港"]})
    assert deps.write_out is not None
    assert deps.write_out["draft"]["caption"] == "x"


def test_route_after_fast_rules_confirm_intercept() -> None:
    assert N.route_after_fast_rules(_base_state(confirm_intent=True)) == (
        "ack_confirm"
    )
    assert N.route_after_fast_rules(_base_state(confirm_intent=False)) == (
        "thread_recap"
    )
    assert N.route_after_fast_rules(_base_state()) == "thread_recap"


def test_route_after_session_agent_whitelist() -> None:
    for marker in (
        "query_generator",
        "research_ingest",
        "load_context",
        "brainstormer",
        "edit_copy",
        "executor_post",
        "chat",
        "bogus",
    ):
        assert N.route_after_session_agent(_base_state(agent_next=marker)) == "__end__"


@pytest.mark.asyncio
async def test_agent_fallback_reply_without_llm(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: False)
    out = await N.session_agent(_base_state())
    assert out["agent_next"] is None
    assert out["mode"] == MODE_CHAT
    assert out["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_agent_empty_reply_end_uses_idle_fallback(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(""))
    out = await N.session_agent(_base_state())
    assert out["agent_next"] is None
    assert out["mode"] == MODE_CHAT
    assert out["messages"][-1]["content"] == N._idle_agent_reply(chinese=True)


@pytest.mark.asyncio
async def test_parked_turn_reply_persisted_as_assistant_message(monkeypatch) -> None:
    import uuid as uuid_mod
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from internal.session.service.persist import _persist_after_invoke

    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_submit_angles_call(), "俾你揀角度先。"))
    out = await N.session_agent(_base_state())
    assert out["agent_next"] == "angle_gate"
    assert out["messages"][-1]["content"] == "俾你揀角度先。"

    saved: list[tuple[str, str]] = []
    saved_ids: list = []

    async def fake_add(db, *, session_id, role, content, metadata=None, created_at=None):
        saved.append((role, content))
        msg = SimpleNamespace(id=uuid_mod.uuid4(), role=role, content=content)
        saved_ids.append(msg.id)
        return msg

    tracked: list = []
    session = SimpleNamespace(
        id=uuid_mod.uuid4(),
        company_id=uuid_mod.uuid4(),
        user_id=uuid_mod.uuid4(),
        mode=MODE_AGENT,
        status="active",
        state={},
        updated_at=None,
    )
    with (
        patch("internal.memory.repos.add_session_message", fake_add),
        patch("internal.session.events.session_event_bus.publish_many", AsyncMock()),
        patch(
            "internal.session.service.persist.session_leases.verify_active",
            AsyncMock(return_value=True),
        ),
        patch(
            "internal.session.service.persist.session_leases.track_message",
            lambda _sid, mid: tracked.append(mid),
        ),
    ):
        result = await _persist_after_invoke(
            AsyncMock(),
            cast("Any", session),
            user_msg=None,
            message_dicts=[{"role": "user", "content": "幫我做帖"}],
            values=out,
            still_interrupted=True,
            parked_node="angle_gate",
            progress_events=[],
            provider_error=None,
            user_content="幫我做帖",
            pre_state={},
            entry=cast("Any", SimpleNamespace(message_ids=[])),
        )

    assert saved == [("assistant", "俾你揀角度先。")]
    assert [m.content for m in result["assistant_messages"]] == ["俾你揀角度先。"]
    assert tracked == saved_ids
    assert session.state["awaiting_angle_pick"] is True
    resumed = _base_state(
        messages=[{"role": "user", "content": "幫我做帖"}, *out["messages"]]
    )
    assert N._agent_history(resumed)[-1] == {
        "role": "assistant",
        "content": "俾你揀角度先。",
    }


def test_graph_topology() -> None:
    edges = {(e.source, e.target) for e in build_session_graph().get_graph().edges}
    assert ("fast_rule_checker", "ack_confirm") in edges
    assert ("fast_rule_checker", "thread_recap") in edges
    assert ("thread_recap", "session_agent") in edges
    assert ("session_agent", "angle_gate") in edges
    assert ("session_agent", "grounding_check") in edges
    assert ("session_agent", "executor_image_gen") in edges
    assert ("session_agent", "persist_preview") in edges
    assert ("session_agent", "ack_confirm") in edges
    assert ("angle_gate", "session_agent") in edges
    assert ("reviewer", "session_agent") in edges
    assert ("_reviewer_fail_bump", "session_agent") in edges
    assert ("grounding_check", "reviewer") in edges
    assert ("hold_locked_plan", "executor_image_gen") in edges
    assert ("executor_image_gen", "persist_preview") in edges
    assert ("persist_preview", "__end__") in edges
    for gone in (
        ("thread_recap", "route_intent"),
        ("query_generator", "research_ingest"),
        ("load_context", "trend_searcher"),
        ("product_matcher", "brainstormer"),
        ("brainstormer", "angle_gate"),
        ("edit_copy", "grounding_check"),
        ("executor_post", "grounding_check"),
        ("_reviewer_fail_bump", "edit_copy"),
        ("executor_image_plan", "executor_image_gen"),
        ("reviewer", "executor_image_plan"),
        ("session_agent", "chat"),
    ):
        assert gone not in edges


@pytest.mark.asyncio
async def test_agent_submit_image_plan_routes_to_gen_park(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_plan_call("studio shot"), ""))
    out = await N.session_agent(
        _base_state(
            mode=MODE_PREVIEW,
            draft={"caption": "cap"},
            need_image=True,
        )
    )
    assert out["agent_next"] == "executor_image_gen"
    assert out["image_plan"]["prompt"] == "studio shot"


@pytest.mark.asyncio
async def test_agent_to_preview_skips_image(monkeypatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    SA.set_agent_model_override(_scripted(_to_preview_call(), ""))
    out = await N.session_agent(
        _base_state(mode=MODE_PREVIEW, draft={"caption": "cap"}, need_image=True)
    )
    assert out["agent_next"] == "persist_preview"
    assert out["need_image"] is False


@pytest.mark.asyncio
async def test_submit_image_plan_refuses_unreviewed_draft() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={"need_image": True, "draft": {"caption": "old"}},
        write_out={"draft": {"caption": "new"}},
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "submit_image_plan")
    out = await tool.ainvoke({"format": "single", "prompt": "p"})
    assert "draft_changed" in out


@pytest.mark.asyncio
async def test_submit_image_plan_refuses_reviewer_pending() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={
            "draft": {"caption": "x"},
            "need_image": True,
            "reviewer_feedback": "tone too salesy",
            "reviewer_passed": False,
        }
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "submit_image_plan")
    out = await tool.ainvoke({"format": "single", "prompt": "p"})
    assert "reviewer_pending" in out


@pytest.mark.asyncio
async def test_submit_image_plan_requires_need_image_flag() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={"need_image": False, "draft": {"caption": "x"}}
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "submit_image_plan")
    out = await tool.ainvoke({"format": "single", "prompt": "p"})
    assert "no_image_needed" in out


@pytest.mark.asyncio
async def test_to_preview_requires_need_image() -> None:
    deps = SA.SessionAgentDeps(draft_in={"need_image": False})
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "handoff")
    out = await tool.ainvoke({"intent": "to_preview"})
    assert "error" in out
    assert deps.next is None


@pytest.mark.asyncio
async def test_to_preview_refuses_while_image_parked() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={"need_image": True, "hold_image_park": True}
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "handoff")
    out = await tool.ainvoke({"intent": "to_preview"})
    assert "park" in out
    assert deps.next is None


@pytest.mark.asyncio
async def test_to_preview_refuses_reviewer_pending() -> None:
    deps = SA.SessionAgentDeps(
        draft_in={
            "draft": {"caption": "x"},
            "need_image": True,
            "reviewer_feedback": "tone too salesy",
            "reviewer_passed": False,
        }
    )
    tool = next(t for t in SA.session_agent_tools(deps) if t.name == "handoff")
    out = await tool.ainvoke({"intent": "to_preview"})
    assert "reviewer_pending" in out
    assert deps.next is None
