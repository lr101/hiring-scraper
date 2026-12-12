"""Persist additional profile PDF documents (Arbeitszeugnisse, certificates, portfolio, other)."""
from alembic import op
import sqlalchemy as sa

revision = '0058_profile_attachments'
down_revision = '0057_auto_apply_quality_controls'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'profile_attachments',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('profile_id', sa.Integer(), sa.ForeignKey('user_profiles.id', ondelete='CASCADE'), nullable=False),
        sa.Column('category', sa.String(32), nullable=False, server_default=sa.text("'other'")),
        sa.Column('label', sa.String(120), nullable=False),
        sa.Column('filename', sa.String(200), nullable=False),
        sa.Column('content_type', sa.String(100), nullable=False, server_default=sa.text("'application/pdf'")),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('include_by_default', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "category IN ('work_reference', 'certificate', 'portfolio', 'other')",
            name='ck_profile_attachments_category',
        ),
    )
    op.create_index('ix_profile_attachments_profile_id', 'profile_attachments', ['profile_id'])


def downgrade() -> None:
    op.drop_index('ix_profile_attachments_profile_id', table_name='profile_attachments')
    op.drop_table('profile_attachments')
