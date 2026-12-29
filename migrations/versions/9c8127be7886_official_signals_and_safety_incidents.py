"""official_signals_and_safety_incidents

Revision ID: 9c8127be7886
Revises: d9a621219c57
Create Date: 2026-12-29 17:39:39.611998

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "9c8127be7886"
down_revision: Union[str, None] = "d9a621219c57"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "raw_news_events",
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
    )
    op.add_column(
        "raw_news_events",
        sa.Column("track", sa.String(length=20), server_default="rss", nullable=False),
    )
    op.add_column(
        "raw_news_events",
        sa.Column("state_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "raw_news_events",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_raw_news_events_status", "raw_news_events", ["status"], unique=False)
    op.create_index("ix_raw_news_events_track", "raw_news_events", ["track"], unique=False)
    op.create_index(
        "ix_raw_news_events_expires_at", "raw_news_events", ["expires_at"], unique=False
    )

    op.create_table(
        "safety_incidents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("incident_key", sa.String(length=200), nullable=False, unique=True),
        sa.Column("source", sa.String(length=80), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("scope", sa.String(length=32), server_default="localized", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_safety_incidents_source", "safety_incidents", ["source"], unique=False)
    op.create_index(
        "ix_safety_incidents_expires_at", "safety_incidents", ["expires_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_safety_incidents_expires_at", table_name="safety_incidents")
    op.drop_index("ix_safety_incidents_source", table_name="safety_incidents")
    op.drop_table("safety_incidents")

    op.drop_index("ix_raw_news_events_expires_at", table_name="raw_news_events")
    op.drop_index("ix_raw_news_events_track", table_name="raw_news_events")
    op.drop_index("ix_raw_news_events_status", table_name="raw_news_events")
    op.drop_column("raw_news_events", "expires_at")
    op.drop_column("raw_news_events", "state_hash")
    op.drop_column("raw_news_events", "track")
    op.drop_column("raw_news_events", "status")
