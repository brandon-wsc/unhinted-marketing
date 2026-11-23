# pyright: reportDeprecated=false, reportUnnecessaryTypeIgnoreComment=false
"""Per-turn LLM credential resolution (ADR 0020).

A company bundle is preloaded in ``company_llm_scope`` (async, one DB read +
decrypt of referenced keys). Sync callers (``_base_kwargs``, ``lc_harness_model``)
read the contextvar — they never query the DB.

Unbound (no scope / ``company_id is None``) or a NULL routing slot falls back
to env. A slot that points at a row whose key cannot be decrypted raises
``LlmProviderError`` at resolve time — it must not silently bill the platform key.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from internal.config import settings
from internal.llm.keys import ByokEncryptionError, decrypt_key, mask_key

logger = logging.getLogger(__name__)

Source = Literal["env", "org"]
ProviderType = Literal["openai", "anthropic", "openai_compatible", "gemini", "vertex_ai"]
# Express REST host (SDK + documented generateContent). Not a LiteLLM api_base.
VERTEX_AI_EXPRESS_API_BASE = "https://aiplatform.googleapis.com/v1/publishers/google"


@dataclass(frozen=True)
class ResolvedModel:
    model_id: str
    api_key: str | None
    api_base: str | None
    provider_type: ProviderType
    source: Source
    key_last4: str | None


@dataclass(frozen=True)
class FailedOrgSlot:
    """Routing points here but the provider key could not be decrypted."""

    model_id: str


OrgSlot = ResolvedModel | FailedOrgSlot | None


@dataclass(frozen=True)
class CompanyLlmBundle:
    cheap: OrgSlot = None
    medium: OrgSlot = None
    strong: OrgSlot = None
    image: OrgSlot = None

    def has_provider(self) -> bool:
        return any(
            isinstance(slot, ResolvedModel)
            for slot in (self.cheap, self.medium, self.strong, self.image)
        )


_bundle: ContextVar[CompanyLlmBundle | None] = ContextVar("byok_llm_bundle", default=None)


def current_bundle() -> CompanyLlmBundle | None:
    return _bundle.get()


@contextmanager
def llm_bundle_scope(bundle: CompanyLlmBundle | None) -> Iterator[None]:
    """Sync test / inner hook: pin a prebuilt bundle (or None = unbound)."""
    token = _bundle.set(bundle)
    try:
        yield
    finally:
        _bundle.reset(token)


def _env_vertex_express_key() -> str | None:
    """Express key from env. Never ``GEMINI_API_KEY`` (that is AI Studio).

    Prefer ``VERTEX_AI_API_KEY``. Else the SDK pair ``GOOGLE_API_KEY`` +
    ``GOOGLE_GENAI_USE_VERTEXAI=true``. The flag is read, never written.
    """
    explicit = (settings.vertex_ai_api_key or "").strip()
    if explicit:
        return explicit
    if settings.google_genai_use_vertexai:
        raw = (settings.google_api_key or "").strip()
        return raw or None
    return None


def env_has_llm_credentials() -> bool:
    return bool(
        (settings.openai_api_key or "").strip()
        or (settings.anthropic_api_key or "").strip()
        or (settings.gemini_api_key or "").strip()
        or _env_vertex_express_key()
    )


def bundle_has_credentials() -> bool:
    bundle = _bundle.get()
    return bool(bundle is not None and bundle.has_provider())


_LITELLM_OPENAI_PREFIX = "openai/"
_LITELLM_OPENROUTER_PREFIX = "openrouter/"


def openai_compat_model_id(model_id: str) -> str:
    """Catalog id for an OpenAI-compatible base URL (keep OpenRouter org/model).

    Strips LiteLLM's ``openai/`` and ``openrouter/`` provider prefixes. Slash
    slugs such as ``deepseek/deepseek-v4-flash-0731`` stay intact so the proxy
    receives the catalog id, not the last path segment. ``anthropic/…`` is
    left alone — on OpenRouter that is the catalog prefix, not a LiteLLM
    reason to drop the org.
    """
    lowered = model_id.lower()
    if lowered.startswith(_LITELLM_OPENAI_PREFIX) or lowered.startswith(
        _LITELLM_OPENROUTER_PREFIX
    ):
        return model_id.split("/", 1)[1]
    return model_id


def prefix_litellm_model(model_id: str, api_base: str | None) -> str:
    """When a custom api_base is set, force the OpenAI-compatible LiteLLM client.

    Bare ids like ``deepseek-chat`` make LiteLLM pick the native Deepseek
    provider and ignore a custom api_base. Prefix ``openai/`` so the request
    goes through the OpenAI-compatible HTTP client.

    Slash slugs (OpenRouter ``org/model``) get the same prefix. ``openai/`` is
    already the compat client; ``openrouter/org/model`` is rewritten to
    ``openai/org/model`` so LiteLLM does not use the native OpenRouter
    provider (which ignores api_base).
    """
    if not (api_base or "").strip():
        return model_id
    lowered = model_id.lower()
    if lowered.startswith(_LITELLM_OPENAI_PREFIX):
        return model_id
    if lowered.startswith(_LITELLM_OPENROUTER_PREFIX):
        return f"openai/{model_id.split('/', 1)[1]}"
    return f"openai/{model_id}"


_LITELLM_GEMINI_PREFIX = "gemini/"
_LITELLM_IMAGEN_PREFIX = "imagen/"


def gemini_litellm_model_id(model_id: str) -> str:
    """Force LiteLLM's native Gemini HTTP client (never the OpenAI-compat prefix)."""
    lowered = model_id.lower()
    if lowered.startswith(_LITELLM_GEMINI_PREFIX) or lowered.startswith(_LITELLM_IMAGEN_PREFIX):
        return model_id
    if lowered.startswith("vertex_ai/"):
        model_id = model_id.split("/", 1)[1]
        lowered = model_id.lower()
    if lowered.startswith("publishers/google/models/"):
        model_id = model_id.split("/", 3)[-1]
        lowered = model_id.lower()
    if lowered.startswith("models/"):
        model_id = model_id.split("/", 1)[1]
    return f"gemini/{model_id}"


