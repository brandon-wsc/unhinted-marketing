# pyright: reportUnusedFunction=false
from __future__ import annotations

import logging

import httpx
from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BadRequestError,
    InvalidRequestError,
    NotFoundError,
    RateLimitError,
    Timeout,
    UnsupportedParamsError,
)

from internal.llm.ssrf import ResponseTooLargeError, UnsafeUrlError

from .types import LlmProviderError

logger = logging.getLogger(__name__)


def _google_status_error(exc: BaseException, model: str) -> LlmProviderError:
    code = int(getattr(exc, "code", 0) or 0)
    if code in (401, 403):
        return LlmProviderError(
            f"LLM authentication failed for {model}. Check the Vertex Express API key.",
            model=model,
            kind="auth",
        )
    if code == 429:
        return LlmProviderError(
            f"LLM rate limit hit for {model}. Try again shortly.",
            model=model,
            kind="rate_limit",
        )
    if code == 404:
        return LlmProviderError(
            f"Model {model} was not found on Vertex Express. Check the model id.",
            model=model,
            kind="unsupported",
        )
    if 400 <= code < 500:
        return LlmProviderError(
            f"LLM rejected the request for {model} (bad model id or unsupported params).",
            model=model,
            kind="bad_request",
        )
    return LlmProviderError(
        f"LLM call failed for {model}: {str(exc)[:240]}",
        model=model,
        kind="provider",
    )


def _wrap_google_genai_error(exc: BaseException, *, model: str) -> LlmProviderError:
    try:
        from google.genai.errors import APIError
    except ImportError:
        APIError = ()
    if isinstance(exc, APIError):
        return _google_status_error(exc, model)
    if isinstance(exc, TimeoutError):
        return LlmProviderError(
            f"LLM timed out talking to {model}. Check network and that the Express key is valid.",
            model=model,
            kind="timeout",
        )
    return _wrap_provider_error(exc, model=model)


def _looks_like_unsupported_image(text: str) -> bool:
    lower = text.lower()
    return any(
        tip in lower
        for tip in (
            "does not support",
            "doesn't support",
            "not support",
            "unsupported",
            "not supported",
            "image_generation not",
            "no endpoint",
            "unknown model for image",
            "not a valid model",
            "is not a valid model",
            "model_not_found",
            "does not exist",
            "invalid model",
            "not available for image",
            "images generations",
            "/images/generations",
        )
    )


def _wrap_typed_provider_error(exc: BaseException, model: str) -> LlmProviderError | None:
    if isinstance(exc, Timeout):
        return LlmProviderError(
            f"LLM timed out talking to {model}. Check network, LLM_API_BASE, and that the model is reachable.",
            model=model,
            kind="timeout",
        )
    if isinstance(exc, APIConnectionError):
        return LlmProviderError(
            f"Could not connect to LLM endpoint for {model}. Check LLM_API_BASE / network.",
            model=model,
            kind="connection",
        )
    if isinstance(exc, AuthenticationError):
        return LlmProviderError(
            f"LLM authentication failed for {model}. Check OPENAI_API_KEY (or provider key).",
            model=model,
            kind="auth",
        )
    if isinstance(exc, RateLimitError):
        return LlmProviderError(
            f"LLM rate limit hit for {model}. Try again shortly.",
            model=model,
            kind="rate_limit",
        )
    return None


def _unsupported_image_error(model: str) -> LlmProviderError:
    return LlmProviderError(
        f"Model {model} cannot generate images (wrong or chat-only model). "
        "Set LLM_IMAGE_MODEL to an image-capable id (e.g. dall-e-3).",
        model=model,
        kind="unsupported",
    )


def _wrap_request_provider_error(
    exc: BaseException, model: str, text: str
) -> LlmProviderError | None:
    if isinstance(exc, (NotFoundError, UnsupportedParamsError)) or _looks_like_unsupported_image(
        text
    ):
        return _unsupported_image_error(model)
    if isinstance(exc, (BadRequestError, InvalidRequestError)):
        if _looks_like_unsupported_image(text):
            return _unsupported_image_error(model)
        return LlmProviderError(
            f"LLM rejected the request for {model} (bad model id or unsupported params). Check LLM_*_MODEL.",
            model=model,
            kind="bad_request",
        )
    return None


