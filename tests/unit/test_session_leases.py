# pyright: reportPrivateUsage=false, reportArgumentType=false, reportOptionalMemberAccess=false
"""Session Lease unit tests (ADR 0067) — keyless MemoryLeaseStore seam.

These cover the lease lifecycle a PG-backed API test cannot isolate:
acquire/reclaim, the MCP Run borrow path, bus wakeup, heartbeat fencing,
cross-replica stop wait/takeover, and shutdown forfeit.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from internal.session import service
from internal.session.events import MemoryEventTransport, session_event_bus
from internal.session.leases import (
    LeaseConflictError,
    MemoryLeaseStore,
    PostgresLeaseStore,
    SessionLeaseManager,
    session_leases,
)


@pytest.fixture()
def store() -> MemoryLeaseStore:
    return MemoryLeaseStore()


@pytest.fixture()
async def manager(store: MemoryLeaseStore):
    mgr = SessionLeaseManager(store=store)
    yield mgr
    mgr.reset_for_tests()


@pytest.fixture(autouse=True)
async def _patch_process_global_leases():
    session_leases.set_store(MemoryLeaseStore())
    yield
    session_leases.reset_for_tests()
    session_leases.set_store(PostgresLeaseStore())


async def _wait_watcher_subscribed(session_id: uuid.UUID) -> None:
    transport = session_event_bus.get_transport()
    assert isinstance(transport, MemoryEventTransport)
    for _ in range(200):
        if transport._subs.get(f"cancel:{session_id}"):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("lease watcher never subscribed")


def _session() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        mode="AGENT",
        status="active",
        state={},
    )


@pytest.mark.asyncio
async def test_second_acquire_conflicts_then_expired_reclaims(manager, store) -> None:
    sid = uuid.uuid4()
    handle = await manager.acquire(None, sid, kind="message")
    with pytest.raises(LeaseConflictError):
        await manager.acquire(None, sid, kind="message")

    store._rows[sid].expires_at = datetime.now(UTC) - timedelta(seconds=1)
    reclaimed = await manager.acquire(None, sid, kind="message")
    assert reclaimed.lease_id != handle.lease_id


@pytest.mark.asyncio
async def test_is_turn_in_flight_ignores_image_ops_and_expired_leases(manager, store) -> None:
    turn_sid = uuid.uuid4()
    op_sid = uuid.uuid4()
    expired_sid = uuid.uuid4()
    await manager.acquire(None, turn_sid, kind="message")
    await manager.acquire(None, op_sid, kind="image_op")
    await manager.acquire(None, expired_sid, kind="message")
    store._rows[expired_sid].expires_at = datetime.now(UTC) - timedelta(seconds=1)

    assert await manager.is_turn_in_flight(turn_sid) is True
    assert await manager.is_turn_in_flight(op_sid) is False
    assert await manager.is_turn_in_flight(expired_sid) is False
    assert await manager.is_turn_in_flight(uuid.uuid4()) is False


@pytest.mark.asyncio
async def test_inner_op_borrows_mcp_run_lease(manager, store) -> None:
    """An inner Turn attaches to the MCP Run lease instead of competing."""
    sid = uuid.uuid4()
    driver = asyncio.current_task()
    assert driver is not None
    handle = await manager.acquire(None, sid, kind="mcp_run")
    manager.bind_task(handle, driver)

    op = await manager.begin(None, sid, task=driver, kind="message")
    assert op.inner is True
    assert await manager.is_busy(sid) is False

    async def probe() -> bool:
        return await manager.is_busy(sid)

    assert await asyncio.create_task(probe()) is True

    await manager.clear(None, sid, entry=op)
    assert handle.op is None
    row = await store.get(None, sid)
    assert row is not None and row.kind == "mcp_run"

    await manager.release_handle(handle)
    assert await store.get(None, sid) is None


@pytest.mark.asyncio
async def test_cancel_wakeup_reaches_owner_over_bus(manager, store) -> None:
    """The cancel:{session} channel must reach the holder's watcher task."""
    sid = uuid.uuid4()
    cancelled = asyncio.Event()

    async def _work() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(_work())
    handle = await manager.acquire(None, sid, kind="message")
    manager.bind_task(handle, task)
    await _wait_watcher_subscribed(sid)

    await manager.request_cancel(None, sid, handle.lease_id, "discard")

    await asyncio.wait_for(cancelled.wait(), timeout=5)
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    row = await store.get(None, sid)
    assert row is not None and row.cancel_requested_at is not None
    await manager.release_handle(handle)


@pytest.mark.asyncio
async def test_heartbeat_loss_fences_the_holder(manager, store) -> None:
    """A vanished row (takeover) marks the handle lost and cancels the task."""
    sid = uuid.uuid4()
    task = asyncio.create_task(asyncio.sleep(60))
    handle = await manager.acquire(None, sid, kind="message")
    with patch("internal.session.leases.HEARTBEAT_SECONDS", 0.05):
        manager.bind_task(handle, task)
        del store._rows[sid]
        for _ in range(40):
            if handle.lost:
                break
            await asyncio.sleep(0.05)
    assert handle.lost is True
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_verify_active_fences_zombie_writes(manager, store) -> None:
    sid = uuid.uuid4()
    task = asyncio.current_task()
    assert task is not None
    op = await manager.begin(None, sid, task=task, kind="message")
    assert await manager.verify_active(None, op) is True
    del store._rows[sid]
    assert await manager.verify_active(None, op) is False
    await manager.release_handle(op.lease)


