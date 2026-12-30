"""Authoritative Session Lease ownership in Postgres (ADR 0067).

Replaces the in-process turn registry: one active lease per session enforced
by the ``session_leases`` primary key. Lease rows carry a fencing ``lease_id``,
a heartbeat-renewed ``expires_at``, the stamped cancel request, and the
persisted compensation anchor needed to finish discard/repark after a replica
dies. The local handle map only mirrors leases this process owns — every
guard that can be answered by Postgres is answered by Postgres.

``MemoryLeaseStore`` exists for keyless unit tests; production always runs
``PostgresLeaseStore`` (single-replica and multi-replica alike).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import os
import secrets
import socket
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.database import open_session
from internal.memory.models import SessionLease as SessionLeaseRow
from internal.session.events import session_event_bus

logger = logging.getLogger(__name__)

# "message" = plain chat turn; resume kinds re-park their interrupt on cancel.
# "image_op" = non-turn AI op (regen / plan edit / upload) — mutex only, never
# a Stop cancel target (ADR 0066). "mcp_run" spans consecutive inner Turns;
# "deleting" blocks new work while DELETE /sessions runs.
OpKind = Literal["message", "resume_image", "choose_angle", "image_op"]
LeaseKind = Literal[
    "message", "resume_image", "choose_angle", "image_op", "mcp_run", "deleting"
]

LEASE_TTL_SECONDS = 45.0
HEARTBEAT_SECONDS = 15.0
STOP_HARD_WAIT_SECONDS = 60.0
RELEASE_POLL_SECONDS = 0.4
IMAGE_OP_SHUTDOWN_GRACE_SECONDS = 8.0
_TURN_KINDS: frozenset[LeaseKind] = frozenset(
    {"message", "resume_image", "choose_angle", "mcp_run"}
)


class LeaseConflictError(RuntimeError):
    """acquire() lost the lease race — a live lease already holds the session."""


class LeaseFencedError(RuntimeError):
    """This process no longer owns the lease — a takeover beat this write."""


@dataclass
class LeaseOp:
    """One cancellable/locking operation running under a lease.

    Carries the live fields Stop compensation needs (pre_state, message_ids,
    parked_restore) — persisted on the lease row so another replica can
    finish the compensation after owner death.
    """

    task: asyncio.Task[Any] | None
    kind: str = "message"
    pre_state: dict[str, Any] = field(default_factory=dict)
    user_message_id: uuid.UUID = field(default_factory=lambda: uuid.UUID(int=0))
    message_ids: list[uuid.UUID] = field(default_factory=list)
    cancelling: bool = False
    discarded: asyncio.Event = field(default_factory=asyncio.Event)
    parked_restore: dict[str, Any] | None = None
    # ADR 0035: "interrupt" keeps the op's messages on cancel; "discard" wipes.
    mode: str = "discard"
    prior_message_count: int = 0
    pre_mode: str | None = None
    accepted_revision: int | None = None
    # Inner op borrowed from an outer mcp_run lease — end_op, not release.
    inner: bool = False
    # Shutdown cancels without compensation (no user_msg delete, no flag wipe).
    forfeit: bool = False
    lease: LeaseHandle | None = None


@dataclass
class LeaseHandle:
    """This process's ownership record for one session lease row."""

    session_id: uuid.UUID
    lease_id: uuid.UUID
    kind: str
    grant_id: uuid.UUID | None
    task: asyncio.Task[Any] | None = None
    op: LeaseOp | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    lost: bool = False
    heartbeat_task: asyncio.Task[None] | None = None
    watcher_task: asyncio.Task[None] | None = None
    on_shutdown: Callable[[uuid.UUID], Awaitable[None]] | None = None


@dataclass
class LeaseRowSnapshot:
    session_id: uuid.UUID
    lease_id: uuid.UUID
    owner_id: str
    kind: str
    grant_id: uuid.UUID | None
    expires_at: datetime
    cancel_requested_at: datetime | None
    cancel_mode: str | None
    compensation: dict[str, Any] | None
    expired: bool = False


