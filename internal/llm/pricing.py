"""Rough per-call USD estimates for eval/cost reporting — never authoritative.

Primary source is LiteLLM's ``model_cost`` map: fetched from upstream
``model_prices_and_context_window.json`` at litellm import, falling back to the
bundled snapshot (see ``LITELLM_MODEL_COST_MAP_URL`` /
``LITELLM_LOCAL_MODEL_COST_MAP``). ``PRICE_PER_1M`` stays as the
hand-maintained gap-fill for ids LiteLLM does not know (dated Anthropic
aliases, image models, …). Unknown models return ``None`` so reports show
``usd: null`` instead of an invented number.
"""

from __future__ import annotations

from typing import Any

# (input, output) USD per 1M tokens — provider list prices; gap-fill only.
PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5": (1.25, 10.00),
    "claude-3-5-haiku-20241022": (0.80, 4.00),
    "claude-sonnet-4-20250514": (3.00, 15.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}

# Provider/router prefixes that wrap a catalog id (see internal/llm/resolve.py).
_PROVIDER_PREFIXES = (
    "openai/",
    "openrouter/",
    "gemini/",
    "imagen/",
    "vertex_ai/",
    "anthropic/",
    "models/",
    "publishers/google/models/",
)


def normalize_model_id(model: str | None) -> str:
    """Reduce a recorded model id to its catalog leaf for price lookup."""
    raw = (model or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    for prefix in _PROVIDER_PREFIXES:
        if lowered.startswith(prefix):
            raw = raw[len(prefix) :]
            lowered = raw.lower()
    return raw


def price_for(model: str | None) -> tuple[float, float] | None:
    """List ``(input, output)`` USD per 1M for a model id, or None if unknown."""
    leaf = normalize_model_id(model)
    if not leaf:
        return None
    if leaf in PRICE_PER_1M:
        return PRICE_PER_1M[leaf]
    # Slash slugs such as ``deepseek/deepseek-v4-flash`` — try the bare leaf too.
    tail = leaf.split("/")[-1]
    return PRICE_PER_1M.get(tail)


def _litellm_model_cost() -> dict[str, Any] | None:
    """LiteLLM's cost map; None when litellm is unavailable. Lazy import."""
    try:
        import litellm
    except ImportError:
        return None
    return litellm.model_cost


def _litellm_cost_entry(model_cost: dict[str, Any], leaf: str) -> dict[str, Any] | None:
    for candidate in (leaf, leaf.rsplit("/", 1)[-1]):
        candidate_entry = model_cost.get(candidate)
        if isinstance(candidate_entry, dict):
            return candidate_entry
    return None


def _litellm_usd(
    leaf: str, prompt: int, completion: int, cached: int | None
) -> float | None:
    """Price ``leaf`` from ``litellm.model_cost``; None when unpriced or $0."""
    model_cost = _litellm_model_cost()
    if not model_cost:
        return None
    entry = _litellm_cost_entry(model_cost, leaf)
    if entry is None:
        return None
    in_cost = entry.get("input_cost_per_token")
    out_cost = entry.get("output_cost_per_token")
    if in_cost is None and out_cost is None:
        return None
    cache_cost = entry.get("cache_read_input_token_cost")
    if cache_cost is None:
        cache_cost = in_cost or 0.0
    cached = min(max(int(cached or 0), 0), prompt)
    usd = (
        (prompt - cached) * (in_cost or 0.0)
        + cached * cache_cost
        + completion * (out_cost or 0.0)
    )
    # Entries with no real pricing resolve to $0 — report as unknown instead.
    return usd if usd > 0 else None


def usd_for(
    model: str | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    cached_tokens: int | None = None,
) -> float | None:
    """Rough USD for one call; None when the model or usage is unknown."""
    leaf = normalize_model_id(model)
    if not leaf:
        return None
    prompt = prompt_tokens or 0
    completion = completion_tokens or 0
    if prompt == 0 and completion == 0:
        return None
    usd = _litellm_usd(leaf, prompt, completion, cached_tokens)
    if usd is not None:
        return usd
    price = price_for(model)
    if price is None:
        return None
    return (prompt * price[0] + completion * price[1]) / 1_000_000


class _UsageRollup:
    def __init__(self) -> None:
        self.prompt = 0
        self.completion = 0
        self.total = 0
        self.latency = 0
        self.usd = 0.0
        self.has_usage = False
        self.unknown: list[str] = []
        self.models: list[str] = []
        self.status_counts: dict[str, int] = {}
        self.ttft: list[int] = []
        self.cached = 0


def _note_unknown_model(model: str | None, unknown: list[str]) -> None:
    label = normalize_model_id(model) or "unknown"
    if label not in unknown:
        unknown.append(label)


def _accumulate_record(rec: object, roll: _UsageRollup) -> None:
    roll.latency += int(getattr(rec, "latency_ms", None) or 0)
    ttft_ms = getattr(rec, "ttft_ms", None)
    if ttft_ms is not None:
        roll.ttft.append(int(ttft_ms))
    roll.cached += int(getattr(rec, "cached_tokens", None) or 0)
    status = getattr(rec, "status", None) or "ok"
    roll.status_counts[str(status)] = roll.status_counts.get(str(status), 0) + 1
    p = getattr(rec, "prompt_tokens", None)
    c = getattr(rec, "completion_tokens", None)
    t = getattr(rec, "total_tokens", None)
    roll.prompt += int(p or 0)
    roll.completion += int(c or 0)
    roll.total += int(t or 0)
    model = getattr(rec, "model", None)
    if model and model not in roll.models:
        roll.models.append(model)
    price = usd_for(model, p, c, getattr(rec, "cached_tokens", None))
    if (p or c) and price is None:
        _note_unknown_model(model, roll.unknown)
    if price is not None:
        roll.usd += price
        roll.has_usage = True
    elif p or c:
        roll.has_usage = True  # tokens known, price unknown


def summarize_usage(records: list[Any]) -> dict[str, Any]:
    """Aggregate LlmCallRecordBuilder-shaped records into one usage dict.

    ``usd`` is None unless every record with usage resolved a price —
    ``unknown_models`` lists the unpriced ids seen so reports stay honest.
    """
    roll = _UsageRollup()
    for rec in records:
        _accumulate_record(rec, roll)
    priced_all = not roll.unknown
    return {
        "calls": len(records),
        "latency_ms": roll.latency,
        "prompt_tokens": roll.prompt or None,
        "completion_tokens": roll.completion or None,
        "total_tokens": roll.total or None,
        "usd": round(roll.usd, 6) if roll.has_usage and priced_all else None,
        "models": roll.models,
        "unknown_models": roll.unknown,
        "status_counts": roll.status_counts,
        "ttft_ms": roll.ttft,
        "cached_tokens": roll.cached or None,
    }
