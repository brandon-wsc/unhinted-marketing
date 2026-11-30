"""ADR 0058 — commit-bound wake hints (pg_notify + HTTP kick).

Two lanes share one contract: they only wake the drain loop. The jobs row
remains the source of truth and the slow sweep stays the backstop.

Producers mark the DB session inside ``enqueue_job`` /
``upsert_instance_settings``; ``finish_job`` and ``reclaim_stale_jobs``
mark too when a slot frees. ``mark_redis_enqueue`` (ADR 0068) queues a
``JobSpec`` for the Redis backend to dispatch once the txn commits.
Session-level hooks (registered in ``database.py``) emit the hints bound
to commit:

- ``before_commit``: one ``pg_notify('jobs', '')`` per transaction
- ``after_commit``: fire-and-forget ``POST {url}/kick`` per marked
  service, plus one ``enqueue(None, spec)`` dispatch per marked spec
- rollback paths clear all marks — a rolled-back txn leaks no hint

Consumers (``cmd.worker serve``, ``cmd.scheduler`` quiet mode) hold a
LISTEN lane (always-on Postgres) and/or a kick listener (any
environment). Neither is required for delivery — the sweep always runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import socket
from collections.abc import Callable
from typing import Protocol

import asyncpg
import httpx
import uvicorn
from sqlalchemy import text
from sqlalchemy.orm import Session

from internal.config import settings

logger = logging.getLogger(__name__)

JOBS_CHANNEL = "jobs"

_NOTIFY_KEY = "wake_notify_jobs"
_KICKS_KEY = "wake_kick_services"
_REDIS_ENQUEUE_KEY = "wake_redis_enqueue"

_KICK_URLS = {"worker": "worker_kick_url", "scheduler": "scheduler_kick_url"}

KICK_TOKEN_HEADER = "x-kick-token"


def kick_token() -> str:
    """Shared-secret proof for ``POST /kick`` (ADR 0069)."""
    return hmac.new(
        settings.jwt_secret.encode(), b"unhinted-kick-v1", hashlib.sha256
    ).hexdigest()


def _sync_session(db) -> Session:
    return getattr(db, "sync_session", db)


def mark_jobs_changed(db) -> None:
    """Jobs table changed this txn → notify once + kick the worker on commit."""
    info = _sync_session(db).info
    info[_NOTIFY_KEY] = True
    info.setdefault(_KICKS_KEY, set()).add("worker")


def mark_settings_changed(db) -> None:
    """Instance settings write this txn → kick the scheduler on commit."""
    _sync_session(db).info.setdefault(_KICKS_KEY, set()).add("scheduler")


def mark_redis_enqueue(db, spec) -> None:
    """Queue a Redis job dispatch to run after the DB transaction commits."""
    info = _sync_session(db).info
    info.setdefault(_REDIS_ENQUEUE_KEY, []).append(spec)


async def _dispatch_enqueue(spec) -> None:
    """Dispatch one marked spec to the configured queue with kick-style retry.

    Committed-but-undelivered is the accepted gap (no outbox yet, ADR 0068);
    the retry covers a briefly-unavailable broker, and a final failure is
    logged loud rather than swallowed.
    """
    from internal.jobs import get_job_queue

    queue = get_job_queue()
    for attempt, delay in enumerate((0.0, *_KICK_BACKOFF_SECONDS)):
        if delay:
            await asyncio.sleep(delay)
        try:
            await queue.enqueue(None, spec)
            return
        except Exception as exc:  # noqa: BLE001 — retry any broker-side failure
            if attempt == len(_KICK_BACKOFF_SECONDS):
                logger.warning(
                    "after-commit dispatch dropped %s job after retries: %s",
                    spec.kind,
                    exc,
                )


def _fire_redis_enqueue(specs) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning(
            "committed txn marked %d job specs but no event loop is running — dispatch dropped",
            len(specs),
        )
        return
    for spec in specs:
        task = loop.create_task(_dispatch_enqueue(spec))
        _kick_tasks.add(task)
        task.add_done_callback(_log_enqueue_result)


def _log_enqueue_result(task) -> None:
    _kick_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("after-commit job dispatch failed: %s", exc)


def before_commit(session: Session) -> None:
    """One notification per committing transaction — never one per row."""
    if session.info.pop(_NOTIFY_KEY, None):
        session.execute(text("select pg_notify(:ch, '')"), {"ch": JOBS_CHANNEL})


def after_commit(session: Session) -> None:
    session.info.pop(_NOTIFY_KEY, None)
    services = session.info.pop(_KICKS_KEY, None)
    specs = session.info.pop(_REDIS_ENQUEUE_KEY, None)
    if specs:
        _fire_redis_enqueue(specs)
    if services:
        _fire_kicks(services)


def after_rollback(session: Session, *_args) -> None:
    session.info.pop(_NOTIFY_KEY, None)
    session.info.pop(_KICKS_KEY, None)
    session.info.pop(_REDIS_ENQUEUE_KEY, None)


_kick_tasks: set[asyncio.Task] = set()
_KICK_BACKOFF_SECONDS = (1.0, 5.0)
_kick_client: httpx.AsyncClient | None = None


def _kick_http() -> httpx.AsyncClient:
    global _kick_client
    if _kick_client is None:
        _kick_client = httpx.AsyncClient()
    return _kick_client


async def _post_kick(client: httpx.AsyncClient, url: str) -> None:
    for attempt, delay in enumerate((0.0, *_KICK_BACKOFF_SECONDS)):
        if delay:
            await asyncio.sleep(delay)
        try:
            resp = await client.post(
                url, timeout=10.0, headers={KICK_TOKEN_HEADER: kick_token()}
            )
            if resp.status_code != 202:
                logger.warning(
                    "kick to %s got status %s — the listener refused it; the sweep backstop covers delivery",
                    url,
                    resp.status_code,
                )
            return
        except httpx.HTTPError as exc:
            if attempt == len(_KICK_BACKOFF_SECONDS):
                logger.warning("kick to %s failed after retries: %s", url, exc)


def _fire_kicks(services: set[str]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for service in services:
        url = getattr(settings, _KICK_URLS[service])
        if not url:
            continue
        task = loop.create_task(
            _post_kick(_kick_http(), url.rstrip("/") + "/kick")
        )
        _kick_tasks.add(task)
        task.add_done_callback(_kick_tasks.discard)


async def wait_for_trigger(
    stop: asyncio.Event, wake: asyncio.Event, delay: float
) -> str:
    """Sleep until stop | wake | timeout. Returns 'stop'|'wake'|'sweep'."""
    stop_task = asyncio.ensure_future(stop.wait())
    wake_task = asyncio.ensure_future(wake.wait())
    try:
        done, _pending = await asyncio.wait(
            {stop_task, wake_task},
            timeout=delay,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for task in (stop_task, wake_task):
            task.cancel()
    if stop_task in done:
        return "stop"
    if wake_task in done:
        # Consume the hint on wake — callers still clear before their next
        # work item (lost-wakeup rule), so this never eats a live flag.
        wake.clear()
        return "wake"
    return "sweep"


def make_kick_app(wake_cb: Callable[[], None]):
    """ASGI app: `POST /kick` only — no body, no params, ever (ADR 0058 §5)."""

    async def app(scope, receive, send):
        ok = (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"] == "/kick"
        )
        if ok:
            headers = dict(scope.get("headers") or [])
            provided = headers.get(KICK_TOKEN_HEADER.encode(), b"")
            ok = hmac.compare_digest(provided, kick_token().encode())
        if ok:
            wake_cb()
        # Drain the request body — kicks carry none, but ASGI requires
        # consumption so the connection stays clean for keep-alive reuse.
        if scope["type"] == "http":
            while True:
                message = await receive()
                if message["type"] == "http.disconnect" or not message.get(
                    "more_body"
                ):
                    break
        await send(
            {
                "type": "http.response.start",
                "status": 202 if ok else 404,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    return app


async def serve_kick(
    port: int, wake_cb: Callable[[], None]
) -> tuple[uvicorn.Server, asyncio.Task]:
    """Kick listener — holds no DB session; internal ingress plus the ADR 0069 token is the boundary.

    Returns ``(server, serve_task)``; callers set ``server.should_exit`` and
    await the task to shut down.
    """
    server = uvicorn.Server(
        uvicorn.Config(
            make_kick_app(wake_cb),
            host="0.0.0.0",
            port=port,
            log_level="warning",
            access_log=False,
        )
    )
    task = asyncio.create_task(server.serve())
    return server, task


def database_url_to_dsn(url: str) -> str:
    """`postgresql+asyncpg://…` → raw asyncpg DSN (SSL query params pass through)."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


