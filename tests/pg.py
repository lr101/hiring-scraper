from __future__ import annotations

import os
import re
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

URL = os.environ.get('TEST_POSTGRES_URL', '')
os.environ.setdefault('RADIUS_STRICT_SOURCE_CHANGES', '1')
_lock = threading.Lock()
_tables: list[str] | None = None
_KEEP = {'alembic_version', 'spatial_ref_sys'}


def url() -> str:
    if not URL or not URL.startswith(('postgresql:', 'postgresql+')):
        raise RuntimeError(
            'Database tests need a disposable PostgreSQL database in TEST_POSTGRES_URL '
            '(and DATABASE_URL set to the same value). Run them with '
            'scripts/dev/postgres-sandbox.sh or scripts/ci/postgres-local.sh.')
    if os.environ.get('DATABASE_URL') != URL:
        raise RuntimeError('Set DATABASE_URL to the same disposable database as TEST_POSTGRES_URL.')
    if not re.fullmatch(r'(hiring|radius)_test\w*', make_url(URL).database or ''):
        raise RuntimeError('TEST_POSTGRES_URL must name a disposable hiring_test*/radius_test* database.')
    return URL


def _prepare() -> list[str]:
    global _tables
    with _lock:
        if _tables is not None:
            return _tables
        from alembic import command
        from alembic.config import Config

        admin = create_engine(url(), isolation_level='AUTOCOMMIT')
        try:
            with admin.connect() as connection:
                connection.execute(text(
                    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hiring_app') "
                    "THEN CREATE ROLE hiring_app NOLOGIN; END IF; END $$"))
            config = Config()
            config.set_main_option('script_location', 'hiring_scraper/app/migrations')
            config.set_main_option('sqlalchemy.url', url())
            command.upgrade(config, 'head')
            _deployment_schema_steps(url())
            with admin.connect() as connection:
                _tables = [name for name in connection.execute(text(
                    "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")).scalars()
                    if name not in _KEEP]
        finally:
            admin.dispose()
        return _tables


def _deployment_schema_steps(database_url: str) -> None:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / 'docker' / 'entrypoint.py'
    spec = importlib.util.spec_from_file_location('radius_entrypoint_for_tests', path)
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)
    entrypoint.ensure_rollback_safe_schema(database_url)