def _snapshot(row: SessionLeaseRow, *, expired: bool = False) -> LeaseRowSnapshot:
    return LeaseRowSnapshot(
        session_id=row.session_id,
        lease_id=row.lease_id,
        owner_id=row.owner_id,
        kind=row.kind,
        grant_id=row.grant_id,
        expires_at=row.expires_at,
        cancel_requested_at=row.cancel_requested_at,
        cancel_mode=row.cancel_mode,
        compensation=row.compensation,
        expired=expired,
    )


class LeaseStore(Protocol):
    """Statement-level persistence for session_leases rows."""

    poll_via_db: bool

    async def try_acquire(
        self,
        db: AsyncSession | None,
        *,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        owner_id: str,
        kind: str,
        grant_id: uuid.UUID | None,
        ttl_seconds: float,
        compensation: dict[str, Any] | None,
    ) -> LeaseRowSnapshot | None: ...

    async def get(self, db: AsyncSession | None, session_id: uuid.UUID) -> LeaseRowSnapshot | None: ...

    async def heartbeat(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        ttl_seconds: float,
    ) -> LeaseRowSnapshot | None: ...

    async def release(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> None: ...

    async def request_cancel(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID, mode: str
    ) -> None: ...

    async def reap(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> LeaseRowSnapshot | None: ...

    async def release_owner(self, db: AsyncSession | None, owner_id: str) -> None: ...

    async def count_for_grant(self, db: AsyncSession | None, grant_id: uuid.UUID) -> int: ...

    async def lock_grant(self, db: AsyncSession | None, grant_id: uuid.UUID) -> None: ...

    async def update_compensation(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        compensation: dict[str, Any] | None,
    ) -> None: ...


class PostgresLeaseStore:
    """session_leases access — every statement is a short, commit-free unit."""

    poll_via_db = True

    async def try_acquire(
        self,
        db: AsyncSession | None,
        *,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        owner_id: str,
        kind: str,
        grant_id: uuid.UUID | None,
        ttl_seconds: float,
        compensation: dict[str, Any] | None,
    ) -> LeaseRowSnapshot | None:
        assert db is not None
        values = {
            "session_id": session_id,
            "lease_id": lease_id,
            "owner_id": owner_id,
            "kind": kind,
            "grant_id": grant_id,
            "expires_at": func.now() + timedelta(seconds=ttl_seconds),
            "compensation": compensation,
        }
        stmt = (
            pg_insert(SessionLeaseRow)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["session_id"],
                set_=values,
                where=SessionLeaseRow.expires_at <= func.now(),
            )
            .returning(SessionLeaseRow)
        )
        row = (await db.execute(stmt)).scalar_one_or_none()
        return _snapshot(row) if row is not None else None

    async def get(self, db: AsyncSession | None, session_id: uuid.UUID) -> LeaseRowSnapshot | None:
        assert db is not None
        stmt = select(
            SessionLeaseRow, SessionLeaseRow.expires_at <= func.now()
        ).where(SessionLeaseRow.session_id == session_id)
        res = (await db.execute(stmt)).first()
        if res is None:
            return None
        return _snapshot(res[0], expired=bool(res[1]))

    async def heartbeat(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        ttl_seconds: float,
    ) -> LeaseRowSnapshot | None:
        assert db is not None
        stmt = (
            update(SessionLeaseRow)
            .where(
                SessionLeaseRow.session_id == session_id,
                SessionLeaseRow.lease_id == lease_id,
            )
            .values(expires_at=func.now() + timedelta(seconds=ttl_seconds))
            .returning(SessionLeaseRow)
        )
        row = (await db.execute(stmt)).scalar_one_or_none()
        return _snapshot(row) if row is not None else None

    async def release(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> None:
        assert db is not None
        await db.execute(
            delete(SessionLeaseRow).where(
                SessionLeaseRow.session_id == session_id,
                SessionLeaseRow.lease_id == lease_id,
            )
        )

    async def request_cancel(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID, mode: str
    ) -> None:
        assert db is not None
        await db.execute(
            update(SessionLeaseRow)
            .where(
                SessionLeaseRow.session_id == session_id,
                SessionLeaseRow.lease_id == lease_id,
            )
            .values(cancel_requested_at=func.now(), cancel_mode=mode)
        )

    async def reap(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> LeaseRowSnapshot | None:
        assert db is not None
        stmt = (
            delete(SessionLeaseRow)
            .where(
                SessionLeaseRow.session_id == session_id,
                SessionLeaseRow.lease_id == lease_id,
            )
            .returning(SessionLeaseRow)
        )
        row = (await db.execute(stmt)).scalar_one_or_none()
        return _snapshot(row) if row is not None else None

    async def release_owner(self, db: AsyncSession | None, owner_id: str) -> None:
        assert db is not None
        await db.execute(
            delete(SessionLeaseRow).where(SessionLeaseRow.owner_id == owner_id)
        )

    async def count_for_grant(self, db: AsyncSession | None, grant_id: uuid.UUID) -> int:
        assert db is not None
        return int(
            await db.scalar(
                select(func.count())
                .select_from(SessionLeaseRow)
                .where(
                    SessionLeaseRow.grant_id == grant_id,
                    SessionLeaseRow.expires_at > func.now(),
                )
            )
            or 0
        )

    async def lock_grant(self, db: AsyncSession | None, grant_id: uuid.UUID) -> None:
        assert db is not None
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"mcp_grant:{grant_id}"},
        )

    async def update_compensation(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        compensation: dict[str, Any] | None,
    ) -> None:
        assert db is not None
        await db.execute(
            update(SessionLeaseRow)
            .where(
                SessionLeaseRow.session_id == session_id,
                SessionLeaseRow.lease_id == lease_id,
            )
            .values(compensation=compensation)
        )


def _memory_snapshot(
    *,
    session_id: uuid.UUID,
    lease_id: uuid.UUID,
    owner_id: str,
    kind: str,
    grant_id: uuid.UUID | None,
    ttl_seconds: float,
    compensation: dict[str, Any] | None,
) -> LeaseRowSnapshot:
    return LeaseRowSnapshot(
        session_id=session_id,
        lease_id=lease_id,
        owner_id=owner_id,
        kind=kind,
        grant_id=grant_id,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        cancel_requested_at=None,
        cancel_mode=None,
        compensation=copy.deepcopy(compensation),
    )


class MemoryLeaseStore:
    """Keyless unit-test seam — same semantics, wall-clock expiry."""

    poll_via_db = False

    def __init__(self) -> None:
        self._rows: dict[uuid.UUID, LeaseRowSnapshot] = {}

    async def try_acquire(
        self,
        db: AsyncSession | None,
        *,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        owner_id: str,
        kind: str,
        grant_id: uuid.UUID | None,
        ttl_seconds: float,
        compensation: dict[str, Any] | None,
    ) -> LeaseRowSnapshot | None:
        existing = self._rows.get(session_id)
        if existing is not None and existing.expires_at > datetime.now(UTC):
            return None
        row = _memory_snapshot(
            session_id=session_id,
            lease_id=lease_id,
            owner_id=owner_id,
            kind=kind,
            grant_id=grant_id,
            ttl_seconds=ttl_seconds,
            compensation=compensation,
        )
        self._rows[session_id] = row
        return copy.copy(row)

    async def get(self, db: AsyncSession | None, session_id: uuid.UUID) -> LeaseRowSnapshot | None:
        row = self._rows.get(session_id)
        if row is None:
            return None
        snap = copy.copy(row)
        snap.expired = row.expires_at <= datetime.now(UTC)
        return snap

    async def heartbeat(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        ttl_seconds: float,
    ) -> LeaseRowSnapshot | None:
        row = self._rows.get(session_id)
        if row is None or row.lease_id != lease_id:
            return None
        row.expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        return copy.copy(row)

    async def release(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> None:
        row = self._rows.get(session_id)
        if row is not None and row.lease_id == lease_id:
            del self._rows[session_id]

    async def request_cancel(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID, mode: str
    ) -> None:
        row = self._rows.get(session_id)
        if row is not None and row.lease_id == lease_id:
            row.cancel_requested_at = datetime.now(UTC)
            row.cancel_mode = mode

    async def reap(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> LeaseRowSnapshot | None:
        row = self._rows.get(session_id)
        if row is not None and row.lease_id == lease_id:
            del self._rows[session_id]
            return copy.copy(row)
        return None

    async def release_owner(self, db: AsyncSession | None, owner_id: str) -> None:
        for sid in [sid for sid, r in self._rows.items() if r.owner_id == owner_id]:
            del self._rows[sid]

    async def count_for_grant(self, db: AsyncSession | None, grant_id: uuid.UUID) -> int:
        now = datetime.now(UTC)
        return sum(
            1
            for r in self._rows.values()
            if r.grant_id == grant_id and r.expires_at > now
        )

    async def lock_grant(self, db: AsyncSession | None, grant_id: uuid.UUID) -> None:
        return None

    async def update_compensation(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        compensation: dict[str, Any] | None,
    ) -> None:
        row = self._rows.get(session_id)
        if row is not None and row.lease_id == lease_id:
            row.compensation = copy.deepcopy(compensation)


def _cancel_channel(session_id: uuid.UUID) -> str:
    return f"cancel:{session_id}"


def _op_compensation(op: LeaseOp) -> dict[str, Any]:
    return {
        "kind": op.kind,
        "pre_state": op.pre_state,
        "user_message_id": str(op.user_message_id),
        "message_ids": [str(mid) for mid in op.message_ids],
        "parked_restore": op.parked_restore,
        "prior_message_count": op.prior_message_count,
        "mode": op.mode,
        "pre_mode": op.pre_mode,
        "accepted_revision": op.accepted_revision,
    }


class SessionLeaseManager:
    """Coordinates lease rows with the local task map this replica owns."""

    def __init__(self, store: LeaseStore | None = None) -> None:
        self._store: LeaseStore = store or PostgresLeaseStore()
        self._local: dict[uuid.UUID, LeaseHandle] = {}
        self.owner_id = f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(4)}"

    def set_store(self, store: LeaseStore) -> None:
        self._store = store

    def reset_for_tests(self) -> None:
        for handle in self._local.values():
            for task in (handle.heartbeat_task, handle.watcher_task):
                if task is not None and not task.done():
                    task.cancel()
            handle.done.set()
        self._local.clear()

    @asynccontextmanager
    async def _db(
        self, db: AsyncSession | None, *, commit: bool
    ) -> AsyncGenerator[AsyncSession | None, None]:
        """Yield a session: caller's when given, store-free for Memory, else own."""
        if not self._store.poll_via_db:
            yield None
            return
        if db is not None:
            yield db
            return
        async with open_session() as own:
            yield own
            if commit:
                await own.commit()

    def get_local(self, session_id: uuid.UUID) -> LeaseHandle | None:
        return self._local.get(session_id)

    def local_op(self, session_id: uuid.UUID) -> LeaseOp | None:
        handle = self._local.get(session_id)
        return handle.op if handle is not None else None

    async def get(
        self, db: AsyncSession | None, session_id: uuid.UUID
    ) -> LeaseRowSnapshot | None:
        async with self._db(db, commit=False) as s:
            return await self._store.get(s, session_id)

    async def is_busy(self, session_id: uuid.UUID, *, db: AsyncSession | None = None) -> bool:
        """True while any replica holds a live lease — except when the caller
        IS the MCP Run driver that owns it (inner turns borrow at begin())."""
        handle = self._local.get(session_id)
        if handle is not None and not handle.done.is_set():
            task = self._handle_task(handle)
            if handle.kind == "mcp_run" and task is asyncio.current_task():
                return False
            if task is None or not task.done():
                return True
        row = await self.get(db, session_id)
        return row is not None and not row.expired

    async def is_turn_in_flight(
        self, session_id: uuid.UUID, *, db: AsyncSession | None = None
    ) -> bool:
        """True while a chat/resume/MCP turn owns the lease (ADR 0076).

        ``is_busy`` also covers image ops and deletion, which Stop cannot
        cancel — the client must not show Stop for those.
        """
        row = await self.get(db, session_id)
        return row is not None and not row.expired and row.kind in _TURN_KINDS

    async def acquire(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        *,
        kind: LeaseKind,
        task: asyncio.Task[Any] | None = None,
        grant_id: uuid.UUID | None = None,
        on_shutdown: Callable[[uuid.UUID], Awaitable[None]] | None = None,
    ) -> LeaseHandle:
        """Insert the lease row (atomic expired-lease reclaim) + local handle.

        With a caller ``db`` the row commits with that transaction; with
        ``db=None`` the store commits immediately. Raises LeaseConflictError
        when a live lease already holds the session.
        """
        lease_id = uuid.uuid4()
        async with self._db(db, commit=db is None) as s:
            row = await self._store.try_acquire(
                s,
                session_id=session_id,
                lease_id=lease_id,
                owner_id=self.owner_id,
                kind=kind,
                grant_id=grant_id,
                ttl_seconds=LEASE_TTL_SECONDS,
                compensation=None,
            )
        if row is None:
            raise LeaseConflictError("session lease already held")
        handle = LeaseHandle(
            session_id=session_id,
            lease_id=lease_id,
            kind=kind,
            grant_id=grant_id,
            task=task,
            on_shutdown=on_shutdown,
        )
        self._local[session_id] = handle
        if task is not None:
            self._start_loops(handle)
        return handle

    def bind_task(self, handle: LeaseHandle, task: asyncio.Task[Any]) -> None:
        """Attach the owner task after spawn — starts heartbeat + cancel watcher."""
        handle.task = task
        self._start_loops(handle)

    def _start_loops(self, handle: LeaseHandle) -> None:
        if handle.heartbeat_task is None or handle.heartbeat_task.done():
            handle.heartbeat_task = asyncio.create_task(self._heartbeat_loop(handle))
        if handle.watcher_task is None or handle.watcher_task.done():
            handle.watcher_task = asyncio.create_task(self._watcher_loop(handle))

    async def begin(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        *,
        task: asyncio.Task[Any],
        kind: OpKind = "message",
    ) -> LeaseOp:
        """Acquire the session lease and open the op that Stop can cancel.

        Inside an MCP Run the inner turn borrows the outer lease: the row is
        untouched (its ``mcp_run`` ownership stays) and compensation is
        updated to the inner op's anchor.
        """
        local = self._local.get(session_id)
        if (
            local is not None
            and local.task is task
            and not local.done.is_set()
            and local.kind == "mcp_run"
        ):
            if local.op is not None and local.op.task is not None and not local.op.task.done():
                raise LeaseConflictError("inner op already active")
            op = LeaseOp(task=task, kind=kind, inner=True, lease=local)
            local.op = op
            return op

        handle = await self.acquire(db, session_id, kind=kind, task=task)
        op = LeaseOp(task=task, kind=kind, lease=handle)
        handle.op = op
        return op

    async def begin_image_op(
        self, session_id: uuid.UUID, *, task: asyncio.Task[Any]
    ) -> LeaseOp:
        """Non-cancellable mutex for non-turn image work (ADR 0066).

        Commits its own short transaction — image ops never share a request
        transaction. ``stop`` does not cancel these; the op runs out and
        releases in seconds.
        """
        handle = await self.acquire(None, session_id, kind="image_op", task=task)
        op = LeaseOp(task=task, kind="image_op", lease=handle)
        handle.op = op
        return op


    async def persist_anchor(self, db: AsyncSession | None, op: LeaseOp) -> None:
        """Write the op's compensation anchor — must run inside the caller's
        Tx1 *before* invoke, so a dead owner's compensation stays completable
        by another replica from the persisted row alone."""
        if op.lease is None:
            return
        async with self._db(db, commit=db is None) as s:
            await self._store.update_compensation(
                s, op.lease.session_id, op.lease.lease_id, _op_compensation(op)
            )

    def track_message(self, session_id: uuid.UUID, message_id: uuid.UUID) -> None:
        op = self.local_op(session_id)
        if op is not None and message_id not in op.message_ids:
            op.message_ids.append(message_id)

    async def clear(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        *,
        entry: LeaseOp | None = None,
    ) -> None:
        """End the op: inner ops hand the lease back to the MCP Run; owned
        leases release the row outright."""
        handle = self._local.get(session_id)
        if handle is None:
            return
        if entry is not None and handle.op is not entry:
            return
        if entry is not None and entry.inner:
            handle.op = None
            async with self._db(db, commit=False) as s:
                await self._store.update_compensation(s, session_id, handle.lease_id, None)
            return
        await self.release_handle(handle)

    async def release_handle(self, handle: LeaseHandle) -> None:
        """Delete the row, drop the local handle, stop its loops.

        Safe when the row is already gone — the session cascade or a
        rolled-back caller transaction may have removed it first.
        """
        current = self._local.get(handle.session_id)
        if current is handle:
            self._local.pop(handle.session_id, None)
        for task in (handle.heartbeat_task, handle.watcher_task):
            if task is not None and not task.done():
                task.cancel()
        handle.done.set()
        async with self._db(None, commit=True) as s:
            await self._store.release(s, handle.session_id, handle.lease_id)


    def _apply_cancel_request(self, handle: LeaseHandle, mode: str | None) -> None:
        op = handle.op
        if op is not None:
            if mode == "interrupt" and op.kind == "message":
                op.mode = "interrupt"
            op.cancelling = True
        task = self._handle_task(handle)
        if task is not None and not task.done():
            task.cancel()

    async def request_cancel(
        self,
        db: AsyncSession | None,
        session_id: uuid.UUID,
        lease_id: uuid.UUID,
        mode: str,
    ) -> None:
        """Stamp the row + publish the wakeup — the owner's heartbeat is the fallback."""
        async with self._db(db, commit=db is None) as s:
            await self._store.request_cancel(s, session_id, lease_id, mode)
        await session_event_bus.publish_channel(
            _cancel_channel(session_id),
            {
                "type": "lease.cancel",
                "data": {"lease_id": str(lease_id), "mode": mode},
            },
        )

    async def wait_release(
        self,
        session_id: uuid.UUID,
        *,
        lease_id: uuid.UUID,
        timeout: float = STOP_HARD_WAIT_SECONDS,
    ) -> LeaseRowSnapshot | None:
        """Poll until the lease row goes away, expires, or the hard cap hits.

        Returns None when the row is gone; the final snapshot when it
        outlived the wait (expired or hung) so the caller can take over.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = await self.get(None, session_id)
            if row is None or row.lease_id != lease_id:
                return None
            if row.expired:
                return row
            await asyncio.sleep(RELEASE_POLL_SECONDS)
        return await self.get(None, session_id)

    async def takeover(
        self, db: AsyncSession | None, session_id: uuid.UUID, lease_id: uuid.UUID
    ) -> LeaseRowSnapshot | None:
        """Atomic delete-and-return — the winner finishes compensation, or a
        dead (expired) lease is reaped before normal flow resumes."""
        async with self._db(db, commit=db is None) as s:
            return await self._store.reap(s, session_id, lease_id)

    async def verify_active(self, db: AsyncSession | None, op: LeaseOp) -> bool:
        """Tx3 fencing — a takeover must never see this op commit over the
        compensated state the winner just wrote. False when the row is gone
        or re-owned; a cancel stamp found on our own row is applied here so
        the op unwinds through the normal cancelled-compensation path."""
        if op.lease is None:
            return True
        if op.lease.lost:
            return False
        row = await self.get(db, op.lease.session_id)
        if row is None or row.lease_id != op.lease.lease_id:
            return False
        if row.cancel_requested_at is not None:
            self._apply_cancel_request(op.lease, row.cancel_mode)
        return True


    async def lock_grant(self, db: AsyncSession, grant_id: uuid.UUID) -> None:
        await self._store.lock_grant(db, grant_id)

    async def count_for_grant(
        self, db: AsyncSession | None, grant_id: uuid.UUID
    ) -> int:
        async with self._db(db, commit=False) as s:
            return await self._store.count_for_grant(s, grant_id)


    async def _heartbeat_loop(self, handle: LeaseHandle) -> None:
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                if await _heartbeat_tick(self, handle):
                    return
        except asyncio.CancelledError:
            pass

    async def _watcher_loop(self, handle: LeaseHandle) -> None:
        """Immediate cross-replica wakeup — Postgres stays the authority."""
        try:
            async for msg in session_event_bus.subscribe_channel(
                _cancel_channel(handle.session_id)
            ):
                if msg.get("type") != "lease.cancel":
                    continue
                data = msg.get("data") or {}
                if data.get("lease_id") != str(handle.lease_id):
                    continue
                self._apply_cancel_request(handle, data.get("mode"))
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning(
                "session lease watcher died (session=%s)",
                handle.session_id,
                exc_info=True,
            )


    @staticmethod
    def _handle_task(handle: LeaseHandle) -> asyncio.Task[Any] | None:
        return handle.task or (handle.op.task if handle.op else None)

    async def shutdown(self, *, image_op_grace: float = IMAGE_OP_SHUTDOWN_GRACE_SECONDS) -> None:
        """Drain local leases before shared resources close (lifespan finally).

        Image ops get a grace window to finish paid work; everything else is
        cancelled promptly without user-visible compensation — no user_msg
        delete, no parked-flag wipe.
        """
        handles = [h for h in self._local.values() if not h.done.is_set()]
        image_handles = [h for h in handles if h.kind == "image_op"]
        await _drain_image_op_grace(image_handles, image_op_grace)
        _cancel_non_image_handles(handles, image_handles)
        await _release_shutdown_handles(self, handles, image_op_grace)
        try:
            async with self._db(None, commit=True) as s:
                await self._store.release_owner(s, self.owner_id)
        except Exception:
            logger.warning("owner lease sweep failed", exc_info=True)

    async def _release_after_shutdown(self, handle: LeaseHandle) -> None:
        if handle.on_shutdown is not None:
            # audit-allow(ERR-03): best-effort shutdown hook; failure must not block
            # releasing the remaining handles
            with contextlib.suppress(Exception):
                await handle.on_shutdown(handle.session_id)
        # audit-allow(ERR-03): shutdown release failure must not block the other handles
        with contextlib.suppress(Exception):
            await self.release_handle(handle)


async def _heartbeat_tick(manager: SessionLeaseManager, handle: LeaseHandle) -> bool:
    try:
        async with manager._db(None, commit=True) as s:
            row = await manager._store.heartbeat(
                s, handle.session_id, handle.lease_id, LEASE_TTL_SECONDS
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "session lease heartbeat failed (session=%s)",
            handle.session_id,
            exc_info=True,
        )
        return False
    if row is None:
        handle.lost = True
        manager._apply_cancel_request(handle, None)
        return True
    if row.cancel_requested_at is not None:
        manager._apply_cancel_request(handle, row.cancel_mode)
    return False


async def _drain_image_op_grace(image_handles: list[LeaseHandle], grace: float) -> None:
    for handle in image_handles:
        task = SessionLeaseManager._handle_task(handle)
        if task is None or task.done():
            continue
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=grace)
        if not task.done():
            task.cancel()


def _cancel_non_image_handles(
    handles: list[LeaseHandle], image_handles: list[LeaseHandle]
) -> None:
    for handle in handles:
        if handle in image_handles:
            continue
        if handle.op is not None:
            handle.op.forfeit = True
        task = SessionLeaseManager._handle_task(handle)
        if task is not None and not task.done():
            task.cancel()


async def _release_shutdown_handles(
    manager: SessionLeaseManager, handles: list[LeaseHandle], grace: float
) -> None:
    for handle in handles:
        task = SessionLeaseManager._handle_task(handle)
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=grace)
        await manager._release_after_shutdown(handle)


session_leases = SessionLeaseManager()
