"""DB session I/O gate (scripts/check_db_session_io.py) — no Postgres."""

from __future__ import annotations

import pytest

from scripts.check_db_session_io import (
    DB_SESSION_IO_ALLOW,
    ROOT,
    check_source,
    scope_files,
)


def hits(source: str, filename: str = "internal/synthetic.py") -> list[tuple[str, str]]:
    return [(f.function, f.call) for f in check_source(source, filename)]


@pytest.mark.parametrize(
    ("source", "expected_call"),
    [
        (
            """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    return await complete_json("prompt")
""",
            "complete_json",
        ),
        (
            """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    return await guarded_request("GET", "https://example.com")
""",
            "guarded_request",
        ),
        (
            """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    return await fetch_feed("https://example.com/rss")
""",
            "fetch_feed",
        ),
        (
            """
import httpx
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    async with httpx.AsyncClient() as client:
        return client
""",
            "httpx.AsyncClient",
        ),
    ],
)
def test_async_session_calling_external_io_is_flagged(
    source: str, expected_call: str
) -> None:
    findings = check_source(source, "internal/synthetic.py")
    assert [(f.function, f.call) for f in findings] == [("handler", expected_call)]
    assert "db-session-io-allow" in findings[0].message


def test_function_without_async_session_passes() -> None:
    source = """
async def handler():
    a = await complete_json("prompt")
    b = await fetch_feed("https://example.com/rss")
    return a, b
"""
    assert check_source(source, "internal/synthetic.py") == []


def test_nested_helper_without_async_session_passes() -> None:
    source = """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    async def fetch_only():
        return await complete_json("prompt")
    return fetch_only
"""
    assert check_source(source, "internal/synthetic.py") == []


def test_allowlisted_publish_passes_only_in_its_file_and_function() -> None:
    source = """
from sqlalchemy.ext.asyncio import AsyncSession

async def execute_publish(db: AsyncSession):
    return await publish_social_post(db)

async def other_fn(db: AsyncSession):
    return await publish_social_post(db)
"""
    assert hits(source, "internal/tools/publish.py") == [("other_fn", "publish_social_post")]
    assert hits(source, "internal/other/publish.py") == [
        ("execute_publish", "publish_social_post"),
        ("other_fn", "publish_social_post"),
    ]


def test_inline_suppression_requires_reason() -> None:
    suppressed = """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    return await complete_json("prompt")  # db-session-io-allow: commits before call
"""
    bare = """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    return await complete_json("prompt")  # db-session-io-allow:
"""
    assert check_source(suppressed, "internal/synthetic.py") == []
    assert hits(bare) == [("handler", "complete_json")]


def test_allowlist_entries_are_valid() -> None:
    assert DB_SESSION_IO_ALLOW
    for (rel, function), reason in DB_SESSION_IO_ALLOW.items():
        assert rel.startswith(("internal/", "cmd/"))
        assert (ROOT / rel).is_file()
        assert function
        assert reason.strip()


def test_repo_tree_passes() -> None:
    failures = []
    for path in scope_files():
        rel = path.relative_to(ROOT).as_posix()
        findings = check_source(path.read_text(encoding="utf-8"), rel)
        failures.extend(
            f"{f.file}:{f.line} {f.function}: {f.message}" for f in findings
        )
    assert failures == []


def test_helper_wrapping_http_after_db_use_is_flagged() -> None:
    source = """
import httpx
from sqlalchemy.ext.asyncio import AsyncSession

async def _fetch_token(url: str) -> str:
    async with httpx.AsyncClient() as client:
        return (await client.get(url)).text

async def handler(db: AsyncSession):
    row = await db.get(object, 1)
    token = await _fetch_token("https://example.com")
    return row, token
"""
    findings = check_source(source, "internal/synthetic.py")
    assert [(f.function, f.call) for f in findings] == [("handler", "_fetch_token")]


def test_helper_fetch_before_first_db_use_passes() -> None:
    source = """
import httpx
from sqlalchemy.ext.asyncio import AsyncSession

async def _fetch_token(url: str) -> str:
    async with httpx.AsyncClient() as client:
        return (await client.get(url)).text

async def handler(db: AsyncSession):
    token = await _fetch_token("https://example.com")
    await db.execute(token)
    return token
"""
    assert check_source(source, "internal/synthetic.py") == []


def test_single_word_inline_suppression_reason_is_rejected() -> None:
    source = """
from sqlalchemy.ext.asyncio import AsyncSession

async def handler(db: AsyncSession):
    return await complete_json("prompt")  # db-session-io-allow: ok
"""
    assert hits(source) == [("handler", "complete_json")]
