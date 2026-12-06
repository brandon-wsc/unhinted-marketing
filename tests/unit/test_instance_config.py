# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Instance settings seeding + Meta BYO creds (ADR 0026 / ADR 0032) — mocked repos."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from internal import config
from internal.config import HOSTED_OAUTH_RELAY_URL
from internal.instance.config import (
    _seed_meta_from_env,
    _snapshot_from_row,
    ensure_instance_settings_seeded,
    reset_snapshot_cache,
    snapshot_from_env,
)
from internal.llm.keys import decrypt_key
from internal.memory.models import InstanceSettings


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config.settings, "byok_encryption_key", Fernet.generate_key().decode()
    )
    monkeypatch.setattr(config.settings, "meta_app_id", "env-app-id")
    monkeypatch.setattr(config.settings, "meta_app_secret", "env-secret")
    monkeypatch.setattr(config.settings, "oauth_relay_url", None)
    monkeypatch.setattr(config.settings, "meta_oauth_instance_id", None)
    monkeypatch.setattr(config.settings, "oauth_relay_secret", None)
    reset_snapshot_cache()


def _mock_repos(
    monkeypatch: pytest.MonkeyPatch, row: InstanceSettings | None
) -> tuple[AsyncMock, dict]:
    """Patch repos get/upsert against a single in-memory row holder."""
    from internal.instance import config as mod

    holder: dict[str, InstanceSettings | None] = {"row": row}

    async def fake_get(_db):
        return holder["row"]

    async def fake_upsert(_db, **fields):
        existing = holder["row"]
        if existing is None:
            existing = InstanceSettings(id=1)
            holder["row"] = existing
        for key, value in fields.items():
            setattr(existing, key, value)
        return existing

    upsert = AsyncMock(side_effect=fake_upsert)
    monkeypatch.setattr(mod.repos, "get_instance_settings", fake_get)
    monkeypatch.setattr(mod.repos, "upsert_instance_settings", upsert)
    return upsert, holder


async def test_seed_meta_from_env_backfills_null_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade path: env-configured installs keep working when the row exists
    but never had Meta creds (meta_app_id IS NULL)."""
    _configure(monkeypatch)
    row = InstanceSettings(id=1)
    _mock_repos(monkeypatch, row)
    db = AsyncMock()

    seeded = await _seed_meta_from_env(db, snapshot_from_env())

    assert seeded is True
    assert row.meta_app_id == "env-app-id"
    assert row.meta_app_secret_last4 == "cret"
    assert decrypt_key(row.meta_app_secret_encrypted) == "env-secret"
    db.commit.assert_awaited()


async def test_seed_meta_from_env_skips_portal_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Portal clear stores "" — env must not resurrect creds on reboot."""
    _configure(monkeypatch)
    row = InstanceSettings(id=1, meta_app_id="")
    upsert, _ = _mock_repos(monkeypatch, row)
    db = AsyncMock()

    seeded = await _seed_meta_from_env(db, snapshot_from_env())

    # Env creds stay out; only relay fields are written (hosted relay URL +
    # generated instance_id).
    assert seeded is True
    assert row.meta_app_id == ""
    fields = upsert.await_args.kwargs
    assert "meta_app_id" not in fields
    assert "meta_app_secret_encrypted" not in fields
    assert fields["meta_oauth_relay_url"] == HOSTED_OAUTH_RELAY_URL
    assert fields["meta_oauth_instance_id"]


async def test_seed_meta_from_env_skips_when_already_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    row = InstanceSettings(id=1, meta_app_id="portal-app")
    upsert, _ = _mock_repos(monkeypatch, row)
    db = AsyncMock()

    seeded = await _seed_meta_from_env(db, snapshot_from_env())

    # Creds are left alone; missing relay fields are filled (hosted URL +
    # generated instance_id).
    assert seeded is True
    fields = upsert.await_args.kwargs
    assert fields["meta_oauth_relay_url"] == HOSTED_OAUTH_RELAY_URL
    assert fields["meta_oauth_instance_id"]


