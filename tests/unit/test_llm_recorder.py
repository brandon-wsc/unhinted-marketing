# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""LLM call recorder — track/context/mark/submit behavior (ADR 0005, no DB)."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from internal.config import settings
from internal.llm import recorder
from internal.llm.router import LlmProviderError


@pytest.fixture
def collected(monkeypatch: pytest.MonkeyPatch) -> list:
    sent: list[recorder.LlmCallRecordBuilder] = []
    monkeypatch.setattr(recorder, "submit", sent.append)
    return sent


async def test_track_ok_buffers_in_context_and_flushes_on_exit(collected: list) -> None:
    sid = uuid.uuid4()
    uid = uuid.uuid4()
    cid = uuid.uuid4()
    with recorder.call_context(
        caller="node:reviewer", node="reviewer",
        session_id=str(sid), user_id=str(uid), company_id=str(cid),
    ):
        with recorder.track(kind="chat_json", tier="strong", model="gpt-test", temperature=0.4,
                            system="sys", user="usr") as rec:
            rec.response_text = '{"passed": true}'
        assert collected == []  # still buffered until the context exits

    assert len(collected) == 1
    rec = collected[0]
    assert rec.status == "ok"
    assert rec.caller == "node:reviewer"
    assert rec.node == "reviewer"
    assert (rec.session_id, rec.user_id, rec.company_id) == (sid, uid, cid)
    assert rec.latency_ms is not None and rec.latency_ms >= 0
    assert rec.response_text == '{"passed": true}'


async def test_nested_context_inherits_unset_fields(collected: list) -> None:
    """A tool scope inside a node re-tags caller without dropping correlation.

    ADR 0062: tools inside session_agent tag ``tool:<name>`` while node and
    session/user/company correlation inherit from the ambient context.
    """
    sid = uuid.uuid4()
    uid = uuid.uuid4()
    cid = uuid.uuid4()
    with (
        recorder.call_context(
            caller="node:session_agent", node="session_agent",
            session_id=sid, user_id=uid, company_id=cid,
        ),
        recorder.call_context(caller="tool:draft_post"),
        recorder.track(kind="chat_json", model="gpt-test") as rec,
    ):
        rec.response_text = "{}"

    assert len(collected) == 1
    rec = collected[0]
    assert rec.caller == "tool:draft_post"
    assert rec.node == "session_agent"
    assert (rec.session_id, rec.user_id, rec.company_id) == (sid, uid, cid)


async def test_track_without_context_submits_immediately(collected: list) -> None:
    with recorder.track(kind="chat_text", model="gpt-test"):
        pass
    assert len(collected) == 1
    assert collected[0].status == "ok"


async def test_track_classifies_provider_error(collected: list) -> None:
    with (
        pytest.raises(LlmProviderError),
        recorder.track(kind="chat_json", model="gpt-test"),
    ):
        raise LlmProviderError("timed out", model="gpt-test", kind="timeout")
    rec = collected[0]
    assert rec.status == "provider_error"
    assert rec.error == {"error": "timed out", "kind": "timeout", "model": "gpt-test"}


async def test_track_classifies_cancelled(collected: list) -> None:
    with (
        pytest.raises(asyncio.CancelledError),
        recorder.track(kind="chat_text", model="gpt-test"),
    ):
        raise asyncio.CancelledError()
    assert collected[0].status == "cancelled"


async def test_track_classifies_unexpected_error(collected: list) -> None:
    with (
        pytest.raises(ValueError),
        recorder.track(kind="chat_json", model="gpt-test"),
    ):
        raise ValueError("boom")
    rec = collected[0]
    assert rec.status == "error"
    assert rec.error["kind"] == "internal"
    assert "boom" in rec.error["message"]


async def test_track_keeps_pre_marked_status(collected: list) -> None:
    with (
        pytest.raises(RuntimeError),
        recorder.track(kind="chat_json", model="gpt-test") as rec,
    ):
        rec.fail("empty_response", {"kind": "empty_response", "message": "empty"})
        raise RuntimeError("LLM returned empty content")
    rec = collected[0]
    assert rec.status == "empty_response"
    assert rec.error["kind"] == "empty_response"


