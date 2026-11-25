"""Graph-side DB access (ADR 0066).

Production never binds a session here — each node/tool opens its own
``open_session()`` for milliseconds at a time so no pool connection is
held across LLM / external I/O. ``session_db(bound)`` remains the test
seam: a bound session wins over ``open_session()`` inside ``short_db``.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncSession

from internal.memory.database import open_session

_db_var: ContextVar[AsyncSession | None] = ContextVar("session_db", default=None)


def get_db() -> AsyncSession:
    db = _db_var.get()
    if db is None:
        raise RuntimeError("Session DB context not set — call set_db() before graph.ainvoke")
    return db


def get_db_or_none() -> AsyncSession | None:
    return _db_var.get()


@contextmanager
def session_db(db: AsyncSession) -> Generator[AsyncSession, None, None]:
    token = _db_var.set(db)
    try:
        yield db
    finally:
        _db_var.reset(token)


@asynccontextmanager
async def short_db() -> AsyncGenerator[AsyncSession, None]:
    """One short-lived session per graph-side DB op.

    A bound session (tests) is yielded as-is — the caller owns its
    lifecycle and commits. Unbound (production) opens ``open_session()``;
    callers must ``commit()`` themselves when they write.
    """
    bound = _db_var.get()
    if bound is not None:
        yield bound
        return
    async with open_session() as db:
        yield db
