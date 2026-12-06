import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    and_,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from internal.config import settings
from internal.jobs.queue import (
    JOB_LEASE_MINUTES,
    JOB_RETRY_BASE_SECONDS,
    JOB_RETRY_MAX_SECONDS,
    KIND_QUESTIONS,
)
from internal.memory.models import (
    Job,
)
from internal.memory.repos._common import affected_rows

_QUESTIONS_CLAIM_LOCK_KEY = "job_claim:questions"

async def _due_questions_exists(db: AsyncSession) -> bool:
    return (
        await db.scalar(
            select(Job.id)
            .where(
                Job.kind == KIND_QUESTIONS,
                Job.status == "pending",
                Job.run_after <= func.now(),
            )
            .limit(1)
        )
        is not None
    )

async def _live_question_job_count(db: AsyncSession) -> int:
    """Running ``questions`` jobs whose lease has not expired (DB clock)."""
    cutoff = func.now() - timedelta(minutes=JOB_LEASE_MINUTES)
    return int(
        await db.scalar(
            select(func.count())
            .select_from(Job)
            .where(
                Job.kind == KIND_QUESTIONS,
                Job.status == "running",
                Job.locked_at >= cutoff,
            )
        )
        or 0
    )

async def _questions_claim_blocked(db: AsyncSession, cap: int) -> bool:
    """Whether the claim pick must exclude ``kind = 'questions'`` (ADR 0067 §4).

    ``cap <= 0`` pauses the kind. With no due questions row nothing needs
    serializing, but the kind stays excluded so a row committed between this
    check and the claim UPDATE cannot slip past the advisory-lock path. With
    a due row the claim is serialized under a transaction-scoped advisory
    lock and blocks at/over the live-lease running count.
    """
    if cap <= 0 or not await _due_questions_exists(db):
        return True
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": _QUESTIONS_CLAIM_LOCK_KEY},
    )
    return await _live_question_job_count(db) >= cap

