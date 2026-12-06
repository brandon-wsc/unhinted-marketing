"""Worker dispatch commit/ack ordering tests (ADRs 0068 and 0072)."""

from __future__ import annotations

from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from cmd.worker import main as worker_main
from internal.jobs import QueuedJob


class _FakeDb:
    def __init__(
        self,
        events: list[str],
        *,
        fail_commit: bool = False,
        fail_second_commit: bool = False,
    ) -> None:
        self._events = events
        self._fail_commit = fail_commit
        self._fail_second_commit = fail_second_commit
        self._commit_count = 0

    async def commit(self) -> None:
        self._events.append("commit")
        self._commit_count += 1
        if self._fail_commit and self._commit_count == 1:
            raise RuntimeError("commit failed")
        if self._fail_second_commit and self._commit_count == 2:
            raise RuntimeError("wake commit failed")

    async def rollback(self) -> None:
        self._events.append("rollback")


class _FakeQueue:
    claims_via_db = False

    def __init__(self, events: list[str], *, completion_in_db: bool = False) -> None:
        self._events = events
        self.completion_in_db = completion_in_db

    async def ack(self, db, job: QueuedJob) -> None:
        self._events.append("ack")

    async def nack(self, db, job: QueuedJob, *, error: str) -> None:
        self._events.append("nack")


def _job() -> QueuedJob:
    return QueuedJob(
        id="job-1",
        kind="test_kind",
        payload={},
        attempts=1,
        max_attempts=3,
    )


def _install_handler(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    queue: _FakeQueue,
    *,
    handler_error: Exception | None = None,
) -> None:
    async def handler(db: AsyncSession, job: QueuedJob) -> None:
        events.append("handler")
        if handler_error is not None:
            raise handler_error

    async def noop_refresh(_db: AsyncSession) -> None:
        return None

    monkeypatch.setattr(worker_main, "get_job_queue", lambda: queue)
    monkeypatch.setattr(worker_main, "_refresh_worker_snapshots", noop_refresh)
    monkeypatch.setitem(worker_main._JOB_HANDLERS, "test_kind", handler)


@pytest.mark.asyncio
async def test_broker_ack_follows_domain_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    queue = _FakeQueue(events)
    _install_handler(monkeypatch, events, queue)
    db = _FakeDb(events)

    await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert events.index("commit") < events.index("ack")


@pytest.mark.asyncio
async def test_dispatch_refreshes_runtime_snapshots_before_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    queue = _FakeQueue(events)
    real_refresh = worker_main._refresh_worker_snapshots
    _install_handler(monkeypatch, events, queue)
    monkeypatch.setattr(worker_main, "_refresh_worker_snapshots", real_refresh)

    async def fake_instance_refresh(db: AsyncSession) -> None:
        events.append("refresh_instance")

    async def fake_media_refresh(db: AsyncSession) -> None:
        events.append("refresh_media")

    monkeypatch.setattr("internal.instance.config.refresh_if_stale", fake_instance_refresh)
    monkeypatch.setattr("internal.media.config.refresh_if_stale", fake_media_refresh)
    db = _FakeDb(events)

    await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert events.index("refresh_instance") < events.index("handler")
    assert events.index("refresh_media") < events.index("handler")


@pytest.mark.asyncio
async def test_db_completion_ack_joins_domain_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    queue = _FakeQueue(events, completion_in_db=True)
    _install_handler(monkeypatch, events, queue)
    db = _FakeDb(events)

    await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert events.index("ack") < events.index("commit")


@pytest.mark.asyncio
async def test_broker_commit_failure_is_not_acknowledged(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    queue = _FakeQueue(events)
    _install_handler(monkeypatch, events, queue)
    db = _FakeDb(events, fail_commit=True)

    with pytest.raises(RuntimeError, match="commit failed"):
        await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert "ack" not in events


@pytest.mark.asyncio
async def test_broker_wake_commit_failure_does_not_fail_completed_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    queue = _FakeQueue(events)
    _install_handler(monkeypatch, events, queue)
    db = _FakeDb(events, fail_second_commit=True)

    await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert events == ["handler", "commit", "ack", "commit"]
    assert "nack" not in events


@pytest.mark.asyncio
async def test_broker_nack_rolls_back_first_and_wake_commit_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    queue = _FakeQueue(events)
    _install_handler(monkeypatch, events, queue, handler_error=RuntimeError("handler failed"))
    db = _FakeDb(events, fail_commit=True)

    await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert events == ["handler", "rollback", "nack", "commit"]


@pytest.mark.asyncio
async def test_db_completion_nack_commit_failure_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    queue = _FakeQueue(events, completion_in_db=True)
    _install_handler(monkeypatch, events, queue, handler_error=RuntimeError("handler failed"))
    db = _FakeDb(events, fail_commit=True)

    with pytest.raises(RuntimeError, match="commit failed"):
        await worker_main._dispatch_claimed(cast(AsyncSession, db), _job())

    assert events == ["handler", "rollback", "nack", "commit"]
