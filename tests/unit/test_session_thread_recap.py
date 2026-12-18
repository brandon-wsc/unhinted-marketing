# pyright: reportArgumentType=false
"""thread_recap node (ADR 0057) — deterministic trigger, incremental fold, degrade."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from internal.session import ingest as ingest_mod
from internal.session import nodes as N
from internal.session import research_harness as RH
from internal.session.context import session_db
from internal.session.state import MODE_CHAT


def _msgs(n: int, *, start: int = 0) -> list[dict[str, str]]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i}"}
        for i in range(start, start + n)
    ]


def _state(**extra):
    state = {"mode": MODE_CHAT, "messages": _msgs(1), "draft": {}}
    state.update(extra)
    return state


@pytest.fixture
def llm_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)


@pytest.fixture
def no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: False)


@pytest.mark.asyncio
async def test_recap_noop_under_threshold(llm_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    complete = AsyncMock(side_effect=AssertionError("must not call LLM"))
    monkeypatch.setattr(N, "complete_text", complete)
    out = await N.thread_recap(_state(messages=_msgs(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW - 1)))
    assert out == {}
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_recap_folds_prefix_at_threshold(
    llm_ok: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    async def fake_complete_text(**kwargs):
        captured.update(kwargs)
        return "用戶一路傾緊 Chiikawa 兔糧，跟住想出帖"

    monkeypatch.setattr(N, "complete_text", fake_complete_text)
    msgs = _msgs(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW)
    out = await N.thread_recap(_state(messages=msgs))

    assert captured["system"] == N.prompts.THREAD_RECAP
    payload = json.loads(captured["user"])
    assert payload["prior_summary"] == ""
    assert payload["new_messages"] == msgs[: N.RECAP_MIN_NEW]
    assert out == {
        "thread_summary": "用戶一路傾緊 Chiikawa 兔糧，跟住想出帖",
        "summary_upto": N.RECAP_MIN_NEW,
    }


@pytest.mark.asyncio
async def test_recap_incremental_slice_only(llm_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    async def fake_complete_text(**kwargs):
        captured.update(kwargs)
        return "updated recap"

    monkeypatch.setattr(N, "complete_text", fake_complete_text)
    # RECAP_MIN_NEW msgs already folded; only the newly-aged slice goes in.
    msgs = _msgs(N.RECAP_RAW_TAIL + 2 * N.RECAP_MIN_NEW)
    out = await N.thread_recap(
        _state(messages=msgs, summary_upto=N.RECAP_MIN_NEW, thread_summary="old recap")
    )
    payload = json.loads(captured["user"])
    assert payload["prior_summary"] == "old recap"
    assert payload["new_messages"] == msgs[N.RECAP_MIN_NEW : 2 * N.RECAP_MIN_NEW]
    assert out["summary_upto"] == 2 * N.RECAP_MIN_NEW


@pytest.mark.asyncio
async def test_recap_waits_for_min_new(llm_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    complete = AsyncMock(side_effect=AssertionError("must not call LLM"))
    monkeypatch.setattr(N, "complete_text", complete)
    # Gap since the last fold is 6 < RECAP_MIN_NEW.
    out = await N.thread_recap(
        _state(
            messages=_msgs(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW + 6),
            summary_upto=N.RECAP_MIN_NEW,
            thread_summary="old recap",
        )
    )
    assert out == {}
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_recap_clamps_stale_summary_upto(
    llm_ok: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    complete = AsyncMock(side_effect=AssertionError("must not call LLM"))
    monkeypatch.setattr(N, "complete_text", complete)
    out = await N.thread_recap(_state(messages=_msgs(30), summary_upto=100, thread_summary="old"))
    assert out == {}
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_recap_llm_error_degrades(llm_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(N, "complete_text", AsyncMock(side_effect=RuntimeError("provider down")))
    out = await N.thread_recap(_state(messages=_msgs(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW)))
    assert out == {}


@pytest.mark.asyncio
async def test_recap_no_credentials(no_llm: None, monkeypatch: pytest.MonkeyPatch) -> None:
    complete = AsyncMock(side_effect=AssertionError("must not call LLM"))
    monkeypatch.setattr(N, "complete_text", complete)
    out = await N.thread_recap(_state(messages=_msgs(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW)))
    assert out == {}
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_agent_payload_includes_thread_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    captured: dict = {}

    async def fake_stream(*, user_prompt, session_id, deps, history=(), extra_tools=()):
        captured["user"] = user_prompt
        captured["history"] = list(history)
        return "收到"

    monkeypatch.setattr(N.SA, "stream_session_agent", fake_stream)
    out = await N.session_agent(
        _state(
            research_rule_pass=True,
            thread_summary="之前傾緊 Chiikawa 兔糧",
            messages=[{"role": "user", "content": "頭先嗰個再講多少少"}],
        )
    )
    payload = json.loads(captured["user"])
    assert payload["thread_summary"] == "之前傾緊 Chiikawa 兔糧"
    assert "history" not in payload
    assert captured["history"] == []
    assert out["messages"][-1]["content"] == "收到"


@pytest.mark.asyncio
async def test_research_payload_includes_thread_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0064 — the research tool's query-gen payload carries the recap."""
    captured: dict[str, str] = {}

    async def fake_agent(payload, _deps):
        captured["user"] = payload
        return

    async def _no_pg(*_a, **_k):
        return []

    async def _no_tavily(*_a, **_k):
        return []

    monkeypatch.setattr(RH, "run_query_generator_agent", fake_agent)
    monkeypatch.setattr(RH, "list_top_signals", _no_pg)
    monkeypatch.setattr(ingest_mod, "fetch_and_upsert_tavily", _no_tavily)
    state = _state(
        messages=[
            {"role": "user", "content": "usagi想食嘅兔糧"},
            {"role": "assistant", "content": "你講邊個 Usagi？"},
            {"role": "user", "content": "Chiikawa"},
        ],
        research={"entity_surface": "Chiikawa", "need_facts": True},
        thread_summary="之前研究過兔糧",
    )
    with session_db(AsyncMock()):
        await RH.run_research_tool(N._research_in_payload(state, "Chiikawa"))
    payload = json.loads(captured["user"])
    assert payload["thread_summary"] == "之前研究過兔糧"


