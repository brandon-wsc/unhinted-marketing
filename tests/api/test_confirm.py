import asyncio
import json
import uuid

import pytest

from internal.memory import repos
from tests.api.helpers import auth_header, register_user, seed_preview_session


@pytest.mark.asyncio
async def test_manual_draft_update(client, db_session) -> None:
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="seed-token-aaaaaaaa",
    )

    res = await client.post(
        f"/api/sessions/{session_id}/draft",
        headers=auth_header(data["access_token"]),
        json={
            "caption": "Updated caption",
            "hashtags": ["hk", "trends"],
            "cta": "Learn more",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["revision"] == 2
    assert body["mode"] == "PREVIEW"
    assert body["copy"]["caption"] == "Updated caption"
    assert body["copy"]["hashtags"] == ["hk", "trends"]
    assert body["approval_token"] != "seed-token-aaaaaaaa"


@pytest.mark.asyncio
async def test_confirm_invalid_token(client, db_session) -> None:
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token="valid-token-bbbbbbbb",
    )

    res = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=auth_header(data["access_token"]),
        json={
            "approval_token": "wrong-token-xxxxxxxx",
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "platform": "stub",
        },
    )
    assert res.status_code == 400
    assert "approval_token" in res.json()["detail"]


@pytest.mark.asyncio
async def test_confirm_idempotency(client, db_session) -> None:
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "confirm-token-cccccccc"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
    )
    idem = f"idem-{uuid.uuid4().hex}"
    headers = auth_header(data["access_token"])
    payload = {
        "approval_token": token,
        "idempotency_key": idem,
        "platform": "stub",
    }

    first = await client.post(f"/api/sessions/{session_id}/confirm", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    receipt_id = first.json()["receipt_id"]
    assert first.json()["status"] == "stubbed"

    second = await client.post(f"/api/sessions/{session_id}/confirm", headers=headers, json=payload)
    assert second.status_code == 200
    assert second.json()["receipt_id"] == receipt_id
    assert second.json()["idempotency_key"] == idem


@pytest.mark.asyncio
async def test_confirm_concurrent_same_key_publishes_once(
    client, db_session, monkeypatch
) -> None:
    """Concurrent confirms with the same key must publish externally once."""
    from internal.tools.publish import STUB_STATUS, PublishOutcome

    calls = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _slow_stub(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return PublishOutcome(status=STUB_STATUS, platform="stub", message="stub")

    monkeypatch.setattr("internal.tools.publish.publish_social_post", _slow_stub)

    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "race-confirm-token-bbbb"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
    )
    headers = auth_header(data["access_token"])
    payload = {
        "approval_token": token,
        "idempotency_key": f"idem-{uuid.uuid4().hex}",
        "platform": "stub",
    }
    url = f"/api/sessions/{session_id}/confirm"

    first = asyncio.create_task(client.post(url, headers=headers, json=payload))
    await asyncio.wait_for(entered.wait(), timeout=5.0)
    second = asyncio.create_task(client.post(url, headers=headers, json=payload))
    await asyncio.sleep(0.05)  # let the loser reach the blocked unique insert
    release.set()
    res1, res2 = await asyncio.gather(first, second)

    assert calls == 1
    assert res1.status_code == 200, res1.text
    assert res2.status_code == 200, res2.text
    assert res1.json()["receipt_id"] == res2.json()["receipt_id"]


@pytest.mark.asyncio
async def test_confirm_idempotency_key_not_shared_across_users(client, db_session) -> None:
    """User-private: replaying another user's idempotency_key must not leak their receipt."""
    owner = await register_user(client, email=f"own-idem-{uuid.uuid4().hex[:8]}@example.com")
    other = await register_user(
        client,
        email=f"oth-idem-{uuid.uuid4().hex[:8]}@example.com",
        organization_name="Other Idem Co",
    )
    owner_uid = uuid.UUID(owner["user"]["id"])
    owner_cid = uuid.UUID(owner["user"]["organizations"][0]["id"])
    other_uid = uuid.UUID(other["user"]["id"])
    other_cid = uuid.UUID(other["user"]["organizations"][0]["id"])

    owner_token = "owner-confirm-token-dddd"
    other_token = "other-confirm-token-eeee"
    owner_sid = await seed_preview_session(
        db_session,
        user_id=owner_uid,
        company_id=owner_cid,
        approval_token=owner_token,
    )
    other_sid = await seed_preview_session(
        db_session,
        user_id=other_uid,
        company_id=other_cid,
        approval_token=other_token,
    )

    shared_idem = f"shared-idem-{uuid.uuid4().hex}"
    first = await client.post(
        f"/api/sessions/{owner_sid}/confirm",
        headers=auth_header(owner["access_token"]),
        json={
            "approval_token": owner_token,
            "idempotency_key": shared_idem,
            "platform": "stub",
        },
    )
    assert first.status_code == 200, first.text

    conflict = await client.post(
        f"/api/sessions/{other_sid}/confirm",
        headers=auth_header(other["access_token"]),
        json={
            "approval_token": other_token,
            "idempotency_key": shared_idem,
            "platform": "stub",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "Idempotency key already used"


@pytest.mark.asyncio
async def test_confirm_copy_only_requires_image(client, db_session) -> None:
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "copy-only-token-ffff"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
        with_media=False,
    )
    res = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=auth_header(data["access_token"]),
        json={
            "approval_token": token,
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "platform": "stub",
        },
    )
    assert res.status_code == 400
    assert res.json()["detail"] == "image_required"
    listed = await client.get("/api/sessions", headers=auth_header(data["access_token"]))
    row = next(s for s in listed.json()["sessions"] if s["id"] == str(session_id))
    assert row["status"] == "active"


@pytest.mark.asyncio
async def test_confirm_placeholder_image_url_without_media_is_copy_only(client, db_session) -> None:
    """Leftover placeholder:// image_url is not a publish image (ADR 0022)."""
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "placeholder-url-token-jjjj"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
        with_media=False,
    )
    draft = await repos.get_preview_draft_by_token(db_session, session_id, token)
    assert draft is not None
    draft.image_url = "placeholder://seed"
    await db_session.commit()

    res = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=auth_header(data["access_token"]),
        json={
            "approval_token": token,
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "platform": "stub",
        },
    )
    assert res.status_code == 400
    assert res.json()["detail"] == "image_required"


