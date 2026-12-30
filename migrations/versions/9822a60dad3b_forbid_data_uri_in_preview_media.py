"""forbid_data_uri_in_preview_media

Revision ID: 9822a60dad3b
Revises: 863f4e808edb
Create Date: 2026-12-30 21:38:17.052358

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9822a60dad3b"
down_revision: str | None = "863f4e808edb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # NOT VALID lets databases with historical pre-ADR-0024 data: rows upgrade
    # safely while Postgres enforces the check on every new INSERT/UPDATE.
    op.execute(
        "ALTER TABLE preview_images "
        "ADD CONSTRAINT ck_preview_images_no_data_uri "
        "CHECK (url IS NULL OR lower(ltrim(url)) NOT LIKE 'data:%') NOT VALID"
    )
    op.execute(
        "ALTER TABLE preview_drafts "
        "ADD CONSTRAINT ck_preview_drafts_no_data_uri "
        "CHECK (image_url IS NULL OR lower(ltrim(image_url)) NOT LIKE 'data:%') NOT VALID"
    )


def downgrade() -> None:
    op.drop_constraint("ck_preview_drafts_no_data_uri", "preview_drafts", type_="check")
    op.drop_constraint("ck_preview_images_no_data_uri", "preview_images", type_="check")
