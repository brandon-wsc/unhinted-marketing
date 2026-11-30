# pyright: reportPrivateUsage=false
"""RedisJobQueue contract tests (ADR 0068 Slice 2) — fakeredis, no server needed."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import fakeredis.aioredis
import pytest

from internal.jobs import JobSpec
from internal.jobs.redis import (
    _DELAYED,
    _GROUP,
    _STREAM,
    _STREAM_DLQ,
    RedisJobQueue,
)


@pytest.fixture
def fake_redis(monkeypatch):
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("internal.cache.get_redis_client", lambda: client)
    return client


@pytest.mark.asyncio
async def test_enqueue_and_claim_roundtrip(fake_redis) -> None:
    queue = RedisJobQueue()
    spec = JobSpec(kind="hot_search", payload={"region": "HK"}, dedupe_key="hs:1")
    enqueued = await queue.enqueue(None, spec)
    assert enqueued is not None
    assert enqueued.kind == "hot_search"

    job, _due = await queue.claim_next(None, worker_id="w1")
    assert job is not None
    assert job.kind == "hot_search"
    assert job.payload == {"region": "HK"}
    assert job.attempts == 1


@pytest.mark.asyncio
async def test_enqueue_dedupe_key_returns_none(fake_redis) -> None:
    queue = RedisJobQueue()
    spec = JobSpec(kind="hot_search", dedupe_key="hs:dup")
    assert await queue.enqueue(None, spec) is not None
    assert await queue.enqueue(None, spec) is None


@pytest.mark.asyncio
async def test_run_after_defers_delivery(fake_redis) -> None:
    queue = RedisJobQueue()
    spec = JobSpec(
        kind="hot_search", run_after=datetime.now(UTC) + timedelta(seconds=60)
    )
    assert await queue.enqueue(None, spec) is not None
    job, due_in = await queue.claim_next(None, worker_id="w1")
    assert job is None
    assert due_in is not None and due_in <= 60


@pytest.mark.asyncio
async def test_run_after_past_delivers_immediately(fake_redis) -> None:
    queue = RedisJobQueue()
    spec = JobSpec(
        kind="hot_search", run_after=datetime.now(UTC) - timedelta(seconds=1)
    )
    assert await queue.enqueue(None, spec) is not None
    job, _ = await queue.claim_next(None, worker_id="w1")
    assert job is not None and job.kind == "hot_search"


@pytest.mark.asyncio
async def test_ack_removes_from_stream_and_pel(fake_redis) -> None:
    queue = RedisJobQueue()
    await queue.enqueue(None, JobSpec(kind="hot_search"))
    job, _ = await queue.claim_next(None, worker_id="w1")
    assert job is not None
    await queue.ack(None, job)
    assert job.status == "succeeded"
    assert await fake_redis.xlen(_STREAM) == 0
    assert (await fake_redis.xpending(_STREAM, _GROUP))["pending"] == 0


@pytest.mark.asyncio
async def test_nack_requeues_with_backoff_then_dlq(fake_redis) -> None:
    queue = RedisJobQueue()
    await queue.enqueue(None, JobSpec(kind="hot_search", max_attempts=2))
    job, _ = await queue.claim_next(None, worker_id="w1")
    assert job is not None

    await queue.nack(None, job, error="boom")
    assert job.status == "pending"
    assert await fake_redis.zcard(_DELAYED) == 1

    # Force the retry due now by shifting the score back.
    member = (await fake_redis.zrange(_DELAYED, 0, 0))[0]
    await fake_redis.zadd(_DELAYED, {member: 0})
    retry, _ = await queue.claim_next(None, worker_id="w1")
    assert retry is not None
    assert retry.attempts == 2

    await queue.nack(None, retry, error="boom again")
    assert retry.status == "failed"
    assert await fake_redis.xlen(_STREAM_DLQ) == 1
    raw = (await fake_redis.xrange(_STREAM_DLQ))[0][1]
    assert json.loads(raw["job"])["error"] == "boom again"


@pytest.mark.asyncio
async def test_questions_gate_blocks_when_capped(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(
        "internal.jobs.redis.settings.question_run_max_concurrency", 1
    )
    queue = RedisJobQueue()
    for cid in ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"):
        await queue.enqueue(
            None, JobSpec(kind="questions", payload={"company_id": cid})
        )
    first, _ = await queue.claim_next(None, worker_id="w1")
    assert first is not None and first.kind == "questions"
    second, due_in = await queue.claim_next(None, worker_id="w1")
    assert second is None
    assert due_in is not None and due_in <= 5

    await queue.ack(None, first)
    member = (await fake_redis.zrange(_DELAYED, 0, 0))[0]
    await fake_redis.zadd(_DELAYED, {member: 0})
    third, _ = await queue.claim_next(None, worker_id="w1")
    assert third is not None and third.kind == "questions"


@pytest.mark.asyncio
async def test_questions_gate_block_does_not_stall_other_kinds(
    fake_redis, monkeypatch
) -> None:
    monkeypatch.setattr(
        "internal.jobs.redis.settings.question_run_max_concurrency", 1
    )
    queue = RedisJobQueue()
    for cid in ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"):
        await queue.enqueue(
            None, JobSpec(kind="questions", payload={"company_id": cid})
        )
    await queue.enqueue(None, JobSpec(kind="hot_search"))

    first, _ = await queue.claim_next(None, worker_id="w1")
    assert first is not None and first.kind == "questions"
    # The gate-blocked questions head must not stall the hot_search behind it.
    second, _ = await queue.claim_next(None, worker_id="w1")
    assert second is not None and second.kind == "hot_search"


@pytest.mark.asyncio
async def test_unparseable_entry_lands_in_dlq(fake_redis) -> None:
    queue = RedisJobQueue()
    await queue.claim_next(None, worker_id="w1")  # creates the consumer group
    await fake_redis.xadd(_STREAM, {"job": "{not-json"})
    job, _ = await queue.claim_next(None, worker_id="w1")
    assert job is None
    assert await fake_redis.xlen(_STREAM_DLQ) == 1


@pytest.mark.asyncio
async def test_has_live_questions_job_scope(fake_redis) -> None:
    queue = RedisJobQueue()
    cid = uuid.UUID("11111111-1111-1111-1111-111111111111")
    await queue.enqueue(
        None, JobSpec(kind="questions", payload={"company_id": str(cid)})
    )
    assert await queue.has_live_questions_job(None, company_id=cid) is True
    other = uuid.UUID("22222222-2222-2222-2222-222222222222")
    assert await queue.has_live_questions_job(None, company_id=other) is False


@pytest.mark.asyncio
async def test_reclaim_stale_moves_idle_pending(fake_redis) -> None:
    queue = RedisJobQueue()
    await queue.enqueue(None, JobSpec(kind="hot_search"))
    job, _ = await queue.claim_next(None, worker_id="w1")
    assert job is not None

    # Fake an abandoned claim: force the entry's idle time past the lease.
    pending = await fake_redis.xpending_range(_STREAM, _GROUP, min="-", max="+", count=10)
    assert len(pending) == 1
    mid = pending[0]["message_id"]
    await fake_redis.xclaim(_STREAM, _GROUP, "w1", 0, [mid], idle=16 * 60 * 1000)

    reclaimed = await queue.reclaim_stale(None)
    assert reclaimed == 1
    requeued, _ = await queue.claim_next(None, worker_id="w2")
    assert requeued is not None and requeued.id == job.id


@pytest.mark.asyncio
async def test_enqueue_with_db_marks_commit_bound_dispatch(fake_redis) -> None:
    from unittest.mock import MagicMock

    from internal.memory import wake

    queue = RedisJobQueue()
    db = MagicMock()
    db.sync_session.info = {}
    spec = JobSpec(kind="hot_search")
    result = await queue.enqueue(db, spec)
    assert result is not None
    marked = db.sync_session.info[wake._REDIS_ENQUEUE_KEY]
    assert len(marked) == 1
    assert marked[0].job_id == result.id
