"""Session event bus with in-process and multiplexed Redis Pub/Sub transports (ADR 0067)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Protocol

import redis.asyncio as aioredis

from internal.cache import KEY_PREFIX, get_redis_client

if TYPE_CHECKING:
    import uuid
    from collections.abc import AsyncIterator, Awaitable

    from redis.asyncio.client import PubSub

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 15.0
QUEUE_MAXSIZE = 64
_EVENT_CHANNEL_PREFIX = f"{KEY_PREFIX}:ev:"


class _RedisPubSubClient(Protocol):
    def publish(self, channel: str, message: bytes) -> Awaitable[int]: ...

    def pubsub(self) -> PubSub: ...


class EventTransport(Protocol):
    """Channel-scoped pub/sub transport shared by SSE fan-out and control signals."""

    async def publish(self, channel: str, payload: dict[str, Any]) -> None: ...

    def subscribe(
        self,
        channel: str,
        *,
        heartbeat_seconds: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]: ...

    async def aclose(self) -> None: ...


async def _iter_queue(
    queue: asyncio.Queue[dict[str, Any] | None],
    *,
    heartbeat_seconds: float | None,
) -> AsyncIterator[dict[str, Any]]:
    while True:
        if heartbeat_seconds is None:
            item = await queue.get()
        else:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
            except TimeoutError:
                yield {"type": "heartbeat", "data": {}}
                continue
        if item is None:
            break
        yield item


def _enqueue_sentinel(queue: asyncio.Queue[dict[str, Any] | None]) -> None:
    try:
        queue.put_nowait(None)
    except asyncio.QueueFull:
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(None)


def _fanout(
    queues: list[asyncio.Queue[dict[str, Any] | None]],
    channel: str,
    payload: dict[str, Any],
) -> None:
    event_type = payload.get("type", "event")
    for q in queues:
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            logger.warning("Event queue full for %s — dropping %s", channel, event_type)


class MemoryEventTransport:
    """Process-local event transport — single-replica default."""

    def __init__(self) -> None:
        self._subs: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            queues = list(self._subs.get(channel, ()))
        _fanout(queues, channel, payload)

    async def subscribe(
        self,
        channel: str,
        *,
        heartbeat_seconds: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        async with self._lock:
            self._subs[channel].add(queue)
        try:
            async for item in _iter_queue(queue, heartbeat_seconds=heartbeat_seconds):
                yield item
        finally:
            async with self._lock:
                subs = self._subs.get(channel)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        self._subs.pop(channel, None)

    async def aclose(self) -> None:
        async with self._lock:
            all_queues = [q for qs in self._subs.values() for q in qs]
            self._subs.clear()
        for q in all_queues:
            _enqueue_sentinel(q)


class RedisEventTransport:
    """Multiplexed Redis Pub/Sub transport — one subscriber connection per replica.

    Every RedisError degrades fail-open: publishers drop without raising,
    subscribers stay alive on heartbeats while the reader reconnects with
    backoff and re-subscribes all active channels (ADR 0067 §3).
    """

    def __init__(
        self,
        client: _RedisPubSubClient,
        *,
        poll_timeout: float = 0.5,
        reconnect_initial: float = 0.5,
        reconnect_max: float = 5.0,
    ) -> None:
        self._client = client
        self._poll_timeout = poll_timeout
        self._reconnect_initial = reconnect_initial
        self._reconnect_max = reconnect_max
        self._subs: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._sub_lock = asyncio.Lock()
        self._has_subs = asyncio.Event()
        self._pubsub: PubSub | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False

    @staticmethod
    def _rchan(channel: str) -> str:
        return f"{_EVENT_CHANNEL_PREFIX}{channel}"

    @property
    def active_channels(self) -> frozenset[str]:
        return frozenset(self._subs)

    @property
    def is_subscribed(self) -> bool:
        return self._pubsub is not None and bool(self._pubsub.subscribed)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        try:
            await self._client.publish(self._rchan(channel), raw)
        except aioredis.RedisError:
            logger.warning("event bus publish failed for %s", channel, exc_info=True)

    async def subscribe(
        self,
        channel: str,
        *,
        heartbeat_seconds: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        async with self._lock:
            if self._closed:
                return
            first_for_channel = not self._subs[channel]
            self._subs[channel].add(queue)

        try:
            if first_for_channel:
                await self._subscribe_redis_channel(channel)
            async with self._lock:
                if self._closed:
                    return
                if self._subs:
                    self._has_subs.set()
            self._ensure_reader_started()

            async for item in _iter_queue(queue, heartbeat_seconds=heartbeat_seconds):
                yield item
        finally:
            await self._unsubscribe_local(channel, queue)

    def _ensure_reader_started(self) -> None:
        if self._closed:
            return
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._reader_loop())

    async def _subscribe_redis_channel(self, channel: str) -> None:
        async with self._lock:
            closed = self._closed
        if closed:
            return
        async with self._sub_lock:
            if self._closed:
                return
            if self._pubsub is None:
                self._pubsub = self._client.pubsub()
            try:
                await self._pubsub.subscribe(self._rchan(channel))
            except aioredis.RedisError:
                logger.warning("event bus subscribe failed for %s", channel, exc_info=True)
                await self._close_pubsub_locked()

    async def _unsubscribe_local(
        self,
        channel: str,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        last_for_channel = False
        async with self._lock:
            subs = self._subs.get(channel)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subs.pop(channel, None)
                    last_for_channel = True
            if not self._subs:
                self._has_subs.clear()

        if last_for_channel:
            async with self._sub_lock:
                async with self._lock:
                    still_empty = channel not in self._subs
                if still_empty and self._pubsub is not None:
                    with contextlib.suppress(aioredis.RedisError):
                        await self._pubsub.unsubscribe(self._rchan(channel))

    async def _close_pubsub_locked(self) -> None:
        pubsub = self._pubsub
        self._pubsub = None
        if pubsub is not None:
            with contextlib.suppress(aioredis.RedisError):
                await pubsub.aclose()

    async def _reconnect(self, delay: float) -> float:
        async with self._sub_lock:
            await self._close_pubsub_locked()
        await asyncio.sleep(delay)
        if self._closed:
            return delay
        async with self._lock:
            active = list(self._subs)
        if not active:
            return self._reconnect_initial
        async with self._sub_lock:
            if self._closed:
                return delay
            pubsub = self._client.pubsub()
            try:
                await pubsub.subscribe(*(self._rchan(ch) for ch in active))
            except aioredis.RedisError:
                logger.warning("event bus reconnect failed — retrying", exc_info=True)
                with contextlib.suppress(aioredis.RedisError):
                    await pubsub.aclose()
                return min(delay * 2, self._reconnect_max)
            self._pubsub = pubsub
            return self._reconnect_initial

    async def _dispatch_message(self, message: dict[str, Any]) -> None:
        if message.get("type") != "message":
            return
        raw_channel = message.get("channel")
        raw_data = message.get("data")
        if raw_channel is None or raw_data is None:
            return
        rchan = (
            raw_channel.decode("utf-8", errors="replace")
            if isinstance(raw_channel, bytes)
            else str(raw_channel)
        )
        if not rchan.startswith(_EVENT_CHANNEL_PREFIX):
            return
        channel = rchan.removeprefix(_EVENT_CHANNEL_PREFIX)
        try:
            text = raw_data.decode("utf-8") if isinstance(raw_data, bytes) else str(raw_data)
            payload = json.loads(text)
        except (ValueError, UnicodeDecodeError):
            logger.warning("event bus dropped malformed payload on %s", channel)
            return
        if not isinstance(payload, dict):
            return
        async with self._lock:
            queues = list(self._subs.get(channel, ()))
        _fanout(queues, channel, payload)

    async def _reader_loop(self) -> None:
        delay = self._reconnect_initial
        while not self._closed:
            await self._has_subs.wait()
            if self._closed:
                return
            pubsub = self._pubsub
            if pubsub is None or not pubsub.subscribed:
                delay = await self._reconnect(delay)
                continue
            delay = await _poll_bus_message(self, pubsub, delay)

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            self._has_subs.set()
            all_queues = [q for qs in self._subs.values() for q in qs]
            self._subs.clear()
        for q in all_queues:
            _enqueue_sentinel(q)
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        async with self._sub_lock:
            await self._close_pubsub_locked()


class SessionEventBus:
    def __init__(self, transport: EventTransport | None = None) -> None:
        self._injected_transport = transport
        self._transport: EventTransport | None = transport
        self._turn_progress: dict[uuid.UUID, list[dict[str, Any]]] = {}

    def get_transport(self) -> EventTransport:
        if self._transport is None:
            client = get_redis_client()
            self._transport = (
                RedisEventTransport(client) if client is not None else MemoryEventTransport()
            )
        return self._transport

    def begin_turn_progress(self, session_id: uuid.UUID) -> None:
        self._turn_progress[session_id] = []

    def record_turn_progress(
        self, session_id: uuid.UUID, event_type: str, data: dict[str, Any]
    ) -> None:
        bucket = self._turn_progress.get(session_id)
        if bucket is not None:
            bucket.append({"type": event_type, "data": data})

    def end_turn_progress(self, session_id: uuid.UUID) -> list[dict[str, Any]]:
        return list(self._turn_progress.pop(session_id, []))

    async def publish_channel(self, channel: str, payload: dict[str, Any]) -> None:
        await self.get_transport().publish(channel, payload)

    async def subscribe_channel(
        self,
        channel: str,
        *,
        heartbeat_seconds: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        async for item in self.get_transport().subscribe(
            channel,
            heartbeat_seconds=heartbeat_seconds,
        ):
            yield item

    async def publish(
        self,
        session_id: uuid.UUID,
        event_type: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        payload = {"type": event_type, "data": data or {}}
        await self.publish_channel(f"sse:{session_id}", payload)

    async def publish_many(self, session_id: uuid.UUID, events: list[dict[str, Any]]) -> None:
        for ev in events:
            etype = str(ev.get("type") or "event")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            await self.publish(session_id, etype, data)

    async def subscribe(self, session_id: uuid.UUID) -> AsyncIterator[dict[str, Any]]:
        async for item in self.subscribe_channel(
            f"sse:{session_id}",
            heartbeat_seconds=HEARTBEAT_SECONDS,
        ):
            yield item

    async def aclose(self) -> None:
        transport = self._transport
        self._transport = self._injected_transport
        if transport is not None:
            await transport.aclose()

    def reset_for_tests(self) -> None:
        self._transport = self._injected_transport
        self._turn_progress.clear()


async def _poll_bus_message(
    transport: RedisEventTransport, pubsub: PubSub, delay: float
) -> float:
    try:
        message = await pubsub.get_message(
            ignore_subscribe_messages=True,
            timeout=transport._poll_timeout,
        )
    except aioredis.RedisError:
        logger.warning("event bus reader error — reconnecting", exc_info=True)
        return await transport._reconnect(delay)
    except RuntimeError:
        if pubsub.connection is not None:
            raise
        logger.warning("event bus pubsub connection reset — reconnecting")
        return await transport._reconnect(delay)
    if message is not None:
        await transport._dispatch_message(message)
    return transport._reconnect_initial


def format_sse(event_type: str, data: dict[str, Any]) -> str:
    body = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event_type}\ndata: {body}\n\n"


session_event_bus = SessionEventBus()
