from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

import cmd.api.routes.auth as auth_routes
import internal.auth.verification as verification_domain
from internal.auth.service import AuthError, issue_user_session, register_cloud_user
from internal.auth.verification import hash_verification_token
from internal.memory.models import EmailVerificationToken, User


@pytest.fixture
def verification_deliveries(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    deliveries: list[dict] = []

    async def capture(**kwargs) -> None:
        deliveries.append(kwargs)

    monkeypatch.setattr(auth_routes, "deliver_verification_email", capture)
    return deliveries


def _register_body(email: str, **overrides) -> dict:
    body = {
        "email": email,
        "password": "password123",
        "display_name": "Cloud User",
        "organization_name": "Cloud Co",
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_cloud_register_verify_login_and_replay(client, cloud_mode, verification_deliveries) -> None:
    email = f"cloud-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post(
        "/api/auth/register",
        json=_register_body(email, invite_token="invite-token-123"),
    )
    assert res.status_code == 202, res.text
    assert res.json() == {"status": "pending_verification", "email": email}
    assert "refresh_token" not in res.cookies
    assert len(verification_deliveries) == 1
    assert verification_deliveries[0]["next_path"] == "/invite/invite-token-123"
    raw_token = verification_deliveries[0]["raw_token"]

    login = await client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert login.status_code == 403
    assert login.json()["detail"] == "email_verification_required"

    invalid = await client.post(
        "/api/auth/verify-email", json={"token": "x" * 32}
    )
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "verification_token_invalid"

    verified = await client.post("/api/auth/verify-email", json={"token": raw_token})
    assert verified.status_code == 200, verified.text
    body = verified.json()
    assert body["user"]["email"] == email
    assert body["access_token"]
    assert "refresh_token" in verified.cookies

    replay = await client.post("/api/auth/verify-email", json={"token": raw_token})
    assert replay.status_code == 200
    assert replay.json() == {"status": "already_verified"}
    assert "access_token" not in replay.json()

    login = await client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert login.status_code == 200


@pytest.mark.asyncio
async def test_refresh_rejects_unverified_user_even_with_token_row(
    client, db_session, cloud_mode, verification_deliveries
) -> None:
    email = f"refresh-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post("/api/auth/register", json=_register_body(email))
    assert res.status_code == 202
    user = await db_session.scalar(select(User).where(User.email == email))
    assert user is not None
    _access, refresh = await issue_user_session(db_session, user)
    await db_session.commit()

    client.cookies.set("refresh_token", refresh, path="/api/auth")
    refused = await client.post("/api/auth/refresh")
    assert refused.status_code == 403
    assert refused.json()["detail"] == "email_verification_required"


@pytest.mark.asyncio
async def test_simultaneous_verify_clicks_issue_only_one_session(
    client, cloud_mode, verification_deliveries
) -> None:
    email = f"race-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post("/api/auth/register", json=_register_body(email))
    assert res.status_code == 202
    raw_token = verification_deliveries[-1]["raw_token"]

    first, second = await asyncio.gather(
        client.post("/api/auth/verify-email", json={"token": raw_token}),
        client.post("/api/auth/verify-email", json={"token": raw_token}),
    )
    assert first.status_code == 200
    assert second.status_code == 200
    bodies = [first.json(), second.json()]
    assert sum("access_token" in body for body in bodies) == 1
    assert sum(body.get("status") == "already_verified" for body in bodies) == 1


@pytest.mark.asyncio
async def test_verify_and_resend_race_does_not_deadlock(
    client, cloud_mode, verification_deliveries, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verification_domain, "RESEND_COOLDOWN_SECONDS", 0)
    for _ in range(3):
        email = f"lock-race-{uuid.uuid4().hex[:8]}@example.com"
        res = await client.post("/api/auth/register", json=_register_body(email))
        assert res.status_code == 202
        raw_token = verification_deliveries[-1]["raw_token"]

        verify, resend = await asyncio.gather(
            client.post("/api/auth/verify-email", json={"token": raw_token}),
            client.post("/api/auth/verify-email/resend", json={"email": email}),
        )
        assert resend.status_code == 200
        assert verify.status_code in (200, 400)
        assert verify.status_code != 500


@pytest.mark.asyncio
async def test_unverified_reregister_is_idempotent_and_cooldown_suppresses_email(
    client, cloud_mode, verification_deliveries
) -> None:
    email = f"retry-{uuid.uuid4().hex[:8]}@example.com"
    first = await client.post("/api/auth/register", json=_register_body(email))
    assert first.status_code == 202
    first_token = verification_deliveries[-1]["raw_token"]

    retry = await client.post(
        "/api/auth/register",
        json=_register_body(email, password="newpassword456", display_name="Renamed"),
    )
    assert retry.status_code == 202
    assert retry.json() == {"status": "pending_verification", "email": email}
    assert len(verification_deliveries) == 1

    verified = await client.post("/api/auth/verify-email", json={"token": first_token})
    assert verified.status_code == 200
    assert verified.json()["user"]["display_name"] == "Renamed"

    old_login = await client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert old_login.status_code == 401
    new_login = await client.post(
        "/api/auth/login", json={"email": email, "password": "newpassword456"}
    )
    assert new_login.status_code == 200


@pytest.mark.asyncio
async def test_unverified_reregister_cannot_overtake_a_verification_commit(
    client, session_factory, cloud_mode, verification_deliveries
) -> None:
    email = f"register-race-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post("/api/auth/register", json=_register_body(email))
    assert res.status_code == 202

    async with session_factory() as locking_session, session_factory() as retry_session:
        locked_user = await locking_session.scalar(
            select(User).where(User.email == email).with_for_update()
        )
        assert locked_user is not None

        async def retry_register() -> None:
            await register_cloud_user(
                retry_session,
                email=email,
                password="replacement-password",
                display_name="Race Replacement",
            )

        retry = asyncio.create_task(retry_register())
        await asyncio.sleep(0.1)
        assert not retry.done()

        locked_user.email_verified_at = datetime.now(UTC)
        await locking_session.commit()

        with pytest.raises(AuthError) as exc_info:
            await retry
        assert exc_info.value.status_code == 409

    login = await client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert login.status_code == 200


@pytest.mark.asyncio
async def test_resend_supersedes_open_token_and_stays_uniform(
    client, cloud_mode, verification_deliveries, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verification_domain, "RESEND_COOLDOWN_SECONDS", 0)
    email = f"resend-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post("/api/auth/register", json=_register_body(email))
    assert res.status_code == 202
    first_token = verification_deliveries[-1]["raw_token"]

    unknown = await client.post(
        "/api/auth/verify-email/resend",
        json={"email": f"missing-{uuid.uuid4().hex[:8]}@example.com"},
    )
    assert unknown.status_code == 200
    assert unknown.json() == {"message": "ok"}
    assert len(verification_deliveries) == 1

    resent = await client.post("/api/auth/verify-email/resend", json={"email": email})
    assert resent.status_code == 200
    assert len(verification_deliveries) == 2
    second_token = verification_deliveries[-1]["raw_token"]
    assert second_token != first_token

    stale = await client.post("/api/auth/verify-email", json={"token": first_token})
    assert stale.status_code == 400
    assert stale.json()["detail"] == "verification_token_invalid"

    verified = await client.post("/api/auth/verify-email", json={"token": second_token})
    assert verified.status_code == 200

    already_verified = await client.post(
        "/api/auth/verify-email/resend", json={"email": email}
    )
    assert already_verified.status_code == 200
    assert len(verification_deliveries) == 2


@pytest.mark.asyncio
async def test_expired_token_can_resend_by_token(
    client, db_session, cloud_mode, verification_deliveries, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verification_domain, "RESEND_COOLDOWN_SECONDS", 0)
    email = f"expired-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post("/api/auth/register", json=_register_body(email))
    assert res.status_code == 202
    expired_token = verification_deliveries[-1]["raw_token"]

    row = await db_session.scalar(
        select(EmailVerificationToken).where(
            EmailVerificationToken.token_hash == hash_verification_token(expired_token)
        )
    )
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()

    expired = await client.post("/api/auth/verify-email", json={"token": expired_token})
    assert expired.status_code == 400
    assert expired.json()["detail"] == "verification_token_expired"

    resent = await client.post(
        "/api/auth/verify-email/resend", json={"token": expired_token}
    )
    assert resent.status_code == 200
    assert len(verification_deliveries) == 2
    replacement = verification_deliveries[-1]["raw_token"]
    verified = await client.post("/api/auth/verify-email", json={"token": replacement})
    assert verified.status_code == 200


@pytest.mark.asyncio
async def test_resend_requires_exactly_one_identifier(client, cloud_mode) -> None:
    neither = await client.post("/api/auth/verify-email/resend", json={})
    assert neither.status_code == 422
    both = await client.post(
        "/api/auth/verify-email/resend",
        json={"email": "user@example.com", "token": "x" * 32},
    )
    assert both.status_code == 422
