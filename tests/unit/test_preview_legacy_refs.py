from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from internal.session import previews


@pytest.mark.parametrize(
    "ref",
    [None, "sessions/s/r1-abc.png", "placeholder://p/1.png", "https://cdn/x.png"],
)
def test_storable_preview_ref_keeps_stored_refs(ref: str | None) -> None:
    assert previews.storable_preview_ref(ref) == ref


@pytest.mark.parametrize(
    "ref",
    ["data:image/png;base64,AAAA", "DATA:image/jpeg;base64,BBBB", "  data:image/webp;base64,CCCC"],
)
def test_storable_preview_ref_drops_legacy_data_uri(ref: str) -> None:
    assert previews.storable_preview_ref(ref) is None


@pytest.mark.asyncio
async def test_media_for_new_draft_drops_legacy_image_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = object()
    session: Any = SimpleNamespace(id=uuid.uuid4(), state={"revision": 4})
    inserted: dict[str, Any] = {}

    async def insert_image(db_session: Any, **kwargs: Any) -> SimpleNamespace:
        inserted.update(kwargs)
        return SimpleNamespace(
            id=uuid.uuid4(),
            url=kwargs["url"],
            plan=kwargs["plan"],
            format=kwargs["format"],
            role=kwargs["role"],
            seq=kwargs["seq"],
            status=kwargs["status"],
        )

    monkeypatch.setattr(previews.repos, "insert_preview_image", insert_image)

    _, _, primary_url, _ = await previews._media_for_new_draft(
        db,
        session,
        image_url="data:image/png;base64,AAAA",
        image_plan=None,
        image_format="single",
        reuse_media_ids=None,
        create_image_row=True,
    )
    assert inserted["url"] is None
    assert inserted["status"] == "pending"
    assert primary_url is None


@pytest.mark.asyncio
async def test_copy_session_preview_drops_legacy_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = object()
    source: Any = SimpleNamespace(id=uuid.uuid4(), mode="preview")
    target: Any = SimpleNamespace(id=uuid.uuid4(), state={}, mode="chat")
    img_id = uuid.uuid4()
    draft: Any = SimpleNamespace(
        revision=2,
        media_ids=[img_id],
        copy={"caption": "hi", "hashtags": [], "cta": ""},
        image_url="data:image/png;base64,DRAFT",
        image_plan=None,
        source_signal_ids=[],
        platform="instagram",
        approval_token="old-token",
        created_at=None,
    )
    img: Any = SimpleNamespace(
        id=img_id,
        url="data:image/png;base64,IMG",
        plan={},
        format="single",
        role="primary",
        seq=0,
        status="ready",
    )
    inserted: dict[str, Any] = {}
    upserted: dict[str, Any] = {}

    async def get_latest(db_session: Any, sid: uuid.UUID) -> Any:
        return draft

    async def get_by_ids(db_session: Any, ids: list[uuid.UUID]) -> list[Any]:
        return [img]

    async def insert_image(db_session: Any, **kwargs: Any) -> SimpleNamespace:
        inserted.update(kwargs)
        return SimpleNamespace(id=uuid.uuid4())

    async def upsert_draft(db_session: Any, **kwargs: Any) -> SimpleNamespace:
        upserted.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(previews.repos, "get_latest_preview_draft", get_latest)
    monkeypatch.setattr(previews.repos, "get_preview_images_by_ids", get_by_ids)
    monkeypatch.setattr(previews.repos, "insert_preview_image", insert_image)
    monkeypatch.setattr(previews.repos, "upsert_preview_draft", upsert_draft)

    result = await previews.copy_session_preview(db, source, target, as_of=None)

    assert result.copied is True
    assert inserted["url"] is None
    assert inserted["status"] == "pending"
    assert upserted["image_url"] is None
    assert target.state["image_url"] is None
