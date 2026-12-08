"""Partial indexes that keep discovery claims to a few pages on a large inventory."""
from alembic import op
import sqlalchemy as sa


revision = '0049_discovery_claim_indexes'
down_revision = '0048_analysis_raw_similarity'
branch_labels = None
depends_on = None


_CONCURRENT_INDEXES: tuple[tuple[str, str], ...] = (
    (
        # Oldest-due window for ranked rescans and the Germany campaign claim.
        # The predicate matches the window's filters and the lease is included,
        # so the window is an index-only scan: no random heap reads to discard
        # leased, parked or job-board rows on a slow disk.
        'ix_companies_discovery_due',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_companies_discovery_due '
        'ON companies (next_discovery_at ASC NULLS FIRST, crawl_priority DESC, id) '
        'INCLUDE (discovery_lease_until) '
        "WHERE website_url IS NOT NULL AND website_url <> '' AND crawl_paused IS false "
        "AND (category IS NULL OR category <> 'job_board_source')",
    ),
    (
        # Oldest-due window of missing-homepage searches, index-only.
        'ix_companies_homepage_resolution_due',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_companies_homepage_resolution_due '
        'ON companies (homepage_resolution_next_at, id) '
        'INCLUDE (homepage_resolution_attempts, homepage_resolution_lease_until) '
        'WHERE website_url IS NULL AND homepage_source_tags IS NOT NULL',
    ),
    (
        # "Does this company have an active campaign task?" without scanning the queue.
        'ix_discovery_job_companies_active_company',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_discovery_job_companies_active_company '
        "ON discovery_job_companies (company_id) WHERE status IN ('queued', 'running')",
    ),
    (
        # Keyset sweep over one campaign's queued tasks (parked companies).
        'ix_discovery_job_companies_queued',
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_discovery_job_companies_queued '
        "ON discovery_job_companies (discovery_job_id, id) WHERE status = 'queued'",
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
    # Concurrent builds keep companies and the campaign queue writable.
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        for index_name, create_sql in _CONCURRENT_INDEXES:
            _ensure_concurrent_index(bind, index_name, create_sql)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for index_name, _ in reversed(_CONCURRENT_INDEXES):
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {index_name}')
