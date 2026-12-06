# pyright: reportUnusedFunction=false
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import litellm

from .errors import _is_provider_failure, _wrap_provider_error

logger = logging.getLogger(__name__)


def _note_first_token(first: list[bool], on_first_token: Any) -> None:
    if not first[0]:
        return
    first[0] = False
    if on_first_token is not None:
        on_first_token()


async def aclose_stream(stream: Any) -> None:
    """Best-effort close of a LiteLLM/httpx streaming response (Stop / cancel)."""
    if stream is None:
        return
    close = getattr(stream, "aclose", None)
    if close is None:
        close = getattr(stream, "close", None)
    if close is None:
        return
    try:
        result = close()
        if asyncio.iscoroutine(result):
            await result
    except Exception:
        logger.debug("LLM stream aclose failed", exc_info=True)


def _delta_text(chunk: Any) -> str | None:
    choices = getattr(chunk, "choices", None) or []
    if not choices:
        return None
    delta = getattr(choices[0], "delta", None)
    piece = getattr(delta, "content", None) if delta is not None else None
    if piece:
        return str(piece)
    return None


def _sink_completion_usage(chunk: Any, usage_sink: Any) -> None:
    if usage_sink is None:
        return
    usage = getattr(chunk, "usage", None)
    if usage is not None:
        usage_sink(usage)


def _completion_piece(
    chunk: Any, usage_sink: Any, first: list[bool], on_first_token: Any
) -> str | None:
    _sink_completion_usage(chunk, usage_sink)
    piece = _delta_text(chunk)
    if not piece:
        return None
    _note_first_token(first, on_first_token)
    return piece


def _reraise_completion(exc: BaseException, model: str) -> None:
    if _is_provider_failure(exc):
        raise _wrap_provider_error(exc, model=model) from exc


async def _astream_completion(
    *,
    model: str,
    kwargs: dict[str, Any],
    usage_sink: Any = None,
    on_first_token: Any = None,
) -> AsyncIterator[str]:
    """Stream chat completion deltas; always aclose on exit (including CancelledError)."""
    response: Any = None
    first = [True]
    try:
        response = await litellm.acompletion(**kwargs)
        async for chunk in response:
            piece = _completion_piece(chunk, usage_sink, first, on_first_token)
            if piece:
                yield piece
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _reraise_completion(exc, model)
        raise
    finally:
        await aclose_stream(response)