async def test_seed_relay_url_env_overrides_seeded_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relay URL has no portal writer — a later OAUTH_RELAY_URL change must
    still apply on the next boot (env is authoritative for this field)."""
    _configure(monkeypatch)
    row = InstanceSettings(id=1, meta_oauth_relay_url=HOSTED_OAUTH_RELAY_URL)
    upsert, _ = _mock_repos(monkeypatch, row)
    db = AsyncMock()

    monkeypatch.setattr(config.settings, "oauth_relay_url", "https://relay.example.com")
    reset_snapshot_cache()
    seeded = await _seed_meta_from_env(db, snapshot_from_env())

    assert seeded is True
    assert upsert.await_args.kwargs["meta_oauth_relay_url"] == "https://relay.example.com"


async def test_seed_relay_url_env_unset_restores_hosted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing OAUTH_RELAY_URL falls the row back to the hosted relay."""
    _configure(monkeypatch)
    row = InstanceSettings(id=1, meta_oauth_relay_url="https://relay.example.com")
    upsert, _ = _mock_repos(monkeypatch, row)
    db = AsyncMock()

    seeded = await _seed_meta_from_env(db, snapshot_from_env())

    assert seeded is True
    assert upsert.await_args.kwargs["meta_oauth_relay_url"] == HOSTED_OAUTH_RELAY_URL


async def test_seed_relay_secret_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0034 — OAUTH_RELAY_SECRET seeds the row only while unset."""
    _configure(monkeypatch)
    monkeypatch.setattr(config.settings, "oauth_relay_secret", "relay-secret-xyz")
    row = InstanceSettings(id=1)
    _mock_repos(monkeypatch, row)
    db = AsyncMock()

    seeded = await _seed_meta_from_env(db, snapshot_from_env())

    assert seeded is True
    assert row.meta_oauth_relay_secret_last4 == "-xyz"
    assert decrypt_key(row.meta_oauth_relay_secret_encrypted) == "relay-secret-xyz"


async def test_seed_relay_secret_skips_when_already_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Portal-pasted secret wins — env must not overwrite it on reboot."""
    _configure(monkeypatch)
    monkeypatch.setattr(config.settings, "oauth_relay_secret", "env-relay-secret")
    row = InstanceSettings(id=1, meta_oauth_relay_secret_encrypted="enc-existing")
    upsert, _ = _mock_repos(monkeypatch, row)
    db = AsyncMock()

    await _seed_meta_from_env(db, snapshot_from_env())

    assert "meta_oauth_relay_secret_encrypted" not in upsert.await_args.kwargs


async def test_ensure_seeded_creates_row_with_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    _, holder = _mock_repos(monkeypatch, None)
    db = AsyncMock()

    await ensure_instance_settings_seeded(db)

    row = holder["row"]
    assert row is not None
    assert row.meta_app_id == "env-app-id"
    assert decrypt_key(row.meta_app_secret_encrypted) == "env-secret"
    from internal.instance import config as mod

    snap = mod.get_snapshot()
    assert snap.meta_app_id == "env-app-id"
    assert snap.meta_app_secret == "env-secret"
    assert snap.meta_oauth_mode == "byo"


async def test_ensure_seeded_existing_row_backfills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    row = InstanceSettings(id=1)
    _mock_repos(monkeypatch, row)
    db = AsyncMock()

    await ensure_instance_settings_seeded(db)

    assert row.meta_app_id == "env-app-id"
    from internal.instance import config as mod

    assert mod.get_snapshot().meta_app_secret == "env-secret"


async def test_snapshot_from_row_handles_undecryptable_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    row = InstanceSettings(
        id=1, meta_app_id="app", meta_app_secret_encrypted="not-fernet"
    )
    snap = _snapshot_from_row(row)
    assert snap.meta_app_id == "app"
    assert snap.meta_app_secret == ""
    assert snap.meta_oauth_mode == "byo"


