"""knowledge_sources (ADR 0075 outbound read-only MCP knowledge sources)

Tables: knowledge_sources, knowledge_source_tools, knowledge_grants, knowledge_query_audits

Revision ID: d9a621219c57
Revises: 79134efabd88
Create Date: 2026-12-12 15:07:47.644288

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d9a621219c57"
down_revision: Union[str, None] = "79134efabd88"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "company_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("endpoint_url", sa.Text(), nullable=False),
        sa.Column(
            "transport", sa.Text(), nullable=False, server_default="streamable_http"
        ),
        sa.Column("usage_hint", sa.Text(), nullable=False),
        sa.Column("auth_mode", sa.Text(), nullable=False, server_default="user_oauth"),
        sa.Column("oauth_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("oauth_client_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("shared_token_encrypted", sa.Text(), nullable=True),
        sa.Column("shared_token_last4", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="active"),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("company_id", "slug", name="uq_knowledge_sources_company_slug"),
    )
    op.create_index("ix_knowledge_sources_company_id", "knowledge_sources", ["company_id"])

    op.create_table(
        "knowledge_source_tools",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "source_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("pinned_schema_hash", sa.Text(), nullable=False),
        sa.Column(
            "pinned_input_schema",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "pinned_output_schema",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("status", sa.Text(), nullable=False, server_default="approved"),
        sa.Column(
            "approved_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "approved_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "source_id", "tool_name", name="uq_knowledge_source_tools_source_tool"
        ),
    )
    op.create_index(
        "ix_knowledge_source_tools_source_id", "knowledge_source_tools", ["source_id"]
    )

    op.create_table(
        "knowledge_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "source_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("knowledge_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("access_token_encrypted", sa.Text(), nullable=False),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scopes", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="active"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("source_id", "user_id", name="uq_knowledge_grants_source_user"),
    )
    op.create_index("ix_knowledge_grants_source_id", "knowledge_grants", ["source_id"])
    op.create_index("ix_knowledge_grants_user_id", "knowledge_grants", ["user_id"])

    op.create_table(
        "knowledge_query_audits",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("auth_mode", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("slice_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_knowledge_query_audits_company_created",
        "knowledge_query_audits",
        ["company_id", "created_at"],
    )
    op.create_index(
        "ix_knowledge_query_audits_source_id",
        "knowledge_query_audits",
        ["source_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_knowledge_query_audits_source_id", table_name="knowledge_query_audits")
    op.drop_index(
        "ix_knowledge_query_audits_company_created", table_name="knowledge_query_audits"
    )
    op.drop_table("knowledge_query_audits")

    op.drop_index("ix_knowledge_grants_user_id", table_name="knowledge_grants")
    op.drop_index("ix_knowledge_grants_source_id", table_name="knowledge_grants")
    op.drop_table("knowledge_grants")

    op.drop_index("ix_knowledge_source_tools_source_id", table_name="knowledge_source_tools")
    op.drop_table("knowledge_source_tools")

    op.drop_index("ix_knowledge_sources_company_id", table_name="knowledge_sources")
    op.drop_table("knowledge_sources")
