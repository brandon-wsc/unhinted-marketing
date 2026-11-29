"""Shared-state backends (ADR 0065) — memory + Redis (fakeredis) + selection."""

from __future__ import annotations

from typing import NoReturn

import fakeredis.aioredis
import pytest
import redis.asyncio as aioredis

from internal import cache as C
from internal.config import settings


@pytest.fixture
def fake_redis() -> fakeredis.aioredis.FakeRedis:
    return fakeredis.aioredis.FakeRedis()


class _BoomClient(fakeredis.aioredis.FakeRedis):
    """Every call raises RedisError — exercises the fail-open paths."""

    async def get(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")

    async def set(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")

    async def delete(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")

    async def time(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")

    def pipeline(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")

    def scan_iter(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")

    async def zrem(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("down")


@pytest.mark.asyncio
async def test_memory_cache_roundtrip_and_delete() -> None:
    c = C.MemoryCache()
    assert await c.get("k") is None
    await c.set("k", b"v", ttl_seconds=60.0)
    assert await c.get("k") == b"v"
    await c.delete("k")
    assert await c.get("k") is None


@pytest.mark.asyncio
async def test_memory_cache_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    c = C.MemoryCache()
    now = [1000.0]
    monkeypatch.setattr("internal.cache.time.monotonic", lambda: now[0])
    await c.set("k", b"v", ttl_seconds=10.0)
    now[0] += 30.0
    assert await c.get("k") is None


@pytest.mark.asyncio
async def test_memory_cache_delete_prefix() -> None:
    c = C.MemoryCache()
    await c.set("byok_models:a", b"1", ttl_seconds=60.0)
    await c.set("byok_models:b", b"2", ttl_seconds=60.0)
    await c.set("image_api:x", b"3", ttl_seconds=60.0)
    assert await c.delete_prefix("byok_models:") == 2
    assert await c.get("byok_models:a") is None
    assert await c.get("image_api:x") == b"3"


@pytest.mark.asyncio
async def test_redis_cache_roundtrip_and_prefix(fake_redis) -> None:
    c = C.RedisCache(fake_redis)
    await c.set("byok_models:a", b"payload", ttl_seconds=60.0)
    assert await c.get("byok_models:a") == b"payload"
    assert await fake_redis.get("unh:cache:byok_models:a") == b"payload"

    await c.set("byok_models:b", b"2", ttl_seconds=60.0)
    await c.set("image_api:x", b"3", ttl_seconds=60.0)
    assert await c.delete_prefix("byok_models:") == 2
    assert await c.get("byok_models:b") is None
    assert await c.get("image_api:x") == b"3"


@pytest.mark.asyncio
async def test_redis_cache_ttl_set(fake_redis) -> None:
    c = C.RedisCache(fake_redis)
    await c.set("k", b"v", ttl_seconds=45.0)
    ttl_ms = await fake_redis.pttl("unh:cache:k")
    assert 0 < ttl_ms <= 45_000


@pytest.mark.asyncio
async def test_redis_cache_fails_open() -> None:
    c = C.RedisCache(_BoomClient())
    assert await c.get("k") is None
    await c.set("k", b"v", ttl_seconds=1.0)  # must not raise
    await c.delete("k")
    assert await c.delete_prefix("p:") == 0


@pytest.mark.asyncio
async def test_redis_rate_limiter_allows_then_blocks(fake_redis) -> None:
    rl = C.RedisRateLimiter(fake_redis)
    assert await rl.allow("login:ip", max_requests=2, window_seconds=60.0)
    assert await rl.allow("login:ip", max_requests=2, window_seconds=60.0)
    assert not await rl.allow("login:ip", max_requests=2, window_seconds=60.0)
    # A denied hit cleans up — next key check is unaffected either way.
    assert await rl.allow("other:ip", max_requests=2, window_seconds=60.0)


@pytest.mark.asyncio
async def test_redis_rate_limiter_reset(fake_redis) -> None:
    rl = C.RedisRateLimiter(fake_redis)
    assert await rl.allow("k", max_requests=1, window_seconds=60.0)
    assert not await rl.allow("k", max_requests=1, window_seconds=60.0)
    await rl.reset()
    assert await rl.allow("k", max_requests=1, window_seconds=60.0)


@pytest.mark.asyncio
async def test_redis_rate_limiter_fails_open() -> None:
    rl = C.RedisRateLimiter(_BoomClient())
    assert await rl.allow("k", max_requests=1, window_seconds=60.0)
    await rl.reset()  # must not raise


def test_memory_backends_when_redis_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "redis_url", None)
    C.reset_shared_state_for_tests()
    assert C.get_redis_client() is None
    assert isinstance(C.get_cache(), C.MemoryCache)
    assert isinstance(C.get_rate_limiter(), C.MemoryRateLimiter)
    C.reset_shared_state_for_tests()


def test_redis_backends_when_url_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "redis_url", "redis://localhost:6379/0")
    C.reset_shared_state_for_tests()
    assert C.get_redis_client() is not None
    assert isinstance(C.get_cache(), C.RedisCache)
    assert isinstance(C.get_rate_limiter(), C.RedisRateLimiter)
    C.reset_shared_state_for_tests()


@pytest.mark.parametrize("env_var", ["UVICORN_WORKERS", "WEB_CONCURRENCY"])
def test_multi_worker_guard_fails_fast_without_redis(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
) -> None:
    monkeypatch.setattr(settings, "redis_url", None)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.setenv(env_var, "2")
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        C.assert_multi_worker_redis_configured()


def test_multi_worker_guard_allows_single_worker_or_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.setattr(settings, "redis_url", None)
    C.assert_multi_worker_redis_configured()

    monkeypatch.setenv("UVICORN_WORKERS", "1")
    monkeypatch.setenv("WEB_CONCURRENCY", "not-a-number")
    C.assert_multi_worker_redis_configured()

    monkeypatch.setenv("UVICORN_WORKERS", "4")
    monkeypatch.setattr(settings, "redis_url", "redis://localhost:6379/0")
    C.assert_multi_worker_redis_configured()