def gemini_catalog_id(model_id: str) -> str:
    """Bare Gemini/Imagen id for GoogleModel (strip LiteLLM / Vertex resource prefixes)."""
    leaf = model_id
    lowered = leaf.lower()
    if lowered.startswith(_LITELLM_GEMINI_PREFIX) or lowered.startswith(_LITELLM_IMAGEN_PREFIX):
        leaf = leaf.split("/", 1)[1]
        lowered = leaf.lower()
    if lowered.startswith("vertex_ai/"):
        leaf = leaf.split("/", 1)[1]
        lowered = leaf.lower()
    if lowered.startswith("publishers/google/models/"):
        leaf = leaf.split("/", 3)[-1]
        lowered = leaf.lower()
    if lowered.startswith("models/"):
        leaf = leaf.split("/", 1)[1]
    return leaf


def litellm_model_id(
    model_id: str,
    provider_type: str,
    api_base: str | None,
) -> str:
    """LiteLLM model string for a resolved provider.

    ``gemini`` (AI Studio) uses the native ``gemini/`` HTTP client. ``vertex_ai``
    is not a LiteLLM path — callers must use ``genai.Client(vertexai=True)``
    (ADR 0021 §4). ``openai_compatible`` (or any custom base) keeps
    ``prefix_litellm_model``.
    """
    ptype = (provider_type or "").strip()
    if ptype == "gemini":
        return gemini_litellm_model_id(model_id)
    if ptype == "vertex_ai":
        return gemini_catalog_id(model_id)
    if ptype == "openai_compatible" or (api_base or "").strip():
        return prefix_litellm_model(model_id, api_base)
    return model_id


def effective_api_base(provider_type: str, api_base: str | None) -> str | None:
    """Native Google types ignore a stored base; Express uses a fixed publishers host."""
    ptype = (provider_type or "").strip()
    if ptype == "gemini":
        return None
    if ptype == "vertex_ai":
        return VERTEX_AI_EXPRESS_API_BASE
    return (api_base or "").strip() or None


def _env_provider_type(model_id: str) -> ProviderType:
    if (settings.llm_api_base or "").strip():
        return "openai_compatible"
    lowered = model_id.lower()
    if "claude" in lowered or lowered.startswith("anthropic"):
        return "anthropic"
    if (
        "gemini" in lowered
        or lowered.startswith("imagen")
        or "/imagen" in lowered
        or lowered.startswith(_LITELLM_IMAGEN_PREFIX)
        or lowered.startswith("vertex_ai/")
    ):
        # GEMINI_API_KEY wins so existing AI Studio env deploys stay bit-identical.
        # Never treat GEMINI_API_KEY as Express.
        if (settings.gemini_api_key or "").strip():
            return "gemini"
        if _env_vertex_express_key():
            return "vertex_ai"
        return "gemini"
    return "openai"


def _env_api_key(provider_type: ProviderType) -> str | None:
    if provider_type == "anthropic":
        raw = (settings.anthropic_api_key or "").strip()
        return raw or None
    if provider_type == "gemini":
        raw = (settings.gemini_api_key or "").strip()
        return raw or None
    if provider_type == "vertex_ai":
        return _env_vertex_express_key()
    raw = (settings.openai_api_key or "").strip()
    return raw or None


def _env_chat(tier: str) -> ResolvedModel:
    mapping = {
        "cheap": settings.llm_cheap_model,
        "medium": settings.llm_medium_model,
        "strong": settings.llm_strong_model,
    }
    model_id = mapping[tier]
    provider_type = _env_provider_type(model_id)
    api_key = _env_api_key(provider_type)
    api_base = (settings.llm_api_base or "").strip() or None
    return ResolvedModel(
        model_id=model_id,
        api_key=api_key,
        api_base=api_base,
        provider_type=provider_type,
        source="env",
        key_last4=mask_key(api_key) if api_key else None,
    )


