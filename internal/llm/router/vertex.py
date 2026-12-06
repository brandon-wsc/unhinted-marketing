# pyright: reportUnusedFunction=false
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from internal.config import settings
from internal.llm.resolve import gemini_catalog_id

from .errors import _is_provider_failure, _wrap_google_genai_error
from .streaming import _note_first_token, aclose_stream


def _vertex_timeout_ms() -> int:
    return max(1, int(settings.llm_timeout_seconds * 1000))


def _sink_vertex_usage(chunk: Any, usage_sink: Any) -> None:
    if usage_sink is None:
        return
    usage = getattr(chunk, "usage_metadata", None)
    if usage is not None:
        usage_sink(usage)


async def _vertex_stream_pieces(
    stream: Any, usage_sink: Any, on_first_token: Any
) -> AsyncIterator[str]:
    first = [True]
    async for chunk in stream:
        _sink_vertex_usage(chunk, usage_sink)
        piece = getattr(chunk, "text", None)
        if piece:
            _note_first_token(first, on_first_token)
            yield str(piece)


def _vertex_stream_config(system: str, temperature: float, *, json_mode: bool) -> dict[str, Any]:
    config_kwargs: dict[str, Any] = {"temperature": temperature}
    if system:
        config_kwargs["system_instruction"] = system
    if json_mode:
        config_kwargs["response_mime_type"] = "application/json"
    return config_kwargs


def _reraise_vertex_failure(exc: BaseException, model: str) -> None:
    if _is_provider_failure(exc) or isinstance(exc, TimeoutError):
        raise _wrap_google_genai_error(exc, model=model) from exc


async def _vertex_astream_text(
    *,
    resolved: Any,
    system: str,
    user: str,
    temperature: float,
    json_mode: bool = False,
    usage_sink: Any = None,
    on_first_token: Any = None,
) -> AsyncIterator[str]:
    from google.genai import types
    from google.genai.errors import APIError
    from internal.llm import router as R

    model = gemini_catalog_id(resolved.model_id)
    config_kwargs = _vertex_stream_config(system, temperature, json_mode=json_mode)
    stream: Any = None
    try:
        client = R.express_client(resolved.api_key or "", timeout_ms=_vertex_timeout_ms())
        stream = await client.aio.models.generate_content_stream(
            model=model,
            contents=user,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        async for piece in _vertex_stream_pieces(stream, usage_sink, on_first_token):
            yield piece
    except asyncio.CancelledError:
        raise
    except APIError as exc:
        raise _wrap_google_genai_error(exc, model=model) from exc
    except Exception as exc:
        _reraise_vertex_failure(exc, model)
        raise
    finally:
        await aclose_stream(stream)


async def _vertex_complete_text(
    *,
    resolved: Any,
    system: str,
    user: str,
    temperature: float,
    usage_sink: Any = None,
) -> str:
    from google.genai import types
    from google.genai.errors import APIError
    from internal.llm import router as R

    model = gemini_catalog_id(resolved.model_id)
    config_kwargs: dict[str, Any] = {"temperature": temperature}
    if system:
        config_kwargs["system_instruction"] = system
    try:
        client = R.express_client(resolved.api_key or "", timeout_ms=_vertex_timeout_ms())
        response = await client.aio.models.generate_content(
            model=model,
            contents=user,
            config=types.GenerateContentConfig(**config_kwargs),
        )
    except APIError as exc:
        raise _wrap_google_genai_error(exc, model=model) from exc
    except Exception as exc:
        if _is_provider_failure(exc) or isinstance(exc, TimeoutError):
            raise _wrap_google_genai_error(exc, model=model) from exc
        raise
    if usage_sink is not None:
        usage_sink(getattr(response, "usage_metadata", None))
    text = getattr(response, "text", None)
    return str(text).strip() if text else ""


async def _vertex_generate_image(*, resolved: Any, prompt: str) -> Any:
    from google.genai.errors import APIError
    from internal.llm import router as R

    model = gemini_catalog_id(resolved.model_id)
    try:
        client = R.express_client(resolved.api_key or "", timeout_ms=_vertex_timeout_ms())
        return await client.aio.models.generate_content(
            model=model,
            contents=prompt,
        )
    except APIError as exc:
        raise _wrap_google_genai_error(exc, model=model) from exc
    except Exception as exc:
        if _is_provider_failure(exc) or isinstance(exc, TimeoutError):
            raise _wrap_google_genai_error(exc, model=model) from exc
        raise
