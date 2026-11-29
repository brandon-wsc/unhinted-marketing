"""session_leases

Tables: session_leases (ADR 0067 — authoritative Session Lease for
multi-replica turn/image-op/MCP-run/deletion coordination)

Revision ID: d4bbd00a5560
Revises: 60befc1654b6
Create Date: 2026-11-30 00:18:51.454564

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'd4bbd00a5560'
down_revision: Union[str, None] = '60befc1654b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "session_leases",
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("lease_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_id", sa.String(length=80), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("grant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "acquired_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_mode", sa.String(length=20), nullable=True),
        sa.Column("compensation", postgresql.JSONB(), nullable=True),
    )
    op.create_index("ix_session_leases_owner_id", "session_leases", ["owner_id"])
    op.create_index("ix_session_leases_grant_id", "session_leases", ["grant_id"])
    op.create_index("ix_session_leases_expires_at", "session_leases", ["expires_at"])
    op.create_unique_constraint("uq_session_leases_lease_id", "session_leases", ["lease_id"])


def downgrade() -> None:
    op.drop_table("session_leases")
