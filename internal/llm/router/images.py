# pyright: reportUnusedFunction=false
from __future__ import annotations

from typing import Any

import httpx
import litellm

from internal.config import settings
from internal.llm.recorder import track
from internal.llm.resolve import (
    Source,
    effective_api_base,
    gemini_catalog_id,
    openai_compat_model_id,
)
from internal.llm.ssrf import BYOK_PROBE_TIMEOUT_SECONDS, UnsafeUrlError

from .errors import (
    _is_provider_failure,
    _wrap_compat_http_exc,
    _wrap_http_image_error,
    _wrap_provider_error,
)
from .routing import _litellm_model
from .types import LlmProviderError
from .vertex import _vertex_generate_image


def _b64_data_url(raw: str) -> str:
    mime = "image/jpeg" if raw.startswith("/9j/") else "image/png"
    return f"data:{mime};base64,{raw}"


def _dict_inline_b64(part: dict) -> str | None:
    inline = part.get("inlineData") or part.get("inline_data") or {}
    if isinstance(inline, dict) and inline.get("data"):
        return str(inline["data"])
    for key in ("b64_json", "b64", "bytesBase64Encoded", "data"):
        val = part.get(key)
        if val and key != "data":
            return str(val)
    return None


def _attr_inline_b64(part: Any) -> str | None:
    for attr in ("b64_json", "b64", "bytesBase64Encoded"):
        val = getattr(part, attr, None)
        if val:
            return str(val)
    inline = getattr(part, "inline_data", None) or getattr(part, "inlineData", None)
    if inline is None:
        return None
    data = inline.get("data") if isinstance(inline, dict) else getattr(inline, "data", None)
    return str(data) if data else None


def _inline_b64(part: Any) -> str | None:
    if isinstance(part, dict):
        return _dict_inline_b64(part)
    return _attr_inline_b64(part)


def _field_or_key(response: Any, name: str) -> Any:
    value = getattr(response, name, None)
    if value is None and isinstance(response, dict):
        return response.get(name)
    return value


def _candidate_inline_b64(candidates: Any) -> str | None:
    if not candidates:
        return None
    first = candidates[0]
    content = first.get("content") if isinstance(first, dict) else getattr(first, "content", None)
    if content is None:
        return None
    parts = content.get("parts") if isinstance(content, dict) else getattr(content, "parts", None)
    if not parts:
        return None
    for part in parts:
        found = _inline_b64(part)
        if found:
            return found
    return None


def _gemini_inline_b64(response: Any) -> str | None:
    found = _candidate_inline_b64(_field_or_key(response, "candidates"))
    if found:
        return found
    images = _field_or_key(response, "images")
    if images:
        return _inline_b64(images[0])
    return None


def _data_item_url(first: Any) -> str | None:
    b64 = first.get("b64_json") if isinstance(first, dict) else getattr(first, "b64_json", None)
    if b64:
        return _b64_data_url(str(b64))
    inline = _inline_b64(first)
    if inline:
        return _b64_data_url(inline)
    url = first.get("url") if isinstance(first, dict) else getattr(first, "url", None)
    if url:
        return str(url)
    return None


def image_result_to_url(response: Any) -> str | None:
    """Normalize OpenAI Images or Gemini inline-b64 responses to a hostable ref.

    Inline bytes win over a provider ``url`` — they persist without a fetch
    (ADR 0043 §2); the URL path is only for providers that return no bytes.
    """
    data = getattr(response, "data", None)
    if data is None and isinstance(response, dict):
        data = response.get("data")
    if data:
        found = _data_item_url(data[0])
        if found:
            return found
    gemini = _gemini_inline_b64(response)
    if gemini:
        return _b64_data_url(gemini)
    return None


async def _vertex_image_url(resolved: Any, prompt: str) -> str:
    model = gemini_catalog_id(resolved.model_id)
    with track(
        kind="image", tier=None, model=model, temperature=None, system=None, user=prompt
    ) as rec:
        response = await _vertex_generate_image(resolved=resolved, prompt=prompt)
        rec.set_usage(getattr(response, "usage_metadata", None))
        url = image_result_to_url(response)
        if url:
            rec.response_text = url
            return rec.response_text
        raise LlmProviderError(
            f"Image model {model} response had neither url nor b64_json.",
            model=model,
            kind="provider",
        )


