"""On-prem first-run setup + invite-only register (ADR 0026)."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from internal.config import settings
from tests.api.helpers import auth_header, invite_token_from_url, register_user


@pytest.fixture
def cloud_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deployment_mode", "cloud")


def _setup_body(email: str) -> dict:
    return {
        "email": email,
        "password": "password123",
        "display_name": "First Admin",
        "organization_name": "First Co",
    }


async def _run_setup(client: AsyncClient) -> dict:
    res = await client.post("/api/setup", json=_setup_body(f"admin-{uuid.uuid4().hex[:8]}@example.com"))
    assert res.status_code == 201, res.text
    return res.json()


@pytest.mark.asyncio
async def test_setup_status_pending_on_fresh_onprem(client: AsyncClient) -> None:
    res = await client.get("/api/setup/status")
    assert res.status_code == 200
    body = res.json()
    assert body["deployment_mode"] == "onprem"
    assert body["setup_required"] is True
    assert body["web_base_url"]


@pytest.mark.asyncio
async def test_setup_creates_superadmin_and_seals(client: AsyncClient) -> None:
    email = f"admin-{uuid.uuid4().hex[:8]}@example.com"
    res = await client.post(
        "/api/setup",
        json={**_setup_body(email), "web_base_url": "https://mktg.example.com/"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["user"]["email"] == email
    assert body["user"]["platform_level"] == 9
    org = body["user"]["organizations"][0]
    assert org["name"] == "First Co"
    assert org["role"] == "owner"
    assert "refresh_token" in res.cookies

    status = (await client.get("/api/setup/status")).json()
    assert status["setup_required"] is False

    # The base URL landed on the instance row (trailing slash stripped).
    got = await client.get(
        "/api/instance/settings", headers=auth_header(body["access_token"])
    )
    assert got.status_code == 200
    assert got.json()["web_base_url"] == "https://mktg.example.com"
    assert got.json()["setup_completed"] is True

    again = await client.post("/api/setup", json=_setup_body(f"second-{uuid.uuid4().hex[:8]}@example.com"))
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_setup_organization_name_optional(client: AsyncClient) -> None:
    body = _setup_body(f"admin-{uuid.uuid4().hex[:8]}@example.com")
    del body["organization_name"]
    res = await client.post("/api/setup", json=body)
    assert res.status_code == 201, res.text
    org = res.json()["user"]["organizations"][0]
    assert org["name"] == "First Admin's Company"


@pytest.mark.asyncio
async def test_setup_rejected_on_cloud(client: AsyncClient, cloud_mode) -> None:
    res = await client.post("/api/setup", json=_setup_body(f"admin-{uuid.uuid4().hex[:8]}@example.com"))
    assert res.status_code == 404
    status = (await client.get("/api/setup/status")).json()
    assert status["setup_required"] is False


@pytest.mark.asyncio
async def test_onprem_register_blocked_then_invite_only(client: AsyncClient) -> None:
    invited_email = f"invitee-{uuid.uuid4().hex[:8]}@example.com"

    # Before setup, self-serve register points users at the wizard.
    res = await client.post(
        "/api/auth/register",
        json={
            "email": f"early-{uuid.uuid4().hex[:8]}@example.com",
            "password": "password123",
            "display_name": "Early",
        },
    )
    assert res.status_code == 403
    assert res.json()["detail"] == "setup_required"

    owner = await _run_setup(client)
    company_id = owner["user"]["organizations"][0]["id"]

    # After setup, register without an invite is rejected.
    res = await client.post(
        "/api/auth/register",
        json={
            "email": invited_email,
            "password": "password123",
            "display_name": "Invited",
        },
    )
    assert res.status_code == 403
    assert res.json()["detail"] == "invite_required"

    invite = await client.post(
        f"/api/companies/{company_id}/invites",
        headers=auth_header(owner["access_token"]),
        json={"email": invited_email, "role": "member"},
    )
    assert invite.status_code == 201, invite.text
    token = invite_token_from_url(invite.json()["invite_url"])

    # Email mismatch against the invite is rejected.
    res = await client.post(
        "/api/auth/register",
        json={
            "email": f"other-{uuid.uuid4().hex[:8]}@example.com",
            "password": "password123",
            "display_name": "Other",
            "invite_token": token,
        },
    )
    assert res.status_code == 403
    assert res.json()["detail"] == "invite_required"

    # Matching email + token registers.
    res = await client.post(
        "/api/auth/register",
        json={
            "email": invited_email,
            "password": "password123",
            "display_name": "Invited",
            "invite_token": token,
        },
    )
    assert res.status_code == 201, res.text
    assert res.json()["user"]["platform_level"] == 3


@pytest.mark.asyncio
async def test_cloud_register_stays_open(client: AsyncClient, cloud_mode) -> None:
    res = await client.post(
        "/api/auth/register",
        json={
            "email": f"open-{uuid.uuid4().hex[:8]}@example.com",
            "password": "password123",
            "display_name": "Open",
        },
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "pending_verification"
    assert "refresh_token" not in res.cookies


@pytest.mark.asyncio
async def test_instance_settings_gating(client: AsyncClient) -> None:
    owner = await _run_setup(client)
    member = await register_user(client)
    admin = await register_user(client, platform_level=6)

    # Members cannot read instance settings.
    res = await client.get("/api/instance/settings", headers=auth_header(member["access_token"]))
    assert res.status_code == 403

    # Platform admins can read but not write.
    res = await client.get("/api/instance/settings", headers=auth_header(admin["access_token"]))
    assert res.status_code == 200
    res = await client.put(
        "/api/instance/settings",
        headers=auth_header(admin["access_token"]),
        json={"web_base_url": "https://nope.example.com"},
    )
    assert res.status_code == 403

    # Superadmin edits persist and are reflected in the snapshot.
    res = await client.put(
        "/api/instance/settings",
        headers=auth_header(owner["access_token"]),
        json={"web_base_url": "https://mktg2.example.com"},
    )
    assert res.status_code == 200
    assert res.json()["web_base_url"] == "https://mktg2.example.com"


@pytest.mark.asyncio
async def test_instance_settings_meta_app_creds(client: AsyncClient) -> None:
    """ADR 0032 — BYO Meta app creds live on instance_settings; PUT rotates the
    secret only on a non-empty value and changing the app id drops it."""
    owner = await _run_setup(client)
    headers = auth_header(owner["access_token"])

    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={
            "web_base_url": "https://mktg.example.com",
            "meta_app_id": "999888",
            "meta_app_secret": "s3cr3t-value",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["meta_app_id"] == "999888"
    assert body["meta_app_secret_last4"] == "alue"
    assert body["meta_oauth_mode"] == "byo"
    assert (
        body["meta_oauth_callback_url"]
        == "https://mktg.example.com/api/social/oauth/callback"
    )
    assert "s3cr3t" not in res.text

    # Secret rotates only when a non-empty value is sent.
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"meta_app_secret": "newsecret99"},
    )
    assert res.json()["meta_app_secret_last4"] == "et99"
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"meta_app_secret": ""},
    )
    assert res.json()["meta_app_secret_last4"] == "et99"

    # ADR 0034 — the relay shared secret follows the same write-only +
    # last4 rules; the raw value never comes back.
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"meta_oauth_relay_secret": "relay-secret-1234"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["meta_oauth_relay_secret_last4"] == "1234"
    assert "relay-secret" not in res.text
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"meta_oauth_relay_secret": ""},
    )
    assert res.json()["meta_oauth_relay_secret_last4"] == "1234"

    # A different app id can never pair with the old secret.
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"meta_app_id": "111222"},
    )
    assert res.json()["meta_app_id"] == "111222"
    assert res.json()["meta_app_secret_last4"] is None

    # Clearing the app id stays cleared.
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"meta_app_id": ""},
    )
    assert res.json()["meta_app_id"] == ""


@pytest.mark.asyncio
async def test_invite_url_uses_db_base_url(client: AsyncClient) -> None:
    owner = await _run_setup(client)
    company_id = owner["user"]["organizations"][0]["id"]

    res = await client.put(
        "/api/instance/settings",
        headers=auth_header(owner["access_token"]),
        json={"web_base_url": "https://portal.example.com"},
    )
    assert res.status_code == 200

    invite = await client.post(
        f"/api/companies/{company_id}/invites",
        headers=auth_header(owner["access_token"]),
        json={"email": f"inv-{uuid.uuid4().hex[:8]}@example.com", "role": "member"},
    )
    assert invite.status_code == 201, invite.text
    assert invite.json()["invite_url"].startswith("https://portal.example.com/invite/")


@pytest.mark.asyncio
async def test_instance_settings_ingest_schedule(client: AsyncClient) -> None:
    """ADR 0050 — ingest schedule knobs default to env values and persist
    through PUT; bounds are enforced by the schema."""
    owner = await _run_setup(client)
    headers = auth_header(owner["access_token"])

    # Never-set fields report the env-derived effective values.
    res = await client.get("/api/instance/settings", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert (
        body["scheduler_hot_search_interval_minutes"]
        == settings.scheduler_hot_search_interval_minutes
    )
    assert (
        body["scheduler_questions_interval_hours"]
        == settings.scheduler_questions_interval_hours
    )
    assert body["news_promote_window_hours"] == settings.news_promote_window_hours
    assert (
        body["news_promote_trends_rank_max"] == settings.news_promote_trends_rank_max
    )
    assert body["scheduler_hot_search_enabled"] is True

    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={
            "scheduler_hot_search_interval_minutes": 30,
            "scheduler_questions_interval_hours": 6,
            "news_promote_window_hours": 48,
            "news_promote_trends_rank_max": 5,
            "scheduler_hot_search_enabled": False,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["scheduler_hot_search_interval_minutes"] == 30
    assert body["scheduler_questions_interval_hours"] == 6
    assert body["news_promote_window_hours"] == 48
    assert body["news_promote_trends_rank_max"] == 5
    assert body["scheduler_hot_search_enabled"] is False

    # Persisted across reads.
    body = (
        await client.get("/api/instance/settings", headers=headers)
    ).json()
    assert body["scheduler_hot_search_interval_minutes"] == 30

    # Out-of-range values are rejected.
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"scheduler_hot_search_interval_minutes": 2},
    )
    assert res.status_code == 422
    res = await client.put(
        "/api/instance/settings",
        headers=headers,
        json={"news_promote_trends_rank_max": 99},
    )
    assert res.status_code == 422
