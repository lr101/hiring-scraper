"""Auto-apply settings, manual-application sheet rows, send ledger, inbox state, and application emails."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '0054_auto_apply'
down_revision = '0053_single_profile'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'auto_apply_settings',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('mode', sa.String(16), nullable=False, server_default=sa.text("'dry_run'")),
        sa.Column('min_score', sa.Integer(), nullable=False, server_default=sa.text('60')),
        sa.Column('manual_score', sa.Integer(), nullable=False, server_default=sa.text('85')),
        sa.Column('daily_limit', sa.Integer(), nullable=False, server_default=sa.text('5')),
        sa.Column('channels', postgresql.JSONB(), nullable=False,
                  server_default=sa.text("""'["email", "form"]'::jsonb""")),
        sa.Column('sheet_url', sa.Text(), nullable=True),
        sa.Column('sheet_imported_url', sa.Text(), nullable=True),
        sa.Column('sheet_generation', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('sheet_interval_minutes', sa.Integer(), nullable=False, server_default=sa.text('30')),
        sa.Column('sheet_last_import_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sheet_last_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sheet_last_error', sa.Text(), nullable=True),
        sa.Column('sheet_row_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('planner_cursor_score', sa.Integer(), nullable=True),
        sa.Column('planner_cursor_job_id', sa.Integer(), nullable=True),
        sa.Column('inbox_enabled', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('settings_version', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint('id = 1', name='ck_auto_apply_settings_singleton'),
        sa.CheckConstraint("mode IN ('dry_run', 'live')", name='ck_auto_apply_settings_mode'),
        sa.CheckConstraint('min_score >= 0 AND min_score <= 100', name='ck_auto_apply_settings_min_score'),
        sa.CheckConstraint('manual_score >= 0 AND manual_score <= 100 AND manual_score >= min_score',
                           name='ck_auto_apply_settings_manual_score'),
        sa.CheckConstraint('daily_limit >= 1 AND daily_limit <= 100', name='ck_auto_apply_settings_daily_limit'),
        sa.CheckConstraint('sheet_interval_minutes >= 5 AND sheet_interval_minutes <= 1440',
                           name='ck_auto_apply_settings_sheet_interval'),
    )

    op.create_table(
        'external_applications',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('row_key', sa.String(64), nullable=False, unique=True),
        sa.Column('title', sa.String(500), nullable=False),
        sa.Column('title_key', sa.Text(), nullable=True),
        sa.Column('company', sa.String(500), nullable=False),
        sa.Column('company_keys', postgresql.ARRAY(sa.Text()), nullable=False,
                  server_default=sa.text("'{}'::text[]")),
        sa.Column('location', sa.String(500), nullable=True),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('raw_status', sa.String(120), nullable=True),
        sa.Column('event_date', sa.Date(), nullable=True),
        sa.Column('link', sa.Text(), nullable=True),
        sa.Column('normalized_url', sa.Text(), nullable=True),
        sa.Column('url_key', sa.Text(), nullable=True),
        sa.Column('source_url', sa.Text(), nullable=True),
        sa.Column('generation', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('matched_job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint("status IN ('planned', 'applied', 'interview', 'rejected', 'accepted', 'closed')",
                           name='ck_external_applications_status'),
    )
    op.create_index('ix_external_applications_status', 'external_applications', ['status'])
    op.create_index('ix_external_applications_url_key', 'external_applications', ['url_key'])
    op.create_index('ix_external_applications_matched_job_id', 'external_applications', ['matched_job_id'])
    op.create_index('ix_external_applications_company_keys', 'external_applications', ['company_keys'],
                    postgresql_using='gin')

    op.create_table(
        'auto_applications',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('profile_id', sa.Integer(), sa.ForeignKey('user_profiles.id', ondelete='CASCADE'), nullable=False),
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True),
        sa.Column('vacancy_key', sa.String(128), nullable=False),
        sa.Column('company_keys', postgresql.ARRAY(sa.Text()), nullable=False,
                  server_default=sa.text("'{}'::text[]")),
        sa.Column('channel', sa.String(16), nullable=False),
        sa.Column('target', sa.Text(), nullable=False),
        sa.Column('mode', sa.String(16), nullable=False),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('claim_token', postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column('sending_started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('send_attempted', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('rearmed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('planned_score', sa.Integer(), nullable=True),
        sa.Column('planned_content_hash', sa.String(64), nullable=True),
        sa.Column('settings_version', sa.Integer(), nullable=True),
        sa.Column('message_id', sa.String(512), nullable=True),
        sa.Column('documents', postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column('log', postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('notified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('notify_skipped', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('notify_attempts', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('notify_next_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('notify_claim_token', postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column('notify_claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("channel IN ('email', 'form')", name='ck_auto_applications_channel'),
        sa.CheckConstraint("mode IN ('dry_run', 'live')", name='ck_auto_applications_mode'),
        sa.CheckConstraint(
            "state IN ('queued', 'preparing', 'ready', 'sending', 'sent', "
            "'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain')",
            name='ck_auto_applications_state',
        ),
        sa.CheckConstraint('notify_attempts >= 0', name='ck_auto_applications_notify_attempts'),
    )
    op.create_index('ix_auto_applications_job_id', 'auto_applications', ['job_id'])
    op.create_index(
        'uq_auto_applications_live_vacancy',
        'auto_applications',
        ['profile_id', 'vacancy_key'],
        unique=True,
        postgresql_where=sa.text("mode = 'live' AND (state <> 'skipped' OR send_attempted)"),
    )
    op.create_index(
        'ix_auto_applications_active_work',
        'auto_applications',
        ['state', 'next_attempt_at', 'id'],
        postgresql_where=sa.text("state IN ('queued', 'preparing', 'ready', 'sending')"),
    )
    op.create_index(
        'ix_auto_applications_profile_created',
        'auto_applications',
        ['profile_id', sa.text('created_at DESC'), sa.text('id DESC')],
    )
    op.create_index(
        'ix_auto_applications_live_sent',
        'auto_applications',
        ['profile_id', 'sent_at'],
        postgresql_where=sa.text("mode = 'live' AND channel = 'email' AND send_attempted"),
    )
    op.create_index('ix_auto_applications_vacancy_mode', 'auto_applications', ['profile_id', 'vacancy_key', 'mode'])
    op.create_index('ix_auto_applications_company_keys', 'auto_applications', ['company_keys'],
                    postgresql_using='gin')
    op.create_index(
        'ix_auto_applications_form_ready_notify',
        'auto_applications',
        ['notify_next_attempt_at', 'id'],
        postgresql_where=sa.text(
            "state = 'needs_manual' AND reason = 'form_ready' AND notified_at IS NULL AND notify_attempts < 5"
        ),
    )

    op.create_table(
        'auto_apply_send_receipts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('job_id', sa.Integer(), nullable=False, unique=True),
        sa.Column('vacancy_key', sa.String(128), nullable=False),
        sa.Column('company_key', sa.Text(), nullable=True),
        sa.Column('channel', sa.String(16), nullable=False),
        sa.Column('first_attempt_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('claim_token', postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column('auto_application_id', sa.Integer(),
                  sa.ForeignKey('auto_applications.id', ondelete='SET NULL'), nullable=True),
        sa.CheckConstraint("channel IN ('email', 'form')", name='ck_auto_apply_send_receipts_channel'),
    )
    op.create_index(
        'ix_auto_apply_send_receipts_auto_application_id',
        'auto_apply_send_receipts',
        ['auto_application_id'],
    )
    op.create_index(
        'ix_auto_apply_send_receipts_claim_token',
        'auto_apply_send_receipts',
        ['claim_token'],
    )

    op.create_table(
        'auto_apply_notifications',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('message_id', sa.String(512), nullable=False, unique=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('row_count', sa.Integer(), nullable=False),
        sa.CheckConstraint('row_count >= 1', name='ck_auto_apply_notifications_row_count'),
    )

    op.create_table(
        'auto_apply_notified_jobs',
        sa.Column('job_id', sa.Integer(), primary_key=True),
        sa.Column('claim_token', postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('reserved_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint("state IN ('reserved', 'notified')", name='ck_auto_apply_notified_jobs_state'),
    )
    op.create_index(
        'ix_auto_apply_notified_jobs_claim_token',
        'auto_apply_notified_jobs',
        ['claim_token'],
    )

    op.create_table(
        'auto_apply_inbox_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        # Round 28: the IMAP account the cursor belongs to (a hash, never the username).
        sa.Column('account_id', sa.String(32), nullable=True),
        sa.Column('folder', sa.String(255), nullable=False, server_default=sa.text("'INBOX'")),
        sa.Column('uidvalidity', sa.BigInteger(), nullable=True),
        sa.Column('last_uid', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        # Round 26: rescan boundary after a mailbox generation change (NULL when no rescan is pending).
        sa.Column('rescan_boundary_uid', sa.BigInteger(), nullable=True),
        # Round 27: SEARCH SINCE date of a pending rescan or initial scan (NULL once it is done).
        sa.Column('rescan_since', sa.Date(), nullable=True),
        # Round 28: the pending boundary belongs to the account's first scan (no merge, not review-only).
        sa.Column('initial_scan', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('last_poll_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint('id = 1', name='ck_auto_apply_inbox_state_singleton'),
        sa.CheckConstraint('last_uid >= 0', name='ck_auto_apply_inbox_state_last_uid'),
    )

    op.create_table(
        'application_emails',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('account_id', sa.String(32), nullable=True),
        sa.Column('folder', sa.String(255), nullable=True),
        sa.Column('uidvalidity', sa.BigInteger(), nullable=True),
        sa.Column('uid', sa.BigInteger(), nullable=True),
        sa.Column('raw_sha256', sa.String(64), nullable=True),
        sa.Column('message_id', sa.String(512), nullable=False),
        sa.Column('in_reply_to', sa.String(512), nullable=True),
        sa.Column('references', postgresql.ARRAY(sa.Text()), nullable=False,
                  server_default=sa.text("'{}'::text[]")),
        sa.Column('from_address', sa.String(320), nullable=False),
        sa.Column('from_domain', sa.String(255), nullable=False),
        sa.Column('subject', sa.String(500), nullable=False, server_default=sa.text("''")),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('snippet', sa.String(600), nullable=False, server_default=sa.text("''")),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('confidence', sa.Float(), nullable=False),
        sa.Column('match_strength', sa.String(16), nullable=False, server_default=sa.text("'none'")),
        sa.Column('needs_review_reason', sa.String(64), nullable=True),
        sa.Column('auto_application_id', sa.Integer(),
                  sa.ForeignKey('auto_applications.id', ondelete='SET NULL'), nullable=True),
        sa.Column('job_id', sa.Integer(),
                  sa.ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True),
        sa.Column('external_application_id', sa.Integer(),
                  sa.ForeignKey('external_applications.id', ondelete='SET NULL'), nullable=True),
        sa.Column('applied', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('previous_stage', sa.String(32), nullable=True),
        sa.Column('effect_record', postgresql.JSONB(), nullable=True),
        sa.Column('focus_suppressed', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('ignored', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('resolved_by', sa.String(16), nullable=False, server_default=sa.text("'auto'")),
        sa.Column('model_status', sa.String(16), nullable=True),
        sa.Column('model_attempts', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('model_next_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('model_kind', sa.String(24), nullable=True),
        sa.Column('model_confidence', sa.Float(), nullable=True),
        sa.Column('evidence_quote', sa.String(300), nullable=True),
        sa.Column('model_quote_invalid', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('no_effect_reason', sa.String(32), nullable=True),
        sa.Column('dsn_original_message_id', sa.String(512), nullable=True),
        sa.Column('dsn_failed_recipients', postgresql.ARRAY(sa.Text()), nullable=False,
                  server_default=sa.text("'{}'::text[]")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint(
            "kind IN ('acknowledgement', 'rejection', 'interview', 'offer', 'request', "
            "'bounce', 'delivery_delay', 'unparseable', 'too_large', 'size_unknown', 'other')",
            name='ck_application_emails_kind',
        ),
        sa.CheckConstraint(
            "model_status IS NULL OR model_status IN ('pending', 'confirmed', 'disagreed', 'unavailable')",
            name='ck_application_emails_model_status',
        ),
        sa.CheckConstraint(
            'model_confidence IS NULL OR (model_confidence >= 0.0 AND model_confidence <= 1.0)',
            name='ck_application_emails_model_confidence',
        ),
        sa.CheckConstraint('confidence >= 0.0 AND confidence <= 1.0', name='ck_application_emails_confidence'),
        sa.CheckConstraint("resolved_by IN ('auto', 'user')", name='ck_application_emails_resolved_by'),
        sa.CheckConstraint("match_strength IN ('strong', 'weak', 'user', 'none')",
                           name='ck_application_emails_match_strength'),
    )
    op.create_index('ix_application_emails_message_id', 'application_emails', ['message_id'])
    # NULLS NOT DISTINCT: a delivery without UIDVALIDITY still has one row per (folder, uid) (G5).
    # Round 28: the delivery key is scoped to the IMAP account.
    op.create_index(
        'uq_application_emails_delivery',
        'application_emails',
        ['account_id', 'folder', 'uidvalidity', 'uid'],
        unique=True,
        postgresql_nulls_not_distinct=True,
        postgresql_where=sa.text('folder IS NOT NULL AND uid IS NOT NULL'),
    )
    op.create_index(
        'ix_application_emails_model_pending',
        'application_emails',
        ['model_next_attempt_at', 'id'],
        postgresql_where=sa.text("model_status = 'pending'"),
    )
    # Round 25: looks up a stored message by its full raw digest after a mailbox generation change.
    op.create_index(
        'ix_application_emails_raw_sha256',
        'application_emails',
        ['raw_sha256'],
        postgresql_where=sa.text('raw_sha256 IS NOT NULL'),
    )
    op.create_index(
        'ix_application_emails_received_at',
        'application_emails',
        [sa.text('received_at DESC'), sa.text('id DESC')],
    )
    op.create_index('ix_application_emails_auto_application_id', 'application_emails', ['auto_application_id'])
    op.create_index('ix_application_emails_job_id', 'application_emails', ['job_id'])
    op.create_index('ix_application_emails_external_application_id', 'application_emails', ['external_application_id'])
    op.create_index(
        'ix_application_emails_active_kind',
        'application_emails',
        ['kind', sa.text('received_at DESC'), sa.text('id DESC')],
        postgresql_where=sa.text('ignored = false'),
    )
    op.create_index(
        'ix_application_emails_snippet_cleanup',
        'application_emails',
        ['received_at', 'id'],
        postgresql_where=sa.text("snippet <> ''"),
    )

    op.alter_column(
        'application_momentum_events',
        'job_id',
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.add_column(
        'application_momentum_events',
        sa.Column('source', sa.String(24), nullable=False, server_default=sa.text("'radius'")),
    )
    op.add_column(
        'application_momentum_events',
        sa.Column('sheet_row_key', sa.String(64), nullable=True),
    )
    op.create_check_constraint(
        'ck_application_momentum_source',
        'application_momentum_events',
        "source IN ('radius', 'sheet')",
    )
    op.create_check_constraint(
        'ck_application_momentum_target',
        'application_momentum_events',
        'job_id IS NOT NULL OR sheet_row_key IS NOT NULL',
    )
    op.create_index(
        'uq_application_momentum_sheet_row',
        'application_momentum_events',
        ['profile_id', 'event_type', 'sheet_row_key'],
        unique=True,
        postgresql_where=sa.text('sheet_row_key IS NOT NULL'),
    )

    op.execute("""
        CREATE OR REPLACE FUNCTION disable_auto_apply_on_profile_delete() RETURNS trigger AS $$
        BEGIN
            UPDATE auto_apply_settings
               SET enabled = false,
                   mode = 'dry_run',
                   updated_at = now()
             WHERE id = 1;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute('DROP TRIGGER IF EXISTS user_profiles_disable_auto_apply ON user_profiles')
    op.execute("""
        CREATE TRIGGER user_profiles_disable_auto_apply
        AFTER DELETE ON user_profiles
        FOR EACH ROW EXECUTE FUNCTION disable_auto_apply_on_profile_delete()
    """)

    op.execute(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON '
        'auto_apply_settings, external_applications, auto_applications, auto_apply_send_receipts, '
        'auto_apply_notifications, auto_apply_notified_jobs, auto_apply_inbox_state, '
        'application_emails TO hiring_app'
    )
    op.execute(
        'GRANT USAGE, SELECT ON SEQUENCE '
        'external_applications_id_seq, auto_applications_id_seq, auto_apply_send_receipts_id_seq, '
        'auto_apply_notifications_id_seq, application_emails_id_seq TO hiring_app'
    )


def downgrade() -> None:
    op.execute('DROP TRIGGER IF EXISTS user_profiles_disable_auto_apply ON user_profiles')
    op.execute('DROP FUNCTION IF EXISTS disable_auto_apply_on_profile_delete()')

    op.drop_index('uq_application_momentum_sheet_row', table_name='application_momentum_events')
    op.drop_constraint('ck_application_momentum_target', 'application_momentum_events', type_='check')
    op.drop_constraint('ck_application_momentum_source', 'application_momentum_events', type_='check')
    op.execute('DELETE FROM application_momentum_events WHERE job_id IS NULL')
    op.drop_column('application_momentum_events', 'sheet_row_key')
    op.drop_column('application_momentum_events', 'source')
    op.alter_column(
        'application_momentum_events',
        'job_id',
        existing_type=sa.Integer(),
        nullable=False,
    )

    op.drop_table('application_emails')
    op.drop_table('auto_apply_inbox_state')
    op.drop_table('auto_apply_notified_jobs')
    op.drop_table('auto_apply_notifications')
    op.drop_table('auto_apply_send_receipts')
    op.drop_table('auto_applications')
    op.drop_table('external_applications')
    op.drop_table('auto_apply_settings')
