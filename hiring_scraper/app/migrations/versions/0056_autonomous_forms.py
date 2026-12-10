"""Opt-in autonomous website applications, daily ceiling of 25, and batched update digests."""
from alembic import op
import sqlalchemy as sa

revision = '0056_autonomous_forms'
down_revision = '0055_sheet_match_keys'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS form_automation BOOLEAN NOT NULL DEFAULT false')
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS digest_interval_hours INTEGER NOT NULL DEFAULT 12')
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS digest_last_sent_at TIMESTAMPTZ')
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS digest_last_attempt_at TIMESTAMPTZ')
    op.execute('UPDATE auto_apply_settings SET daily_limit = LEAST(daily_limit, 25) WHERE daily_limit > 25')
    op.execute('UPDATE auto_apply_settings SET digest_interval_hours = LEAST(GREATEST(digest_interval_hours, 1), 168)')
    op.drop_constraint('ck_auto_apply_settings_daily_limit', 'auto_apply_settings')
    op.create_check_constraint('ck_auto_apply_settings_daily_limit', 'auto_apply_settings',
                               'daily_limit >= 1 AND daily_limit <= 25')
    op.execute('ALTER TABLE auto_apply_settings DROP CONSTRAINT IF EXISTS ck_auto_apply_settings_digest_interval')
    op.create_check_constraint('ck_auto_apply_settings_digest_interval', 'auto_apply_settings',
                               'digest_interval_hours >= 1 AND digest_interval_hours <= 168')
    op.alter_column('auto_apply_settings', 'daily_limit', server_default=sa.text('25'))


def downgrade() -> None:
    op.execute('ALTER TABLE auto_apply_settings DROP CONSTRAINT IF EXISTS ck_auto_apply_settings_digest_interval')
    op.drop_constraint('ck_auto_apply_settings_daily_limit', 'auto_apply_settings')
    op.create_check_constraint('ck_auto_apply_settings_daily_limit', 'auto_apply_settings',
                               'daily_limit >= 1 AND daily_limit <= 100')
    op.alter_column('auto_apply_settings', 'daily_limit', server_default=sa.text('5'))
    # Keep the additive opt-in and digest columns for rolling upgrades, as with runtime schema columns.
