"""live_questions_cache

Revision ID: 863f4e808edb
Revises: 9c8127be7886
Create Date: 2026-12-29 21:41:08.176080

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = '863f4e808edb'
down_revision: Union[str, None] = '9c8127be7886'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'live_questions',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('company_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('signal_id', sa.String(length=200), nullable=False),
        sa.Column('state_hash', sa.String(length=64), nullable=False),
        sa.Column('questions', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(['company_id'], ['entities.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'company_id',
            'signal_id',
            'state_hash',
            name='uq_live_questions_company_signal_hash',
        ),
    )
    op.create_index('ix_live_questions_company_id', 'live_questions', ['company_id'], unique=False)
    op.create_index('ix_live_questions_expires_at', 'live_questions', ['expires_at'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_live_questions_expires_at', table_name='live_questions')
    op.drop_index('ix_live_questions_company_id', table_name='live_questions')
    op.drop_table('live_questions')
