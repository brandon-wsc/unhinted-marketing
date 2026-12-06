# pyright: reportUnusedFunction=false
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, cast

import litellm

from internal.llm.recorder import LlmCallRecordBuilder, track
from internal.llm.resolve import gemini_catalog_id

from .errors import _is_provider_failure, _wrap_provider_error
from .langchain import _lc_astream_text
from .routing import _base_kwargs
from .streaming import _astream_completion
from .types import ModelTier
from .vertex import _vertex_astream_text, _vertex_complete_text


async def _drain_text_stream(
    stream: AsyncIterator[str],
    rec: LlmCallRecordBuilder,
    *,
    strip: bool = False,
) -> str:
    """Drain a text stream into ``rec``; stash partial text before re-raise.

    ADR 0060 §3 — a cancelled/erroring stream still records what it managed
    to return; an empty completion is an ``empty_response`` failure.
    """
    parts: list[str] = []
    try:
        async for piece in stream:
            parts.append(piece)
    except BaseException:
        rec.response_text = "".join(parts).strip() or None
        raise
    content = "".join(parts)
    if strip:
        content = content.strip()
    if not content:
        rec.fail(
            "empty_response",
            {"kind": "empty_response", "message": "LLM returned empty content"},
        )
        raise RuntimeError("LLM returned empty content")
    rec.response_text = content
    return content