@pytest.mark.asyncio
async def test_count_for_grant_and_takeover(manager, store) -> None:
    gid = uuid.uuid4()
    h1 = await manager.acquire(None, uuid.uuid4(), kind="mcp_run", grant_id=gid)
    await manager.acquire(None, uuid.uuid4(), kind="mcp_run", grant_id=gid)
    await manager.acquire(None, uuid.uuid4(), kind="mcp_run", grant_id=uuid.uuid4())
    assert await manager.count_for_grant(None, gid) == 2

    taken = await manager.takeover(None, h1.session_id, h1.lease_id)
    assert taken is not None and taken.lease_id == h1.lease_id
    assert await manager.count_for_grant(None, gid) == 1


@pytest.mark.asyncio
async def test_cross_replica_stop_waits_for_release() -> None:
    """Stop on a foreign-owned lease stamps cancel and waits for release."""
    session = _session()
    store = session_leases._store
    foreign = await store.try_acquire(
        None,
        session_id=session.id,
        lease_id=uuid.uuid4(),
        owner_id="replica-b",
        kind="message",
        grant_id=None,
        ttl_seconds=45.0,
        compensation=None,
    )

    async def _release() -> None:
        await asyncio.sleep(0.05)
        await store.release(None, session.id, foreign.lease_id)

    assert foreign is not None
    releaser = asyncio.create_task(_release())
    db = AsyncMock()
    with patch(
        "internal.session.previews.latest_preview_payload",
        AsyncMock(return_value=None),
    ):
        result = await service.stop_session_turn(db, session, mode="discard")
    await releaser

    assert result["status"] == "cancelled"
    assert await store.get(None, session.id) is None


@pytest.mark.asyncio
async def test_cross_replica_stop_takeover_compensates(monkeypatch) -> None:
    """Owner dead past the hard cap → stop reaps the row and runs the anchor."""
    session = _session()
    store = session_leases._store
    anchor = {
        "kind": "message",
        "pre_state": {},
        "user_message_id": str(uuid.uuid4()),
        "message_ids": [],
        "parked_restore": None,
        "prior_message_count": 0,
    }
    await store.try_acquire(
        None,
        session_id=session.id,
        lease_id=uuid.uuid4(),
        owner_id="replica-b",
        kind="message",
        grant_id=None,
        ttl_seconds=45.0,
        compensation=anchor,
    )
    monkeypatch.setattr("internal.session.service.stop.STOP_HARD_WAIT_SECONDS", 0.3)
    db = AsyncMock()
    with (
        patch(
            "internal.session.service.park._discard_turn_state",
            AsyncMock(return_value=None),
        ) as discard,
        patch(
            "internal.session.previews.latest_preview_payload",
            AsyncMock(return_value=None),
        ),
    ):
        result = await service.stop_session_turn(db, session, mode="discard")

    discard.assert_awaited_once()
    assert await store.get(None, session.id) is None
    assert result["status"] == "cancelled"


@pytest.mark.asyncio
async def test_expired_foreign_lease_reaped_not_compensated() -> None:
    """An already-dead lease is reaped; ordinary idle/parked rules apply."""
    session = _session()
    store = session_leases._store
    assert isinstance(store, MemoryLeaseStore)
    await store.try_acquire(
        None,
        session_id=session.id,
        lease_id=uuid.uuid4(),
        owner_id="replica-b",
        kind="message",
        grant_id=None,
        ttl_seconds=45.0,
        compensation={"kind": "message", "pre_state": {"draft": {}}},
    )
    store._rows[session.id].expires_at = datetime.now(UTC) - timedelta(seconds=1)

    db = AsyncMock()
    with (
        patch(
            "internal.session.service.park.session_is_parked",
            AsyncMock(return_value=False),
        ),
        patch(
            "internal.session.previews.latest_preview_payload",
            AsyncMock(return_value=None),
        ),
    ):
        result = await service.stop_session_turn(db, session, mode="discard")

    assert result["status"] == "idle"
    assert await store.get(None, session.id) is None


@pytest.mark.asyncio
async def test_shutdown_cancels_and_releases(manager, store) -> None:
    """Graceful shutdown forfeits ops and sweeps this owner's rows."""
    sid = uuid.uuid4()
    cancelled = asyncio.Event()

    async def _work() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(_work())
    op = await manager.begin(None, sid, task=task, kind="message")
    assert op.lease is not None

    await manager.shutdown(image_op_grace=0.05)

    assert op.forfeit is True
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert await store.get(None, sid) is None
    assert manager.get_local(sid) is None