def test_recap_constants() -> None:
    assert N.RECAP_RAW_TAIL == 24
    assert N.RECAP_MIN_NEW == 12
    assert N.RECAP_MAX_FOLD == 60
    assert N.RECAP_MSG_CHARS == 1200


def test_thread_recap_tier_is_medium() -> None:
    from internal.llm.router import ModelTier
    from internal.session.tiers import NODE_MODEL_TIERS

    assert NODE_MODEL_TIERS["thread_recap"] is ModelTier.MEDIUM
    assert NODE_MODEL_TIERS["session_agent"] is ModelTier.CHEAP


def test_live_window_is_unsummarized_tail() -> None:
    msgs = _msgs(N.RECAP_RAW_TAIL + 12)
    state = _state(messages=msgs, summary_upto=8)
    assert N._live_messages(state) == msgs[8:]
    assert N._live_thread(state) == [
        {"role": m["role"], "content": m["content"]} for m in msgs[8:]
    ]


def test_live_window_clamps_stale_summary_upto() -> None:
    msgs = _msgs(N.RECAP_RAW_TAIL + 12)
    # summary_upto beyond the transcript clamps to prefix_len (len - raw tail).
    state = _state(messages=msgs, summary_upto=100)
    assert N._live_messages(state) == msgs[len(msgs) - N.RECAP_RAW_TAIL :]


def test_live_window_without_summary_is_whole_transcript() -> None:
    msgs = _msgs(10)
    assert N._live_messages(_state(messages=msgs)) == msgs


def test_live_window_capped_when_recap_keeps_failing() -> None:
    msgs = _msgs(60)
    cap = N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW - 1
    assert cap == 35
    assert N._live_messages(_state(messages=msgs)) == msgs[-cap:]