def _wrap_message_provider_error(text: str, model: str) -> LlmProviderError:
    lower = text.lower()
    if "timeout" in lower:
        return LlmProviderError(
            f"LLM timed out talking to {model}. Check network, LLM_API_BASE, and that the model is reachable.",
            model=model,
            kind="timeout",
        )
    if "auth" in lower or "unauthorized" in lower or "invalid api key" in lower:
        return LlmProviderError(
            f"LLM authentication failed for {model}. Check API key / LLM_API_BASE.",
            model=model,
            kind="auth",
        )
    return LlmProviderError(
        f"LLM call failed for {model}: {text[:240]}",
        model=model,
        kind="provider",
    )


def _wrap_provider_error(exc: BaseException, *, model: str) -> LlmProviderError:
    typed = _wrap_typed_provider_error(exc, model)
    if typed is not None:
        return typed
    text = str(exc)
    request_error = _wrap_request_provider_error(exc, model, text)
    if request_error is not None:
        return request_error
    return _wrap_message_provider_error(text, model)


def _wrap_http_image_error(response: httpx.Response, *, model: str) -> LlmProviderError:
    text = (response.text or "")[:500]
    code = int(response.status_code)
    if code in (401, 403):
        return LlmProviderError(
            f"LLM authentication failed for {model}. Check API key / LLM_API_BASE.",
            model=model,
            kind="auth",
        )
    if code == 429:
        return LlmProviderError(
            f"LLM rate limit hit for {model}. Try again shortly.",
            model=model,
            kind="rate_limit",
        )
    if code == 404 or _looks_like_unsupported_image(text):
        return LlmProviderError(
            f"Model {model} cannot generate images (wrong or chat-only model). "
            "Set LLM_IMAGE_MODEL to an image-capable id (e.g. dall-e-3).",
            model=model,
            kind="unsupported",
        )
    if 400 <= code < 500:
        logger.warning("image HTTP %s for %s: %s", code, model, text[:500])
        return LlmProviderError(
            f"LLM rejected the request for {model} (bad model id or unsupported params). Check LLM_*_MODEL.",
            model=model,
            kind="bad_request",
        )
    return LlmProviderError(
        f"LLM call failed for {model}: {text[:240]}",
        model=model,
        kind="provider",
    )


def _wrap_compat_http_exc(exc: BaseException, *, model: str) -> LlmProviderError:
    if isinstance(exc, ResponseTooLargeError):
        return LlmProviderError(
            f"LLM endpoint returned an oversized response for {model}.",
            model=model,
            kind="provider",
        )
    if isinstance(exc, UnsafeUrlError):
        return LlmProviderError(
            f"Could not connect to LLM endpoint for {model}. Check LLM_API_BASE / network.",
            model=model,
            kind="connection",
        )
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return LlmProviderError(
            f"LLM timed out talking to {model}. Check network, LLM_API_BASE, and that the model is reachable.",
            model=model,
            kind="timeout",
        )
    if isinstance(exc, httpx.HTTPError):
        return LlmProviderError(
            f"Could not connect to LLM endpoint for {model}. Check LLM_API_BASE / network.",
            model=model,
            kind="connection",
        )
    return _wrap_provider_error(exc, model=model)


def _is_provider_failure(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            Timeout,
            APIConnectionError,
            AuthenticationError,
            RateLimitError,
            BadRequestError,
            InvalidRequestError,
            NotFoundError,
            UnsupportedParamsError,
        ),
    ):
        return True
    text = str(exc).lower()
    return any(
        tip in text
        for tip in (
            "timeout",
            "connection timed out",
            "connection error",
            "authentication",
            "unauthorized",
            "invalid api key",
            "model_not_found",
            "does not exist",
            "invalid model",
            "does not support",
            "doesn't support",
            "not support",
            "unsupported",
            "not supported",
        )
    )