def wait_for_blocker(connection, blocker_pid: int, *, timeout: float = 3) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if connection.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_locks
                 WHERE NOT granted AND :pid = ANY(pg_blocking_pids(pid))
            )
        """), {'pid': blocker_pid}):
            return
        time.sleep(0.01)
    raise AssertionError(f'No transaction waited for PostgreSQL backend {blocker_pid}')


def reset() -> None:
    tables = _prepare()
    admin = create_engine(url(), isolation_level='AUTOCOMMIT')
    try:
        with admin.connect() as connection:
            connection.execute(text(
                'SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                'WHERE datname = current_database() AND pid <> pg_backend_pid()'))
            connection.execute(text('SET lock_timeout = 10000'))
            connection.execute(text('TRUNCATE ' + ', '.join(f'"{name}"' for name in tables)
                                    + ' RESTART IDENTITY CASCADE'))
    finally:
        admin.dispose()


_DEFAULT_OPTIONS = '-c lock_timeout=20000 -c statement_timeout=120000'


def _with_default_timeouts(options: dict) -> dict:
    connect_args = dict(options.pop('connect_args', {}))
    connect_args['options'] = f"{_DEFAULT_OPTIONS} {connect_args.get('options', '')}".strip()
    return {**options, 'connect_args': connect_args}


def engine(test, **options) -> Engine:
    reset()
    created = create_engine(url(), **_with_default_timeouts(options))
    test.addCleanup(created.dispose)
    return created


def isolated_engine(test, **options) -> Engine:
    from uuid import uuid4

    _prepare()
    schema = 'isolated_' + uuid4().hex
    admin = create_engine(url(), isolation_level='AUTOCOMMIT')
    with admin.connect() as connection:
        connection.execute(text(f'CREATE SCHEMA {schema}'))
    connect_args = dict(options.pop('connect_args', {}))
    connect_args['options'] = f'{_DEFAULT_OPTIONS} -c search_path={schema}'
    created = create_engine(url(), connect_args=connect_args, **options)

    def cleanup():
        created.dispose()
        with admin.connect() as connection:
            connection.execute(text(
                'SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                'WHERE datname = current_database() AND pid <> pg_backend_pid()'))
            connection.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin.dispose()

    test.addCleanup(cleanup)
    return created


def create_isolated_schema(bound: Engine, *, exclude=()) -> None:
    from hiring_scraper.app.models import Base

    skip = {'semantic_search_documents', *exclude}
    Base.metadata.create_all(bound, tables=[table for table in Base.metadata.sorted_tables
                                            if table.name not in skip])


def session(test, **options) -> Session:
    bound = engine(test, **options)
    opened = Session(bound)
    test.addCleanup(opened.close)
    return opened


def factory(test, **options) -> sessionmaker:
    return sessionmaker(engine(test, **options), autoflush=False, expire_on_commit=False)


def server_url() -> str:
    reset()
    return url()


@contextmanager
def patched_session_local(bound: Engine):
    import sys
    from contextlib import ExitStack
    from unittest.mock import patch

    factory_ = sessionmaker(bind=bound, autoflush=False, expire_on_commit=False)
    with ExitStack() as stack:
        for module in list(sys.modules.values()):
            name = getattr(module, '__name__', '') or ''
            if not name.startswith('hiring_scraper.'):
                continue
            if hasattr(module, 'SessionLocal'):
                stack.enter_context(patch.object(module, 'SessionLocal', factory_))
            if isinstance(getattr(module, 'engine', None), Engine):
                stack.enter_context(patch.object(module, 'engine', bound))
        yield factory_


def run_workers(bound: Engine, *, matching: bool = True, search: bool = True, max_rounds: int = 60) -> None:
    from unittest.mock import patch

    from hiring_scraper.app import job_analysis_worker, job_search, search_snapshots  # noqa: F401
    from tests.model_outputs import run_analysis_worker

    with patched_session_local(bound), patch.object(search_snapshots, '_SEARCH_SNAPSHOT_REFRESH_DELAY_SECONDS', 0):
        for _ in range(max_rounds):
            worked = False
            if matching:
                worked = run_analysis_worker() or worked
                for step in (job_search.refresh_profile_match_indexes_once,
                             job_search.refresh_dirty_job_matches_once):
                    try:
                        worked = bool(step()) or worked
                    except job_search.ProfileIndexChanged:
                        worked = True
            if search:
                worked = bool(search_snapshots.backfill_job_location_scopes_once()) or worked
                worked = bool(search_snapshots.process_search_snapshot_refresh_once()) or worked
            if not worked:
                return
    raise AssertionError('Background work did not settle')


def settled(bound: Engine, read, session: Session | None = None, *, matching: bool = True, search: bool = True):
    read()
    if session is not None:
        session.commit()
    run_workers(bound, matching=matching, search=search)
    if session is not None:
        session.expire_all()
    return read()


def list_jobs(bound: Engine, *args, **kwargs):
    from hiring_scraper.app import api

    return settled(bound, lambda: api.list_jobs(*args, **kwargs), kwargs.get('session'), matching=False)


def list_applications(bound: Engine, *args, **kwargs):
    from hiring_scraper.app import api

    return settled(bound, lambda: api.list_applications(*args, **kwargs), kwargs.get('session'), search=False)


def with_options(base: str, **settings) -> str:
    parts = urlsplit(base)
    query = dict(parse_qsl(parts.query))
    query['options'] = ' '.join(f'-c {key}={value}' for key, value in settings.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


__all__ = ['URL', 'list_applications', 'list_jobs', 'run_workers', 'settled', 'create_isolated_schema', 'engine', 'factory', 'isolated_engine', 'patched_session_local', 'reset', 'server_url', 'session',
           'url', 'with_options', 'make_url']
