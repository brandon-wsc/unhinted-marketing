"""Happy-path signals + recommended-questions (beyond auth-only checks)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from internal.memory import repos
from internal.memory.models import Job, RawNewsEvent
from tests.api.helpers import auth_header, register_user


@pytest.mark.asyncio
async def test_signals_top_empty(client) -> None:
    data = await register_user(client)
    res = await client.get("/api/signals/top", headers=auth_header(data["access_token"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["region"] == "HK"
    assert body["count"] == 0
    assert body["signals"] == []


@pytest.mark.asyncio
async def test_signals_top_with_rows(client, db_session) -> None:
    data = await register_user(client)
    await repos.upsert_signal(
        db_session,
        signal_id=f"sig-{uuid.uuid4().hex[:8]}",
        source="google_trends",
        title="HK typhoon",
        url="https://example.com/typhoon",
        excerpt="weather",
        metrics={"rank": 1, "keyword": "typhoon"},
        region="HK",
    )
    await db_session.commit()

    res = await client.get("/api/signals/top", headers=auth_header(data["access_token"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["count"] >= 1
    assert body["signals"][0]["title"] == "HK typhoon"


@pytest.mark.asyncio
async def test_upsert_signal_url_hash_collision_keeps_existing(db_session) -> None:
    """RSS + Tavily often share a URL; url_hash unique must not abort the txn."""
    url = "https://example.com/same-article"
    first = await repos.upsert_signal(
        db_session,
        signal_id="google_news_hk:abc",
        source="google_news_hk",
        title="RSS title",
        url=url,
        excerpt="rss",
        metrics={"rank": 1},
    )
    await db_session.flush()
    second = await repos.upsert_signal(
        db_session,
        signal_id="tavily:xyz",
        source="tavily",
        title="Tavily title",
        url=url,
        excerpt="tavily excerpt",
        metrics={"query": "foo"},
    )
    await db_session.commit()
    assert second.signal_id == first.signal_id == "google_news_hk:abc"
    rows = (
        await db_session.scalars(
            select(RawNewsEvent).where(RawNewsEvent.url_hash == repos.url_hash(url))
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].excerpt == "tavily excerpt"


@pytest.mark.asyncio
async def test_recommended_questions_miss_returns_202(client, db_session) -> None:
    """GET miss enqueues a questions job (ADR 0039) and answers 202 generating."""
    data = await register_user(client)
    company_id = data["user"]["organizations"][0]["id"]

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "running"
    assert body["run_id"] is None  # worker creates the run row on claim
    assert body["company_id"] == company_id

    jobs = (
        await db_session.scalars(select(Job).where(Job.kind == "questions"))
    ).all()
    assert len(jobs) == 1
    assert jobs[0].payload == {"company_id": company_id, "trigger": "get_miss"}
    assert jobs[0].status == "pending"

    # A poll in the same minute dedupes onto the same job — no stampede.
    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 202
    jobs = (
        await db_session.scalars(select(Job).where(Job.kind == "questions"))
    ).all()
    assert len(jobs) == 1


@pytest.mark.asyncio
async def test_recommended_questions_failed_run_surfaced(client, db_session) -> None:
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    run = await repos.create_question_run(db_session, company_id=company_id, trigger="get_miss")
    await repos.finish_question_run(db_session, run, status="failed", error="llm down")
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "failed"
    assert body["run_id"] == str(run.id)


@pytest.mark.asyncio
async def test_recommended_questions_miss_joins_active_run(client, db_session) -> None:
    """An in-flight run is joined — no new job, response carries its run_id."""
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    run = await repos.create_question_run(db_session, company_id=company_id, trigger="get_miss")
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "running"
    assert body["run_id"] == str(run.id)

    jobs = (
        await db_session.scalars(select(Job).where(Job.kind == "questions"))
    ).all()
    assert jobs == []


@pytest.mark.asyncio
async def test_recommended_questions_refresh_enqueues_job(client, db_session) -> None:
    data = await register_user(client)
    company_id = data["user"]["organizations"][0]["id"]

    res = await client.post(
        f"/api/companies/{company_id}/recommended-questions/refresh",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "running"
    assert body["run_id"] is None

    jobs = (
        await db_session.scalars(select(Job).where(Job.kind == "questions"))
    ).all()
    assert len(jobs) == 1
    assert jobs[0].payload == {"company_id": company_id, "trigger": "refresh"}


@pytest.mark.asyncio
async def test_recommended_questions_happy_path(client, db_session) -> None:
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    await repos.save_recommended_questions(
        db_session,
        company_id=company_id,
        questions=[
            {
                "id": "q1",
                "text": "點樣用呢個 trend 做 content？",
                "rationale": "hot",
                "source_signal_ids": ["s1"],
                "persona_slug": "brand_manager",
            }
        ],
        source_signal_ids=["s1"],
        ttl_hours=12,
    )
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["company_id"] == str(company_id)
    assert body["is_stale"] is False
    assert body["run_status"] == "idle"
    assert body["questions"][0]["id"] == "q1"
    assert body["source_signal_ids"] == ["s1"]


@pytest.mark.asyncio
async def test_recommended_questions_stale(client, db_session) -> None:
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    row = await repos.save_recommended_questions(
        db_session,
        company_id=company_id,
        questions=[{"id": "q1", "text": "Old?"}],
        source_signal_ids=[],
        ttl_hours=1,
    )
    row.expires_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 200
    assert res.json()["is_stale"] is True
    assert res.json()["run_status"] == "idle"


@pytest.mark.asyncio
async def test_recommended_questions_run_status_running(client, db_session) -> None:
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    await repos.save_recommended_questions(
        db_session,
        company_id=company_id,
        questions=[{"id": "q1", "text": "Old?"}],
        source_signal_ids=["s1"],
        ttl_hours=12,
    )
    await repos.create_question_run(db_session, company_id=company_id, trigger="refresh")
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 200
    body = res.json()
    assert body["questions"][0]["id"] == "q1"
    assert body["run_status"] == "running"


@pytest.mark.asyncio
async def test_recommended_questions_run_status_failed_after_cache(client, db_session) -> None:
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    await repos.save_recommended_questions(
        db_session,
        company_id=company_id,
        questions=[{"id": "q1", "text": "Old?"}],
        source_signal_ids=["s1"],
        ttl_hours=12,
    )
    run = await repos.create_question_run(db_session, company_id=company_id, trigger="refresh")
    await repos.finish_question_run(db_session, run, status="failed", error="no questions")
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 200
    assert res.json()["run_status"] == "failed"


@pytest.mark.asyncio
async def test_recommended_questions_prepends_active_live_question_and_withdraws_on_expire(
    client, db_session
) -> None:
    data = await register_user(client)
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    future = datetime.now(UTC) + timedelta(hours=4)

    await repos.save_recommended_questions(
        db_session,
        company_id=company_id,
        questions=[
            {
                "id": "q1",
                "text": "中秋前夕點出 post？",
                "source_signal_ids": ["hk_festival:mid_autumn:2026-09-25"],
            }
        ],
        source_signal_ids=["hk_festival:mid_autumn:2026-09-25"],
        ttl_hours=12,
    )
    sig = await repos.upsert_signal(
        db_session,
        signal_id="hko_warning:TC8NE",
        source="hko_warning",
        title="八號東北烈風或暴風信號生效",
        url="https://www.hko.gov.hk/tc/wxinfo/dailywx/wxwarntoday.htm",
        excerpt="八號風球生效",
        metrics={"fact_summary": "八號風球生效", "implied_public_mood": "留家避風"},
        status="active",
        track="breaking",
        state_hash="t8hash01",
        expires_at=future,
    )
    await repos.upsert_live_questions(
        db_session,
        company_id=company_id,
        signal_id=sig.signal_id,
        state_hash="t8hash01",
        questions=[
            {
                "id": "live:hko_warning:TC8NE:t8hash01",
                "text": "八號波留喺屋企，點出個有共鳴 post？",
                "rationale": "打風留家",
                "source_signal_ids": [sig.signal_id],
                "persona_slug": None,
            }
        ],
        expires_at=future,
    )
    await db_session.commit()

    res = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert [q["id"] for q in body["questions"]] == ["live:hko_warning:TC8NE:t8hash01", "q1"]
    assert body["source_signal_ids"][0] == sig.signal_id

    handoff = await repos.get_question_item(
        db_session, company_id, "live:hko_warning:TC8NE:t8hash01"
    )
    assert handoff is not None
    assert handoff["source_signal_ids"] == [sig.signal_id]

    await repos.expire_missing_official_signals(
        db_session,
        sources=("hko_warning",),
        active_signal_ids=set(),
        now=datetime.now(UTC),
    )
    await db_session.commit()

    after = await client.get(
        f"/api/companies/{company_id}/recommended-questions",
        headers=auth_header(data["access_token"]),
    )
    assert after.status_code == 200, after.text
    assert [q["id"] for q in after.json()["questions"]] == ["q1"]