def _reraise_dedicated_image(exc: BaseException, catalog: str) -> None:
    if isinstance(
        exc, (UnsafeUrlError, httpx.HTTPError, TimeoutError, OSError)
    ) or _is_provider_failure(exc):
        raise _wrap_compat_http_exc(exc, model=catalog) from exc


async def _dedicated_image_url(
    *,
    prompt: str,
    api_base: str,
    api_key: str | None,
    source: Source,
    catalog: str,
    timeout: float,
) -> str:
    with track(
        kind="image", tier=None, model=catalog, temperature=None, system=None, user=prompt
    ) as rec:
        try:
            from internal.llm import router as R

            response = await R.post_dedicated_image(
                api_base=api_base,
                api_key=api_key,
                source=source,
                model=catalog,
                prompt=prompt,
                timeout=timeout,
            )
        except Exception as exc:
            _reraise_dedicated_image(exc, catalog)
            raise
        if response.status_code >= 400:
            raise _wrap_http_image_error(response, model=catalog)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            rec.set_usage(payload.get("usage"))
        url = image_result_to_url(payload)
        if url:
            rec.response_text = url
            return rec.response_text
        raise LlmProviderError(
            f"Image model {catalog} response had neither url nor b64_json.",
            model=catalog,
            kind="provider",
        )


async def _litellm_image_url(
    *,
    prompt: str,
    size: str,
    raw: str,
    api_base: str | None,
    api_key: str | None,
    ptype: str,
) -> str:
    model = _litellm_model(raw, api_base, ptype)
    kwargs: dict = {
        "model": model,
        "prompt": prompt,
        "size": size,
        "timeout": settings.llm_timeout_seconds,
    }
    if api_base:
        kwargs["api_base"] = api_base
    if api_key:
        kwargs["api_key"] = api_key

    with track(
        kind="image", tier=None, model=model, temperature=None, system=None, user=prompt
    ) as rec:
        try:
            response = await litellm.aimage_generation(**kwargs)
        except Exception as exc:
            if _is_provider_failure(exc):
                raise _wrap_provider_error(exc, model=model) from exc
            raise

        rec.set_usage(getattr(response, "usage", None))
        url = image_result_to_url(response)
        if url:
            rec.response_text = url
            return rec.response_text
        raise LlmProviderError(
            f"Image model {model} response had neither url nor b64_json.",
            model=model,
            kind="provider",
        )


async def generate_image(*, prompt: str, size: str = "1024x1024") -> str:
    """Call the configured image model; return a hostable URL.

    Raises ``LlmProviderError`` when the model is missing, chat-only, or the
    provider rejects the request — callers must surface this to the UI.
    """
    from internal.llm import router as R

    raw = R.resolve_image_model()
    if not raw:
        raise LlmProviderError(
            "No image model configured (set LLM_IMAGE_MODEL, e.g. dall-e-3). "
            "Chat-only models cannot generate images.",
            kind="unsupported",
        )
    if raw.lower() == "placeholder":
        raise LlmProviderError(
            "LLM_IMAGE_MODEL=placeholder — mock mode is handled by the session node.",
            model=raw,
            kind="unsupported",
        )

    resolved = R.resolve_image()
    if resolved is not None and resolved.provider_type == "vertex_ai":
        return await _vertex_image_url(resolved, prompt)

    R.configure_litellm()
    ptype = resolved.provider_type if resolved is not None else "openai"
    api_base = effective_api_base(ptype, resolved.api_base) if resolved is not None else None
    api_key = resolved.api_key if resolved is not None else None
    source = resolved.source if resolved is not None else "env"
    catalog = openai_compat_model_id(raw)
    timeout = float(settings.llm_timeout_seconds)

    if api_base and ptype in ("openai", "openai_compatible"):
        kind = await R.resolve_compat_image_api(
            api_base=api_base,
            api_key=api_key,
            source=source,
            timeout=float(BYOK_PROBE_TIMEOUT_SECONDS),
        )
        if kind == "dedicated":
            return await _dedicated_image_url(
                prompt=prompt,
                api_base=api_base,
                api_key=api_key,
                source=source,
                catalog=catalog,
                timeout=timeout,
            )

    return await _litellm_image_url(
        prompt=prompt,
        size=size,
        raw=raw,
        api_base=api_base,
        api_key=api_key,
        ptype=ptype,
    )