async def complete_json(
    *,
    tier: ModelTier,
    system: str,
    user: str,
    temperature: float = 0.4,
) -> str:
    """JSON completion via streaming so Stop can aclose mid-response."""
    from internal.llm import router as R

    resolved = R.resolve_llm_model(tier)
    lc = (
        None
        if resolved.provider_type == "vertex_ai"
        else R._lc_chat_model(resolved, temperature=temperature, json_mode=True)
    )
    kwargs: dict = {}
    if resolved.provider_type == "vertex_ai":
        model = gemini_catalog_id(resolved.model_id)
    elif lc is not None:
        model = lc[1]
    else:
        kwargs = _base_kwargs(tier, temperature)
        model = str(kwargs["model"])
        kwargs["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        kwargs["response_format"] = {"type": "json_object"}
        kwargs["stream"] = True
        # Ask for a final usage chunk (dropped for providers that don't support it).
        kwargs["stream_options"] = {"include_usage": True}
    with track(
        kind="chat_json",
        tier=tier,
        model=model,
        temperature=temperature,
        system=system,
        user=user,
    ) as rec:
        if resolved.provider_type == "vertex_ai":
            stream = _vertex_astream_text(
                resolved=resolved,
                system=system,
                user=user,
                temperature=temperature,
                json_mode=True,
                usage_sink=rec.set_usage,
                on_first_token=rec.mark_first_token,
            )
        elif lc is not None:
            stream = _lc_astream_text(
                chat=lc[0],
                model=model,
                system=system,
                user=user,
                usage_sink=rec.set_usage,
                on_first_token=rec.mark_first_token,
            )
        else:
            stream = _astream_completion(
                model=model,
                kwargs=kwargs,
                usage_sink=rec.set_usage,
                on_first_token=rec.mark_first_token,
            )
        return await _drain_text_stream(stream, rec)


async def _complete_vertex_text(
    *,
    tier: ModelTier,
    resolved: Any,
    system: str,
    user: str,
    temperature: float,
) -> str:
    model = gemini_catalog_id(resolved.model_id)
    with track(
        kind="chat_text",
        tier=tier,
        model=model,
        temperature=temperature,
        system=system,
        user=user,
    ) as rec:
        content = await _vertex_complete_text(
            resolved=resolved,
            system=system,
            user=user,
            temperature=temperature,
            usage_sink=rec.set_usage,
        )
        if not content:
            rec.fail(
                "empty_response",
                {"kind": "empty_response", "message": "LLM returned empty content"},
            )
            raise RuntimeError("LLM returned empty content")
        rec.response_text = content
        return rec.response_text


async def complete_text(
    *,
    tier: ModelTier,
    system: str,
    user: str,
    temperature: float = 0.5,
) -> str:
    from internal.llm import router as R

    resolved = R.resolve_llm_model(tier)
    if resolved.provider_type == "vertex_ai":
        return await _complete_vertex_text(
            tier=tier,
            resolved=resolved,
            system=system,
            user=user,
            temperature=temperature,
        )
    lc = R._lc_chat_model(resolved, temperature=temperature)
    if lc is not None:
        chat, model = lc
        with track(
            kind="chat_text",
            tier=tier,
            model=model,
            temperature=temperature,
            system=system,
            user=user,
        ) as rec:
            return await _drain_text_stream(
                _lc_astream_text(
                    chat=chat,
                    model=model,
                    system=system,
                    user=user,
                    usage_sink=rec.set_usage,
                    on_first_token=rec.mark_first_token,
                ),
                rec,
                strip=True,
            )
    kwargs = _base_kwargs(tier, temperature)
    model = str(kwargs["model"])
    kwargs["messages"] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    with track(
        kind="chat_text",
        tier=tier,
        model=model,
        temperature=temperature,
        system=system,
        user=user,
    ) as rec:
        try:
            response = cast("litellm.ModelResponse", await litellm.acompletion(**kwargs))
        except Exception as exc:
            if _is_provider_failure(exc):
                raise _wrap_provider_error(exc, model=model) from exc
            raise
        content = response.choices[0].message.content
        if not content:
            rec.fail(
                "empty_response",
                {"kind": "empty_response", "message": "LLM returned empty content"},
            )
            raise RuntimeError("LLM returned empty content")
        rec.set_usage(getattr(response, "usage", None))
        rec.response_text = content.strip()
        return rec.response_text


def _astream_text_plan(
    resolved: Any,
    tier: ModelTier,
    temperature: float,
    system: str,
    user: str,
) -> tuple[Any, dict, str]:
    from internal.llm import router as R

    lc = (
        None
        if resolved.provider_type == "vertex_ai"
        else R._lc_chat_model(resolved, temperature=temperature)
    )
    kwargs: dict = {}
    if resolved.provider_type == "vertex_ai":
        model = gemini_catalog_id(resolved.model_id)
    elif lc is not None:
        model = lc[1]
    else:
        kwargs = _base_kwargs(tier, temperature)
        model = str(kwargs["model"])
        kwargs["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
    return lc, kwargs, model


async def astream_text(
    *,
    tier: ModelTier,
    system: str,
    user: str,
    temperature: float = 0.5,
) -> AsyncIterator[str]:
    """Yield assistant text pieces as the model streams them; aclose on cancel."""
    from internal.llm import router as R

    resolved = R.resolve_llm_model(tier)
    lc, kwargs, model = _astream_text_plan(resolved, tier, temperature, system, user)
    with track(
        kind="chat_text",
        tier=tier,
        model=model,
        temperature=temperature,
        system=system,
        user=user,
    ) as rec:
        if resolved.provider_type == "vertex_ai":
            stream = _vertex_astream_text(
                resolved=resolved,
                system=system,
                user=user,
                temperature=temperature,
                usage_sink=rec.set_usage,
                on_first_token=rec.mark_first_token,
            )
        elif lc is not None:
            stream = _lc_astream_text(
                chat=lc[0],
                model=model,
                system=system,
                user=user,
                usage_sink=rec.set_usage,
                on_first_token=rec.mark_first_token,
            )
        else:
            stream = _astream_completion(
                model=model,
                kwargs=kwargs,
                usage_sink=rec.set_usage,
                on_first_token=rec.mark_first_token,
            )
        parts: list[str] = []
        try:
            async for piece in stream:
                parts.append(piece)
                yield piece
        except BaseException:
            rec.response_text = "".join(parts).strip() or None
            raise
        rec.response_text = "".join(parts)