def _env_image() -> ResolvedModel | None:
    raw = (settings.llm_image_model or "").strip()
    if not raw:
        return None
    provider_type = _env_provider_type(raw)
    api_key = _env_api_key(provider_type)
    api_base = (settings.llm_api_base or "").strip() or None
    return ResolvedModel(
        model_id=raw,
        api_key=api_key,
        api_base=api_base,
        provider_type=provider_type,
        source="env",
        key_last4=mask_key(api_key) if api_key else None,
    )


def _tier_slot(tier: Any) -> str:
    return str(getattr(tier, "value", tier))


def _raise_decrypt_failed(model_id: str) -> None:
    from internal.llm.router import LlmProviderError

    raise LlmProviderError(
        f"Could not decrypt the org API key for model {model_id}. "
        "Check BYOK_ENCRYPTION_KEY.",
        model=model_id,
        kind="auth",
    )


def resolve_llm_model(tier: Any) -> ResolvedModel:
    slot_name = _tier_slot(tier)
    bundle = _bundle.get()
    if bundle is not None:
        slot = getattr(bundle, slot_name)
        if isinstance(slot, FailedOrgSlot):
            _raise_decrypt_failed(slot.model_id)
        if isinstance(slot, ResolvedModel):
            return slot
    return _env_chat(slot_name)


def resolve_image() -> ResolvedModel | None:
    bundle = _bundle.get()
    if bundle is not None:
        slot = bundle.image
        if isinstance(slot, FailedOrgSlot):
            _raise_decrypt_failed(slot.model_id)
        if isinstance(slot, ResolvedModel):
            return slot
    return _env_image()


def _slot_from_model(
    model: Any,
    providers: dict[uuid.UUID, Any],
    *,
    expected_capability: str,
) -> OrgSlot:
    if model is None:
        return None
    cap = (getattr(model, "capability", None) or "").strip()
    if cap and cap != expected_capability:
        logger.warning(
            "BYOK routing skipped model %s: capability %s != %s",
            model.id,
            cap,
            expected_capability,
        )
        return None
    provider = providers.get(model.provider_id)
    if provider is None:
        logger.warning("BYOK routing skipped model %s: provider missing", model.id)
        return None
    try:
        api_key = decrypt_key(provider.api_key_encrypted)
    except ByokEncryptionError:
        return FailedOrgSlot(model_id=str(model.model_id))
    ptype = str(provider.provider_type or "openai")
    if ptype not in ("openai", "anthropic", "openai_compatible", "gemini", "vertex_ai"):
        ptype = "openai"
    api_base = effective_api_base(ptype, provider.api_base)
    return ResolvedModel(
        model_id=str(model.model_id),
        api_key=api_key,
        api_base=api_base,
        provider_type=ptype,  # type: ignore[arg-type]
        source="org",
        key_last4=provider.key_last4 or mask_key(api_key),
    )


async def load_company_llm_bundle(
    db: AsyncSession,
    company_id: uuid.UUID,
) -> CompanyLlmBundle:
    from internal.memory import repos

    routing = await repos.get_byok_routing(db, company_id)
    if routing is None:
        return CompanyLlmBundle()
    ids = [
        mid
        for mid in (
            routing.cheap_model_id,
            routing.medium_model_id,
            routing.strong_model_id,
            routing.image_model_id,
        )
        if mid is not None
    ]
    models = await repos.list_byok_models_by_ids(db, company_id, ids)
    by_id = {m.id: m for m in models}
    provider_ids = list({m.provider_id for m in models})
    providers = {
        p.id: p
        for p in await repos.list_byok_providers_by_ids(db, company_id, provider_ids)
    }
    return CompanyLlmBundle(
        cheap=_slot_from_model(
            by_id.get(routing.cheap_model_id) if routing.cheap_model_id else None,
            providers,
            expected_capability="chat",
        ),
        medium=_slot_from_model(
            by_id.get(routing.medium_model_id) if routing.medium_model_id else None,
            providers,
            expected_capability="chat",
        ),
        strong=_slot_from_model(
            by_id.get(routing.strong_model_id) if routing.strong_model_id else None,
            providers,
            expected_capability="chat",
        ),
        image=_slot_from_model(
            by_id.get(routing.image_model_id) if routing.image_model_id else None,
            providers,
            expected_capability="image",
        ),
    )


@asynccontextmanager
async def company_llm_scope(
    db: AsyncSession,
    company_id: uuid.UUID | None,
) -> AsyncIterator[None]:
    bundle: CompanyLlmBundle | None = None
    if company_id is not None:
        bundle = await load_company_llm_bundle(db, company_id)
    with llm_bundle_scope(bundle):
        yield
