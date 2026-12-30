"""Write-boundary guard tests forbidding data: URIs in preview media columns."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from internal.memory.media_ref_type import StoredMediaRef, validate_stored_media_ref
from internal.memory.repos.previews import insert_preview_image, upsert_preview_draft

_PG_DIALECT = postgresql.dialect()


@pytest.mark.parametrize(
    "bad_ref",
    [
        "data:image/png;base64,iVBORw0KGgo",
        "DATA:image/jpeg;base64,abc",
        "  data:image/webp;base64,xyz",
    ],
)
def test_validate_and_type_reject_data_uri(bad_ref: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        validate_stored_media_ref(bad_ref)
    msg = str(exc_info.value)
    assert "persist_generated_image" in msg
    assert "put_bytes" in msg

    col_type = StoredMediaRef()
    with pytest.raises(ValueError) as type_exc:
        col_type.process_bind_param(bad_ref, _PG_DIALECT)
    assert "persist_generated_image" in str(type_exc.value)
    assert "put_bytes" in str(type_exc.value)


@pytest.mark.parametrize(
    "good_ref",
    [
        None,
        "sessions/abc/r1-deadbeef.png",
        "placeholder://preview/1",
        "https://cdn.example.com/a.png",
    ],
)
def test_validate_and_type_allow_non_data_refs(good_ref: str | None) -> None:
    assert validate_stored_media_ref(good_ref) == good_ref
    assert StoredMediaRef().process_bind_param(good_ref, _PG_DIALECT) == good_ref


def test_stored_media_ref_reads_legacy_data_uri_unchanged() -> None:
    legacy = "data:image/png;base64,legacy"
    assert StoredMediaRef().process_result_value(legacy, _PG_DIALECT) == legacy


@pytest.mark.asyncio
async def test_insert_preview_image_rejects_data_uri_before_db_write() -> None:
    db = MagicMock()
    db.flush = AsyncMock()

    with pytest.raises(ValueError, match="persist_generated_image"):
        await insert_preview_image(
            db,
            session_id=uuid.uuid4(),
            url="data:image/png;base64,abc",
            plan=None,
        )

    db.add.assert_not_called()
    db.flush.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_preview_draft_rejects_data_uri_before_db_write() -> None:
    db = MagicMock()
    db.flush = AsyncMock()

    with pytest.raises(ValueError, match="persist_generated_image"):
        await upsert_preview_draft(
            db,
            session_id=uuid.uuid4(),
            revision=1,
            copy={"caption": "hi", "hashtags": [], "cta": ""},
            image_url="data:image/png;base64,abc",
            image_plan=None,
            source_signal_ids=[],
            approval_token="tok-1",
        )

    db.add.assert_not_called()
    db.flush.assert_not_called()
