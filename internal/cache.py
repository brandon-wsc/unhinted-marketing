"""Shared-state backends (ADR 0065): byte caches + sliding-window rate limits.

``REDIS_URL`` picks the backend — unset → in-process memory (the on-prem
single-container default); set → Redis. Backend is fixed at process start,
same as ``DEPLOYMENT_MODE``.

Redis only ever holds *non-authoritative* state: Postgres stays the source
of truth, and a backend failure degrades to a cache miss / fail-open rather
than a broken request. Do not move authoritative state (turn ownership,
parked-gate flags, approval tokens) behind this module.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Protocol

import redis.asyncio as aioredis

from internal.config import settings

logger = logging.getLogger(__name__)

# Every key this process writes is namespaced so one Redis can be shared
# with other apps (or flushed per-concern without FLUSHDB).
KEY_PREFIX = "unh"
_CACHE_PREFIX = f"{KEY_PREFIX}:cache:"
_RATE_LIMIT_PREFIX = f"{KEY_PREFIX}:rl:"


class CacheBackend(Protocol):
    """Byte-valued TTL cache; callers own (de)serialization + domain key prefix."""

    async def get(self, key: str) -> bytes | None: ...

    async def set(self, key: str, value: bytes, *, ttl_seconds: float) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def delete_prefix(self, prefix: str) -> int: ...


class RateLimiter(Protocol):
    """Sliding-window limiter — same contract on either backend."""

    async def allow(self, key: str, *, max_requests: int, window_seconds: float) -> bool: ...

    async def reset(self) -> None: ...


class MemoryCache:
    """Process-local ``CacheBackend`` — the single-replica default."""

    _SWEEP_THRESHOLD = 5000

    def __init__(self) -> None:
        self._entries: dict[str, tuple[float, bytes]] = {}
        self._lock = threading.Lock()

    async def get(self, key: str) -> bytes | None:
        now = time.monotonic()
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                return None
            expires, value = hit
            if expires <= now:
                self._entries.pop(key, None)
                return None
            return value

    async def set(self, key: str, value: bytes, *, ttl_seconds: float) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries[key] = (now + ttl_seconds, value)
            if len(self._entries) > self._SWEEP_THRESHOLD:
                self._sweep(now)

    def _sweep(self, now: float) -> None:
        assert self._lock.locked()
        for key, (expires, _value) in list(self._entries.items()):
            if expires <= now:
                del self._entries[key]

    async def delete(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    async def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            keys = [k for k in self._entries if k.startswith(prefix)]
            for key in keys:
                del self._entries[key]
            return len(keys)


class RedisCache:
    """``CacheBackend`` on Redis. Every failure is a miss — never raises."""

    def __init__(self, client: aioredis.Redis) -> None:
        self._client = client

    @staticmethod
    def _key(key: str) -> str:
        return f"{_CACHE_PREFIX}{key}"

    async def get(self, key: str) -> bytes | None:
        try:
            raw = await self._client.get(self._key(key))
        except aioredis.RedisError:
            logger.warning("cache get failed — treating as miss", exc_info=True)
            return None
        if raw is None:
            return None
        return raw if isinstance(raw, bytes) else raw.encode()

    async def set(self, key: str, value: bytes, *, ttl_seconds: float) -> None:
        try:
            await self._client.set(
                self._key(key), value, px=max(int(ttl_seconds * 1000), 1)
            )
        except aioredis.RedisError:
            logger.warning("cache set failed — skipping write-through", exc_info=True)

    async def delete(self, key: str) -> None:
        try:
            await self._client.delete(self._key(key))
        except aioredis.RedisError:
            logger.warning("cache delete failed", exc_info=True)

    async def delete_prefix(self, prefix: str) -> int:
        removed = 0
        try:
            async for key in self._client.scan_iter(match=f"{_CACHE_PREFIX}{prefix}*"):
                removed += await self._client.delete(key)
        except aioredis.RedisError:
            logger.warning("cache delete_prefix failed", exc_info=True)
        return removed


class MemoryRateLimiter:
    """Process-local sliding window — thread-safe, single-replica default."""

    _SWEEP_THRESHOLD = 5000

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._windows: dict[str, float] = {}
        self._lock = threading.Lock()

    async def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._windows.clear()

    async def allow(self, key: str, *, max_requests: int, window_seconds: float) -> bool:
        now = time.monotonic()
        with self._lock:
            window = self._windows.setdefault(key, window_seconds)
            q = self._hits[key]
            cutoff = now - window
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                del self._hits[key]
                q = self._hits[key]
            self._windows[key] = window
            if len(q) >= max_requests:
                return False
            q.append(now)
            if len(self._hits) > self._SWEEP_THRESHOLD:
                self._sweep(now)
            return True

    def _sweep(self, now: float) -> None:
        assert self._lock.locked()
        for key in list(self._hits):
            q = self._hits[key]
            cutoff = now - self._windows[key]
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                del self._hits[key], self._windows[key]


class RedisRateLimiter:
    """Shared sliding-window limiter on Redis sorted sets.

    Sorted-set window on the SERVER clock — client clocks skew across
    replicas and monotonic clocks don't exist cross-process. One
    MULTI/EXEC does evict → add → count → refresh-TTL atomically
    (no Lua — a transaction pipeline tests identically on fakeredis);
    a denied hit removes its own member afterwards.

    Fails open on ``RedisError`` — a limiter outage must not take auth or
    MCP down with it. Degraded means every call allows, which is what the
    per-process deployment already provides.
    """

    def __init__(self, client: aioredis.Redis) -> None:
        self._client = client

    async def allow(self, key: str, *, max_requests: int, window_seconds: float) -> bool:
        member = f"{time.time_ns()}:{uuid.uuid4().hex[:8]}"
        window_ms = max(int(window_seconds * 1000), 1)
        rkey = f"{_RATE_LIMIT_PREFIX}{key}"
        try:
            sec, usec = await self._client.time()
            now_ms = sec * 1000 + usec // 1000
            pipe = self._client.pipeline(transaction=True)
            pipe.zremrangebyscore(rkey, "-inf", now_ms - window_ms)
            pipe.zadd(rkey, {member: now_ms})
            pipe.zcard(rkey)
            pipe.pexpire(rkey, window_ms)
            results = await pipe.execute()
        except aioredis.RedisError:
            logger.warning("rate limiter backend error — failing open", exc_info=True)
            return True
        if int(results[2]) <= max_requests:
            return True
        with contextlib.suppress(aioredis.RedisError):
            await self._client.zrem(rkey, member)
        return False

    async def reset(self) -> None:
        try:
            async for key in self._client.scan_iter(match=f"{_RATE_LIMIT_PREFIX}*"):
                await self._client.delete(key)
        except aioredis.RedisError:
            logger.warning("rate limiter reset failed", exc_info=True)


_redis_client: aioredis.Redis | None = None
_cache_backend: CacheBackend | None = None
_rate_limiter: RateLimiter | None = None


def get_redis_client() -> aioredis.Redis | None:
    """Shared async client; ``None`` when ``REDIS_URL`` is unset (memory mode).

    ``from_url`` defers connecting until the first command, so building the
    client costs nothing on deployments that never call it.
    """
    global _redis_client
    if _redis_client is None and settings.redis_url:
        _redis_client = aioredis.from_url(settings.redis_url, decode_responses=False)
    return _redis_client


def get_cache() -> CacheBackend:
    global _cache_backend
    if _cache_backend is None:
        client = get_redis_client()
        _cache_backend = RedisCache(client) if client is not None else MemoryCache()
    return _cache_backend


def get_rate_limiter() -> RateLimiter:
    global _rate_limiter
    if _rate_limiter is None:
        client = get_redis_client()
        _rate_limiter = (
            RedisRateLimiter(client) if client is not None else MemoryRateLimiter()
        )
    return _rate_limiter


async def aclose_shared_state() -> None:
    """Lifespan shutdown — drop singletons and close the Redis pool if opened."""
    global _redis_client, _cache_backend, _rate_limiter
    _cache_backend = None
    _rate_limiter = None
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


_MULTI_WORKER_ENV_VARS = ("UVICORN_WORKERS", "WEB_CONCURRENCY")


def assert_multi_worker_redis_configured() -> None:
    """Fail fast when multi-worker API scaling is requested without REDIS_URL (ADR 0067)."""
    if settings.redis_url:
        return
    for var in _MULTI_WORKER_ENV_VARS:
        raw = os.environ.get(var, "").strip()
        if not raw:
            continue
        try:
            count = int(raw)
        except ValueError:
            continue
        if count > 1:
            msg = (
                f"{var}={count} requires REDIS_URL to be set "
                "(ADR 0067: multi-replica API coordination needs Redis)."
            )
            raise RuntimeError(msg)


def reset_shared_state_for_tests() -> None:
    """Drop cached singletons so ``settings`` monkeypatches re-apply."""
    global _redis_client, _cache_backend, _rate_limiter
    _cache_backend = None
    _rate_limiter = None
    _redis_client = None
