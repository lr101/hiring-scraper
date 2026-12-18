"""Add targeted indexes for Journey, Explore, and analysis queue query performance."""
from alembic import op
import sqlalchemy as sa


revision = '0063_query_performance_indexes'
down_revision = '0062_application_motivations'
branch_labels = None
depends_on = None


_CONCURRENT_INDEXES: tuple[tuple[str, str], ...] = (
    (
        'ix_application_momentum_events_profile_type_date',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_momentum_events_profile_type_date '
        'ON application_momentum_events (profile_id, event_type, occurred_at DESC)',
    ),
    (
        'ix_job_analysis_queue_similarity_job',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_analysis_queue_similarity_job '
        'ON job_analysis_queue (similarity, job_id) WHERE similarity IS NOT NULL',
    ),
    (
        'ix_job_search_results_snapshot_discovered',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_search_results_snapshot_discovered '
        'ON job_search_results (snapshot_key, discovered_rank DESC, posted_rank DESC, title_sort, job_id)',
    ),
    (
        'ix_application_documents_stale',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_documents_stale '
        'ON application_documents (profile_id, job_id) WHERE stale_inputs IS TRUE',
    ),
    (
        'ix_auto_applications_profile_job_active',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_auto_applications_profile_job_active '
        "ON auto_applications (profile_id, job_id) WHERE state <> 'skipped' AND job_id IS NOT NULL",
    ),
    (
        'ix_application_emails_job_received',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_emails_job_received '
        'ON application_emails (job_id, received_at DESC, id DESC) WHERE job_id IS NOT NULL',
    ),
)


_SEARCH_RESULTS_INDEX = 'ix_job_search_results_snapshot_discovered'


def _index_state(bind: sa.Connection, index_name: str):
    return bind.execute(
        sa.text("""
            SELECT i.indisvalid
              FROM pg_class AS c
              JOIN pg_namespace AS n ON n.oid = c.relnamespace
              JOIN pg_index AS i ON i.indexrelid = c.oid
             WHERE n.nspname = current_schema()
               AND c.relname = :index_name
        """),
        {'index_name': index_name},
    ).first()


def _ensure_concurrent_index(bind: sa.Connection, index_name: str, create_sql: str) -> None:
    row = _index_state(bind, index_name)
    if row is not None and not row[0]:
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {index_name}')
    op.execute(create_sql)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        search_index = _index_state(bind, _SEARCH_RESULTS_INDEX)
        if search_index is None or not search_index[0]:
            if search_index is not None:
                op.execute(f'DROP INDEX IF EXISTS {_SEARCH_RESULTS_INDEX}')
            op.execute('TRUNCATE TABLE job_search_results, job_search_snapshots')
        for index_name, create_sql in _CONCURRENT_INDEXES:
            _ensure_concurrent_index(bind, index_name, create_sql)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for index_name, _ in reversed(_CONCURRENT_INDEXES):
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {index_name}')
