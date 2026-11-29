"""SessionEventBus and EventTransport tests (ADR 0067)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, NoReturn

import fakeredis
import fakeredis.aioredis
import pytest
import redis.asyncio as aioredis

from internal import cache as C
from internal.config import settings
from internal.session.events import (
    MemoryEventTransport,
    RedisEventTransport,
    SessionEventBus,
)


class _BoomPubSubClient(fakeredis.aioredis.FakeRedis):
    """Raises RedisError on publish and pubsub subscribe."""

    async def publish(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("redis down")

    def pubsub(self, *_a: object, **_k: object) -> Any:
        return _BoomPubSub()


class _BoomPubSub:
    subscribed = False

    async def subscribe(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("redis down")

    async def unsubscribe(self, *_a: object, **_k: object) -> None:
        return None

    async def get_message(self, *_a: object, **_k: object) -> NoReturn:
        raise aioredis.RedisError("redis down")

    async def aclose(self) -> None:
        return None


class _CountingClient:
    """Counts pubsub() opens to verify multiplexed single-connection behavior."""

    def __init__(self, inner: fakeredis.aioredis.FakeRedis) -> None:
        self._inner = inner
        self.pubsub_calls = 0

    async def publish(self, channel: str, message: bytes) -> int:
        return await self._inner.publish(channel, message)

    def pubsub(self) -> Any:
        self.pubsub_calls += 1
        return self._inner.pubsub()


class _FlakyClient:
    """Fails the first pubsub() call, then delegates to a working FakeRedis."""

    def __init__(self, inner: fakeredis.aioredis.FakeRedis) -> None:
        self._inner = inner
        self.pubsub_calls = 0

    async def publish(self, channel: str, message: bytes) -> int:
        return await self._inner.publish(channel, message)

    def pubsub(self) -> Any:
        self.pubsub_calls += 1
        if self.pubsub_calls == 1:
            return _BoomPubSub()
        return self._inner.pubsub()


async def _collect_one(stream: Any, *, timeout: float = 2.0) -> dict[str, Any]:
    return await asyncio.wait_for(anext(stream), timeout=timeout)


async def _close_stream(stream: Any) -> None:
    await stream.aclose()


@pytest.mark.asyncio
async def test_memory_transport_fanout_and_isolation() -> None:
    transport = MemoryEventTransport()
    s1 = transport.subscribe("sse:a")
    s2 = transport.subscribe("sse:a")
    other = transport.subscribe("sse:b")

    t1 = asyncio.create_task(_collect_one(s1))
    t2 = asyncio.create_task(_collect_one(s2))
    t_other = asyncio.create_task(_collect_one(other))
    await asyncio.sleep(0)

    await transport.publish("sse:a", {"type": "message.delta", "data": {"content": "hi"}})
    await transport.publish("sse:b", {"type": "preview.updated", "data": {"revision": 1}})

    assert await t1 == {"type": "message.delta", "data": {"content": "hi"}}
    assert await t2 == {"type": "message.delta", "data": {"content": "hi"}}
    assert await t_other == {"type": "preview.updated", "data": {"revision": 1}}

    await transport.aclose()


@pytest.mark.asyncio
async def test_memory_transport_heartbeat_keeps_subscription_alive() -> None:
    transport = MemoryEventTransport()
    stream = transport.subscribe("sse:hb", heartbeat_seconds=0.02)

    hb = await _collect_one(stream)
    assert hb == {"type": "heartbeat", "data": {}}

    waiter = asyncio.create_task(_collect_one(stream))
    await asyncio.sleep(0)
    await transport.publish("sse:hb", {"type": "message.delta", "data": {"content": "after-hb"}})
    assert await waiter == {"type": "message.delta", "data": {"content": "after-hb"}}

    await transport.aclose()


@pytest.mark.asyncio
async def test_redis_transport_cross_replica_fanout_and_multiplex() -> None:
    server = fakeredis.FakeServer()
    replica_a_client = fakeredis.aioredis.FakeRedis(server=server)
    replica_b_client = _CountingClient(fakeredis.aioredis.FakeRedis(server=server))

    bus_a = SessionEventBus(
        RedisEventTransport(replica_a_client, poll_timeout=0.02, reconnect_initial=0.02)
    )
    transport_b = RedisEventTransport(
        replica_b_client,  # type: ignore[arg-type]
        poll_timeout=0.02,
        reconnect_initial=0.02,
    )
    bus_b = SessionEventBus(transport_b)

    sid1 = uuid.uuid4()
    sid2 = uuid.uuid4()
    stream1 = bus_b.subscribe(sid1)
    stream2 = bus_b.subscribe(sid2)

    t1 = asyncio.create_task(_collect_one(stream1))
    t2 = asyncio.create_task(_collect_one(stream2))
    await asyncio.sleep(0.05)

    assert replica_b_client.pubsub_calls == 1

    await bus_a.publish(sid1, "message.delta", {"content": "hello"})
    await bus_a.publish(sid2, "preview.updated", {"revision": 3})

    assert await t1 == {"type": "message.delta", "data": {"content": "hello"}}
    assert await t2 == {"type": "preview.updated", "data": {"revision": 3}}
    assert replica_b_client.pubsub_calls == 1

    await _close_stream(stream1)
    await _close_stream(stream2)
    await bus_a.aclose()
    await bus_b.aclose()


@pytest.mark.asyncio
async def test_redis_transport_unsubscribes_channel_when_last_subscriber_leaves() -> None:
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server)
    transport = RedisEventTransport(client, poll_timeout=0.02, reconnect_initial=0.02)

    stream = transport.subscribe("sse:temp")
    waiter = asyncio.create_task(_collect_one(stream))
    await asyncio.sleep(0.05)

    assert "sse:temp" in transport.active_channels
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await _close_stream(stream)

    assert "sse:temp" not in transport.active_channels
    await transport.aclose()


@pytest.mark.asyncio
async def test_redis_transport_fails_open_on_publish_and_subscribe_error() -> None:
    transport = RedisEventTransport(
        _BoomPubSubClient(),
        poll_timeout=0.02,
        reconnect_initial=0.02,
    )
    await transport.publish("sse:down", {"type": "message.delta", "data": {"content": "x"}})

    stream = transport.subscribe("sse:down", heartbeat_seconds=0.03)
    hb = await _collect_one(stream)
    assert hb == {"type": "heartbeat", "data": {}}

    await _close_stream(stream)
    await transport.aclose()


@pytest.mark.asyncio
async def test_redis_transport_reconnects_and_resubscribes_after_outage() -> None:
    server = fakeredis.FakeServer()
    real_client = fakeredis.aioredis.FakeRedis(server=server)
    flaky = _FlakyClient(real_client)
    transport = RedisEventTransport(
        flaky,  # type: ignore[arg-type]
        poll_timeout=0.02,
        reconnect_initial=0.02,
        reconnect_max=0.05,
    )

    stream = transport.subscribe("sse:recover")
    waiter = asyncio.create_task(_collect_one(stream, timeout=2.0))

    for _ in range(40):
        if transport.is_subscribed:
            break
        await asyncio.sleep(0.02)

    assert flaky.pubsub_calls >= 2
    await transport.publish("sse:recover", {"type": "agent.progress", "data": {"node": "agent"}})
    assert await waiter == {"type": "agent.progress", "data": {"node": "agent"}}

    await _close_stream(stream)
    await transport.aclose()


def test_session_event_bus_selects_transport_from_redis_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = SessionEventBus()

    monkeypatch.setattr(settings, "redis_url", None)
    C.reset_shared_state_for_tests()
    bus.reset_for_tests()
    assert isinstance(bus.get_transport(), MemoryEventTransport)

    monkeypatch.setattr(settings, "redis_url", "redis://localhost:6379/0")
    C.reset_shared_state_for_tests()
    bus.reset_for_tests()
    assert isinstance(bus.get_transport(), RedisEventTransport)

    C.reset_shared_state_for_tests()
    bus.reset_for_tests()


def test_turn_progress_stays_process_local() -> None:
    bus = SessionEventBus(MemoryEventTransport())
    sid = uuid.uuid4()
    bus.begin_turn_progress(sid)
    bus.record_turn_progress(sid, "agent.progress", {"node": "research", "status": "running"})
    events = bus.end_turn_progress(sid)
    assert events == [
        {"type": "agent.progress", "data": {"node": "research", "status": "running"}}
    ]
    assert bus.end_turn_progress(sid) == []
