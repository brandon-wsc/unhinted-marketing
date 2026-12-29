"""API integration fixtures. Requires TEST_DATABASE_URL (never uses DATABASE_URL)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from cmd.api.main import create_app
from internal.memory.database import get_db
from internal.session.graph import allow_memory_checkpointer_fallback, set_session_graph

REPO_ROOT = Path(__file__).resolve().parents[2]

TRUNCATE_TABLES = (
    "jobs",
    "tool_receipts",
    "preview_drafts",
    "preview_images",
    "session_messages",
    "session_node_steps",
    "question_node_steps",
    "question_runs",
    "attachment_sessions",
    "document_chunks",
    "attachments",
    "session_leases",
    "sessions",
    "llm_call_records",
    "live_questions",
    "recommended_questions",
    "safety_incidents",
    "edges",
    "raw_news_events",
    "product_proposals",
    "products",
    "org_invites",
    "byok_routing",
    "byok_models",
    "byok_providers",
    "knowledge_query_audits",
    "knowledge_grants",
    "knowledge_source_tools",
    "knowledge_sources",
    "social_accounts",
    "migration_done_keys",
    "storage_migrations",
    "storage_configs",
    "instance_settings",
    "oauth_auth_requests",
    "oauth_codes",
    "mcp_personal_tokens",
    "oauth_grants",
    "refresh_tokens",
    "email_verification_tokens",
    "organization_members",
    "entities",
    "users",
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: API tests that need TEST_DATABASE_URL",
    )


@pytest.fixture(scope="session")
def test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL not set — skipping API integration tests")
    return url


@pytest.fixture(scope="session")
def migrated_database(test_database_url: str) -> str:
    """Run alembic against the test DB (subprocess so settings load fresh)."""
    env = {**os.environ, "DATABASE_URL": test_database_url}
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )
    return test_database_url


@pytest_asyncio.fixture
async def engine(migrated_database: str):
    # Function-scoped: session-scoped async engines break across pytest-asyncio loops.
    from internal.memory.database import attach_pgvector

    eng = create_async_engine(migrated_database, echo=False, pool_pre_ping=True)
    attach_pgvector(eng)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(autouse=True)
async def clean_db(engine, migrated_database: str, monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Truncate app tables before each API test."""
    from cryptography.fernet import Fernet

    from internal.auth.rate_limit import reset_auth_rate_limiter
    from internal.config import settings
    from internal.llm.probes import reset_model_list_cache

    monkeypatch.setattr(settings, "byok_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "publish_adapter", "stub")
    monkeypatch.setattr(settings, "deployment_mode", "onprem")
    monkeypatch.setattr(settings, "s3_endpoint_url", None)
    monkeypatch.setattr(settings, "s3_bucket", None)
    monkeypatch.setattr(settings, "s3_access_key", None)
    monkeypatch.setattr(settings, "s3_secret_key", None)
    monkeypatch.setattr(settings, "s3_public_base_url", None)
    monkeypatch.setattr(settings, "media_root", str(tmp_path / "media"))
    from internal.instance.config import (
        reset_snapshot_cache as reset_instance_snapshot_cache,
    )
    from internal.media.config import reset_snapshot_cache

    reset_snapshot_cache()
    reset_instance_snapshot_cache()
    await reset_auth_rate_limiter()
    await reset_model_list_cache()
    async with engine.begin() as conn:
        tables = ", ".join(TRUNCATE_TABLES)
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    set_session_graph(None)
    yield
    set_session_graph(None)


@asynccontextmanager
async def _noop_lifespan(app):
    """Skip Postgres checkpointer; graph lazy-inits with MemorySaver if needed."""
    set_session_graph(None)
    try:
        yield
    finally:
        set_session_graph(None)


@pytest_asyncio.fixture
async def app(session_factory, clean_db):
    from internal.memory.database import set_session_factory

    set_session_factory(session_factory)
    allow_memory_checkpointer_fallback()
    application = create_app(lifespan_fn=_noop_lifespan)

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    application.dependency_overrides[get_db] = _override_get_db
    yield application
    application.dependency_overrides.clear()
    set_session_factory(None)


@pytest_asyncio.fixture
async def client(app) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def db_session(session_factory) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session
        await session.rollback()


@pytest.fixture
def cloud_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from internal.config import settings

    monkeypatch.setattr(settings, "deployment_mode", "cloud")
