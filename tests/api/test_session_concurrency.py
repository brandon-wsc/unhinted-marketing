"""Concurrent-request guards: session lease + per-session row lock."""

from __future__ import annotations

import asyncio
import contextlib
import uuid

import pytest

from internal.session.leases import session_leases
from tests.api.helpers import auth_header, register_user, seed_preview_session


@pytest.fixture(autouse=True)
async def _clean_leases():
    session_leases.reset_for_tests()
    yield
    session_leases.reset_for_tests()


async def _fake_busy(db, session_id: uuid.UUID) -> asyncio.Task:
    task = asyncio.create_task(asyncio.sleep(60))
    await session_leases.begin(db, session_id, task=task, kind="message")
    await db.commit()
    return task


async def _stop_fake(task: asyncio.Task, session_id: uuid.UUID) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await session_leases.clear(None, session_id)


@pytest.mark.asyncio
async def test_draft_update_rejected_while_turn_busy(client, db_session) -> None:
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="busy-draft-token-01",
    )

    task = await _fake_busy(db_session, uuid.UUID(str(session_id)))
    try:
        res = await client.post(
            f"/api/sessions/{session_id}/draft",
            headers=auth_header(data["access_token"]),
            json={"caption": "Manual edit", "hashtags": [], "cta": ""},
        )
        assert res.status_code == 400
        assert "in progress" in res.json()["detail"]
    finally:
        await _stop_fake(task, uuid.UUID(str(session_id)))


@pytest.mark.asyncio
async def test_concurrent_draft_updates_serialize(client, db_session) -> None:
    """Two simultaneous PATCHes must not collide on
    uq_preview_drafts_session_revision — the session row lock queues them."""
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="race-draft-token-02",
    )
    headers = auth_header(data["access_token"])
    url = f"/api/sessions/{session_id}/draft"

    res1, res2 = await asyncio.gather(
        client.post(url, headers=headers, json={"caption": "first", "hashtags": [], "cta": ""}),
        client.post(url, headers=headers, json={"caption": "second", "hashtags": [], "cta": ""}),
    )
    assert res1.status_code == 200, res1.text
    assert res2.status_code == 200, res2.text
    assert sorted(r.json()["revision"] for r in (res1, res2)) == [2, 3]


@pytest.mark.asyncio
async def test_delete_session_rejected_while_turn_busy(client, db_session) -> None:
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="busy-delete-token-3",
    )
    headers = auth_header(data["access_token"])
    sid = uuid.UUID(str(session_id))

    task = await _fake_busy(db_session, sid)
    try:
        res = await client.delete(f"/api/sessions/{session_id}", headers=headers)
        assert res.status_code == 409
    finally:
        await _stop_fake(task, sid)

    res = await client.delete(f"/api/sessions/{session_id}", headers=headers)
    assert res.status_code == 204


@pytest.mark.asyncio
async def test_stop_foreign_lease_stamps_and_takes_over(client, db_session) -> None:
    """ADR 0067 §2 — a Stop landing on a foreign-owned lease stamps the cancel
    durably, waits for the (dead) owner, then reaps the row via takeover."""
    from datetime import UTC, datetime, timedelta

    from internal.memory.models import SessionLease

    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="foreign-stop-token-5",
    )
    sid = uuid.UUID(str(session_id))

    db_session.add(
        SessionLease(
            session_id=sid,
            lease_id=uuid.uuid4(),
            owner_id="replica-b-dead",
            kind="message",
            expires_at=datetime.now(UTC) + timedelta(seconds=1.5),
        )
    )
    await db_session.commit()

    res = await client.post(
        f"/api/sessions/{session_id}/stop",
        headers=auth_header(data["access_token"]),
        json={},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "cancelled"
    # Owner never released — the waiter took over and reaped the row.
    assert await db_session.get(SessionLease, sid) is None


@pytest.mark.asyncio
async def test_media_mutation_rejected_while_turn_busy(client, db_session) -> None:
    from internal.memory import repos

    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="busy-media-token-04",
    )
    draft = await repos.get_latest_preview_draft(db_session, uuid.UUID(str(session_id)))
    assert draft is not None and draft.media_ids
    image_id = draft.media_ids[0]

    task = await _fake_busy(db_session, uuid.UUID(str(session_id)))
    try:
        res = await client.post(
            f"/api/sessions/{session_id}/media/{image_id}/remove",
            headers=auth_header(data["access_token"]),
        )
        assert res.status_code == 400
        assert "in progress" in res.json()["detail"]
    finally:
        await _stop_fake(task, uuid.UUID(str(session_id)))
