"""Skip repeated job/match/semantic writes, set jobs fillfactor, drop dead title btree."""
from collections.abc import Callable
from time import sleep

from alembic import op
import sqlalchemy as sa


revision = '0050_skip_repeated_writes'
down_revision = '0049_discovery_claim_indexes'
branch_labels = None
depends_on = None


def _run_short_ddl(apply: Callable[[], None]) -> None:
    bind = op.get_bind()
    attempts = 5
    for attempt in range(attempts):
        try:
            with bind.begin_nested():
                op.execute("SET LOCAL lock_timeout = '2s'")
                apply()
            return
        except sa.exc.DBAPIError as error:
            if getattr(error.orig, 'sqlstate', None) != '55P03':
                raise
            if attempt == attempts - 1:
                raise RuntimeError(
                    f'0050 skip-repeated-writes DDL could not acquire its locks after {attempts} attempts'
                ) from error
            sleep(0.25 * 2 ** attempt)


def _apply_ddl() -> None:
    inspector = sa.inspect(op.get_bind())
    job_columns = {column['name'] for column in inspector.get_columns('jobs')}
    if 'source_content_hash' not in job_columns:
        op.add_column('jobs', sa.Column('source_content_hash', sa.String(length=64), nullable=True))
    match_columns = {column['name'] for column in inspector.get_columns('profile_job_matches')}
    if 'match_input_hash' not in match_columns:
        op.add_column('profile_job_matches', sa.Column('match_input_hash', sa.String(length=64), nullable=True))

    # Leave headroom on new heap pages so occasional last_seen_at/status updates can be HOT.
    op.execute('ALTER TABLE jobs SET (fillfactor = 85)')

    # Keep the original queue functions, which remove stale vectors before
    # enqueueing their replacements. Only updates to embedded fields need them.
    op.execute('DROP TRIGGER IF EXISTS companies_semantic_refresh_update ON companies')
    op.execute("""
        CREATE TRIGGER companies_semantic_refresh_update
        AFTER UPDATE OF name, domain, category, state, location_label ON companies
        FOR EACH ROW
        WHEN (
            (OLD.name, OLD.domain, OLD.category, OLD.state, OLD.location_label)
            IS DISTINCT FROM
            (NEW.name, NEW.domain, NEW.category, NEW.state, NEW.location_label)
        )
        EXECUTE FUNCTION queue_company_semantic_refresh()
    """)
    op.execute('DROP TRIGGER IF EXISTS jobs_semantic_refresh_update ON jobs')
    op.execute("""
        CREATE TRIGGER jobs_semantic_refresh_update
        AFTER UPDATE OF title, description, location_text, work_arrangement,
            employment_type, schedule, department, seniority ON jobs
        FOR EACH ROW
        WHEN (
            (OLD.title, OLD.description, OLD.location_text, OLD.work_arrangement,
             OLD.employment_type, OLD.schedule, OLD.department, OLD.seniority)
            IS DISTINCT FROM
            (NEW.title, NEW.description, NEW.location_text, NEW.work_arrangement,
             NEW.employment_type, NEW.schedule, NEW.department, NEW.seniority)
        )
        EXECUTE FUNCTION queue_job_semantic_refresh()
    """)


def _remove_ddl() -> None:
    # Restore the original unguarded update triggers.
    op.execute('DROP TRIGGER IF EXISTS companies_semantic_refresh_update ON companies')
    op.execute("""
        CREATE TRIGGER companies_semantic_refresh_update
        AFTER UPDATE OF name, domain, category, state, location_label ON companies
        FOR EACH ROW EXECUTE FUNCTION queue_company_semantic_refresh()
    """)
    op.execute('DROP TRIGGER IF EXISTS jobs_semantic_refresh_update ON jobs')
    op.execute("""
        CREATE TRIGGER jobs_semantic_refresh_update
        AFTER UPDATE OF title, description, location_text, is_remote, work_arrangement,
            employment_type, schedule, department, seniority ON jobs
        FOR EACH ROW EXECUTE FUNCTION queue_job_semantic_refresh()
    """)

    op.execute('ALTER TABLE jobs RESET (fillfactor)')

    inspector = sa.inspect(op.get_bind())
    match_columns = {column['name'] for column in inspector.get_columns('profile_job_matches')}
    if 'match_input_hash' in match_columns:
        op.drop_column('profile_job_matches', 'match_input_hash')
    job_columns = {column['name'] for column in inspector.get_columns('jobs')}
    if 'source_content_hash' in job_columns:
        op.drop_column('jobs', 'source_content_hash')


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    _run_short_ddl(_apply_ddl)
    with op.get_context().autocommit_block():
        op.execute('DROP INDEX CONCURRENTLY IF EXISTS ix_jobs_title')


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    with op.get_context().autocommit_block():
        valid = bind.scalar(sa.text("""
            SELECT i.indisvalid
              FROM pg_class AS c
              JOIN pg_namespace AS n ON n.oid = c.relnamespace
              JOIN pg_index AS i ON i.indexrelid = c.oid
             WHERE n.nspname = current_schema()
               AND c.relname = 'ix_jobs_title'
        """))
        if valid is False:
            op.execute('DROP INDEX CONCURRENTLY IF EXISTS ix_jobs_title')
        op.execute('CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_jobs_title ON jobs (title)')
    _run_short_ddl(_remove_ddl)