async def test_mark_last_call_sets_parse_and_fallback(collected: list) -> None:
    with recorder.call_context(caller="node:route_intent", node="route_intent"):
        with recorder.track(kind="chat_json", model="gpt-test"):
            pass
        recorder.mark_last_call(parse_ok=False, fallback_used=True)
    rec = collected[0]
    assert rec.parse_ok is False
    assert rec.fallback_used is True


async def test_mark_last_call_without_context_is_noop() -> None:
    recorder.mark_last_call(parse_ok=True, fallback_used=True)  # must not raise


async def test_mark_last_call_parse_ok_true(collected: list) -> None:
    with recorder.call_context(caller="node:reviewer", node="reviewer"):
        with recorder.track(kind="chat_json", model="gpt-test"):
            pass
        recorder.mark_last_call(parse_ok=True)
    assert collected[0].parse_ok is True


async def test_context_parses_uuid_strings_and_ignores_bad(collected: list) -> None:
    with (
        recorder.call_context(caller="node:chat", node="chat", session_id="not-a-uuid"),
        recorder.track(kind="chat_text", model="gpt-test"),
    ):
        pass
    assert collected[0].session_id is None


async def test_flush_order_matches_call_order(collected: list) -> None:
    with recorder.call_context(caller="node:chat", node="chat"):
        with recorder.track(kind="chat_text", model="m1") as rec:
            rec.response_text = "first"
        with recorder.track(kind="chat_text", model="m2") as rec:
            rec.response_text = "second"
    assert [r.response_text for r in collected] == ["first", "second"]


def test_mark_first_token_first_call_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([100.25])
    monkeypatch.setattr(recorder.time, "monotonic", lambda: next(ticks))
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec._started_mono = 100.0
    rec.mark_first_token()
    rec.mark_first_token()  # second call must not overwrite
    assert rec.ttft_ms == 250


async def test_track_stamps_ttft_when_marked(collected: list) -> None:
    with recorder.track(kind="chat_json", model="gpt-test") as rec:
        rec.mark_first_token()
    assert collected[0].ttft_ms is not None
    assert collected[0].latency_ms is not None
    assert collected[0].ttft_ms <= collected[0].latency_ms


async def test_track_ttft_none_when_never_marked(collected: list) -> None:
    with recorder.track(kind="chat_json", model="gpt-test"):
        pass
    assert collected[0].ttft_ms is None


def test_set_usage_from_object_and_dict() -> None:
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage(SimpleNamespace(prompt_tokens=3, completion_tokens=5, total_tokens=8))
    assert (rec.prompt_tokens, rec.completion_tokens, rec.total_tokens) == (3, 5, 8)

    rec2 = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec2.set_usage({"prompt_tokens": 10, "completion_tokens": 4})
    assert rec2.total_tokens == 14  # summed when total missing

    rec3 = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec3.set_usage(SimpleNamespace(input_tokens=7, output_tokens=2))
    assert (rec3.prompt_tokens, rec3.completion_tokens, rec3.total_tokens) == (7, 2, 9)

    rec4 = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec4.set_usage(None)
    assert rec4.total_tokens is None

    rec5 = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec5.set_usage(
        SimpleNamespace(
            prompt_token_count=2, candidates_token_count=4, total_token_count=6
        )
    )
    assert (rec5.prompt_tokens, rec5.completion_tokens, rec5.total_tokens) == (2, 4, 6)


def test_set_usage_cached_tokens_provider_shapes() -> None:
    # LiteLLM passthrough (DeepSeek/OpenRouter-style hit field).
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage({"prompt_cache_hit_tokens": 100, "prompt_tokens": 200})
    assert rec.cached_tokens == 100

    # OpenAI nested details, object form.
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage(
        SimpleNamespace(
            prompt_tokens=200,
            prompt_tokens_details=SimpleNamespace(cached_tokens=42),
        )
    )
    assert rec.cached_tokens == 42

    # OpenAI nested details, dict form.
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage({"prompt_tokens_details": {"cached_tokens": 7}})
    assert rec.cached_tokens == 7

    # Anthropic.
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage({"cache_read_input_tokens": 55})
    assert rec.cached_tokens == 55

    # Objects exposing cache_read_tokens still map (pydantic-ai-era shape).
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage(SimpleNamespace(cache_read_tokens=9))
    assert rec.cached_tokens == 9

    # No cache fields anywhere — stays None, not 0.
    rec = recorder.LlmCallRecordBuilder(kind="chat_json")
    rec.set_usage(SimpleNamespace(prompt_tokens=3, completion_tokens=1))
    assert rec.cached_tokens is None


