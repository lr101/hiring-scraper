"""Checkpoint manual queue scans and bounded layout repair."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0060_manual_recovery'
down_revision = '0059_country_snapshot_inputs'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('auto_apply_settings', sa.Column('manual_recheck', JSONB(), nullable=True))
    op.add_column('auto_applications', sa.Column('layout_repair_digest', sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column('auto_applications', 'layout_repair_digest')
    op.drop_column('auto_apply_settings', 'manual_recheck')