def test_to_lc_history_maps_roles() -> None:
    from internal.session.harness import to_lc_history

    out = to_lc_history(
        [
            {"role": "user", "content": "問"},
            {"role": "assistant", "content": "答"},
        ]
    )
    assert [type(m) for m in out] == [HumanMessage, AIMessage]
    assert [m.content for m in out] == ["問", "答"]


def test_to_lc_history_strips_and_caps_content() -> None:
    from internal.session.harness import HISTORY_MSG_CHARS, to_lc_history

    out = to_lc_history(
        [
            {"role": "user", "content": "  " + "x" * (HISTORY_MSG_CHARS + 10) + "  "},
            {"role": "assistant", "content": "  short  "},
        ]
    )
    assert len(out) == 2
    assert len(out[0].content) == HISTORY_MSG_CHARS
    assert out[1].content == "short"
    assert to_lc_history([{"role": "user", "content": "abcdef"}], char_cap=3)[0].content == "abc"


def test_to_lc_history_drops_leading_assistant_rows() -> None:
    from internal.session.harness import to_lc_history

    out = to_lc_history(
        [
            {"role": "assistant", "content": "older answer"},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ]
    )
    assert [type(m) for m in out] == [HumanMessage, AIMessage]
    assert [m.content for m in out] == ["q", "a"]
    assert to_lc_history([{"role": "assistant", "content": "only"}]) == []


def test_to_lc_history_coalesces_adjacent_same_role() -> None:
    from internal.session.harness import to_lc_history

    out = to_lc_history(
        [
            {"role": "user", "content": "one"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "reply"},
            {"role": "assistant", "content": "more"},
            {"role": "user", "content": "three"},
        ]
    )
    assert [type(m) for m in out] == [HumanMessage, AIMessage, HumanMessage]
    assert [m.content for m in out] == ["one\n\ntwo", "reply\n\nmore", "three"]


def test_to_lc_history_skips_empty_and_other_roles() -> None:
    from internal.session.harness import to_lc_history

    out = to_lc_history(
        [
            {"role": "system", "content": "sys"},
            {"role": "tool", "content": "tool out"},
            {"role": "user", "content": "   "},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": "ok"},
        ]
    )
    assert [type(m) for m in out] == [HumanMessage, AIMessage]
    assert [m.content for m in out] == ["q", "ok"]
    assert to_lc_history([]) == []


def test_agent_history_filters_live_tail() -> None:
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "assistant", "content": "   "},
        {"role": "tool", "content": "tool out"},
    ]
    assert N._agent_history(_state(messages=msgs)) == [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
    ]


def test_agent_history_drops_trailing_current_user() -> None:
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "current ask"},
    ]
    assert N._agent_history(_state(messages=msgs)) == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
    ]


def test_agent_history_uses_summarized_tail() -> None:
    msgs = _msgs(N.RECAP_RAW_TAIL + 12)
    msgs.append({"role": "user", "content": "current ask"})
    expected = msgs[8:-1]
    assert N._agent_history(_state(messages=msgs, summary_upto=8)) == expected


@pytest.mark.asyncio
async def test_session_agent_history_is_live_tail_minus_current_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    captured: dict = {}

    async def fake_stream(*, user_prompt, session_id, deps, history=(), extra_tools=()):
        captured["user"] = user_prompt
        captured["history"] = list(history)
        return "收到"

    monkeypatch.setattr(N.SA, "stream_session_agent", fake_stream)
    msgs = [*_msgs(14), {"role": "user", "content": "current ask"}]
    await N.session_agent(_state(research_rule_pass=True, messages=msgs))
    payload = json.loads(captured["user"])
    assert "history" not in payload
    assert payload["latest"] == "current ask"
    assert captured["history"] == msgs[:-1]


