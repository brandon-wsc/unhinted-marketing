"""Postgres-backed ``JobQueue`` implementation (ADR 0039 + 0058 + 0067 + 0068)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from internal.jobs.queue import JobSpec, QueuedJob
from internal.memory import repos
from internal.memory.models import Job

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession


def _to_queued_job(row: Job) -> QueuedJob:
    return QueuedJob(
        id=str(row.id),
        kind=row.kind,
        payload=dict(row.payload or {}),
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        dedupe_key=row.dedupe_key,
        status=row.status,
        error=row.error,
        backend_ref=row,
    )


def _require_db(db: AsyncSession | None) -> AsyncSession:
    if db is None:
        msg = "PostgresJobQueue requires an active AsyncSession"
        raise RuntimeError(msg)
    return db


def _require_job_row(job: QueuedJob) -> Job:
    if not isinstance(job.backend_ref, Job):
        msg = f"Expected Job backend_ref, got {type(job.backend_ref).__name__}"
        raise TypeError(msg)
    return job.backend_ref


def _sync_from_row(job: QueuedJob, row: Job) -> None:
    job.status = row.status
    job.error = row.error
    job.attempts = row.attempts


class PostgresJobQueue:
    """Default ``JobQueue`` backed by the Postgres ``jobs`` table."""

    claims_via_db = True
    completion_in_db = True

    async def enqueue(
        self,
        db: AsyncSession | None,
        spec: JobSpec,
    ) -> QueuedJob | None:
        session = _require_db(db)
        row = await repos.enqueue_job(
            session,
            kind=spec.kind,
            payload=dict(spec.payload),
            dedupe_key=spec.dedupe_key,
            run_after=spec.run_after,
            max_attempts=spec.max_attempts,
        )
        return _to_queued_job(row) if row is not None else None

    async def claim_next(
        self,
        db: AsyncSession | None,
        *,
        worker_id: str,
    ) -> tuple[QueuedJob | None, float | None]:
        session = _require_db(db)
        row = await repos.claim_next_job(session, worker_id=worker_id)
        if row is None:
            due_in = await repos.next_pending_due_in(session)
            return None, due_in
        return _to_queued_job(row), None

    async def ack(
        self,
        db: AsyncSession | None,
        job: QueuedJob,
    ) -> None:
        session = _require_db(db)
        row = _require_job_row(job)
        await repos.finish_job(session, row, ok=True)
        _sync_from_row(job, row)

    async def nack(
        self,
        db: AsyncSession | None,
        job: QueuedJob,
        *,
        error: str,
    ) -> None:
        session = _require_db(db)
        row = _require_job_row(job)
        await repos.finish_job(session, row, ok=False, error=error)
        _sync_from_row(job, row)

    async def reclaim_stale(
        self,
        db: AsyncSession | None,
    ) -> int:
        session = _require_db(db)
        return await repos.reclaim_stale_jobs(session)

    async def has_live_questions_job(
        self,
        db: AsyncSession | None,
        *,
        company_id: uuid.UUID,
        exclude_job_id: uuid.UUID | None = None,
    ) -> bool:
        session = _require_db(db)
        return await repos.has_live_questions_job(
            session,
            company_id=company_id,
            exclude_job_id=exclude_job_id,
        )
