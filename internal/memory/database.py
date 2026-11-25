from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session as OrmSession

from internal.config import settings
from internal.memory import wake

# pool_pre_ping: drop dead connections before checkout (idle Postgres kill /
# Docker restart). pool_recycle: force refresh before long-lived sockets go stale.
engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout_seconds,
)


def attach_pgvector(eng: AsyncEngine) -> None:
    """Register pgvector codecs on each asyncpg connection (COLLECT K4)."""

    @event.listens_for(eng.sync_engine, "connect")
    def _register_pgvector(dbapi_connection, _connection_record) -> None:
        try:
            from pgvector.asyncpg import register_vector

            dbapi_connection.run_async(register_vector)
        except Exception:
            # Extension may be missing on fresh DBs before migrate; retrieve falls back.
            return


attach_pgvector(engine)

# ADR 0058 — session-level wake-hint hooks. Class-level listeners cover
# every Session (including AsyncSession inner sessions and test factories):
# producers mark db.info in enqueue_job / upsert_instance_settings and the
# hooks emit pg_notify + HTTP kicks bound to commit only.
event.listen(OrmSession, "before_commit", wake.before_commit)
event.listen(OrmSession, "after_commit", wake.after_commit)
event.listen(OrmSession, "after_rollback", wake.after_rollback)
event.listen(OrmSession, "after_soft_rollback", wake.after_rollback)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# Background jobs (migrate loop) open their own session. Tests may replace
# this so they hit TEST_DATABASE_URL instead of DATABASE_URL.
_session_factory = SessionLocal


def set_session_factory(factory) -> None:
    global _session_factory
    _session_factory = factory or SessionLocal


def open_session():
    """Short-lived session for work that must not span a FastAPI response.

    Used by background jobs and SSE snapshot (stream must not hold a pool
    connection). Prefer this over ``Depends(get_db)`` on StreamingResponse.
    """
    return _session_factory()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session
