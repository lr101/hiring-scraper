"""Profile filter verdicts for postings and the re-check sweep state."""
from alembic import op
import sqlalchemy as sa


revision = '0052_scrape_filter'
down_revision = '0051_cleanup_indexes'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Only filtered postings get a row, so the table stays small and verdict
    # changes never rewrite the wide jobs rows.
    op.create_table(
        'job_filters',
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('reason', sa.String(24), nullable=False),
        sa.Column('spec_hash', sa.String(16), nullable=False),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_job_filters_recheck', 'job_filters', ['job_id'],
                    postgresql_where=sa.text("spec_hash = ''"))
    op.create_table(
        'scrape_filter_progress',
        sa.Column('key', sa.String(16), primary_key=True),
        sa.Column('profiles_key', sa.String(16), nullable=False),
        sa.Column('spec_hash', sa.String(16), nullable=False),
        sa.Column('cursor', sa.Integer(), nullable=True),
        sa.Column('recheck_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('scrape_filter_progress')
    op.drop_table('job_filters')