async def test_snapshot_from_row_meta_oauth_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    assert _snapshot_from_row(InstanceSettings(id=1, meta_oauth_mode="relay")).meta_oauth_mode == "relay"
    # Unknown values fall back to byo rather than leaking through.
    assert _snapshot_from_row(InstanceSettings(id=1, meta_oauth_mode="bogus")).meta_oauth_mode == "byo"


async def test_snapshot_ingest_schedule_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0050 — NULL schedule columns resolve to the env value; set values win."""
    _configure(monkeypatch)
    monkeypatch.setattr(config.settings, "scheduler_hot_search_interval_minutes", 45)
    monkeypatch.setattr(config.settings, "scheduler_questions_interval_hours", 8)
    monkeypatch.setattr(config.settings, "news_promote_window_hours", 36)
    monkeypatch.setattr(config.settings, "news_promote_trends_rank_max", 7)

    snap = _snapshot_from_row(InstanceSettings(id=1))
    assert snap.scheduler_hot_search_interval_minutes == 45
    assert snap.scheduler_questions_interval_hours == 8
    assert snap.news_promote_window_hours == 36
    assert snap.news_promote_trends_rank_max == 7
    assert snap.scheduler_hot_search_enabled is True

    snap = _snapshot_from_row(
        InstanceSettings(
            id=1,
            scheduler_hot_search_interval_minutes=15,
            news_promote_trends_rank_max=3,
            scheduler_hot_search_enabled=False,
        )
    )
    assert snap.scheduler_hot_search_interval_minutes == 15
    assert snap.scheduler_questions_interval_hours == 8
    assert snap.news_promote_window_hours == 36
    assert snap.news_promote_trends_rank_max == 3
    # An explicit False must survive — env fallback only applies to NULL.
    assert snap.scheduler_hot_search_enabled is False


async def test_instance_refresh_if_stale_reloads_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal.instance import config as mod

    _configure(monkeypatch)
    now = 100.0
    monkeypatch.setattr(mod.time, "monotonic", lambda: now)

    row = InstanceSettings(id=1, web_base_url="https://first.example")
    _mock_repos(monkeypatch, row)
    db = AsyncMock()

    first = await mod.refresh_if_stale(db)
    assert first.web_base_url == "https://first.example"

    row.web_base_url = "https://second.example"
    now = 100.0 + mod.TTL_SECONDS - 1.0
    still_cached = await mod.refresh_if_stale(db)
    assert still_cached.web_base_url == "https://first.example"

    now = 100.0 + mod.TTL_SECONDS + 1.0
    refreshed = await mod.refresh_if_stale(db)
    assert refreshed.web_base_url == "https://second.example"


async def test_media_refresh_if_stale_reloads_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from internal.media import config as mod
    from internal.memory.models import StorageConfig

    mod.reset_snapshot_cache()
    now = 200.0
    monkeypatch.setattr(mod.time, "monotonic", lambda: now)

    active = StorageConfig(backend="local", active=True)

    async def fake_active(_db):
        return active

    async def fake_migration(_db):
        return None

    monkeypatch.setattr(mod.repos, "get_active_storage_config", fake_active)
    monkeypatch.setattr(mod.repos, "get_open_storage_migration", fake_migration)
    db = AsyncMock()

    first = await mod.refresh_if_stale(db)
    assert first.backend == "local"

    active = StorageConfig(
        backend="s3",
        bucket="media-bucket",
        endpoint_url="https://s3.example",
        region="ap-east-1",
        active=True,
    )
    now = 200.0 + mod.TTL_SECONDS - 1.0
    assert (await mod.refresh_if_stale(db)).backend == "local"

    now = 200.0 + mod.TTL_SECONDS + 1.0
    refreshed = await mod.refresh_if_stale(db)
    assert refreshed.backend == "s3"
    assert refreshed.bucket == "media-bucket"
