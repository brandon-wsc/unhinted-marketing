"""Job queue protocol, value objects, and backend factory (ADR 0068)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from internal.config import settings

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

# Shared lease / retry policy (single home — every backend and repos.py use
# these, never local copies). ``repos`` uses minutes for lease defaults.
JOB_LEASE_MINUTES = 15
JOB_RETRY_BASE_SECONDS = 30
JOB_RETRY_MAX_SECONDS = 1800

KIND_QUESTIONS = "questions"


@dataclass(frozen=True, slots=True)
class JobSpec:
    """Backend-agnostic specification for enqueueing a background job.

    ``job_id`` lets commit-bound backends stamp the id before dispatch so the
    ``QueuedJob`` handed back to the caller carries the delivered job's id.
    Dedupe is enforced at dispatch time — a non-``None`` return from a
    commit-bound ``enqueue`` does not guarantee delivery (the dedupe check
    and the broker write both happen after commit).
    """

    kind: str
    payload: Mapping[str, object] = field(default_factory=dict)
    dedupe_key: str | None = None
    run_after: datetime | None = None
    max_attempts: int = 3
    job_id: str | None = None


@dataclass(slots=True)
class QueuedJob:
    """Backend-agnostic claimed or enqueued job."""

    id: str
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    dedupe_key: str | None = None
    status: str = "running"
    error: str | None = None
    backend_ref: object = None


class JobQueue(Protocol):
    """Portable queue contract shared by Postgres, Redis Streams, and future MQ backends."""

    #: True when ``claim_next`` / ``reclaim_stale`` need an ``AsyncSession``
    #: (Postgres ``SKIP LOCKED``). False for broker backends — idle workers
    #: then never open a DB session.
    claims_via_db: bool

    #: True when authoritative completion state is written through ``db`` and
    #: must commit atomically with handler writes. False when completion lives
    #: in an external broker, so domain writes must commit before a destructive
    #: broker ack.
    completion_in_db: bool

    async def enqueue(
        self,
        db: AsyncSession | None,
        spec: JobSpec,
    ) -> QueuedJob | None: ...

    async def claim_next(
        self,
        db: AsyncSession | None,
        *,
        worker_id: str,
    ) -> tuple[QueuedJob | None, float | None]: ...

    async def ack(
        self,
        db: AsyncSession | None,
        job: QueuedJob,
    ) -> None: ...

    async def nack(
        self,
        db: AsyncSession | None,
        job: QueuedJob,
        *,
        error: str,
    ) -> None: ...

    async def reclaim_stale(
        self,
        db: AsyncSession | None,
    ) -> int: ...

    async def has_live_questions_job(
        self,
        db: AsyncSession | None,
        *,
        company_id: uuid.UUID,
        exclude_job_id: uuid.UUID | None = None,
    ) -> bool: ...


_job_queue: JobQueue | None = None


def set_job_queue(queue: JobQueue | None) -> None:
    """Override the process-wide queue backend (tests / explicit wiring)."""
    global _job_queue
    _job_queue = queue


def _build_job_queue() -> JobQueue:
    backend = settings.job_queue_backend
    if backend == "postgres":
        from internal.jobs.postgres import PostgresJobQueue

        return PostgresJobQueue()
    if backend == "redis":
        if not settings.redis_url:
            msg = "JOB_QUEUE_BACKEND=redis requires REDIS_URL to be set"
            raise RuntimeError(msg)
        from internal.jobs.redis import RedisJobQueue

        return RedisJobQueue()
    msg = f"Unsupported job_queue_backend: {backend!r}"
    raise RuntimeError(msg)


def get_job_queue() -> JobQueue:
    """Return the configured ``JobQueue`` singleton."""
    global _job_queue
    if _job_queue is None:
        _job_queue = _build_job_queue()
    return _job_queue
