"""Concurrent-request guards: busy turn registry + per-session row lock."""

from __future__ import annotations

import asyncio
import contextlib
import uuid

import pytest

from internal.session.turn_registry import session_turn_registry
from tests.api.helpers import auth_header, register_user, seed_preview_session


@pytest.fixture(autouse=True)
async def _clear_registry():
    session_turn_registry._entries.clear()
    session_turn_registry._closed.clear()
    yield
    session_turn_registry._entries.clear()
    session_turn_registry._closed.clear()


async def _fake_busy(session_id: uuid.UUID) -> asyncio.Task:
    task = asyncio.create_task(asyncio.sleep(60))
    await session_turn_registry.begin(
        session_id,
        task=task,
        pre_state={},
        user_message_id=uuid.uuid4(),
    )
    return task


async def _stop_fake(task: asyncio.Task, session_id: uuid.UUID) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await session_turn_registry.clear(session_id)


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

    task = await _fake_busy(uuid.UUID(str(session_id)))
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

    task = await _fake_busy(sid)
    try:
        res = await client.delete(f"/api/sessions/{session_id}", headers=headers)
        assert res.status_code == 409
    finally:
        await _stop_fake(task, sid)

    res = await client.delete(f"/api/sessions/{session_id}", headers=headers)
    assert res.status_code == 204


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

    task = await _fake_busy(uuid.UUID(str(session_id)))
    try:
        res = await client.post(
            f"/api/sessions/{session_id}/media/{image_id}/remove",
            headers=auth_header(data["access_token"]),
        )
        assert res.status_code == 400
        assert "in progress" in res.json()["detail"]
    finally:
        await _stop_fake(task, uuid.UUID(str(session_id)))
