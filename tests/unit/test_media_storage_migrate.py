"""Storage snapshot + dual-write (ADR 0025) — no DB required."""

from __future__ import annotations

import base64
import uuid
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from internal.media import storage as S
from internal.media.config import (
    StorageSnapshot,
    publish_snapshot,
    reset_snapshot_cache,
    snapshot_from_env,
)
from internal.media.migrate import count_orphan_files, enumerate_store_keys

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
KEY = "sessions/abc/r1-deadbeef.png"


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, **kwargs):
        self.objects[kwargs["Key"]] = kwargs["Body"]

    def head_object(self, **kwargs):
        body = self.objects.get(kwargs["Key"])
        if body is None:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "missing"}},
                "HeadObject",
            )
        return {"ContentLength": len(body)}

    def delete_object(self, **kwargs):
        self.objects.pop(kwargs["Key"], None)


@pytest.fixture(autouse=True)
def no_real_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dual-write put_bytes must not open DATABASE_URL from unit tests."""

    class _NoDb:
        async def __aenter__(self):
            raise RuntimeError("unit test: no DB")

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("internal.memory.database.open_session", lambda: _NoDb())


@pytest.fixture(autouse=True)
def local_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "media"
    monkeypatch.setattr(S.settings, "deployment_mode", "onprem")
    monkeypatch.setattr(S.settings, "s3_endpoint_url", None)
    monkeypatch.setattr(S.settings, "s3_bucket", None)
    monkeypatch.setattr(S.settings, "s3_access_key", None)
    monkeypatch.setattr(S.settings, "s3_secret_key", None)
    monkeypatch.setattr(S.settings, "s3_public_base_url", None)
    monkeypatch.setattr(S.settings, "media_root", str(root))
    monkeypatch.setattr(S.settings, "web_base_url", "https://example.test")
    reset_snapshot_cache()
    return root


def _dual_snap() -> StorageSnapshot:
    return StorageSnapshot(
        backend="local",
        dual_write=True,
        dual_bucket="unhinted-media",
        dual_endpoint_url="https://s3.example.test",
        dual_region="us-east-1",
        dual_access_key="ak",
        dual_secret_key="sk",
    )


@pytest.mark.asyncio
async def test_dual_write_puts_local_and_s3(
    local_media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeS3()

    class FakeSession:
        def client(self, *args, **kwargs):
            return fake

    monkeypatch.setattr(S, "_boto3_session", lambda: FakeSession())
    publish_snapshot(_dual_snap())

    stored_key = await S.put_bytes(key=KEY, data=TINY_PNG, content_type="image/png")
    assert stored_key == KEY
    assert S.public_url(stored_key) == f"/api/media/{KEY}"
    assert (local_media / KEY).read_bytes() == TINY_PNG
    assert fake.objects[KEY] == TINY_PNG


@pytest.mark.asyncio
async def test_dual_write_s3_failure_still_serves_local(
    local_media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Boom:
        def put_object(self, **kwargs):
            raise RuntimeError("s3 down")

    class FakeSession:
        def client(self, *args, **kwargs):
            return Boom()

    monkeypatch.setattr(S, "_boto3_session", lambda: FakeSession())
    publish_snapshot(_dual_snap())

    stored_key = await S.put_bytes(key=KEY, data=TINY_PNG, content_type="image/png")
    assert stored_key == KEY
    assert S.public_url(stored_key).endswith(KEY)
    assert (local_media / KEY).read_bytes() == TINY_PNG


@pytest.mark.asyncio
async def test_dual_delete_hits_both(local_media: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeS3()
    fake.objects[KEY] = TINY_PNG
    path = local_media / KEY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_PNG)

    class FakeSession:
        def client(self, *args, **kwargs):
            return fake

    monkeypatch.setattr(S, "_boto3_session", lambda: FakeSession())
    publish_snapshot(_dual_snap())
    await S.delete_key(KEY)
    assert not path.exists()
    assert KEY not in fake.objects


def test_local_read_grace_after_s3_flip() -> None:
    publish_snapshot(StorageSnapshot(backend="s3", bucket="b", dual_write=True, dual_bucket="b"))
    assert S.media_backend() == "s3"
    assert S.local_read_grace() is True
    publish_snapshot(StorageSnapshot(backend="s3", bucket="b", dual_write=False))
    assert S.local_read_grace() is False


def test_enumerate_store_keys_peels_mixed_refs() -> None:
    keys = enumerate_store_keys(
        [
            KEY,
            f"/api/media/{KEY}",
            "https://cdn.example/a.png",
            "placeholder://x",
            "data:image/png;base64,xx",
            None,  # type: ignore[list-item]
        ]
    )
    assert keys == [KEY]


def test_count_orphan_files(local_media: Path) -> None:
    known = local_media / KEY
    known.parent.mkdir(parents=True)
    known.write_bytes(TINY_PNG)
    orphan = local_media / "sessions" / "abc" / "leftover.png"
    orphan.write_bytes(TINY_PNG)
    assert count_orphan_files({KEY}) == 1


def test_env_seed_onprem_incomplete_stays_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """S3_* is seed-only (ADR 0025); a half-set env must not select S3."""
    monkeypatch.setattr(S.settings, "s3_bucket", "unhinted-media")
    monkeypatch.setattr(S.settings, "s3_endpoint_url", None)
    reset_snapshot_cache()
    assert snapshot_from_env().backend == "local"


def test_env_seed_ignores_single_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S.settings, "s3_access_key", "only-access")
    monkeypatch.setattr(S.settings, "s3_secret_key", None)
    reset_snapshot_cache()
    assert snapshot_from_env().backend == "local"
    assert snapshot_from_env().access_key == ""


def test_env_seed_cloud_requires_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S.settings, "deployment_mode", "cloud")
    reset_snapshot_cache()
    with pytest.raises(RuntimeError, match="S3_BUCKET"):
        snapshot_from_env()


def test_enumerate_store_keys_includes_attachment_keys() -> None:
    """ADR 0047 scratch bytes are store objects too — storage migration must
    enumerate ``attachments/{id}/{name}`` keys or a local→S3 flip strands
    every uploaded file (preview-only enumeration)."""
    key = f"attachments/{uuid.uuid4()}/menu.pdf"
    keys = enumerate_store_keys([key, f"/api/media/{KEY}"])
    assert key in keys and KEY in keys


def test_extract_store_key_accepts_attachment_keys() -> None:
    from internal.media.storage import extract_store_key

    key = f"attachments/{uuid.uuid4()}/menu.pdf"
    assert extract_store_key(key) == key
    # …but the unauthenticated media route's gate stays strict.
    from internal.media.storage import is_store_key

    assert is_store_key(key) is False


def test_extract_store_key_accepts_long_attachment_names() -> None:
    """Long (but stored) attachment filenames must still enumerate — the
    upload cap bounds new keys, and older/foreign keys peel regardless."""
    from internal.media.storage import extract_store_key

    key = f"attachments/{uuid.uuid4()}/{'a' * 320}.pdf"
    assert extract_store_key(key) == key
