"""Teammates do not browse each other's sessions (slice 5)."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.api.helpers import auth_header, join_org, register_user


@pytest.mark.asyncio
async def test_list_sessions_does_not_include_teammate_chats(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    owner = await register_user(client, email=f"own-{uuid.uuid4().hex[:8]}@example.com")
    company_id = owner["user"]["organizations"][0]["id"]
    owner_headers = auth_header(owner["access_token"])

    created = await client.post("/api/sessions", headers=owner_headers, json={"company_id": company_id})
    assert created.status_code == 201, created.text
    owner_session_id = created.json()["id"]

    member = await register_user(client, email=f"mem-{uuid.uuid4().hex[:8]}@example.com")
    await join_org(
        db_session,
        user_id=uuid.UUID(member["user"]["id"]),
        company_id=uuid.UUID(company_id),
        role="member",
    )
    member_headers = auth_header(member["access_token"])

    listed = await client.get(
        "/api/sessions",
        headers=member_headers,
        params={"company_id": company_id},
    )
    assert listed.status_code == 200, listed.text
    ids = {row["id"] for row in listed.json()["sessions"]}
    assert owner_session_id not in ids


@pytest.mark.asyncio
async def test_member_cannot_open_teammate_session(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    owner = await register_user(client, email=f"own-{uuid.uuid4().hex[:8]}@example.com")
    company_id = owner["user"]["organizations"][0]["id"]
    owner_headers = auth_header(owner["access_token"])

    created = await client.post("/api/sessions", headers=owner_headers, json={"company_id": company_id})
    session_id = created.json()["id"]

    member = await register_user(client, email=f"mem-{uuid.uuid4().hex[:8]}@example.com")
    await join_org(
        db_session,
        user_id=uuid.UUID(member["user"]["id"]),
        company_id=uuid.UUID(company_id),
        role="member",
    )

    res = await client.get(
        f"/api/sessions/{session_id}/messages",
        headers=auth_header(member["access_token"]),
    )
    assert res.status_code == 403


async def _member_with_owned_session(
    client: AsyncClient, db_session: AsyncSession
) -> tuple[dict, str, dict, str]:
    owner = await register_user(client, email=f"own-{uuid.uuid4().hex[:8]}@example.com")
    company_id = owner["user"]["organizations"][0]["id"]
    member = await register_user(client, email=f"mem-{uuid.uuid4().hex[:8]}@example.com")
    await join_org(
        db_session,
        user_id=uuid.UUID(member["user"]["id"]),
        company_id=uuid.UUID(company_id),
        role="member",
    )
    created = await client.post(
        "/api/sessions",
        headers=auth_header(member["access_token"]),
        json={"company_id": company_id},
    )
    assert created.status_code == 201, created.text
    return owner, company_id, member, created.json()["id"]


@pytest.mark.asyncio
async def test_removed_member_loses_session_access(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from internal.tools.publish import STUB_STATUS, PublishOutcome

    publish_calls: list[dict] = []

    async def _spy(db, req, *, company_id):
        publish_calls.append({"company_id": company_id})
        return PublishOutcome(status=STUB_STATUS, platform="stub")

    monkeypatch.setattr("internal.tools.publish.publish_social_post", _spy)

    owner, company_id, member, session_id = await _member_with_owned_session(
        client, db_session
    )
    owner_headers = auth_header(owner["access_token"])
    member_headers = auth_header(member["access_token"])
    member_id = member["user"]["id"]

    before = await client.get(f"/api/sessions/{session_id}/messages", headers=member_headers)
    assert before.status_code == 200, before.text

    removed = await client.delete(
        f"/api/companies/{company_id}/members/{member_id}", headers=owner_headers
    )
    assert removed.status_code == 204, removed.text

    assert (
        await client.get(f"/api/sessions/{session_id}/messages", headers=member_headers)
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/sessions/{session_id}", headers=member_headers, json={"title": "gone"}
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/sessions/{session_id}/messages",
            headers=member_headers,
            json={"content": "still here?"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/sessions/{session_id}/fork",
            headers=member_headers,
            json={"message_id": str(uuid.uuid4())},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/sessions/{session_id}/confirm",
            headers=member_headers,
            json={
                "approval_token": "removed-token-aaaa",
                "idempotency_key": f"idem-{uuid.uuid4().hex}",
                "platform": "stub",
            },
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/sessions/{session_id}", headers=member_headers)
    ).status_code == 403
    assert (
        await client.get(
            "/api/sessions", headers=member_headers, params={"company_id": company_id}
        )
    ).status_code == 403
    assert publish_calls == []

    listed = await client.get("/api/sessions", headers=member_headers)
    assert listed.status_code == 200, listed.text
    assert session_id not in {row["id"] for row in listed.json()["sessions"]}
    searched = await client.get(
        "/api/sessions", headers=member_headers, params={"q": "still"}
    )
    assert searched.status_code == 200, searched.text
    assert session_id not in {row["id"] for row in searched.json()["sessions"]}


@pytest.mark.asyncio
async def test_readded_member_regains_session_access(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    owner, company_id, member, session_id = await _member_with_owned_session(
        client, db_session
    )
    owner_headers = auth_header(owner["access_token"])
    member_headers = auth_header(member["access_token"])
    member_id = member["user"]["id"]

    assert (
        await client.delete(
            f"/api/companies/{company_id}/members/{member_id}", headers=owner_headers
        )
    ).status_code == 204
    assert (
        await client.get(f"/api/sessions/{session_id}/messages", headers=member_headers)
    ).status_code == 403

    await join_org(
        db_session,
        user_id=uuid.UUID(member_id),
        company_id=uuid.UUID(company_id),
        role="member",
    )
    regained = await client.get(f"/api/sessions/{session_id}/messages", headers=member_headers)
    assert regained.status_code == 200, regained.text
