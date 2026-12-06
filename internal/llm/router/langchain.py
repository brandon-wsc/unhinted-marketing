# pyright: reportUnusedFunction=false
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any

from pydantic import SecretStr

from internal.config import settings
from internal.llm.resolve import (
    effective_api_base,
    gemini_catalog_id,
    openai_compat_model_id,
)

from .errors import _wrap_google_genai_error, _wrap_provider_error
from .streaming import _note_first_token, aclose_stream
from .types import LlmProviderError

logger = logging.getLogger(__name__)


def _lc_model_id(resolved: Any) -> str:
    """API model id for the LangChain path (mirrors ``live_harness_model``)."""
    api_base = effective_api_base(resolved.provider_type, resolved.api_base)
    if resolved.provider_type == "openai_compatible" or api_base:
        return openai_compat_model_id(resolved.model_id)
    return resolved.model_id.split("/")[-1]


def _lc_chat_model(
    resolved: Any, *, temperature: float | None, json_mode: bool = False
) -> tuple[Any, str] | None:
    """``(ChatModel, model_label)`` for the LangChain path, else ``None``.

    Deliberately narrow (ADR 0060 §5): only ``openai``/``openai_compatible``
    (any api_base) run on LangChain here. ``anthropic`` + AI-Studio ``gemini``
    stay on litellm and ``vertex_ai`` keeps the hand-rolled api_key-only path
    (ADR 0021 §4) — the full provider map lives in ``lc_harness_model`` for
    the session harnesses.
    """
    if resolved.provider_type not in ("openai", "openai_compatible"):
        return None
    try:
        from langchain_openai import ChatOpenAI
    except ImportError:
        return None
    api_base = effective_api_base(resolved.provider_type, resolved.api_base)
    model = _lc_model_id(resolved)
    chat = ChatOpenAI(
        model=model,
        api_key=SecretStr(resolved.api_key or "not-set"),
        base_url=api_base,
        temperature=temperature,
        timeout=settings.llm_timeout_seconds,
        stream_usage=True,
        max_retries=0,
        model_kwargs=({"response_format": {"type": "json_object"}} if json_mode else {}),
    )
    return chat, model


