"""SQLAlchemy column type and write-boundary guard for stored preview media refs.

Preview columns store object keys (or legacy external/placeholder refs), never
inline ``data:`` URIs (ADR 0024).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.types import Text, TypeDecorator

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect

_DATA_URI_ERROR = (
    "Refusing to persist a data: URI in Postgres; upload bytes via "
    "internal.media.storage.persist_generated_image() or put_bytes() and "
    "store the returned object key."
)


def validate_stored_media_ref(value: str | None) -> str | None:
    if value is None:
        return None
    if value.lstrip().lower().startswith("data:"):
        raise ValueError(_DATA_URI_ERROR)
    return value


class StoredMediaRef(TypeDecorator[str]):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        del dialect
        return validate_stored_media_ref(value)

    def process_result_value(self, value: str | None, dialect: Dialect) -> str | None:
        del dialect
        return value
