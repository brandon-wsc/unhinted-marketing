"""Unit tests for the JobQueue abstraction and PostgresJobQueue adapter (ADR 0068)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from internal.jobs import (
    JobSpec,
    PostgresJobQueue,
    QueuedJob,
    get_job_queue,
    set_job_queue,
)
from internal.memory.models import Job


@pytest.fixture(autouse=True)
def _reset_queue_singleton():
    set_job_queue(None)
    yield
    set_job_queue(None)


def test_get_job_queue_defaults_to_postgres() -> None:
    queue = get_job_queue()
    assert isinstance(queue, PostgresJobQueue)
    assert queue.claims_via_db is True
    assert queue.completion_in_db is True


def test_get_job_queue_redis_requires_redis_url() -> None:
    with (
        patch("internal.jobs.queue.settings") as mock_settings,
        pytest.raises(RuntimeError, match="REDIS_URL"),
    ):
        mock_settings.job_queue_backend = "redis"
        mock_settings.redis_url = None
        get_job_queue()


def test_get_job_queue_redis_backend() -> None:
    from internal.jobs.redis import RedisJobQueue

    with patch("internal.jobs.queue.settings") as mock_settings:
        mock_settings.job_queue_backend = "redis"
        mock_settings.redis_url = "redis://localhost:6379/0"
        queue = get_job_queue()
        assert isinstance(queue, RedisJobQueue)
        assert queue.claims_via_db is False
        assert queue.completion_in_db is False


@pytest.mark.asyncio
async def test_postgres_job_queue_enqueue_and_dedupe() -> None:
    queue = PostgresJobQueue()
    db = MagicMock()
    row = Job(
        id=uuid.uuid4(),
        kind="hot_search",
        payload={"region": "HK"},
        dedupe_key="hot_search:1",
        status="pending",
        attempts=0,
        max_attempts=3,
    )
    with patch("internal.jobs.postgres.repos.enqueue_job", new=AsyncMock(return_value=row)) as mock_enq:
        result = await queue.enqueue(
            db,
            JobSpec(kind="hot_search", payload={"region": "HK"}, dedupe_key="hot_search:1"),
        )
        assert result is not None
        assert result.id == str(row.id)
        assert result.kind == "hot_search"
        assert result.payload == {"region": "HK"}
        assert result.backend_ref is row
        mock_enq.assert_awaited_once()

    with patch("internal.jobs.postgres.repos.enqueue_job", new=AsyncMock(return_value=None)):
        dup = await queue.enqueue(db, JobSpec(kind="hot_search", dedupe_key="hot_search:1"))
        assert dup is None


@pytest.mark.asyncio
async def test_postgres_job_queue_claim_empty_returns_due_in() -> None:
    queue = PostgresJobQueue()
    db = MagicMock()
    with (
        patch("internal.jobs.postgres.repos.claim_next_job", new=AsyncMock(return_value=None)),
        patch("internal.jobs.postgres.repos.next_pending_due_in", new=AsyncMock(return_value=42.5)),
    ):
        job, due_in = await queue.claim_next(db, worker_id="w1")
        assert job is None
        assert due_in == 42.5


@pytest.mark.asyncio
async def test_postgres_job_queue_ack_and_nack_sync_status() -> None:
    queue = PostgresJobQueue()
    db = MagicMock()
    row = Job(
        id=uuid.uuid4(),
        kind="questions",
        payload={},
        status="running",
        attempts=1,
        max_attempts=3,
    )
    job = QueuedJob(
        id=str(row.id),
        kind="questions",
        payload={},
        attempts=1,
        max_attempts=3,
        status="running",
        backend_ref=row,
    )

    async def _fail_job(_db, target_row, *, ok: bool, error: str | None = None):
        assert ok is False
        target_row.status = "pending"
        target_row.error = error
        return target_row

    with patch("internal.jobs.postgres.repos.finish_job", side_effect=_fail_job):
        await queue.nack(db, job, error="boom")
        assert job.status == "pending"
        assert job.error == "boom"

    async def _succeed_job(_db, target_row, *, ok: bool, error: str | None = None):
        assert ok is True
        target_row.status = "succeeded"
        target_row.error = None
        return target_row

    with patch("internal.jobs.postgres.repos.finish_job", side_effect=_succeed_job):
        await queue.ack(db, job)
        assert job.status == "succeeded"
        assert job.error is None


@pytest.mark.asyncio
async def test_postgres_job_queue_has_live_questions_job() -> None:
    queue = PostgresJobQueue()
    db = MagicMock()
    cid = uuid.uuid4()
    eid = uuid.uuid4()

    with patch(
        "internal.jobs.postgres.repos.has_live_questions_job",
        new=AsyncMock(return_value=True),
    ) as mock_live:
        assert (
            await queue.has_live_questions_job(
                db, company_id=cid, exclude_job_id=eid
            )
            is True
        )
        mock_live.assert_awaited_once_with(db, company_id=cid, exclude_job_id=eid)


@pytest.mark.asyncio
async def test_postgres_job_queue_requires_db_session() -> None:
    queue = PostgresJobQueue()
    with pytest.raises(RuntimeError, match="AsyncSession"):
        await queue.reclaim_stale(None)
