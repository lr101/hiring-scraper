"""Allow a daily auto-apply limit up to 100 and record when a row first needed manual work."""
from alembic import op
import sqlalchemy as sa

revision = '0064_auto_apply_daily_cap'
down_revision = '0063_query_performance_indexes'
branch_labels = None
depends_on = None


def _set_limit_ceiling(ceiling: int) -> None:
    op.drop_constraint('ck_auto_apply_settings_daily_limit', 'auto_apply_settings')
    op.create_check_constraint('ck_auto_apply_settings_daily_limit', 'auto_apply_settings',
                               f'daily_limit >= 1 AND daily_limit <= {ceiling}')


def upgrade() -> None:
    op.add_column('auto_applications', sa.Column('manual_at', sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE auto_applications SET manual_at = updated_at WHERE state = 'needs_manual'")
    _set_limit_ceiling(100)


def downgrade() -> None:
    op.execute('UPDATE auto_apply_settings SET daily_limit = 25 WHERE daily_limit > 25')
    _set_limit_ceiling(25)
    op.drop_column('auto_applications', 'manual_at')
