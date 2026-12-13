from __future__ import annotations

import logging
import os
import random
import re
import time
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, TimeoutError as DatabasePoolTimeout
from sqlalchemy.orm import Session, sessionmaker


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg:///hiring")


def create_runtime_engine(database_url: str):
    if not database_url.startswith(('postgresql:', 'postgresql+')):
        raise RuntimeError('DATABASE_URL must be a PostgreSQL URL, for example postgresql+psycopg://user@host/hiring')
    postgres_settings = {
        'lock_timeout': max(1, int(os.getenv('DB_LOCK_TIMEOUT_MS', '5000'))),
        'statement_timeout': max(1, int(os.getenv('DB_STATEMENT_TIMEOUT_MS', '120000'))),
        'idle_in_transaction_session_timeout': max(1, int(os.getenv('DB_IDLE_TRANSACTION_TIMEOUT_MS', '120000'))),
    }
    synchronous_commit = os.getenv('DB_SYNCHRONOUS_COMMIT', '').strip().lower()
    if synchronous_commit in {'on', 'off', 'local', 'remote_write', 'remote_apply'}:
        postgres_settings['synchronous_commit'] = synchronous_commit
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=max(1, int(os.getenv('DB_POOL_SIZE') or os.getenv('HIRING_DB_POOL_SIZE', '4'))),
        max_overflow=max(0, int(os.getenv('DB_MAX_OVERFLOW') or os.getenv('HIRING_DB_MAX_OVERFLOW', '2'))),
        pool_timeout=max(.1, float(os.getenv('DB_POOL_TIMEOUT_SECONDS', '10'))),
        pool_recycle=1800,
        connect_args={
            'connect_timeout': max(1, int(os.getenv('DB_CONNECT_TIMEOUT_SECONDS', '5'))),
            'application_name': (os.getenv('DB_APPLICATION_NAME') or 'radius')[:63],
            'options': ' '.join(f'-c {name}={value}' for name, value in postgres_settings.items()),
        },
    )


def dialect_insert(_session: Session | None = None):
    from sqlalchemy.dialects.postgresql import insert
    return insert


def is_transient_database_error(error: BaseException) -> bool:
    if isinstance(error, DatabasePoolTimeout):
        return True
    if not isinstance(error, DBAPIError):
        return False
    if error.connection_invalidated:
        return True
    code = getattr(error.orig, 'sqlstate', None) or getattr(error.orig, 'pgcode', None)
    if code:
        return code.startswith('08') or code in {
            '40001', '40P01', '55P03', '57014', '57P01', '57P02', '57P03', '53300',
        }
    return isinstance(error, OperationalError) and type(error.orig).__module__.startswith('psycopg')


LOG = logging.getLogger(__name__)


def log_worker_failure(logger: logging.Logger, message: str, error: BaseException) -> None:
    if is_transient_database_error(error):
        reason = str(getattr(error, 'orig', None) or error).strip().splitlines()[0]
        logger.warning("%s (database contention: %s)", message, reason)
    else:
        logger.error(message, exc_info=error)


def retry_transient(operation, *, action: str, attempts: int = 4, retry_on: tuple = ()):
    for attempt in range(attempts):
        try:
            return operation()
        except Exception as error:
            retryable = isinstance(error, retry_on) or is_transient_database_error(error)
            if not retryable or attempt + 1 == attempts:
                raise
            delay = min(2.0, 0.25 * (2 ** attempt)) + random.uniform(0, 0.15)
            LOG.warning("Contention while %s (%s); retrying in %.2fs (%s/%s)",
                        action, type(getattr(error, 'orig', error)).__name__, delay, attempt + 1, attempts)
            time.sleep(delay)


RUNTIME_COLUMNS = (
    "ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS form_automation BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS digest_interval_hours INTEGER NOT NULL DEFAULT 12",
    "ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS digest_last_sent_at TIMESTAMPTZ",
    "ALTER TABLE auto_apply_settings ADD COLUMN IF NOT EXISTS digest_last_attempt_at TIMESTAMPTZ",
    "ALTER TABLE job_search_snapshot_refreshes "
    "ADD COLUMN IF NOT EXISTS failure_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE job_search_snapshot_refreshes "
    "ADD COLUMN IF NOT EXISTS interactive BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE semantic_search_index_state "
    "ADD COLUMN IF NOT EXISTS backfill_cursor BIGINT NOT NULL DEFAULT 0",
)
RUNTIME_INDEXES = (
    ("ix_companies_lower_domain",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_companies_lower_domain ON companies (lower(domain))"),
    ("ix_job_analyses_source_hash",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_analyses_source_hash ON job_analyses (source_hash)"),
    ("ix_jobs_feed_description_md5",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_jobs_feed_description_md5 "
     "ON jobs (feed_id, md5(description)) WHERE description IS NOT NULL"),
)


def _ensure_concurrent_index(connection, name: str, create_sql: str) -> None:
    valid = connection.execute(text(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relname = :name AND n.nspname = current_schema()"
    ), {"name": name}).scalar()
    if valid is False:
        connection.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
    connection.execute(text(create_sql))


_RUNTIME_TABLE = re.compile(r"\b(?:ALTER TABLE|ON)\s+([a-z_][a-z0-9_]*)\b")


def _table_exists(connection, statement: str) -> bool:
    table = _RUNTIME_TABLE.search(statement)
    if table is None:
        return True
    return connection.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": table.group(1)}).scalar()


def ensure_runtime_schema(database_url: str) -> None:
    schema_engine = create_engine(database_url, isolation_level="AUTOCOMMIT")
    try:
        with schema_engine.connect() as connection:
            for statement in RUNTIME_COLUMNS:
                if _table_exists(connection, statement):
                    connection.execute(text(statement))
            for name, create_sql in RUNTIME_INDEXES:
                if _table_exists(connection, create_sql):
                    _ensure_concurrent_index(connection, name, create_sql)
    finally:
        schema_engine.dispose()


engine = create_runtime_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_session() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
