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
from unittest.mock import AsyncMock

import pytest
from unittest.mock import patch

from internal.llm.resolve import CompanyLlmBundle
from internal.session import service
from internal.session.turn_registry import (
    TurnEntry,
    TurnInFlightError,
    session_turn_registry,
)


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

    monkeypatch.setattr(service, "get_session_graph", _FakeGraph)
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
    entry = await session_turn_registry.begin_image_op(sid, task=task)
    try:
        assert entry.kind == "image_op"
        assert session_turn_registry.is_busy(sid)
        with pytest.raises(TurnInFlightError):
            await session_turn_registry.begin_image_op(sid, task=task)
        with pytest.raises(TurnInFlightError):
            await session_turn_registry.begin(
                sid, task=task, pre_state={}, user_message_id=uuid.uuid4()
            )
    finally:
        await session_turn_registry.clear(sid, entry=entry)
    assert not session_turn_registry.is_busy(sid)


@pytest.mark.asyncio
async def test_stop_does_not_cancel_image_op() -> None:
    """ADR 0066 — POST /stop against an image_op is busy, not a cancel."""
    sid = uuid.uuid4()
    entry = TurnEntry(
        task=asyncio.current_task(),
        pre_state={},
        user_message_id=uuid.uuid4(),
        message_ids=[],
        kind="image_op",
    )
    session_turn_registry._entries[sid] = entry
    try:
        session = SimpleNamespace(id=sid)
        with pytest.raises(service.SessionTurnConflict):
            await service.stop_session_turn(AsyncMock(), session, mode="discard")
        assert not entry.task.cancelled()
    finally:
        del session_turn_registry._entries[sid]