class WakeTarget(Protocol):
    """Anything a NOTIFY can nudge — an ``asyncio.Event`` or a fan-out shim."""

    def set(self) -> None: ...


class ListenLane:
    """Raw asyncpg LISTEN connection — never borrowed from the SQLAlchemy
    pool (``pool_recycle`` would retire it). Capability-tested at start and
    re-probed on every sweep: transaction-mode poolers and dead conns both
    fail the loopback and degrade to kick-only/fallback."""

    def __init__(
        self,
        dsn: str,
        wake: WakeTarget,
        *,
        channel: str = JOBS_CHANNEL,
        probe_timeout: float = 20.0,
        connect_timeout: float = 15.0,
    ) -> None:
        self.dsn = dsn
        self.channel = channel
        self.wake = wake
        self.probe_timeout = probe_timeout
        self.connect_timeout = connect_timeout
        self.conn: asyncpg.Connection | None = None
        self._probe_event = asyncio.Event()

    @property
    def alive(self) -> bool:
        return self.conn is not None and not self.conn.is_closed()

    async def start(self) -> bool:
        try:
            conn = await asyncpg.connect(self.dsn, timeout=int(self.connect_timeout))
            await conn.add_listener(self.channel, self._on_notify)
            conn.add_termination_listener(self._on_terminate)
            sock = conn._transport.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if not await self._probe(conn):
                await conn.close()
                logger.warning("LISTEN lane loopback failed (pooler?); disabling")
                return False
            self.conn = conn
            logger.info("LISTEN lane up on channel %s", self.channel)
            return True
        except (TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
            logger.exception("LISTEN lane failed to start")
            return False

    def _on_notify(self, *_args) -> None:
        self.wake.set()
        self._probe_event.set()

    def _on_terminate(self, *_args) -> None:
        if self.conn is not None:
            logger.warning("LISTEN connection terminated; lane down until next sweep")
        self.conn = None

    async def probe(self) -> bool:
        conn = self.conn
        if conn is None or conn.is_closed():
            return False
        return await self._probe(conn)

    async def _probe(self, conn: asyncpg.Connection) -> bool:
        """Loopback liveness: notify on a DIFFERENT conn, must arrive here."""
        probe = None
        try:
            self._probe_event.clear()
            probe = await asyncpg.connect(self.dsn, timeout=int(self.connect_timeout))
            await probe.execute("select pg_notify($1, 'probe')", self.channel)
            await asyncio.wait_for(self._probe_event.wait(), self.probe_timeout)
            return True
        except (TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
            return False
        finally:
            if probe is not None:
                await probe.close()

    async def maintain(self) -> None:
        """Sweep-time liveness: probe when up, reconnect+self-test when down."""
        if self.alive and await self.probe():
            return
        if self.conn is not None and not self.conn.is_closed():
            await self.conn.close()
        self.conn = None
        await self.start()

    async def stop(self) -> None:
        if self.conn is not None and not self.conn.is_closed():
            try:
                await self.conn.remove_listener(self.channel, self._on_notify)
                await self.conn.close()
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                pass
        self.conn = None