def test_to_model_caps_long_text() -> None:
    rec = recorder.LlmCallRecordBuilder(
        kind="chat_json", caller="node:x", system_prompt="x" * 60_000
    )
    model = rec.to_model()
    assert len(model.system_prompt) < 60_000
    assert model.system_prompt.endswith("chars]")


def test_to_model_summarizes_image_data_uri() -> None:
    rec = recorder.LlmCallRecordBuilder(kind="image", caller="node:executor_image_gen")
    rec.response_text = "data:image/png;base64," + "A" * 100
    model = rec.to_model()
    assert model.response_text == "data:image/png;base64,<122 chars>"


def test_to_model_defaults_unknown_caller() -> None:
    model = recorder.LlmCallRecordBuilder(kind="chat_json").to_model()
    assert model.caller == "unknown"


def test_to_model_copies_ttft_and_cached_tokens() -> None:
    rec = recorder.LlmCallRecordBuilder(
        kind="chat_json", caller="node:x", ttft_ms=120, cached_tokens=80
    )
    model = rec.to_model()
    assert model.ttft_ms == 120
    assert model.cached_tokens == 80


def test_to_model_copies_key_source_and_last4() -> None:
    rec = recorder.LlmCallRecordBuilder(
        kind="chat_json", caller="node:x", key_source="org", key_last4="org1"
    )
    model = rec.to_model()
    assert model.key_source == "org"
    assert model.key_last4 == "org1"


async def test_track_stamps_org_key_from_bundle(collected: list, monkeypatch: pytest.MonkeyPatch) -> None:
    from internal import config
    from internal.llm.resolve import CompanyLlmBundle, ResolvedModel, llm_bundle_scope

    monkeypatch.setattr(config.settings, "llm_cheap_model", "gpt-env")
    org = ResolvedModel(
        model_id="org-cheap",
        api_key="sk-org-secret",
        api_base="https://openrouter.ai/api/v1",
        provider_type="openai_compatible",
        source="org",
        key_last4="cret",
    )
    with (
        llm_bundle_scope(CompanyLlmBundle(cheap=org)),
        recorder.track(kind="chat_json", tier="cheap", model="org-cheap"),
    ):
        pass
    rec = collected[0]
    assert rec.key_source == "org"
    assert rec.key_last4 == "cret"


async def test_track_stamps_env_key_when_unbound(collected: list, monkeypatch: pytest.MonkeyPatch) -> None:
    from internal import config

    monkeypatch.setattr(config.settings, "llm_cheap_model", "gpt-4o-mini")
    monkeypatch.setattr(config.settings, "openai_api_key", "sk-env-key")
    monkeypatch.setattr(config.settings, "anthropic_api_key", None)
    monkeypatch.setattr(config.settings, "llm_api_base", None)
    with recorder.track(kind="chat_json", tier="cheap", model="gpt-4o-mini"):
        pass
    rec = collected[0]
    assert rec.key_source == "env"
    assert rec.key_last4 == "-key"


async def test_submit_persists_via_background_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_record_enabled", True)
    persisted: list = []

    async def fake_persist(rec: recorder.LlmCallRecordBuilder) -> None:
        persisted.append(rec)

    monkeypatch.setattr(recorder, "_persist_safely", fake_persist)
    recorder.submit(recorder.LlmCallRecordBuilder(kind="chat_json", caller="node:x"))
    await recorder.drain()
    assert len(persisted) == 1


async def test_submit_disabled_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    # Global conftest sets llm_record_enabled=False.
    persisted: list = []

    async def fake_persist(rec: recorder.LlmCallRecordBuilder) -> None:
        persisted.append(rec)

    monkeypatch.setattr(recorder, "_persist_safely", fake_persist)
    recorder.submit(recorder.LlmCallRecordBuilder(kind="chat_json", caller="node:x"))
    await recorder.drain()
    assert persisted == []