@pytest.mark.asyncio
async def test_confirm_object_key_counts_as_image(client, db_session) -> None:
    """Bare object key is an image for Confirm (ADR 0024)."""
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "object-key-token-kkkk"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
        with_media=False,
    )
    draft = await repos.get_preview_draft_by_token(db_session, session_id, token)
    assert draft is not None
    draft.image_url = "sessions/abc/r1-deadbeef.png"
    await db_session.commit()

    res = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=auth_header(data["access_token"]),
        json={
            "approval_token": token,
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "platform": "stub",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "stubbed"


@pytest.mark.asyncio
async def test_confirm_instagram_without_account(client, db_session, monkeypatch) -> None:
    from internal.config import settings

    monkeypatch.setattr(settings, "publish_adapter", "instagram")
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "ig-missing-token-gggg"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
    )
    res = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=auth_header(data["access_token"]),
        json={
            "approval_token": token,
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "platform": "instagram",
        },
    )
    assert res.status_code == 400
    assert res.json()["detail"] == "social_account_not_connected"


@pytest.mark.asyncio
async def test_confirm_failed_publish_leaves_session_active(
    client, db_session, monkeypatch
) -> None:
    from internal.tools.publish import FAILED_STATUS, PublishOutcome

    async def _fail(*args, **kwargs):
        return PublishOutcome(
            status=FAILED_STATUS,
            platform="instagram",
            error_kind="platform_error",
            message="Graph 500",
        )

    monkeypatch.setattr("internal.tools.publish.publish_social_post", _fail)
    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "fail-confirm-token-hhhh"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
    )
    idem = f"idem-{uuid.uuid4().hex}"
    headers = auth_header(data["access_token"])
    res = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=headers,
        json={
            "approval_token": token,
            "idempotency_key": idem,
            "platform": "instagram",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "platform_error"
    assert body["permalink"] is None
    listed = await client.get("/api/sessions", headers=headers)
    row = next(s for s in listed.json()["sessions"] if s["id"] == str(session_id))
    assert row["status"] == "active"

    replay = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=headers,
        json={
            "approval_token": token,
            "idempotency_key": idem,
            "platform": "instagram",
        },
    )
    assert replay.status_code == 200
    assert replay.json()["receipt_id"] == body["receipt_id"]
    assert replay.json()["error_kind"] == "platform_error"


@pytest.mark.asyncio
async def test_session_events_snapshot_includes_confirm_receipt(
    client, db_session, monkeypatch
) -> None:
    from collections.abc import AsyncIterator

    from internal.session import events as events_mod

    async def _empty_subscribe(_session_id: uuid.UUID) -> AsyncIterator[dict]:
        if False:  # pragma: no cover — make this an async generator
            yield {}
        return

    monkeypatch.setattr(events_mod.session_event_bus, "subscribe", _empty_subscribe)

    data = await register_user(client)
    user_id = uuid.UUID(data["user"]["id"])
    company_id = uuid.UUID(data["user"]["organizations"][0]["id"])
    token = "snap-confirm-token-iiiiiiii"
    session_id = await seed_preview_session(
        db_session,
        user_id=user_id,
        company_id=company_id,
        approval_token=token,
    )
    headers = auth_header(data["access_token"])
    confirmed = await client.post(
        f"/api/sessions/{session_id}/confirm",
        headers=headers,
        json={
            "approval_token": token,
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "platform": "stub",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    receipt = confirmed.json()

    res = await client.get(f"/api/sessions/{session_id}/events", headers=headers)
    assert res.status_code == 200
    data_line = next(line for line in res.text.splitlines() if line.startswith("data:"))
    payload = json.loads(data_line.removeprefix("data:").strip())
    assert payload["confirm_receipt"]["receipt_id"] == receipt["receipt_id"]
    assert payload["confirm_receipt"]["status"] == "stubbed"
