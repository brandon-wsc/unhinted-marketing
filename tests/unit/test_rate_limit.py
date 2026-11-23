"""Unit tests for rate limiter backends + JWT secret guard."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from internal.auth.rate_limit import (
    JWT_SECRET_INSECURE_DEFAULT,
    assert_jwt_secret_safe,
    enforce_auth_rate_limit,
    jwt_secret_is_insecure,
    reset_auth_rate_limiter,
)
from internal.cache import MemoryRateLimiter


@pytest.mark.asyncio
async def test_sliding_window_allows_then_blocks() -> None:
    limiter = MemoryRateLimiter()
    assert await limiter.allow("k", max_requests=2, window_seconds=60.0)
    assert await limiter.allow("k", max_requests=2, window_seconds=60.0)
    assert not await limiter.allow("k", max_requests=2, window_seconds=60.0)


@pytest.mark.asyncio
async def test_sliding_window_separate_keys() -> None:
    limiter = MemoryRateLimiter()
    assert await limiter.allow("a", max_requests=1, window_seconds=60.0)
    assert await limiter.allow("b", max_requests=1, window_seconds=60.0)
    assert not await limiter.allow("a", max_requests=1, window_seconds=60.0)


@pytest.mark.asyncio
async def test_sliding_window_sweeps_expired_keys(monkeypatch) -> None:
    """Idle clients must not accumulate — dead keys are dropped, not leaked."""
    monkeypatch.setattr(MemoryRateLimiter, "_SWEEP_THRESHOLD", 3)
    limiter = MemoryRateLimiter()
    now = [1000.0]
    monkeypatch.setattr("internal.cache.time.monotonic", lambda: now[0])

    for i in range(3):
        assert await limiter.allow(f"old{i}", max_requests=5, window_seconds=10.0)
    now[0] += 30.0  # every earlier key's window has fully expired

    assert await limiter.allow("fresh", max_requests=5, window_seconds=10.0)
    assert set(limiter._hits) == {"fresh"}
    assert set(limiter._windows) == {"fresh"}


@pytest.mark.asyncio
async def test_sliding_window_evicts_stale_key_on_access(monkeypatch) -> None:
    """A key whose window fully expired gets a clean deque, not stale counts."""
    limiter = MemoryRateLimiter()
    now = [1000.0]
    monkeypatch.setattr("internal.cache.time.monotonic", lambda: now[0])

    await limiter.allow("k", max_requests=1, window_seconds=10.0)
    now[0] += 30.0
    assert await limiter.allow("k", max_requests=1, window_seconds=10.0)
    assert len(limiter._hits["k"]) == 1


def test_jwt_secret_is_insecure() -> None:
    # Example default is long enough but publicly known → insecure.
    assert len(JWT_SECRET_INSECURE_DEFAULT) >= 32
    assert jwt_secret_is_insecure(JWT_SECRET_INSECURE_DEFAULT)
    assert jwt_secret_is_insecure("short")
    assert not jwt_secret_is_insecure("a" * 32)


def test_assert_jwt_secret_safe_production(monkeypatch) -> None:
    from internal import config

    monkeypatch.setattr(config.settings, "app_env", "production")
    monkeypatch.setattr(config.settings, "allow_insecure_jwt", False)
    monkeypatch.setattr(config.settings, "jwt_secret", JWT_SECRET_INSECURE_DEFAULT)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        assert_jwt_secret_safe()

    monkeypatch.setattr(config.settings, "jwt_secret", "x" * 40)
    assert_jwt_secret_safe()  # does not raise

    monkeypatch.setattr(config.settings, "jwt_secret", JWT_SECRET_INSECURE_DEFAULT)
    monkeypatch.setattr(config.settings, "allow_insecure_jwt", True)
    assert_jwt_secret_safe()


@pytest.mark.asyncio
async def test_enforce_auth_rate_limit(monkeypatch) -> None:
    from internal import config

    await reset_auth_rate_limiter()
    monkeypatch.setattr(config.settings, "auth_rate_limit_enabled", True)
    monkeypatch.setattr(config.settings, "auth_rate_limit_max", 2)
    monkeypatch.setattr(config.settings, "auth_rate_limit_window_seconds", 60)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/auth/login",
        "raw_path": b"/api/auth/login",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    request = Request(scope)

    await enforce_auth_rate_limit(request, bucket="login")
    await enforce_auth_rate_limit(request, bucket="login")
    with pytest.raises(HTTPException) as exc:
        await enforce_auth_rate_limit(request, bucket="login")
    assert exc.value.status_code == 429
    await reset_auth_rate_limiter()
