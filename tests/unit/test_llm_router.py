# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportIndexIssue=false
"""LLM router helpers — provider error wrapping + stream aclose (no live network)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessageChunk
from litellm.exceptions import BadRequestError, NotFoundError

from internal.llm import recorder
from internal.llm import router as R
from internal.llm.resolve import ResolvedModel


def _openai_image(
    model_id: str,
    *,
    api_base: str | None = None,
    provider_type: str = "openai",
    source: str = "env",
) -> ResolvedModel:
    return ResolvedModel(
        model_id=model_id,
        api_key="sk-test",
        api_base=api_base,
        provider_type=provider_type,
        source=source,
        key_last4="test",
    )


def _stub_image(monkeypatch: pytest.MonkeyPatch, resolved: ResolvedModel) -> None:
    monkeypatch.setattr(R, "resolve_image_model", lambda: resolved.model_id)
    monkeypatch.setattr(R, "resolve_image", lambda: resolved)
    monkeypatch.setattr(R, "configure_litellm", lambda: None)


def test_wrap_unsupported_image_bad_request() -> None:
    exc = BadRequestError(
        message="model deepseek-v4-flash does not support image generation",
        model="deepseek-v4-flash",
        llm_provider="openai",
    )
    err = R._wrap_provider_error(exc, model="openai/deepseek-v4-flash")
    assert err.kind == "unsupported"
    assert "cannot generate images" in err.message


def test_wrap_oversized_response_as_provider() -> None:
    from internal.llm.ssrf import ResponseTooLargeError

    err = R._wrap_compat_http_exc(ResponseTooLargeError("too big"), model="m")
    assert err.kind == "provider"
    assert "oversized response" in err.message


def test_wrap_not_found_as_unsupported() -> None:
    exc = NotFoundError(
        message="The model `deepseek-v4-flash` does not exist",
        model="deepseek-v4-flash",
        llm_provider="openai",
    )
    err = R._wrap_provider_error(exc, model="deepseek-v4-flash")
    assert err.kind == "unsupported"


@pytest.mark.asyncio
async def test_generate_image_requires_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "resolve_image_model", lambda: None)
    with pytest.raises(R.LlmProviderError) as ei:
        await R.generate_image(prompt="x")
    assert ei.value.kind == "unsupported"


@pytest.mark.asyncio
async def test_generate_image_rejects_chat_only_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_image(monkeypatch, _openai_image("deepseek-v4-flash"))

    async def boom(**_kwargs):
        raise BadRequestError(
            message="This model does not support /images/generations",
            model="deepseek-v4-flash",
            llm_provider="openai",
        )

    monkeypatch.setattr(R.litellm, "aimage_generation", boom)
    with pytest.raises(R.LlmProviderError) as ei:
        await R.generate_image(prompt="HK cafe")
    assert ei.value.kind == "unsupported"
    assert ei.value.model is not None


@pytest.mark.asyncio
async def test_generate_image_returns_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_image(monkeypatch, _openai_image("dall-e-3"))

    # dict item: MagicMock auto-attrs would fake inline-b64 presence (ADR 0043 §2)
    item = {"url": "https://cdn.example/a.png", "b64_json": None}
    response = MagicMock()
    response.data = [item]
    monkeypatch.setattr(
        R.litellm, "aimage_generation", AsyncMock(return_value=response)
    )

    url = await R.generate_image(prompt="x")
    assert url == "https://cdn.example/a.png"


@pytest.mark.asyncio
async def test_generate_image_normalizes_gemini_inline_b64(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_image(
        monkeypatch,
        _openai_image(
            "imagen-3.0-generate-002",
            provider_type="gemini",
        ),
    )

    response = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo"}},
                    ]
                }
            }
        ]
    }
    monkeypatch.setattr(
        R.litellm, "aimage_generation", AsyncMock(return_value=response)
    )
    url = await R.generate_image(prompt="x")
    assert url == "data:image/png;base64,iVBORw0KGgo"


def test_image_result_to_url_openai_and_gemini() -> None:
    # dict item: MagicMock auto-attrs would fake inline-b64 presence (ADR 0043 §2)
    item = {"url": "https://cdn.example/a.png", "b64_json": None}
    response = MagicMock()
    response.data = [item]
    response.candidates = None
    response.images = None
    assert R.image_result_to_url(response) == "https://cdn.example/a.png"
    both = {"url": "https://cdn.example/a.png", "b64_json": "aGk="}
    both_response = MagicMock()
    both_response.data = [both]
    both_response.candidates = None
    both_response.images = None
    assert R.image_result_to_url(both_response) == "data:image/png;base64,aGk="
    assert R.image_result_to_url({"data": [{"b64_json": "/9j/xxxx"}]}) == (
        "data:image/jpeg;base64,/9j/xxxx"
    )
    assert R.image_result_to_url(
        {"candidates": [{"content": {"parts": [{"inline_data": {"data": "abc"}}]}}]}
    ) == "data:image/png;base64,abc"


class _FakeStream:
    def __init__(
        self,
        pieces: list[str],
        *,
        fail_after: int | None = None,
        usage: object | None = None,
    ):
        self.pieces = pieces
        self.fail_after = fail_after
        self.usage = usage
        self._usage_emitted = False
        self.aclose_calls = 0
        self._i = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.fail_after is not None and self._i >= self.fail_after:
            raise asyncio.CancelledError()
        if self._i >= len(self.pieces):
            if self.usage is not None and not self._usage_emitted:
                self._usage_emitted = True
                chunk = MagicMock()
                chunk.choices = []
                chunk.usage = self.usage
                return chunk
            raise StopAsyncIteration
        text = self.pieces[self._i]
        self._i += 1
        chunk = MagicMock()
        delta = MagicMock()
        delta.content = text
        choice = MagicMock()
        choice.delta = delta
        chunk.choices = [choice]
        chunk.usage = None
        return chunk

    async def aclose(self):
        self.aclose_calls += 1


@pytest.mark.asyncio
async def test_astream_text_aclose_on_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _FakeLcChat(["Hel", "lo"])
    _stub_lc_provider(monkeypatch, chat)

    parts = [
        p
        async for p in R.astream_text(
            tier=R.ModelTier.CHEAP, system="s", user="u"
        )
    ]
    assert "".join(parts) == "Hello"
    assert chat.closed == 1


@pytest.mark.asyncio
async def test_astream_text_aclose_on_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _FakeLcChat(["a", "b", "c"], fail_after=1)
    _stub_lc_provider(monkeypatch, chat)

    gen = R.astream_text(tier=R.ModelTier.CHEAP, system="s", user="u")
    first = await gen.__anext__()
    assert first == "a"
    with pytest.raises(asyncio.CancelledError):
        await gen.__anext__()
    # Generator cleanup (aclose finally) runs when the generator is closed.
    await gen.aclose()
    assert chat.closed >= 1


class _FakeLcChat:
    """ChatOpenAI stand-in for the LangChain path (ADR 0060).

    ``astream`` yields ``AIMessageChunk`` pieces; ``closed`` counts generator
    teardown (the ``aclose`` the seam issues on complete/cancel).
    """

    def __init__(
        self,
        pieces: list[str],
        *,
        usage: dict | None = None,
        fail_after: int | None = None,
        token_estimates: tuple[int, int] | None = None,
        messages_count_fails: bool = False,
        per_text: int | None = None,
    ) -> None:
        self.pieces = list(pieces)
        self.usage = usage
        self.fail_after = fail_after
        self.token_estimates = token_estimates
        self.messages_count_fails = messages_count_fails
        self.per_text = per_text
        self.closed = 0

    def get_num_tokens_from_messages(self, _messages: list) -> int:
        # Real ChatOpenAI hard-raises this for non-OpenAI model ids.
        if self.messages_count_fails or self.token_estimates is None:
            raise NotImplementedError("no tokenizer")
        return self.token_estimates[0]

    def get_num_tokens(self, _text: str) -> int:
        if self.per_text is not None:
            return self.per_text
        if self.token_estimates is None:
            raise NotImplementedError("no tokenizer")
        return self.token_estimates[1]

    def astream(self, _messages: list, **_kwargs: object):
        return self._gen()

    async def _gen(self):
        try:
            if self.fail_after is not None and self.fail_after <= 0:
                raise asyncio.CancelledError()
            for i, piece in enumerate(self.pieces):
                yield AIMessageChunk(content=piece)
                if self.fail_after is not None and i + 1 >= self.fail_after:
                    raise asyncio.CancelledError()
            if self.usage is not None:
                yield AIMessageChunk(content="", usage_metadata=self.usage)
        finally:
            self.closed += 1


def _stub_lc_provider(monkeypatch: pytest.MonkeyPatch, chat: _FakeLcChat) -> None:
    """Route complete_json onto the LangChain path with a fake chat model."""
    monkeypatch.setattr(R, "resolve_llm_model", lambda _tier: _openai_image("gpt-test"))
    monkeypatch.setattr(R, "_lc_chat_model", lambda *_a, **_k: (chat, "gpt-test"))


@pytest.mark.asyncio
async def test_complete_json_streams_and_aclose(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _FakeLcChat(['{"ok":', " true}"])
    _stub_lc_provider(monkeypatch, chat)

    raw = await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert raw == '{"ok": true}'
    assert chat.closed == 1


@pytest.mark.asyncio
async def test_complete_json_aclose_on_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _FakeLcChat(['{"a":', "1}"], fail_after=1)
    _stub_lc_provider(monkeypatch, chat)

    with pytest.raises(asyncio.CancelledError):
        await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert chat.closed == 1


# --- ADR 0005: call recording -----------------------------------------------


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list:
    sent: list = []
    monkeypatch.setattr(recorder, "submit", sent.append)
    return sent


@pytest.mark.asyncio
async def test_complete_json_records_ok_with_usage(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    usage = {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}
    _stub_lc_provider(monkeypatch, _FakeLcChat(['{"ok": true}'], usage=usage))

    raw = await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")

    assert raw == '{"ok": true}'
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.kind == "chat_json"
    assert rec.status == "ok"
    assert rec.model == "gpt-test"
    assert rec.response_text == '{"ok": true}'
    assert (rec.prompt_tokens, rec.completion_tokens, rec.total_tokens) == (3, 5, 8)
    assert rec.latency_ms is not None
    assert rec.ttft_ms is not None


@pytest.mark.asyncio
async def test_complete_json_estimates_usage_when_stream_silent(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    """Providers that skip ``include_usage`` chunks still record usage — the
    client-side estimate fallback LiteLLM used to provide (ADR 0041)."""
    chat = _FakeLcChat(['{"ok": true}'], token_estimates=(10, 4))
    _stub_lc_provider(monkeypatch, chat)

    raw = await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")

    assert raw == '{"ok": true}'
    rec = recorded[0]
    assert rec.status == "ok"
    assert (rec.prompt_tokens, rec.completion_tokens, rec.total_tokens) == (10, 4, 14)


@pytest.mark.asyncio
async def test_complete_json_estimates_usage_via_text_fallback(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    """``get_num_tokens_from_messages`` hard-raises on non-OpenAI model ids
    (e.g. deepseek slugs); the estimate falls back to per-content counts."""
    chat = _FakeLcChat(['{"ok": true}'], messages_count_fails=True, per_text=4)
    _stub_lc_provider(monkeypatch, chat)

    await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")

    rec = recorded[0]
    # fallback: 2 prompt messages x4 + completion text x4
    assert (rec.prompt_tokens, rec.completion_tokens, rec.total_tokens) == (8, 4, 12)


def test_lc_chat_model_requests_usage_and_json_mode() -> None:
    lc = R._lc_chat_model(_openai_image("gpt-test"), temperature=0.4, json_mode=True)
    assert lc is not None
    chat, model = lc
    assert model == "gpt-test"
    assert chat.stream_usage is True
    assert chat.model_kwargs == {"response_format": {"type": "json_object"}}
    assert chat.max_retries == 0


def test_lc_chat_model_compat_strips_slug_and_sets_base() -> None:
    lc = R._lc_chat_model(
        _openai_image(
            "openrouter/deepseek/deepseek-chat",
            api_base="https://openrouter.ai/api/v1",
            provider_type="openai_compatible",
        ),
        temperature=0.4,
        json_mode=True,
    )
    assert lc is not None
    chat, model = lc
    assert model == "deepseek/deepseek-chat"
    assert str(chat.openai_api_base) == "https://openrouter.ai/api/v1"


def test_lc_chat_model_skips_anthropic_and_gemini() -> None:
    for ptype in ("anthropic", "gemini"):
        assert (
            R._lc_chat_model(
                _openai_image("x", provider_type=ptype),
                temperature=0.4,
                json_mode=True,
            )
            is None
        )


@pytest.mark.asyncio
async def test_complete_json_falls_back_to_litellm_for_anthropic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = _FakeStream(['{"ok": true}'])

    async def fake_acompletion(**_kwargs):
        return stream

    monkeypatch.setattr(
        R,
        "resolve_llm_model",
        lambda _tier: _openai_image("claude-test", provider_type="anthropic"),
    )
    monkeypatch.setattr(R, "configure_litellm", lambda: None)
    monkeypatch.setattr(R, "resolve_model", lambda _tier: "claude-test")
    monkeypatch.setattr(R.settings, "llm_api_base", None)
    monkeypatch.setattr(R.litellm, "acompletion", fake_acompletion)

    raw = await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert raw == '{"ok": true}'
    assert stream.aclose_calls == 1


@pytest.mark.asyncio
async def test_complete_json_records_cancel(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    _stub_lc_provider(monkeypatch, _FakeLcChat(['{"a":'], fail_after=1))
    with pytest.raises(asyncio.CancelledError):
        await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert recorded[0].status == "cancelled"
    # ADR 0060 §3 — partial text is stashed on the record before re-raise.
    assert recorded[0].response_text == '{"a":'


@pytest.mark.asyncio
async def test_complete_json_ttft_none_when_cancel_before_first_token(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    _stub_lc_provider(monkeypatch, _FakeLcChat(["x"], fail_after=0))
    with pytest.raises(asyncio.CancelledError):
        await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert recorded[0].status == "cancelled"
    assert recorded[0].ttft_ms is None


@pytest.mark.asyncio
async def test_complete_json_stashes_partial_on_litellm_cancel(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    stream = _FakeStream(['{"a":', '"b"'], fail_after=1)

    async def fake_acompletion(**_kwargs):
        return stream

    monkeypatch.setattr(
        R,
        "resolve_llm_model",
        lambda _tier: _openai_image("claude-test", provider_type="anthropic"),
    )
    monkeypatch.setattr(R, "configure_litellm", lambda: None)
    monkeypatch.setattr(R, "resolve_model", lambda _tier: "claude-test")
    monkeypatch.setattr(R.settings, "llm_api_base", None)
    monkeypatch.setattr(R.litellm, "acompletion", fake_acompletion)

    with pytest.raises(asyncio.CancelledError):
        await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")

    assert recorded[0].status == "cancelled"
    assert recorded[0].response_text == '{"a":'


@pytest.mark.asyncio
async def test_complete_text_stashes_partial_on_cancel(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    _stub_lc_provider(monkeypatch, _FakeLcChat(["he", "y"], fail_after=1))
    with pytest.raises(asyncio.CancelledError):
        await R.complete_text(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert recorded[0].status == "cancelled"
    assert recorded[0].response_text == "he"


def test_map_lc_error_maps_framework_cancel() -> None:
    """ADR 0060 §3 — a framework cancellation type maps to CancelledError."""
    mapped = R.map_lc_error(
        concurrent.futures.CancelledError("worker cancelled"), model="gpt-test"
    )
    assert isinstance(mapped, asyncio.CancelledError)


@pytest.mark.asyncio
async def test_complete_text_records_ok_with_usage(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    usage = {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}
    _stub_lc_provider(monkeypatch, _FakeLcChat(["  hi  "], usage=usage))

    text = await R.complete_text(tier=R.ModelTier.CHEAP, system="s", user="u")

    assert text == "hi"
    rec = recorded[0]
    assert rec.kind == "chat_text"
    assert rec.status == "ok"
    assert rec.response_text == "hi"
    assert (rec.prompt_tokens, rec.completion_tokens, rec.total_tokens) == (1, 2, 3)


@pytest.mark.asyncio
async def test_astream_text_records_cancel(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    _stub_lc_provider(monkeypatch, _FakeLcChat(["a", "b"], fail_after=1))

    gen = R.astream_text(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert await gen.__anext__() == "a"
    with pytest.raises(asyncio.CancelledError):
        await gen.__anext__()
    await gen.aclose()

    assert len(recorded) == 1
    assert recorded[0].status == "cancelled"
    assert recorded[0].response_text == "a"


@pytest.mark.asyncio
async def test_record_picks_up_call_context(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    sid = uuid.uuid4()
    _stub_lc_provider(monkeypatch, _FakeLcChat(['{"ok": true}']))

    with recorder.call_context(
        caller="node:route_intent", node="route_intent", session_id=str(sid)
    ):
        await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")

    rec = recorded[0]
    assert rec.caller == "node:route_intent"
    assert rec.node == "route_intent"
    assert rec.session_id == sid


@pytest.mark.asyncio
async def test_generate_image_records_provider_error(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    _stub_image(monkeypatch, _openai_image("deepseek-v4-flash"))

    async def boom(**_kwargs):
        raise BadRequestError(
            message="This model does not support /images/generations",
            model="deepseek-v4-flash",
            llm_provider="openai",
        )

    monkeypatch.setattr(R.litellm, "aimage_generation", boom)
    with pytest.raises(R.LlmProviderError):
        await R.generate_image(prompt="HK cafe")

    rec = recorded[0]
    assert rec.kind == "image"
    assert rec.status == "provider_error"
    assert rec.error["kind"] == "unsupported"
    assert rec.user_prompt == "HK cafe"


@pytest.mark.asyncio
async def test_complete_json_vertex_express_skips_litellm(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    from internal.llm.resolve import CompanyLlmBundle, ResolvedModel, llm_bundle_scope

    vertex = ResolvedModel(
        model_id="gemini-2.5-flash",
        api_key="AQ.test",
        api_base=None,
        provider_type="vertex_ai",
        source="org",
        key_last4="test",
    )
    called: dict[str, object] = {}

    class FakeModels:
        async def generate_content_stream(self, **kwargs):
            called["stream"] = kwargs

            async def gen():
                yield SimpleNamespace(text='{"ok": true}', usage_metadata=None)

            return gen()

    class FakeClient:
        aio = SimpleNamespace(models=FakeModels())

    monkeypatch.setattr(R, "express_client", lambda *_a, **_k: FakeClient())

    async def boom(**_kwargs):
        raise AssertionError("LiteLLM must not run for vertex_ai")

    monkeypatch.setattr(R.litellm, "acompletion", boom)

    with llm_bundle_scope(CompanyLlmBundle(cheap=vertex)):
        raw = await R.complete_json(tier=R.ModelTier.CHEAP, system="s", user="u")
    assert raw == '{"ok": true}'
    assert called["stream"]["model"] == "gemini-2.5-flash"
    assert recorded[0].ttft_ms is not None


@pytest.mark.asyncio
async def test_generate_image_vertex_express_skips_litellm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal.llm.resolve import CompanyLlmBundle, ResolvedModel, llm_bundle_scope

    vertex = ResolvedModel(
        model_id="gemini-2.5-flash-image",
        api_key="AQ.test",
        api_base=None,
        provider_type="vertex_ai",
        source="org",
        key_last4="test",
    )
    response = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo"}},
                    ]
                }
            }
        ]
    }

    class FakeModels:
        async def generate_content(self, **_kwargs):
            return response

    class FakeClient:
        aio = SimpleNamespace(models=FakeModels())

    monkeypatch.setattr(R, "express_client", lambda *_a, **_k: FakeClient())

    async def boom(**_kwargs):
        raise AssertionError("LiteLLM must not run for vertex_ai")

    monkeypatch.setattr(R.litellm, "aimage_generation", boom)

    with llm_bundle_scope(CompanyLlmBundle(image=vertex)):
        url = await R.generate_image(prompt="HK cafe")
    assert url == "data:image/png;base64,iVBORw0KGgo"


@pytest.mark.asyncio
async def test_generate_image_config_error_not_recorded(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    # No provider call happens when the image model is unset — nothing to record.
    monkeypatch.setattr(R, "resolve_image_model", lambda: None)
    with pytest.raises(R.LlmProviderError):
        await R.generate_image(prompt="x")
    assert recorded == []


@pytest.mark.asyncio
async def test_generate_image_dedicated_catalog_skips_litellm(
    monkeypatch: pytest.MonkeyPatch, recorded: list
) -> None:
    _stub_image(
        monkeypatch,
        _openai_image(
            "openrouter/bytedance-seed/seedream-4.5",
            api_base="https://openrouter.ai/api/v1",
            provider_type="openai_compatible",
            source="env",
        ),
    )
    monkeypatch.setattr(R, "resolve_compat_image_api", AsyncMock(return_value="dedicated"))

    posted: dict[str, object] = {}

    async def fake_post(**kwargs):
        posted.update(kwargs)
        return httpx.Response(
            200,
            json={"data": [{"b64_json": "iVBORw0KGgo"}]},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/images"),
        )

    monkeypatch.setattr(R, "post_dedicated_image", fake_post)

    async def boom(**_kwargs):
        raise AssertionError("LiteLLM must not run for dedicated images")

    monkeypatch.setattr(R.litellm, "aimage_generation", boom)

    url = await R.generate_image(prompt="HK cafe")
    assert url == "data:image/png;base64,iVBORw0KGgo"
    assert posted["model"] == "bytedance-seed/seedream-4.5"
    assert posted["prompt"] == "HK cafe"
    assert "size" not in posted
    rec = recorded[0]
    assert rec.model == "bytedance-seed/seedream-4.5"
    assert rec.status == "ok"


@pytest.mark.asyncio
async def test_generate_image_compat_without_catalog_uses_litellm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_image(
        monkeypatch,
        _openai_image(
            "dall-e-3",
            api_base="https://api.deepseek.com",
            provider_type="openai_compatible",
        ),
    )
    monkeypatch.setattr(R, "resolve_compat_image_api", AsyncMock(return_value="generations"))

    item = {"url": "https://cdn.example/a.png", "b64_json": None}
    response = MagicMock()
    response.data = [item]
    monkeypatch.setattr(R.litellm, "aimage_generation", AsyncMock(return_value=response))

    async def no_post(**_kwargs):
        raise AssertionError("dedicated POST must not run")

    monkeypatch.setattr(R, "post_dedicated_image", no_post)
    url = await R.generate_image(prompt="x")
    assert url == "https://cdn.example/a.png"