def _lc_gemini_harness(resolved: Any) -> tuple[Any, str]:
    model = gemini_catalog_id(resolved.model_id)
    try:
        from langchain_google_genai import ChatGoogleGenerativeAI
    except ImportError as exc:
        raise LlmProviderError(
            "Gemini / Vertex Express session harness needs "
            "langchain-google-genai (pip install langchain-google-genai).",
            model=model,
            kind="unsupported",
        ) from exc
    chat = ChatGoogleGenerativeAI(
        model=model,
        google_api_key=resolved.api_key or "not-set",
        vertexai=resolved.provider_type == "vertex_ai",
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    return chat, model


def _require_lc_pair(resolved: Any, message: str) -> tuple[Any, str]:
    lc = _lc_chat_model(resolved, temperature=None)
    if lc is None:
        raise LlmProviderError(message, model=resolved.model_id, kind="unsupported")
    return lc


def _lc_anthropic_harness(resolved: Any) -> tuple[Any, str]:
    model = resolved.model_id.split("/")[-1]
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError as exc:
        raise LlmProviderError(
            "Anthropic session harness needs langchain-anthropic "
            "(pip install langchain-anthropic).",
            model=model,
            kind="unsupported",
        ) from exc
    chat = ChatAnthropic(
        model_name=model,
        api_key=SecretStr(resolved.api_key or ""),
        stop=None,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    return chat, model


def _lc_openai_harness(resolved: Any) -> tuple[Any, str]:
    if not resolved.api_key:
        raise LlmProviderError(
            "No OpenAI-compatible key for the session harness.",
            model=resolved.model_id,
            kind="auth",
        )
    return _require_lc_pair(resolved, "OpenAI session harness needs langchain-openai.")


def lc_harness_model(resolved: Any) -> tuple[Any, str]:
    """``(ChatModel, model_label)`` for the session harnesses — full provider coverage.

    Mirrors the retired ``live_harness_model`` branch order: gemini/vertex
    first, compat/api_base second, claude-by-name third, plain openai last.
    ``vertex_ai`` rides the genai SDK's Express mode (``vertexai=True`` +
    api_key — ADR 0021 §4). Raises ``LlmProviderError`` when the matching
    langchain package is absent.
    """
    lowered = resolved.model_id.lower()
    if resolved.provider_type in ("gemini", "vertex_ai"):
        return _lc_gemini_harness(resolved)
    api_base = effective_api_base(resolved.provider_type, resolved.api_base)
    if resolved.provider_type == "openai_compatible" or api_base:
        return _require_lc_pair(
            resolved, "OpenAI-compatible session harness needs langchain-openai."
        )
    if (
        resolved.provider_type == "anthropic"
        or "claude" in lowered
        or lowered.startswith("anthropic")
    ):
        return _lc_anthropic_harness(resolved)
    return _lc_openai_harness(resolved)


def _anthropic_mapped_request(
    exc: BaseException, model: str, anthropic: Any
) -> LlmProviderError | None:
    if isinstance(exc, anthropic.RateLimitError):
        return LlmProviderError(
            f"LLM rate limit hit for {model}. Try again shortly.",
            model=model,
            kind="rate_limit",
        )
    if isinstance(exc, anthropic.NotFoundError):
        return LlmProviderError(
            f"Model {model} was not found. Check the model id.",
            model=model,
            kind="unsupported",
        )
    if isinstance(exc, anthropic.BadRequestError):
        return LlmProviderError(
            f"LLM rejected the request for {model} (bad model id or unsupported params). Check LLM_*_MODEL.",
            model=model,
            kind="bad_request",
        )
    return None


def _anthropic_mapped(exc: BaseException, model: str) -> LlmProviderError | None:
    try:
        import anthropic
    except ImportError:  # pragma: no cover — optional provider extra
        return None
    if isinstance(exc, anthropic.APITimeoutError):
        return LlmProviderError(
            f"LLM timed out talking to {model}. Check network and that the model is reachable.",
            model=model,
            kind="timeout",
        )
    if isinstance(exc, anthropic.APIConnectionError):
        return LlmProviderError(
            f"Could not connect to LLM endpoint for {model}. Check LLM_API_BASE / network.",
            model=model,
            kind="connection",
        )
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return LlmProviderError(
            f"LLM authentication failed for {model}. Check the provider API key.",
            model=model,
            kind="auth",
        )
    return _anthropic_mapped_request(exc, model, anthropic)


def _openai_mapped_rest(exc: BaseException, model: str, openai: Any) -> LlmProviderError:
    if isinstance(exc, openai.RateLimitError):
        return LlmProviderError(
            f"LLM rate limit hit for {model}. Try again shortly.",
            model=model,
            kind="rate_limit",
        )
    if isinstance(exc, openai.NotFoundError):
        return LlmProviderError(
            f"Model {model} was not found. Check the model id.",
            model=model,
            kind="unsupported",
        )
    if isinstance(exc, openai.BadRequestError):
        return LlmProviderError(
            f"LLM rejected the request for {model} (bad model id or unsupported params). Check LLM_*_MODEL.",
            model=model,
            kind="bad_request",
        )
    return _wrap_provider_error(exc, model=model)


def _openai_mapped(exc: BaseException, model: str) -> LlmProviderError:
    try:
        import openai
    except ImportError:  # pragma: no cover
        return _wrap_provider_error(exc, model=model)
    if isinstance(exc, openai.APITimeoutError):
        return LlmProviderError(
            f"LLM timed out talking to {model}. Check network, LLM_API_BASE, and that the model is reachable.",
            model=model,
            kind="timeout",
        )
    if isinstance(exc, openai.APIConnectionError):
        return LlmProviderError(
            f"Could not connect to LLM endpoint for {model}. Check LLM_API_BASE / network.",
            model=model,
            kind="connection",
        )
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return LlmProviderError(
            f"LLM authentication failed for {model}. Check OPENAI_API_KEY (or provider key).",
            model=model,
            kind="auth",
        )
    return _openai_mapped_rest(exc, model, openai)


def wrap_lc_error(exc: BaseException, *, model: str) -> LlmProviderError:
    mapped = _anthropic_mapped(exc, model)
    if mapped is not None:
        return mapped
    try:
        from google.genai.errors import APIError as GoogleAPIError
    except ImportError:  # pragma: no cover — optional provider extra
        GoogleAPIError = None
    if GoogleAPIError is not None and isinstance(exc, GoogleAPIError):
        return _wrap_google_genai_error(exc, model=model)
    return _openai_mapped(exc, model)


def map_lc_error(exc: BaseException, *, model: str) -> BaseException:
    """Map a LangChain-seam exception — ADR 0060 §3 error contract.

    Framework cancellation (``concurrent.futures.CancelledError`` from a
    wrapped ``run_in_executor`` call) maps to ``CancelledError``; everything
    else wraps to ``LlmProviderError``.
    """
    if isinstance(exc, concurrent.futures.CancelledError):
        return asyncio.CancelledError()
    return wrap_lc_error(exc, model=model)


def _lc_direct_token_count(chat: Any, messages: Sequence[Any], text: str) -> int:
    if messages:
        return int(chat.get_num_tokens_from_messages(list(messages)))
    if text:
        return int(chat.get_num_tokens(text))
    return 0


def _lc_content_token_count(chat: Any, messages: Sequence[Any], text: str) -> int:
    total = 0
    for message in messages:
        content = getattr(message, "content", "")
        if isinstance(content, str) and content:
            total += int(chat.get_num_tokens(content))
        for call in getattr(message, "tool_calls", None) or []:
            args = call.get("args") if isinstance(call, dict) else getattr(call, "args", None)
            if args:
                total += int(chat.get_num_tokens(json.dumps(args, ensure_ascii=False)))
    if text:
        total += int(chat.get_num_tokens(text))
    return total


def _lc_token_count(
    chat: Any,
    messages: Sequence[Any] = (),
    text: str = "",
) -> int | None:
    """Token count via the model's counters, then a per-content fallback.

    ``get_num_tokens_from_messages`` hard-raises on model ids it does not
    know (any OpenAI-compatible slug like ``deepseek/...``), while plain
    ``get_num_tokens`` maps them to a generic encoding — so a failed message
    count falls back to counting each message's content (and tool-call args).
    """
    try:
        return _lc_direct_token_count(chat, messages, text)
    except Exception:
        logger.debug("lc message token count failed; per-content fallback", exc_info=True)
    try:
        return _lc_content_token_count(chat, messages, text)
    except Exception:  # noqa: BLE001 — best-effort estimate
        return None


def estimate_lc_usage(
    chat: Any,
    prompt_messages: Sequence[Any],
    *,
    completion_messages: Sequence[Any] = (),
    completion_text: str = "",
) -> dict[str, int] | None:
    """Client-side usage estimate when a provider returns no usage.

    LiteLLM used to fill usage client-side when a stream carried no usage
    chunk; LangChain only reports what the provider sends, so providers that
    ignore ``include_usage`` record NULL token counts — under-counting
    llm_call_records and under-enforcing the ADR 0041 member cap. Returns
    ``None`` when the model cannot count tokens locally.
    """
    prompt = _lc_token_count(chat, prompt_messages)
    if prompt is None:
        return None
    if completion_messages:
        output = _lc_token_count(chat, completion_messages)
    else:
        output = _lc_token_count(chat, text=completion_text)
    output = output or 0
    return {
        "input_tokens": prompt,
        "output_tokens": output,
        "total_tokens": prompt + output,
    }


def _lc_chunk_text(chunk: Any, usage_sink: Any, saw_usage: list[bool]) -> str:
    usage = getattr(chunk, "usage_metadata", None)
    if usage_sink is not None and usage:
        saw_usage[0] = True
        usage_sink(usage)
    return chunk.content if isinstance(chunk.content, str) else ""


def _lc_backfill_usage(
    chat: Any,
    messages: Sequence[Any],
    parts: list[str],
    usage_sink: Any,
    *,
    saw_chunk: bool,
    saw_usage: bool,
) -> None:
    if usage_sink is not None and saw_chunk and not saw_usage:
        estimate = estimate_lc_usage(chat, messages, completion_text="".join(parts))
        if estimate is not None:
            usage_sink(estimate)


async def _lc_astream_text(
    *,
    chat: Any,
    model: str,
    system: str,
    user: str,
    usage_sink: Any = None,
    on_first_token: Any = None,
) -> AsyncIterator[str]:
    """Yield text deltas from a LangChain chat model; aclose on cancel.

    ``_astream_completion`` equivalent on ``BaseChatModel.astream``: usage
    rides trailing chunks (``usage_metadata`` as input_/output_/total_tokens),
    the first non-empty delta marks first token, and closing the generator
    aborts the HTTP stream (``astream`` holds it inside ``async with``).
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    messages = [SystemMessage(content=system), HumanMessage(content=user)]
    agen: Any = None
    first = [True]
    saw_chunk = False
    saw_usage = [False]
    parts: list[str] = []
    try:
        agen = chat.astream(messages)
        async for chunk in agen:
            saw_chunk = True
            piece = _lc_chunk_text(chunk, usage_sink, saw_usage)
            if piece:
                parts.append(piece)
                _note_first_token(first, on_first_token)
                yield piece
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise map_lc_error(exc, model=model) from exc
    finally:
        await aclose_stream(agen)
        _lc_backfill_usage(
            chat, messages, parts, usage_sink, saw_chunk=saw_chunk, saw_usage=saw_usage[0]
        )
