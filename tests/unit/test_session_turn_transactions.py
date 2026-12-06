# pyright: reportArgumentType=false, reportAssignmentType=false, reportOptionalMemberAccess=false, reportPrivateUsage=false
"""ADR 0066 regression guardrails.

``graph.ainvoke`` must run with no bound ``session_db`` and the registry's
``image_op`` kind must block Stop without being a cancel target — together
these keep a pool connection from ever being held across external I/O.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from internal.llm.resolve import CompanyLlmBundle
from internal.session import service
from internal.session.leases import (
    LeaseConflictError,
    LeaseHandle,
    LeaseOp,
    MemoryLeaseStore,
    PostgresLeaseStore,
    session_leases,
)


@pytest.fixture(autouse=True)
async def _memory_leases():
    session_leases.set_store(MemoryLeaseStore())
    yield
    session_leases.reset_for_tests()
    session_leases.set_store(PostgresLeaseStore())


@pytest.fixture(autouse=True)
def _empty_byok_bundle():
    with patch(
        "internal.llm.resolve.load_company_llm_bundle",
        AsyncMock(return_value=CompanyLlmBundle()),
    ):
        yield


@pytest.mark.asyncio
async def test_invoke_graph_does_not_bind_session_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing binds ``_db_var`` during ainvoke — tools open short_db() each."""
    captured: dict[str, object] = {}

    class _FakeGraph:
        async def ainvoke(self, graph_input: dict, config: dict) -> dict:
            from internal.session.context import _db_var

            captured["bound_during_invoke"] = _db_var.get()
            return {"ok": True}

        async def aget_state(self, config: dict) -> object:
            return SimpleNamespace(values={"ok": True}, next=None)

    monkeypatch.setattr("internal.session.graph.get_session_graph", _FakeGraph)
    session = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), company_id=None)
    values, still, parked, perr, _progress, _dur = await service._invoke_graph(
        session,
        graph_input={},
        user_content="hi",
        message_dicts=[],
    )
    assert captured["bound_during_invoke"] is None
    assert values == {"ok": True}
    assert still is False
    assert parked is None
    assert perr is None


@pytest.mark.asyncio
async def test_image_op_lock_blocks_turns_and_ops() -> None:
    """begin_image_op holds the same one-op-per-session mutex as turns."""
    sid = uuid.uuid4()
    task = asyncio.current_task()
    assert task is not None
    entry = await session_leases.begin_image_op(sid, task=task)
    try:
        assert entry.kind == "image_op"
        assert await session_leases.is_busy(sid)
        with pytest.raises(LeaseConflictError):
            await session_leases.begin_image_op(sid, task=task)
        with pytest.raises(LeaseConflictError):
            await session_leases.begin(None, sid, task=task, kind="message")
    finally:
        await session_leases.clear(None, sid, entry=entry)
    assert not await session_leases.is_busy(sid)


@pytest.mark.asyncio
async def test_stop_does_not_cancel_image_op() -> None:
    """ADR 0066 — POST /stop against an image_op is busy, not a cancel."""
    sid = uuid.uuid4()
    task = asyncio.current_task()
    assert task is not None
    handle = LeaseHandle(
        session_id=sid, lease_id=uuid.uuid4(), kind="image_op", grant_id=None
    )
    op = LeaseOp(task=task, kind="image_op", lease=handle)
    handle.op = op
    session_leases._local[sid] = handle
    try:
        session = SimpleNamespace(id=sid)
        with pytest.raises(service.SessionTurnConflict):
            await service.stop_session_turn(AsyncMock(), session, mode="discard")
        assert not task.cancelled()
    finally:
        del session_leases._local[sid]
