"""Redis Streams + ZSET ``JobQueue`` implementation (ADR 0068 Slice 2).

Zero-vendor-lock, high-concurrency backend for cloud deployments — plain Redis
primitives only (no Lua/EVALSHA), so it works on Redis >= 5.0 and compatible
servers (Valkey, Dragonfly, KeyDB):

- ``XREADGROUP`` for at-least-once claims (crash-safe via the group's PEL)
- ``XPENDING`` + ``XCLAIM`` for lease reclaim — mirrors the Postgres 15-min
  lease sweep (``XAUTOCLAIM`` needs >= 6.2; ``XCLAIM`` works since 5.0)
- ``ZSET`` for ``run_after`` / retry-backoff delayed delivery; delivery moves
  entries via ``ZREM`` (the atomic per-member claim) then ``XADD``
- ``SET NX EX`` for ``dedupe_key`` scopes
- A separate DLQ stream once ``attempts >= max_attempts`` (or the entry is
  unparseable — poison entries land there, never dropped)
- ``QUESTION_RUN_MAX_CONCURRENCY`` gate: members in a ``ZSET`` carry an
  expiry score; admission is ``ZCARD <= cap`` after ``ZADD`` — races can
  waste a slot, never over-grant one. A crashed worker's slot frees itself.

All keys are namespaced under ``unh:j:``. Enqueueing with a DB session is
commit-bound (``wake.mark_redis_enqueue`` dispatches on ``after_commit`` and
clears on rollback), so a rolled-back transaction never leaks a job.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import redis.asyncio as aioredis

from internal.config import settings
from internal.jobs.queue import (
    JOB_LEASE_MINUTES,
    JOB_RETRY_BASE_SECONDS,
    JOB_RETRY_MAX_SECONDS,
    KIND_QUESTIONS,
    JobSpec,
    QueuedJob,
)
from internal.memory import wake

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_STREAM = "unh:j:stream"
_STREAM_DLQ = "unh:j:stream:dlq"
_DELAYED = "unh:j:delayed"
_DEDUPE_PREFIX = "unh:j:dedupe:"
_GATE_QUESTIONS = "unh:j:gate:questions"
_GROUP = "workers"
_RECLAIM_CONSUMER = "reclaimer"

_LEASE_MS = JOB_LEASE_MINUTES * 60 * 1000
_DEDUPE_TTL_SECONDS = 24 * 3600
_GATE_RETRY_DELAY_MS = 5000
_DELIVER_BATCH = 100
_CLAIM_MAX_READS = 8


def _require_redis() -> aioredis.Redis:
    from internal.cache import get_redis_client

    client = get_redis_client()
    if client is None:
        msg = "RedisJobQueue requires REDIS_URL to be set"
        raise RuntimeError(msg)
    return client


def _require_stream_id(job: QueuedJob) -> str:
    ref = job.backend_ref
    stream_id = ref.get("stream_id") if isinstance(ref, dict) else None
    if stream_id is None:
        msg = "RedisJobQueue requires a claimed stream job"
        raise RuntimeError(msg)
    return str(stream_id)


def _require_entry(job: QueuedJob) -> dict[str, Any]:
    ref = job.backend_ref
    data = ref.get("data") if isinstance(ref, dict) else None
    if data is None:
        msg = "RedisJobQueue requires the stream entry payload"
        raise RuntimeError(msg)
    return dict(data)


def _serialize_job(
    spec: JobSpec, *, job_id: str, attempts: int, error: str | None = None
) -> str:
    return json.dumps(
        {
            "id": job_id,
            "kind": spec.kind,
            "payload": dict(spec.payload),
            "dedupe_key": spec.dedupe_key,
            "attempts": attempts,
            "max_attempts": spec.max_attempts,
            "error": error,
        },
        ensure_ascii=False,
    )


def _job_from_fields(stream_id: str, fields: object) -> QueuedJob | None:
    if not isinstance(fields, Mapping):
        return None
    try:
        raw = fields.get("job", fields.get(b"job"))
        if raw is None:
            return None
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        data = json.loads(text)
        return QueuedJob(
            id=str(data.get("id") or stream_id),
            kind=str(data["kind"]),
            payload=dict(data.get("payload") or {}),
            attempts=int(data.get("attempts") or 1),
            max_attempts=int(data.get("max_attempts") or 3),
            dedupe_key=data.get("dedupe_key"),
            status="running",
            error=data.get("error"),
            backend_ref={"stream_id": stream_id, "entry": text, "data": data},
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def _pending_job(spec: JobSpec, job_id: str) -> QueuedJob:
    return QueuedJob(
        id=job_id,
        kind=spec.kind,
        payload=dict(spec.payload),
        attempts=0,
        max_attempts=spec.max_attempts,
        dedupe_key=spec.dedupe_key,
        status="pending",
    )


def _matches_questions_scope(
    job: QueuedJob, company_id: uuid.UUID, exclude_job_id: uuid.UUID | None
) -> bool:
    return (
        job.kind == KIND_QUESTIONS
        and str(job.payload.get("company_id")) == str(company_id)
        and job.id != str(exclude_job_id or "")
    )


_NOGROUP = object()


async def _xread_claim(
    queue: RedisJobQueue,
    client: aioredis.Redis,
    worker_id: str,
    read_i: int,
    block_ms: int,
) -> object:
    try:
        return await client.xreadgroup(
            _GROUP,
            worker_id,
            {_STREAM: ">"},
            count=1,
            # block=None issues a plain non-blocking read (block=0
            # would block forever — Redis semantics).
            block=block_ms if read_i == 0 else None,
        )
    except aioredis.ResponseError as exc:
        if "NOGROUP" in str(exc):
            await queue._ensure_group(client)
            return _NOGROUP
        raise


async def _dead_letter_entry(
    queue: RedisJobQueue,
    client: aioredis.Redis,
    mid: str,
    fields: object,
) -> None:
    # Poison entry — DLQ it so it cannot loop forever.
    raw = fields.get("job", fields.get(b"job")) if isinstance(fields, dict) else None
    text = raw.decode() if isinstance(raw, bytes) else str(raw or mid)
    await client.xadd(_STREAM_DLQ, {"job": text})
    await queue._drop_stream_entry(client, mid)


async def _defer_gated_questions(
    queue: RedisJobQueue,
    client: aioredis.Redis,
    job: QueuedJob,
    mid: str,
) -> None:
    # Cap saturated (or paused): defer this entry and keep
    # draining — other kinds behind it must not stall.
    ref = job.backend_ref
    entry = ref.get("entry") if isinstance(ref, dict) else None
    if entry is not None:
        await queue._defer_entry(client, str(entry), _GATE_RETRY_DELAY_MS)
    await queue._drop_stream_entry(client, mid)


async def _claim_one(
    queue: RedisJobQueue,
    client: aioredis.Redis,
    mid: str,
    fields: object,
    now_ms: int,
) -> tuple[QueuedJob | None, bool]:
    job = _job_from_fields(mid, fields or {})
    if job is None:
        await _dead_letter_entry(queue, client, mid, fields)
        return None, False
    if job.kind == KIND_QUESTIONS and not await queue._try_questions_gate(
        client, now_ms, job.id
    ):
        await _defer_gated_questions(queue, client, job, mid)
        return None, True
    return job, False


async def _scan_claim_messages(
    queue: RedisJobQueue,
    client: aioredis.Redis,
    messages: Sequence[tuple[object, object]] | None,
    now_ms: int,
    due_in: float,
) -> tuple[QueuedJob | None, float, bool]:
    for raw_mid, fields in messages or []:
        mid = raw_mid.decode() if isinstance(raw_mid, bytes) else str(raw_mid)
        job, blocked = await _claim_one(queue, client, mid, fields, now_ms)
        if job is not None:
            return job, due_in, False
        if blocked:
            return None, min(due_in, _GATE_RETRY_DELAY_MS / 1000), True
    return None, due_in, False


async def _take_claim(
    queue: RedisJobQueue,
    client: aioredis.Redis,
    entries: object,
    now_ms: int,
    due_in: float,
) -> tuple[QueuedJob | None, float]:
    items: Any = entries.items() if isinstance(entries, dict) else entries
    for _stream, messages in items:
        job, due_in, blocked = await _scan_claim_messages(
            queue, client, messages, now_ms, due_in
        )
        if job is not None:
            return job, due_in
        if blocked:
            break
    return None, due_in


async def _stream_pending_idle(client: aioredis.Redis) -> dict[str, float]:
    pending_idle: dict[str, float] = {}
    with contextlib.suppress(aioredis.ResponseError):
        for info in await client.xpending_range(
            _STREAM, _GROUP, min="-", max="+", count=1000
        ):
            mid = info["message_id"]
            pending_idle[mid.decode() if isinstance(mid, bytes) else str(mid)] = float(
                info["time_since_delivered"]
            )
    return pending_idle


def _delayed_matches_questions(
    raw: object, company_id: uuid.UUID, exclude_job_id: uuid.UUID | None
) -> bool:
    text = raw.decode() if isinstance(raw, bytes) else str(raw)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    return (
        data.get("kind") == KIND_QUESTIONS
        and str((data.get("payload") or {}).get("company_id")) == str(company_id)
        and data.get("id") != str(exclude_job_id or "")
    )


class RedisJobQueue:
    """High-concurrency ``JobQueue`` on Redis Streams + ZSET."""

    claims_via_db = False
    completion_in_db = False

    async def enqueue(
        self,
        db: AsyncSession | None,
        spec: JobSpec,
    ) -> QueuedJob | None:
        job_id = spec.job_id or str(uuid.uuid4())
        if spec.job_id is None:
            spec = replace(spec, job_id=job_id)
        if db is not None:
            # Commit-bound dispatch: the Redis write (incl. the dedupe SET NX)
            # happens in after_commit via wake hooks; rollback clears the mark
            # and leaks nothing. The returned job is a dispatch handle — a
            # deduped spec still yields non-None here.
            wake.mark_redis_enqueue(db, spec)
            # Worker kick on commit (wakes scale-to-zero workers / drain loops).
            wake.mark_jobs_changed(db)
            return _pending_job(spec, job_id)
        client = _require_redis()
        if spec.dedupe_key:
            fresh = await client.set(
                f"{_DEDUPE_PREFIX}{spec.dedupe_key}",
                "1",
                nx=True,
                ex=_DEDUPE_TTL_SECONDS,
            )
            if not fresh:
                return None
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        run_after_ms = (
            int(spec.run_after.timestamp() * 1000) if spec.run_after else now_ms
        )
        entry = _serialize_job(spec, job_id=job_id, attempts=1)
        if run_after_ms <= now_ms:
            await client.xadd(_STREAM, {"job": entry})
        else:
            await client.zadd(_DELAYED, {entry: run_after_ms})
        return _pending_job(spec, job_id)

    async def _deliver_due(self, client: aioredis.Redis, now_ms: int) -> int:
        due = await client.zrangebyscore(
            _DELAYED, "-inf", now_ms, start=0, num=_DELIVER_BATCH
        )
        moved = 0
        for raw in due:
            if not isinstance(raw, bytes | str):
                continue
            # ZREM is the atomic per-member claim — only the worker that
            # removed it pushes to the stream, so concurrent movers can't
            # double-deliver.
            if await client.zrem(_DELAYED, raw):
                await client.xadd(_STREAM, {"job": raw})
                moved += 1
        return moved

    async def _ensure_group(self, client: aioredis.Redis) -> None:
        with contextlib.suppress(aioredis.ResponseError):
            # BUSYGROUP when it already exists; MKSTREAM creates the stream.
            await client.xgroup_create(_STREAM, _GROUP, id="0", mkstream=True)

    async def _try_questions_gate(
        self, client: aioredis.Redis, now_ms: int, member: str
    ) -> bool:
        cap = settings.question_run_max_concurrency
        if cap <= 0:
            return False
        # Expire dead leases, tentatively join, then count: if the set is over
        # cap the contender releases itself. A simultaneous-join race can only
        # waste slots (both contenders release), never over-grant — over-cap
        # membership is visible to at least one side's ZCARD.
        await client.zremrangebyscore(_GATE_QUESTIONS, "-inf", now_ms)
        await client.zadd(_GATE_QUESTIONS, {member: now_ms + _LEASE_MS})
        count = await client.zcard(_GATE_QUESTIONS)
        if count <= cap:
            return True
        await client.zrem(_GATE_QUESTIONS, member)
        return False

    async def _defer_entry(
        self, client: aioredis.Redis, entry: str, delay_ms: int
    ) -> None:
        run_after_ms = int(datetime.now(UTC).timestamp() * 1000) + delay_ms
        await client.zadd(_DELAYED, {entry: run_after_ms})

    async def claim_next(
        self,
        db: AsyncSession | None,  # noqa: ARG002 - protocol signature
        *,
        worker_id: str,
    ) -> tuple[QueuedJob | None, float | None]:
        client = _require_redis()
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        await self._deliver_due(client, now_ms)
        await self._ensure_group(client)

        head = await client.zrange(_DELAYED, 0, 0, withscores=True)
        due_in = (
            max(0.0, float(head[0][1]) / 1000 - now_ms / 1000) if head else None
        )
        # XREADGROUP BLOCK is the wake mechanism; keep the outer drain loop
        # cycling at poll cadence so it re-enters the blocking read promptly.
        poll = float(settings.worker_poll_seconds)
        due_in = min(due_in, poll) if due_in is not None else poll

        block_ms = max(1000, min(int(poll * 1000), 15000))
        for read_i in range(_CLAIM_MAX_READS):
            entries = await _xread_claim(self, client, worker_id, read_i, block_ms)
            if entries is _NOGROUP:
                return None, due_in
            if not entries:
                break
            job, due_in = await _take_claim(self, client, entries, now_ms, due_in)
            if job is not None:
                return job, due_in
        return None, due_in

    async def _release_questions_gate(
        self, client: aioredis.Redis, job: QueuedJob
    ) -> None:
        if job.kind == KIND_QUESTIONS:
            await client.zrem(_GATE_QUESTIONS, job.id)

    async def _drop_stream_entry(self, client: aioredis.Redis, stream_id: str) -> None:
        await client.xack(_STREAM, _GROUP, stream_id)
        await client.execute_command("XDEL", _STREAM, stream_id)

    async def _due_questions_exists(self, client: aioredis.Redis, now_ms: int) -> bool:
        for raw in await client.zrangebyscore(_DELAYED, "-inf", now_ms):
            text = raw.decode() if isinstance(raw, bytes) else str(raw)
            with contextlib.suppress(json.JSONDecodeError):
                if json.loads(text).get("kind") == KIND_QUESTIONS:
                    return True
        for _mid, fields in await client.xrange(_STREAM, count=1000) or []:
            job = _job_from_fields("", fields or {})
            if job is not None and job.kind == KIND_QUESTIONS:
                return True
        return False

    async def _wake_if_questions_due(
        self, client: aioredis.Redis, db: AsyncSession | None, kind: str
    ) -> None:
        if db is None or kind != KIND_QUESTIONS:
            return
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        if await self._due_questions_exists(client, now_ms):
            wake.mark_jobs_changed(db)

    async def ack(
        self,
        db: AsyncSession | None,
        job: QueuedJob,
    ) -> None:
        client = _require_redis()
        await self._drop_stream_entry(client, _require_stream_id(job))
        await self._release_questions_gate(client, job)
        job.status = "succeeded"
        job.error = None
        await self._wake_if_questions_due(client, db, job.kind)

    async def nack(
        self,
        db: AsyncSession | None,
        job: QueuedJob,
        *,
        error: str,
    ) -> None:
        client = _require_redis()
        stream_id = _require_stream_id(job)
        data = _require_entry(job)
        attempts = int(data.get("attempts") or job.attempts)
        max_attempts = int(data.get("max_attempts") or job.max_attempts)
        data["error"] = error[:500]

        if attempts >= max_attempts:
            data["status"] = "failed"
            data["failed_at"] = datetime.now(UTC).isoformat()
            await client.xadd(
                _STREAM_DLQ, {"job": json.dumps(data, ensure_ascii=False)}
            )
            job.status = "failed"
        else:
            delay = min(
                JOB_RETRY_BASE_SECONDS * 2 ** (attempts - 1), JOB_RETRY_MAX_SECONDS
            )
            run_after_ms = int(
                (datetime.now(UTC) + timedelta(seconds=delay)).timestamp() * 1000
            )
            data["attempts"] = attempts + 1
            await client.zadd(
                _DELAYED, {json.dumps(data, ensure_ascii=False): run_after_ms}
            )
            job.status = "pending"
        job.error = error[:500] or None
        job.attempts = attempts
        await self._drop_stream_entry(client, stream_id)
        await self._release_questions_gate(client, job)
        await self._wake_if_questions_due(client, db, job.kind)

    async def reclaim_stale(
        self,
        db: AsyncSession | None,
    ) -> int:
        client = _require_redis()
        try:
            infos = await client.xpending_range(
                _STREAM, _GROUP, min="-", max="+", count=1000, idle=_LEASE_MS
            )
        except aioredis.ResponseError:
            return 0
        ids = [
            m.decode() if isinstance(m, bytes) else str(m)
            for m in (i["message_id"] for i in infos)
        ]
        if not ids:
            return 0
        claimed = await client.xclaim(
            _STREAM, _GROUP, _RECLAIM_CONSUMER, _LEASE_MS, cast("list[Any]", ids)
        )
        moved = 0
        for raw_mid, fields in claimed or []:
            mid = raw_mid.decode() if isinstance(raw_mid, bytes) else str(raw_mid)
            raw = (
                fields.get("job", fields.get(b"job"))
                if isinstance(fields, dict)
                else None
            )
            if raw is not None:
                # Re-add the payload as a fresh stream entry — XCLAIM alone
                # would park it under the reclaimer consumer forever; a new
                # entry is claimable by any worker (Postgres 'pending' parity).
                entry = raw.decode() if isinstance(raw, bytes) else str(raw)
                await client.xadd(_STREAM, {"job": entry})
                moved += 1
            await self._drop_stream_entry(client, mid)
        if moved and db is not None:
            wake.mark_jobs_changed(db)
        return moved

    async def has_live_questions_job(
        self,
        db: AsyncSession | None,  # noqa: ARG002 - protocol signature
        *,
        company_id: uuid.UUID,
        exclude_job_id: uuid.UUID | None = None,
    ) -> bool:
        client = _require_redis()
        pending_idle = await _stream_pending_idle(client)
        for raw_mid, fields in await client.xrange(_STREAM, count=1000) or []:
            mid = raw_mid.decode() if isinstance(raw_mid, bytes) else str(raw_mid)
            job = _job_from_fields(mid, fields or {})
            if job is None or not _matches_questions_scope(
                job, company_id, exclude_job_id
            ):
                continue
            idle = pending_idle.get(mid)
            # Unclaimed = queued; claimed under a live lease = running.
            if idle is None or idle <= _LEASE_MS:
                return True
        for raw in await client.zrange(_DELAYED, 0, -1):
            if _delayed_matches_questions(raw, company_id, exclude_job_id):
                return True
        return False
