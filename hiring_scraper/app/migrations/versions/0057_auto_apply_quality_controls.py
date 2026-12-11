"""Auto-apply approval queue and circuit-breaker pause state."""
from alembic import op

revision = '0057_auto_apply_quality_controls'
down_revision = '0056_autonomous_forms'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS require_approval BOOLEAN NOT NULL DEFAULT false')
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ')
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS pause_reason TEXT')
    op.execute('ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS pause_resumed_at TIMESTAMPTZ')

    op.execute('ALTER TABLE auto_applications DROP CONSTRAINT IF EXISTS ck_auto_applications_state')
    op.create_check_constraint(
        'ck_auto_applications_state',
        'auto_applications',
        "state IN ('queued', 'preparing', 'awaiting_approval', 'ready', 'sending', 'sent', "
        "'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain')",
    )
    op.execute('DROP INDEX IF EXISTS ix_auto_applications_active_work')
    op.execute(
        "CREATE INDEX ix_auto_applications_active_work ON auto_applications (state, next_attempt_at, id) "
        "WHERE state IN ('queued', 'preparing', 'awaiting_approval', 'ready', 'sending')"
    )


def downgrade() -> None:
    op.execute("UPDATE auto_applications SET state = 'needs_manual', reason = COALESCE(reason, 'approval_queue_disabled') "
               "WHERE state = 'awaiting_approval'")
    op.execute('ALTER TABLE auto_applications DROP CONSTRAINT IF EXISTS ck_auto_applications_state')
    op.create_check_constraint(
        'ck_auto_applications_state',
        'auto_applications',
        "state IN ('queued', 'preparing', 'ready', 'sending', 'sent', "
        "'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain')",
    )
    op.execute('DROP INDEX IF EXISTS ix_auto_applications_active_work')
    op.execute(
        "CREATE INDEX ix_auto_applications_active_work ON auto_applications (state, next_attempt_at, id) "
        "WHERE state IN ('queued', 'preparing', 'ready', 'sending')"
    )
    # Keep additive settings columns for rolling upgrades.
