"""In-process registry for in-flight session turns (ADR 0004).

Single-process only — same class of limit as the in-memory SSE bus.
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

# "message" = plain chat turn; resume kinds re-park their interrupt on cancel.
# "image_op" = non-turn AI op (regen / direction-change plan edit / upload)
# — mutex only; never a cancel target (ADR 0066).
TurnKind = Literal["message", "resume_image", "choose_angle", "image_op"]


class TurnInFlightError(RuntimeError):
    """begin() lost the registration race — a turn is already in flight."""


@dataclass
class TurnEntry:
    task: asyncio.Task[Any]
    pre_state: dict[str, Any]
    user_message_id: uuid.UUID
    message_ids: list[uuid.UUID] = field(default_factory=list)
    cancelling: bool = False
    discarded: asyncio.Event = field(default_factory=asyncio.Event)
    kind: TurnKind = "message"
    parked_restore: dict[str, Any] | None = None
    # ADR 0035: "interrupt" keeps the turn's messages on cancel; "discard" wipes.
    mode: str = "discard"
    # Persisted transcript length when the turn started — diff cursor for
    # salvaging completed-node assistant output on interrupt.
    prior_message_count: int = 0


class SessionTurnRegistry:
    def __init__(self) -> None:
        self._entries: dict[uuid.UUID, TurnEntry] = {}
        self._closed: set[uuid.UUID] = set()
        self._lock = asyncio.Lock()

    def get(self, session_id: uuid.UUID) -> TurnEntry | None:
        return self._entries.get(session_id)

    def is_busy(self, session_id: uuid.UUID) -> bool:
        entry = self._entries.get(session_id)
        return entry is not None and not entry.task.done()

    async def begin(
        self,
        session_id: uuid.UUID,
        *,
        task: asyncio.Task[Any],
        pre_state: dict[str, Any],
        user_message_id: uuid.UUID,
    ) -> TurnEntry:
        async with self._lock:
            if session_id in self._closed:
                raise TurnInFlightError("session is being deleted")
            existing = self._entries.get(session_id)
            if existing is not None and not existing.task.done():
                raise TurnInFlightError("session turn already in flight")
            entry = TurnEntry(
                task=task,
                pre_state=copy.deepcopy(pre_state),
                user_message_id=user_message_id,
                message_ids=[user_message_id],
            )
            self._entries[session_id] = entry
            return entry

    async def begin_image_op(
        self,
        session_id: uuid.UUID,
        *,
        task: asyncio.Task[Any],
    ) -> TurnEntry:
        """Non-cancellable mutex for non-turn image work (ADR 0066).

        One session = one in-flight AI operation: regen / direction-change
        plan edits / uploads contend with turns and each other here, so a
        long ``FOR UPDATE`` no longer has to span external I/O. ``stop``
        does not cancel these — the op runs out and releases in seconds.
        """
        async with self._lock:
            if session_id in self._closed:
                raise TurnInFlightError("session is being deleted")
            existing = self._entries.get(session_id)
            if existing is not None and not existing.task.done():
                raise TurnInFlightError("session turn already in flight")
            entry = TurnEntry(
                task=task,
                pre_state={},
                user_message_id=uuid.UUID(int=0),
                message_ids=[],
                kind="image_op",
            )
            self._entries[session_id] = entry
            return entry

    async def try_close(self, session_id: uuid.UUID) -> bool:
        """Atomically refuse new turns when idle — for session deletion.

        Returns False when a turn is in flight (or already closing), True once
        the session is marked: a concurrent ``begin()`` loses under the same
        lock, so no turn can start between the busy check and the delete.
        """
        async with self._lock:
            if session_id in self._closed:
                return False
            existing = self._entries.get(session_id)
            if existing is not None and not existing.task.done():
                return False
            self._closed.add(session_id)
            return True

    def reopen(self, session_id: uuid.UUID) -> None:
        """Lift the deletion mark."""
        self._closed.discard(session_id)

    def track_message(self, session_id: uuid.UUID, message_id: uuid.UUID) -> None:
        entry = self._entries.get(session_id)
        if entry is not None and message_id not in entry.message_ids:
            entry.message_ids.append(message_id)

    async def clear(self, session_id: uuid.UUID, *, entry: TurnEntry | None = None) -> None:
        async with self._lock:
            current = self._entries.get(session_id)
            if current is None:
                return
            if entry is not None and current is not entry:
                return
            del self._entries[session_id]


session_turn_registry = SessionTurnRegistry()