async def enqueue_job(
    db: AsyncSession,
    *,
    kind: str,
    payload: dict | None = None,
    dedupe_key: str | None = None,
    run_after: datetime | None = None,
    max_attempts: int = 3,
) -> Job | None:
    """Insert a job; ``dedupe_key`` makes enqueue idempotent.

    Returns the new row, or ``None`` when a row with the same ``dedupe_key``
    already exists — the key is a one-shot scope, so recurring jobs include a
    time bucket (e.g. ``hot_search:{hour}``).
    """
    stmt = (
        insert(Job)
        .values(
            kind=kind,
            payload=payload or {},
            dedupe_key=dedupe_key,
            run_after=run_after or func.now(),
            max_attempts=max_attempts,
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(Job)
    )
    job = await db.scalar(stmt)
    if job is not None:
        # ADR 0058 — INSERT landed → mark the session so commit emits a
        # wake hint (pg_notify + worker kick). Dedupe no-ops stay silent.
        from internal.memory import wake

        wake.mark_jobs_changed(db)
    return job

async def claim_next_job(db: AsyncSession, *, worker_id: str) -> Job | None:
    """Atomically claim the oldest due ``pending`` job (ADR 0039 + 0067 §4).

    One UPDATE … RETURNING whose inner SELECT is FOR UPDATE SKIP LOCKED —
    concurrent workers can never claim the same row. Never split this into a
    SELECT + UPDATE pair: that drops the concurrency guarantee. Caller commits.

    ``questions`` claims additionally respect the global
    ``QUESTION_RUN_MAX_CONCURRENCY`` cap: when a due questions row exists the
    claim is serialized under a transaction-scoped advisory lock and counts
    running questions jobs under a live lease. At/over the cap (or when the
    cap is ``<= 0``, an ops pause) the claim still proceeds for other kinds.
    """
    conditions = [Job.status == "pending", Job.run_after <= func.now()]
    if await _questions_claim_blocked(db, settings.question_run_max_concurrency):
        conditions.append(Job.kind != "questions")
    due = (
        select(Job.id)
        .where(*conditions)
        .order_by(Job.run_after, Job.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    stmt = (
        update(Job)
        .where(Job.id.in_(due))
        .values(
            status="running",
            locked_at=func.now(),
            locked_by=worker_id,
            attempts=Job.attempts + 1,
        )
        .returning(Job)
    )
    return await db.scalar(stmt)

async def next_pending_due_in(db: AsyncSession) -> float | None:
    """Seconds until the earliest claimable job is due (DB clock).

    ``questions`` rows already due are hidden while the global cap is
    saturated (or paused at ``<= 0``) so callers do not hot-spin waiting for
    a slot; deferred questions rows still arm the timer so a retry wakes
    workers promptly.
    """
    conditions = [Job.status == "pending"]
    cap = settings.question_run_max_concurrency
    if cap <= 0:
        conditions.append(Job.kind != "questions")
    elif await _live_question_job_count(db) >= cap:
        conditions.append(or_(Job.kind != "questions", Job.run_after > func.now()))
    due = await db.scalar(select(func.min(Job.run_after - func.now())).where(*conditions))
    return due.total_seconds() if due is not None else None

async def finish_job(
    db: AsyncSession,
    job: Job,
    *,
    ok: bool,
    error: str | None = None,
) -> Job:
    """Stamp the outcome. Failures retry with exponential backoff in
    ``run_after`` while ``attempts < max_attempts``, else the job is ``failed``."""
    if ok:
        job.status = "succeeded"
        job.error = None
    elif job.attempts < job.max_attempts:
        job.status = "pending"
        delay = min(
            JOB_RETRY_BASE_SECONDS * 2 ** (job.attempts - 1),
            JOB_RETRY_MAX_SECONDS,
        )
        job.run_after = datetime.now(UTC) + timedelta(seconds=delay)
        job.error = (error or "")[:500] or None
        job.locked_at = None
        job.locked_by = None
    else:
        job.status = "failed"
        job.error = (error or "")[:500] or None
    await db.flush()
    if job.kind == KIND_QUESTIONS and await _due_questions_exists(db):
        # ADR 0067 §4
        from internal.memory import wake

        wake.mark_jobs_changed(db)
    return job

async def reclaim_stale_jobs(
    db: AsyncSession, *, older_than_minutes: int = JOB_LEASE_MINUTES
) -> int:
    """Return ``running`` jobs whose lease expired to ``pending``.

    A crashed worker must not wedge the queue: anything still ``running``
    with a ``locked_at`` older than the lease is claimable again. The lease
    window is evaluated on the DB clock — worker app clocks may skew.
    """
    cutoff = func.now() - timedelta(minutes=older_than_minutes)
    result = await db.execute(
        update(Job)
        .where(Job.status == "running", Job.locked_at < cutoff)
        .values(status="pending", locked_at=None, locked_by=None)
    )
    reclaimed = affected_rows(result)
    if reclaimed:
        from internal.memory import wake

        wake.mark_jobs_changed(db)
    return reclaimed

async def has_live_questions_job(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    exclude_job_id: uuid.UUID | None = None,
    lease_minutes: int = JOB_LEASE_MINUTES,
) -> bool:
    """True when a ``questions`` job for the company is queued or executing.

    ``pending`` counts (a worker will start the fill) and so does ``running``
    under a lease younger than ``lease_minutes`` — the jobs row is the
    cross-process proof that a fill is owned (ADR 0039), which an in-process
    ``_live_run_ids`` set cannot see. ``exclude_job_id`` keeps the caller's own
    row from counting as "another worker owns this". The lease window is
    evaluated on the DB clock — worker app clocks may skew.
    """
    cutoff = func.now() - timedelta(minutes=lease_minutes)
    stmt = (
        select(Job.id)
        .where(
            Job.kind == "questions",
            Job.payload["company_id"].astext == str(company_id),
            or_(
                Job.status == "pending",
                and_(Job.status == "running", Job.locked_at >= cutoff),
            ),
        )
        .limit(1)
    )
    if exclude_job_id is not None:
        stmt = stmt.where(Job.id != exclude_job_id)
    return await db.scalar(stmt) is not None
