"""Bounded cleanup indexes and semantic refresh for reopened postings."""
from alembic import op
import sqlalchemy as sa


revision = '0051_cleanup_indexes'
down_revision = '0050_skip_repeated_writes'
branch_labels = None
depends_on = None


_CONCURRENT_INDEXES: tuple[tuple[str, str], ...] = (
    (
        # Closed postings eligible for job deletion and closed-job vector pruning.
        'ix_jobs_closed_cleanup',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_jobs_closed_cleanup '
        'ON jobs (closed_at, id) WHERE is_active IS FALSE AND closed_at IS NOT NULL',
    ),
    (
        'ix_job_application_deduplication_archive_job_id',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_application_deduplication_archive_job_id '
        'ON job_application_deduplication_archive (job_id)',
    ),
    (
        'ix_application_preparation_tasks_job_id',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_preparation_tasks_job_id '
        'ON application_preparation_tasks (job_id)',
    ),
    (
        'ix_application_document_preparation_tasks_job_id',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_document_preparation_tasks_job_id '
        'ON application_document_preparation_tasks (job_id)',
    ),
    (
        'ix_job_search_results_job_id',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_search_results_job_id '
        'ON job_search_results (job_id)',
    ),
    (
        'ix_job_search_snapshots_cleanup',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_search_snapshots_cleanup '
        'ON job_search_snapshots (is_prewarmed, created_at, key)',
    ),
    (
        # Finished feed scan history eligible for time-based pruning.
        'ix_scan_runs_finished_cleanup',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_scan_runs_finished_cleanup '
        "ON scan_runs (finished_at, id) WHERE status <> 'running' AND finished_at IS NOT NULL",
    ),
    (
        # Per-feed recent HTTP status history used by worker._feed_is_gone and cleanup retention.
        'ix_scan_runs_feed_http_id',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_scan_runs_feed_http_id '
        "ON scan_runs (feed_id, id) WHERE status <> 'running' AND http_status IS NOT NULL",
    ),
    (
        # Finished company discovery history eligible for time-based pruning.
        'ix_discovery_runs_finished_cleanup',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_discovery_runs_finished_cleanup '
        "ON discovery_runs (finished_at, id) WHERE status <> 'running' AND finished_at IS NOT NULL",
    ),
    (
        # Non-latest PDF render blobs older than retention.
        'ix_application_document_renders_created_at',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_document_renders_created_at '
        'ON application_document_renders (created_at, profile_id, job_id, kind, version, template)',
    ),
    (
        # Superseded AI-only document versions older than retention.
        'ix_application_documents_ai_created_at',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_application_documents_ai_created_at '
        "ON application_documents (created_at, profile_id, job_id, kind, version) WHERE origin = 'ai'",
    ),
    (
        # Finished preparation tasks eligible for bounded pruning.
        'ix_app_prep_tasks_finished_cleanup',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_app_prep_tasks_finished_cleanup '
        "ON application_document_preparation_tasks (updated_at, profile_id, job_id) "
        "WHERE state NOT IN ('running', 'cancelling') "
        "AND NOT COALESCE(jsonb_typeof(record::jsonb->'held') = 'object' "
        "AND record::jsonb->'held' <> '{}'::jsonb, false)",
    ),
    (
        # Failed render tasks eligible for bounded pruning.
        'ix_app_render_tasks_failed_cleanup',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_app_render_tasks_failed_cleanup '
        "ON application_render_tasks (updated_at, profile_id, job_id, kind, version, template) "
        "WHERE state = 'failed'",
    ),
)


def _ensure_concurrent_index(bind: sa.Connection, index_name: str, create_sql: str) -> None:
    """Create an index concurrently, rebuilding it if a prior run left it INVALID."""
    row = bind.execute(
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
    if row is not None and not row[0]:
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {index_name}')
    op.execute(create_sql)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    with op.get_context().autocommit_block():
        autocommit_bind = op.get_bind()
        for index_name, create_sql in _CONCURRENT_INDEXES:
            _ensure_concurrent_index(autocommit_bind, index_name, create_sql)

    # A posting can reopen without changing any of the embedding inputs in
    # 0050's update trigger. Restore a pruned vector through the normal queue.
    op.execute("""
        CREATE FUNCTION queue_missing_reopened_job_vector() RETURNS trigger AS $$
        BEGIN
            INSERT INTO semantic_search_refreshes (entity_type, entity_id, queued_at)
            SELECT 'job', NEW.id, clock_timestamp()
            WHERE NOT EXISTS (
                SELECT 1 FROM semantic_search_documents
                 WHERE entity_type = 'job' AND entity_id = NEW.id
            )
            ON CONFLICT (entity_type, entity_id) DO NOTHING;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER jobs_semantic_refresh_reopen
        AFTER UPDATE OF is_active ON jobs
        FOR EACH ROW
        WHEN (OLD.is_active IS FALSE AND NEW.is_active IS TRUE)
        EXECUTE FUNCTION queue_missing_reopened_job_vector()
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    op.execute('DROP TRIGGER IF EXISTS jobs_semantic_refresh_reopen ON jobs')
    op.execute('DROP FUNCTION IF EXISTS queue_missing_reopened_job_vector()')
    with op.get_context().autocommit_block():
        for index_name, _ in reversed(_CONCURRENT_INDEXES):
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {index_name}')
