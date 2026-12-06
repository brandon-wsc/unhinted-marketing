# pyright: reportUnusedFunction=false
from __future__ import annotations

import litellm

from internal.config import settings
from internal.llm.resolve import (
    bundle_has_credentials,
    effective_api_base,
    env_has_llm_credentials,
    litellm_model_id,
    resolve_image,
    resolve_llm_model,
)

from .types import ModelTier


def configure_litellm() -> None:
    litellm.drop_params = True


def has_llm_credentials() -> bool:
    return env_has_llm_credentials() or bundle_has_credentials()


def resolve_model(tier: ModelTier) -> str:
    return resolve_llm_model(tier).model_id


def resolve_image_model() -> str | None:
    """Configured image-gen model, or None when unset / blank."""
    resolved = resolve_image()
    if resolved is None:
        return None
    raw = (resolved.model_id or "").strip()
    return raw or None


def _litellm_model(
    model: str,
    api_base: str | None = None,
    provider_type: str = "openai",
) -> str:
    return litellm_model_id(model, provider_type, api_base)


def _base_kwargs(tier: ModelTier, temperature: float) -> dict:
    from internal.llm import router as R

    R.configure_litellm()
    resolved = R.resolve_llm_model(tier)
    raw = R.resolve_model(tier)
    api_base = effective_api_base(resolved.provider_type, resolved.api_base)
    model = _litellm_model(raw, api_base, resolved.provider_type)
    kwargs: dict = {
        "model": model,
        "temperature": temperature,
        "timeout": settings.llm_timeout_seconds,
    }
    if api_base:
        kwargs["api_base"] = api_base
    if resolved.api_key:
        kwargs["api_key"] = resolved.api_key
    return kwargs