@pytest.mark.asyncio
async def test_session_agent_history_skips_summarized_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(N, "has_llm_credentials", lambda: True)
    captured: dict = {}

    async def fake_stream(*, user_prompt, session_id, deps, history=(), extra_tools=()):
        captured["user"] = user_prompt
        captured["history"] = list(history)
        return "收到"

    monkeypatch.setattr(N.SA, "stream_session_agent", fake_stream)
    msgs = _msgs(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW + 4)
    msgs.append({"role": "user", "content": "current ask"})
    await N.session_agent(_state(messages=msgs, summary_upto=8))
    payload = json.loads(captured["user"])
    assert "history" not in payload
    assert captured["history"] == msgs[8:-1]


@pytest.mark.asyncio
async def test_research_fallback_hint_stays_last_six(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0064 — the fallback hint joins prior user turns from the last-6 window."""
    captured: dict[str, str] = {}

    def fake_fallback(entity, user, *, max_len: int = 160):
        captured["entity"] = entity
        captured["hint"] = user
        return ["q-fallback"]

    async def _no_agent(payload, _deps):
        return None

    async def _no_pg(*_a, **_k):
        return []

    async def _no_tavily(*_a, **_k):
        return []

    monkeypatch.setattr(RH, "fallback_search_queries", fake_fallback)
    monkeypatch.setattr(RH, "run_query_generator_agent", _no_agent)
    monkeypatch.setattr(RH, "list_top_signals", _no_pg)
    monkeypatch.setattr(ingest_mod, "fetch_and_upsert_tavily", _no_tavily)
    msgs = [
        {"role": "user", "content": "oldest-topic-xyzzy"},
        {"role": "assistant", "content": "ans-0"},
        *_msgs(6, start=10),
    ]
    state = _state(
        messages=msgs,
        research={"entity_surface": "Chiikawa", "need_facts": True},
    )
    with session_db(AsyncMock()):
        result = await RH.run_research_tool(
            N._research_in_payload(state, "Chiikawa")
        )
    assert (result.state_update or {})["research"]["query_source"] == (
        RH.QUERY_SOURCE_FALLBACK
    )
    assert captured["entity"] == "Chiikawa"
    assert "oldest-topic-xyzzy" not in captured["hint"]
    assert "msg-10" in captured["hint"]


@pytest.mark.asyncio
async def test_recap_first_fold_capped(llm_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    async def fake_complete_text(**kwargs):
        captured.update(kwargs)
        return "recap"

    monkeypatch.setattr(N, "complete_text", fake_complete_text)
    msgs = _msgs(100)
    out = await N.thread_recap(_state(messages=msgs))
    payload = json.loads(captured["user"])
    prefix_len = len(msgs) - N.RECAP_RAW_TAIL
    assert payload["new_messages"] == msgs[prefix_len - N.RECAP_MAX_FOLD : prefix_len]
    assert out["summary_upto"] == prefix_len


@pytest.mark.asyncio
async def test_recap_empty_content_slice_still_marks_fold(
    llm_ok: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    complete = AsyncMock(side_effect=AssertionError("must not call LLM"))
    monkeypatch.setattr(N, "complete_text", complete)
    msgs = [{"role": "user", "content": "   "} for _ in range(N.RECAP_RAW_TAIL + N.RECAP_MIN_NEW)]
    out = await N.thread_recap(_state(messages=msgs))
    assert out == {"summary_upto": N.RECAP_MIN_NEW}
    complete.assert_not_awaited()


def test_thread_recap_edges() -> None:
    from internal.session.graph import build_session_graph

    edges = {(e.source, e.target) for e in build_session_graph().get_graph().edges}
    assert ("fast_rule_checker", "thread_recap") in edges
    assert ("thread_recap", "session_agent") in edges


def test_graph_values_carries_recap_pair() -> None:
    from internal.session.graph_state import graph_values

    session = SimpleNamespace(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        mode=MODE_CHAT,
        state={"thread_summary": "recap text", "summary_upto": 8},
    )
    vals = graph_values(session, [])
    assert vals["thread_summary"] == "recap text"
    assert vals["summary_upto"] == 8

    session.state = {}
    vals = graph_values(session, [])
    assert vals["thread_summary"] == ""
    assert vals["summary_upto"] == 0
