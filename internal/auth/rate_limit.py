"""Rate-limit enforcement for auth endpoints (ADR 0065 backends).

Window state lives behind ``internal.cache.get_rate_limiter`` — in-process
by default, shared across replicas via Redis when ``REDIS_URL`` is set.
"""

from __future__ import annotations

import uuid

from fastapi import HTTPException, Request, status

from internal.cache import RateLimiter, get_rate_limiter
from internal.config import settings

# Published example default in .env.example — long enough (≥32) but not a secret.
JWT_SECRET_INSECURE_DEFAULT = "change-me-to-a-long-random-secret-at-least-32-chars"


def get_auth_rate_limiter() -> RateLimiter:
    return get_rate_limiter()


async def reset_auth_rate_limiter() -> None:
    """Clear counters — used by API tests between cases."""
    await get_rate_limiter().reset()


def _client_key(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


async def enforce_auth_rate_limit(request: Request, *, bucket: str) -> None:
    """Raise 429 when the client exceeds the configured auth window."""
    if not settings.auth_rate_limit_enabled:
        return
    key = f"{bucket}:{_client_key(request)}"
    ok = await get_rate_limiter().allow(
        key,
        max_requests=settings.auth_rate_limit_max,
        window_seconds=float(settings.auth_rate_limit_window_seconds),
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many auth requests — try again later",
            headers={"Retry-After": str(settings.auth_rate_limit_window_seconds)},
        )


async def enforce_invite_rate_limit(*, user_id: uuid.UUID) -> None:
    """Raise 429 when an owner/admin creates too many invites in the window."""
    if not settings.invite_rate_limit_enabled:
        return
    key = f"invite_create:{user_id}"
    ok = await get_rate_limiter().allow(
        key,
        max_requests=settings.invite_rate_limit_max,
        window_seconds=float(settings.invite_rate_limit_window_seconds),
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many invites — try again later",
            headers={"Retry-After": str(settings.invite_rate_limit_window_seconds)},
        )


async def enforce_byok_probe_rate_limit(*, user_id: uuid.UUID) -> None:
    """Raise 429 when an editor probes keys / model lists too often."""
    if not settings.byok_probe_rate_limit_enabled:
        return
    key = f"byok_probe:{user_id}"
    ok = await get_rate_limiter().allow(
        key,
        max_requests=settings.byok_probe_rate_limit_max,
        window_seconds=float(settings.byok_probe_rate_limit_window_seconds),
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many BYOK probes — try again later",
            headers={"Retry-After": str(settings.byok_probe_rate_limit_window_seconds)},
        )


def jwt_secret_is_insecure(secret: str | None = None) -> bool:
    """True if too short, or equal to the published .env.example default."""
    value = (secret if secret is not None else settings.jwt_secret).strip()
    return len(value) < 32 or value == JWT_SECRET_INSECURE_DEFAULT


def assert_jwt_secret_safe() -> None:
    """Refuse weak / known-default JWT secrets outside development."""
    if settings.allow_insecure_jwt:
        return
    if settings.app_env == "development":
        return
    if jwt_secret_is_insecure():
        raise RuntimeError(
            "JWT_SECRET is missing, shorter than 32 chars, or still the published "
            ".env.example default (not a real secret). Set a unique random value, "
            "or APP_ENV=development / ALLOW_INSECURE_JWT=true for local only."
        )
