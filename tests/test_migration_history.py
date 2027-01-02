import os
from pathlib import Path
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import sessionmaker

from tests import pg


class HistoricalUpgradeTests(unittest.TestCase):
    def setUp(self):
        base = make_url(pg.url())
        self.name = f'{base.database}_history_{uuid4().hex[:8]}'
        self.admin = create_engine(base.set(database='postgres'), isolation_level='AUTOCOMMIT')
        with self.admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{self.name}" TEMPLATE template0'))
        self.addCleanup(self.drop)
        self.target = base.set(database=self.name).render_as_string(hide_password=False)
        self.config = Config()
        self.config.set_main_option('script_location', 'hiring_scraper/app/migrations')
        self.config.set_main_option('sqlalchemy.url', self.target)

    def drop(self):
        with self.admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)'))
        self.admin.dispose()

    def test_populated_profile_upgrades_through_deduplication_to_head(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0032_profile_photo')
            engine = create_engine(self.target)
            try:
                with engine.begin() as connection:
                    connection.execute(text(
                        "INSERT INTO user_profiles (name, preferences, created_at, updated_at) "
                        "VALUES ('Historical', '{}', now(), now())"))
                command.upgrade(self.config, 'head')
                with engine.connect() as connection:
                    self.assertEqual(connection.execute(text(
                        'SELECT name, source_version FROM user_profiles')).one(), ('Historical', 0))
            finally:
                engine.dispose()

    def test_migration_0043_invalidates_legacy_ai_matches_and_preserves_user_stages(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0042_profile_match_explanation')
            engine = create_engine(self.target)
            try:
                with engine.begin() as connection:
                    profile_id = connection.execute(text(
                        "INSERT INTO user_profiles (name, preferences, match_index_version, "
                        "presentation_refresh_pending, created_at, updated_at) "
                        "VALUES ('Migrating', '{}', 'legacy-ai-v1', TRUE, now(), now()) RETURNING id"
                    )).scalar_one()
                    company_id = connection.execute(text(
                        "INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count) "
                        "VALUES ('manual', 'c1', 'Acme GmbH', 'not_checked', 0) RETURNING id"
                    )).scalar_one()
                    feed_id = connection.execute(text(
                        "INSERT INTO job_feeds (company_id, provider, feed_url, status, enabled, attempt_count) "
                        "VALUES (:company_id, 'rss', 'https://example.com/feed.xml', 'ok', TRUE, 0) RETURNING id"
                    ), {'company_id': company_id}).scalar_one()
                    job_ids = []
                    for idx in range(1, 5):
                        job_ids.append(connection.execute(text(
                            "INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, "
                            "enrichment, first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                            "VALUES (:feed_id, :ext, :title, :url, FALSE, '{}', '{}', now(), now(), TRUE, 0) RETURNING id"
                        ), {
                            'feed_id': feed_id,
                            'ext': f'job-{idx}',
                            'title': f'Engineer {idx}',
                            'url': f'https://example.com/jobs/{idx}',
                        }).scalar_one())
                    connection.execute(text(
                        "CREATE TABLE IF NOT EXISTS ai_matching_observed_config "
                        "(id INTEGER PRIMARY KEY, version VARCHAR(160) NOT NULL, updated_at TIMESTAMPTZ NOT NULL)"
                    ))
                    connection.execute(text(
                        "INSERT INTO profile_llm_scores (profile_id, job_id, source_hash, version, assessment, scored_at) "
                        "VALUES (:pid, :jid, 'h1', 'v1', '{\"score\": 92}', now())"
                    ), {'pid': profile_id, 'jid': job_ids[0]})
                    connection.execute(text(
                        "INSERT INTO profile_job_matches (profile_id, job_id, match_score, match_tier, "
                        "match_uncertain, explanation, score_version) "
                        "VALUES (:pid, :jid, 92, 'recommended', FALSE, "
                        "'{\"score\": 92, \"source\": \"ai\"}'::jsonb, 'ai-v1')"
                    ), {'pid': profile_id, 'jid': job_ids[0]})
                    connection.execute(text(
                        "INSERT INTO profile_match_progress (profile_id, version, cursor, high_water, advanced_at) "
                        "VALUES (:pid, 'legacy-ai-v1', :cursor, :hw, now())"
                    ), {'pid': profile_id, 'cursor': job_ids[0], 'hw': job_ids[-1]})
                    for jid, status, auto_created in (
                        (job_ids[0], 'new', True),
                        (job_ids[1], 'new', False),
                        (job_ids[2], 'open', False),
                        (job_ids[3], 'waiting_for_reply', False),
                    ):
                        connection.execute(text(
                            "INSERT INTO job_applications (profile_id, job_id, status, auto_created, created_at, updated_at) "
                            "VALUES (:pid, :jid, :status, :auto_created, now(), now())"
                        ), {'pid': profile_id, 'jid': jid, 'status': status, 'auto_created': auto_created})

                command.upgrade(self.config, 'head')

                with engine.connect() as connection:
                    for dropped in (
                        'ai_matching_observed_config',
                        'ai_matching_workers',
                        'ai_matching_tasks',
                        'ai_matching_settings',
                        'ai_matching_selections',
                        'ai_matching_calls',
                        'profile_llm_scores',
                    ):
                        self.assertIsNone(connection.execute(
                            text('SELECT to_regclass(:name)'), {'name': dropped}).scalar_one())
                    self.assertEqual(connection.execute(text('SELECT count(*) FROM profile_job_matches')).scalar_one(), 0)
                    self.assertEqual(connection.execute(text('SELECT count(*) FROM profile_match_progress')).scalar_one(), 0)
                    self.assertEqual(
                        connection.execute(text(
                            'SELECT match_index_version, presentation_refresh_pending FROM user_profiles WHERE id = :pid'
                        ), {'pid': profile_id}).one(),
                        (None, False),
                    )
                    remaining = connection.execute(text(
                        'SELECT job_id, status, auto_created FROM job_applications WHERE profile_id = :pid ORDER BY job_id'
                    ), {'pid': profile_id}).all()
                    self.assertEqual(remaining, [
                        (job_ids[1], 'new', False),
                        (job_ids[2], 'open', False),
                        (job_ids[3], 'waiting_for_reply', False),
                    ])

                command.downgrade(self.config, '0042_profile_match_explanation')
                with engine.connect() as connection:
                    self.assertIsNotNone(connection.execute(
                        text("SELECT to_regclass('profile_llm_scores')")).scalar_one())
                    self.assertEqual(connection.execute(text(
                        'SELECT job_id, status, auto_created FROM job_applications WHERE profile_id = :pid ORDER BY job_id'
                    ), {'pid': profile_id}).all(), [
                        (job_ids[1], 'new', False),
                        (job_ids[2], 'open', False),
                        (job_ids[3], 'waiting_for_reply', False),
                    ])
            finally:
                engine.dispose()

    def test_application_documents_survive_entrypoint_rollback_and_reupgrade(self):
        from docker import entrypoint

        old_head = '0043_drop_ai_assessment'
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, old_head)
        engine = create_engine(self.target)
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO user_profiles (id, name, preferences, created_at, updated_at) "
                "VALUES (1, 'Fictional applicant', '{}', now(), now())"))
            connection.execute(text(
                "INSERT INTO companies (id, source, source_id, name, career_status, discovery_attempt_count) "
                "VALUES (1, 'manual', 'fixture', 'Fictional employer', 'not_checked', 0)"))
            connection.execute(text(
                "INSERT INTO job_feeds (id, company_id, provider, feed_url, status, enabled, attempt_count) "
                "VALUES (1, 1, 'rss', 'https://example.test/feed', 'ok', TRUE, 0)"))
            connection.execute(text(
                "INSERT INTO jobs (id, feed_id, external_id, title, url, is_remote, raw_metadata, enrichment, "
                "first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                "VALUES (2, 1, 'job', 'Engineer', 'https://example.test/job', FALSE, '{}', '{}', now(), now(), TRUE, 0)"))

        executable_dir = str(Path(sys.executable).parent)
        with patch.object(entrypoint, '_application_database_url', return_value=self.target), \
                patch.object(entrypoint, '_application_database_password', return_value='unused'), \
                patch.object(entrypoint, '_ensure_application_role'), \
                patch.dict(os.environ, {'PATH': executable_dir + os.pathsep + os.environ['PATH']}):
            entrypoint._migrate(self.target)
            with engine.begin() as connection:
                connection.execute(text('GRANT USAGE ON SCHEMA public TO hiring_app'))
                connection.execute(text('SET LOCAL ROLE hiring_app'))
                connection.execute(text(
                    "INSERT INTO application_documents "
                    "(profile_id, job_id, kind, version, language, body, origin, created_at) "
                    "VALUES (1, 2, 'letter', 1, 'en', :body, 'user', now())"
                ), {'body': '{"text": "Fictional manual edit"}'})
                connection.execute(text(
                    "INSERT INTO application_document_renders "
                    "(profile_id, job_id, kind, version, template, pdf, pages, created_at) "
                    "VALUES (1, 2, 'letter', 1, 'fixture', :pdf, 1, now())"
                ), {'pdf': b'fictional PDF'})
                connection.execute(text(
                    "INSERT INTO application_document_preparation_tasks "
                    "(profile_id, job_id, record, state, updated_at) "
                    "VALUES (1, 2, :record, 'running', now())"
                ), {'record': '{"kind": "prepare"}'})

            entrypoint._migrate(self.target, rollback_application_documents=True)
            old_config = Config()
            migrations = Path('hiring_scraper/app/migrations').resolve()
            old_config.set_main_option('script_location', str(migrations))
            with TemporaryDirectory() as folder, patch.dict(os.environ, {'DATABASE_URL': self.target}):
                for file in (migrations / 'versions').glob('*.py'):
                    if not (file.name[:4].isdigit() and int(file.name[:4]) >= 44):
                        (Path(folder) / file.name).symlink_to(file)
                old_config.set_main_option('version_locations', folder)
                command.upgrade(old_config, 'head')
            with engine.connect() as connection:
                self.assertEqual(connection.scalar(text('SELECT version_num FROM alembic_version')), old_head)
                connection.execute(text('SET LOCAL ROLE hiring_app'))
                self.assertEqual(connection.scalar(text(
                    "SELECT count(*) FROM application_preparation_tasks WHERE state = 'running'")), 0)

            entrypoint._migrate(self.target)
            with engine.connect() as connection:
                connection.execute(text('SET LOCAL ROLE hiring_app'))
                self.assertEqual(connection.scalar(text(
                    "SELECT body->>'text' FROM application_documents")), 'Fictional manual edit')
                self.assertEqual(connection.scalar(text(
                    'SELECT pdf FROM application_document_renders')), b'fictional PDF')
                self.assertEqual(connection.scalar(text(
                    "SELECT record->>'kind' FROM application_document_preparation_tasks")), 'prepare')

    def test_0046_retries_child_ddl_without_blocking_job_writes(self):
        self.assert_0046_child_ddl_does_not_block_job_writes('0045_local_job_analysis')

    def test_upgrade_through_0045_and_0046_does_not_hold_job_locks(self):
        self.assert_0046_child_ddl_does_not_block_job_writes('0044_application_documents_v2')

    def assert_0046_child_ddl_does_not_block_job_writes(self, start):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, start)
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)
            with engine.begin() as connection:
                connection.execute(text("""
                    WITH company AS (
                        INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count)
                        VALUES ('manual', 'ddl', 'Employer', 'not_checked', 0) RETURNING id
                    ), feed AS (
                        INSERT INTO job_feeds (company_id, provider, feed_url, status, enabled, attempt_count)
                        SELECT id, 'rss', 'https://example.test/feed', 'ok', TRUE, 0 FROM company RETURNING id
                    ), job AS (
                        INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, enrichment,
                                          first_seen_at, last_seen_at, is_active, missing_complete_scans)
                        SELECT id, '1', 'Engineer', 'https://example.test/job', FALSE, '{}', '{}',
                               now(), now(), TRUE, 0 FROM feed RETURNING id
                    )
                    INSERT INTO job_locations (job_id, label) SELECT id, 'Paris' FROM job
                """))
            retrying = threading.Event()
            attempts = 0

            def observe_child_ddl(_connection, _cursor, statement, *_args):
                nonlocal attempts
                if statement.startswith(('LOCK TABLE job_locations',
                                         'DROP TRIGGER IF EXISTS job_locations_invalidate_location_scope')):
                    attempts += 1
                    if attempts == 2:
                        retrying.set()

            event.listen(engine.__class__, 'before_cursor_execute', observe_child_ddl)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with engine.begin() as writer, engine.connect() as observer:
                        writer.execute(text("UPDATE job_locations SET label = 'Lyon'"))
                        pid = writer.scalar(text('SELECT pg_backend_pid()'))
                        migration = pool.submit(command.upgrade, self.config, '0046_job_location_scope')
                        pg.wait_for_blocker(observer, pid)
                        with engine.begin() as job_writer:
                            job_writer.execute(text("SET LOCAL lock_timeout = '1s'"))
                            job_writer.execute(text("UPDATE jobs SET title = 'Senior Engineer'"))
                        self.assertTrue(retrying.wait(5), 'migration did not retry while the child writer was active')
                    migration.result(timeout=15)
            finally:
                event.remove(engine.__class__, 'before_cursor_execute', observe_child_ddl)

            with engine.connect() as connection:
                self.assertEqual(connection.scalar(text('SELECT version_num FROM alembic_version')),
                                 '0046_job_location_scope')
                self.assertEqual(connection.scalar(text('SELECT title FROM jobs')), 'Senior Engineer')
                self.assertEqual(connection.scalar(text('SELECT label FROM job_locations')), 'Lyon')

    def test_0046_job_location_scope_up_down_up_and_worker_backfill(self):
        from hiring_scraper.app.job_location_scope import LOCATION_SCOPE_VERSION, backfill_job_location_scopes_once

        expected_columns = {'germany_candidate', 'location_states', 'location_scope_version'}
        expected_indexes = {
            'ix_jobs_germany_candidate',
            'ix_jobs_location_states',
            'ix_jobs_location_scope_version',
            'ix_jobs_remote_candidate_active',
        }
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0045_local_job_analysis')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)
            with engine.begin() as connection:
                connection.execute(text(
                    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hiring_app') "
                    "THEN CREATE ROLE hiring_app; END IF; END $$"))
                connection.execute(text('GRANT USAGE ON SCHEMA public TO hiring_app'))
                company_id = connection.execute(text(
                    "INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count) "
                    "VALUES ('manual', 'c-scope', 'Scope GmbH', 'not_checked', 0) RETURNING id"
                )).scalar_one()
                feed_id = connection.execute(text(
                    "INSERT INTO job_feeds (company_id, provider, feed_url, status, enabled, attempt_count) "
                    "VALUES (:company_id, 'rss', 'https://example.com/scope.xml', 'ok', TRUE, 0) RETURNING id"
                ), {'company_id': company_id}).scalar_one()
                seed_jobs = [
                    ('munich', 'München', None),
                    ('berlin-cc', 'Remote', ('Berlin Office', 'DE', None, None)),
                    ('bayern-coords', 'Werk', ('South Site', None, 48.1351, 11.5820)),
                    ('paris', 'Paris, France', ('Paris', 'FR', 48.8566, 2.3522)),
                ]
                for ext, location_text, loc in seed_jobs:
                    job_id = connection.execute(text(
                        "INSERT INTO jobs (feed_id, external_id, title, url, location_text, is_remote, "
                        "raw_metadata, enrichment, first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                        "VALUES (:feed_id, :ext, :title, :url, :loc, FALSE, '{}', '{}', now(), now(), TRUE, 0) "
                        "RETURNING id"
                    ), {
                        'feed_id': feed_id,
                        'ext': ext,
                        'title': f'Role {ext}',
                        'url': f'https://example.com/jobs/{ext}',
                        'loc': location_text,
                    }).scalar_one()
                    if loc is not None:
                        label, country_code, lat, lon = loc
                        connection.execute(text(
                            "INSERT INTO job_locations (job_id, label, country_code, latitude, longitude) "
                            "VALUES (:job_id, :label, :country_code, :lat, :lon)"
                        ), {
                            'job_id': job_id,
                            'label': label,
                            'country_code': country_code,
                            'lat': lat,
                            'lon': lon,
                        })

            def assert_upgraded():
                with engine.begin() as connection:
                    self.assertEqual(
                        connection.scalar(text('SELECT version_num FROM alembic_version')),
                        '0046_job_location_scope',
                    )
                    cols = set(connection.scalars(text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'jobs'"
                    )).all())
                    self.assertTrue(expected_columns.issubset(cols))
                    indexes = dict(connection.execute(text(
                        "SELECT indexrelid::regclass::text, indisvalid FROM pg_index "
                        "WHERE indrelid = 'jobs'::regclass"
                    )).all())
                    self.assertTrue(all(indexes.get(name) for name in expected_indexes))
                    connection.execute(text('SET LOCAL ROLE hiring_app'))
                    self.assertEqual(connection.execute(text(
                        "SELECT DISTINCT germany_candidate, location_states, location_scope_version FROM jobs"
                    )).all(), [(None, None, None)])
                    connection.execute(text('UPDATE jobs SET location_text = location_text'))
                    job_id = connection.scalar(text(
                        "UPDATE job_locations SET label = label || ' Annex' WHERE country_code = 'DE' RETURNING job_id"
                    ))
                    self.assertEqual(connection.scalar(text('SELECT job_id FROM job_location_scope_dirty')), job_id)

                with engine.connect() as connection:
                    with connection.begin():
                        connection.execute(text('SET LOCAL ROLE hiring_app'))
                        self.assertEqual(backfill_job_location_scopes_once(
                            session_factory=sessionmaker(bind=connection),
                        ), 4)
                with engine.begin() as connection:
                    connection.execute(text('SET LOCAL ROLE hiring_app'))
                    rows = {
                        row[0]: (row[1], sorted(row[2] or []), row[3])
                        for row in connection.execute(text(
                            "SELECT external_id, germany_candidate, location_states, location_scope_version "
                            "FROM jobs"
                        )).all()
                    }
                    self.assertEqual(rows['munich'], (True, ['Bayern'], LOCATION_SCOPE_VERSION))
                    self.assertEqual(rows['berlin-cc'], (True, ['Berlin'], LOCATION_SCOPE_VERSION))
                    self.assertEqual(rows['bayern-coords'][0], True)
                    self.assertIn('Bayern', rows['bayern-coords'][1])
                    self.assertEqual(rows['bayern-coords'][2], LOCATION_SCOPE_VERSION)
                    self.assertEqual(rows['paris'], (False, [], LOCATION_SCOPE_VERSION))

            class Interrupted(Exception):
                pass

            def interrupt_index_build(_connection, _cursor, statement, *_args):
                if not statement.startswith('CREATE INDEX CONCURRENTLY'):
                    return
                with engine.begin() as writer:
                    writer.execute(text("SET LOCAL lock_timeout = '1s'"))
                    writer.execute(text("UPDATE jobs SET title = title"))
                raise Interrupted

            event.listen(engine.__class__, 'before_cursor_execute', interrupt_index_build)
            try:
                with self.assertRaises(Interrupted):
                    command.upgrade(self.config, '0046_job_location_scope')
            finally:
                event.remove(engine.__class__, 'before_cursor_execute', interrupt_index_build)

            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
                with self.assertRaises(IntegrityError):
                    connection.execute(text(
                        "CREATE UNIQUE INDEX CONCURRENTLY ix_jobs_germany_candidate ON jobs (is_active)"
                    ))
                self.assertFalse(connection.scalar(text(
                    "SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_jobs_germany_candidate'::regclass"
                )))
                connection.execute(text(
                    "CREATE INDEX CONCURRENTLY ix_jobs_location_scope_version ON jobs (location_scope_version, id)"
                ))

            command.upgrade(self.config, '0046_job_location_scope')
            assert_upgraded()

            command.downgrade(self.config, '0045_local_job_analysis')
            with engine.connect() as connection:
                self.assertEqual(
                    connection.scalar(text('SELECT version_num FROM alembic_version')),
                    '0045_local_job_analysis',
                )
                cols = set(connection.scalars(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'jobs'"
                )).all())
                self.assertTrue(expected_columns.isdisjoint(cols))
                indexes = set(connection.scalars(text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'jobs'"
                )).all())
                self.assertTrue(expected_indexes.isdisjoint(indexes))

            command.upgrade(self.config, '0046_job_location_scope')
            assert_upgraded()

    def test_0047_analysis_prerank_up_down_up(self):
        expected_columns = {'priority', 'similarity', 'profile_set_hash'}
        expected_indexes = {
            'ix_job_analysis_queue_priority',
            'ix_job_analysis_queue_scored',
            'ix_job_analysis_queue_prerank',
        }
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0046_job_location_scope')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def assert_upgraded():
                with engine.begin() as connection:
                    self.assertEqual(
                        connection.scalar(text('SELECT version_num FROM alembic_version')),
                        '0047_analysis_prerank',
                    )
                    cols = set(connection.scalars(text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'job_analysis_queue'"
                    )).all())
                    self.assertTrue(expected_columns.issubset(cols))
                    indexes = dict(connection.execute(text(
                        "SELECT indexrelid::regclass::text, indisvalid FROM pg_index "
                        "WHERE indrelid = 'job_analysis_queue'::regclass"
                    )).all())
                    self.assertTrue(all(indexes.get(name) for name in expected_indexes))

            command.upgrade(self.config, '0047_analysis_prerank')
            assert_upgraded()

            command.downgrade(self.config, '0046_job_location_scope')
            with engine.connect() as connection:
                cols = set(connection.scalars(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'job_analysis_queue'"
                )).all())
                self.assertTrue(expected_columns.isdisjoint(cols))
                indexes = set(connection.scalars(text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'job_analysis_queue'"
                )).all())
                self.assertTrue(expected_indexes.isdisjoint(indexes))

            command.upgrade(self.config, '0047_analysis_prerank')
            assert_upgraded()

    def test_0048_raw_similarity_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0047_analysis_prerank')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def columns():
                with engine.connect() as connection:
                    return set(connection.scalars(text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'job_analysis_queue'"
                    )).all())

            command.upgrade(self.config, '0048_analysis_raw_similarity')
            self.assertIn('raw_similarity', columns())
            command.downgrade(self.config, '0047_analysis_prerank')
            self.assertNotIn('raw_similarity', columns())
            self.assertIn('similarity', columns())
            command.upgrade(self.config, 'head')
            self.assertIn('raw_similarity', columns())

    def test_0050_skip_repeated_writes_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0049_discovery_claim_indexes')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def table_columns(table_name):
                with engine.connect() as connection:
                    return set(connection.scalars(text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = :table"
                    ), {'table': table_name}).all())

            def job_indexes():
                with engine.connect() as connection:
                    return set(connection.scalars(text(
                        "SELECT indexname FROM pg_indexes "
                        "WHERE schemaname = 'public' AND tablename = 'jobs'"
                    )).all())

            def jobs_reloptions():
                with engine.connect() as connection:
                    return connection.scalar(text(
                        "SELECT reloptions FROM pg_class WHERE relname = 'jobs'"
                    )) or []

            self.assertIn('ix_jobs_title', job_indexes())
            command.upgrade(self.config, '0050_skip_repeated_writes')
            self.assertIn('source_content_hash', table_columns('jobs'))
            self.assertIn('match_input_hash', table_columns('profile_job_matches'))
            self.assertNotIn('ix_jobs_title', job_indexes())
            self.assertIn('fillfactor=85', jobs_reloptions())

            with engine.begin() as connection:
                company = connection.scalar(text(
                    "INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count) "
                    "VALUES ('test', 'invalid', 'Example', 'not_checked', 0) RETURNING id"
                ))
                feed = connection.scalar(text(
                    "INSERT INTO job_feeds (company_id, provider, feed_url, status, enabled, attempt_count) "
                    "VALUES (:company, 'rss', 'https://example.test', 'parsed', true, 0) RETURNING id"
                ), {'company': company})
                connection.execute(text(
                    "INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, enrichment, "
                    "first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                    "SELECT :feed, n, 'Engineer', 'https://example.test', "
                    "false, '{}', '{}', now(), now(), true, 0 FROM generate_series(1, 2) AS n"
                ), {'feed': feed})
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
                with self.assertRaises(IntegrityError):
                    connection.execute(text("CREATE UNIQUE INDEX CONCURRENTLY ix_jobs_title ON jobs (title)"))
                self.assertFalse(connection.scalar(text(
                    "SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_jobs_title'::regclass"
                )))
            command.downgrade(self.config, '0049_discovery_claim_indexes')
            with engine.connect() as connection:
                self.assertTrue(connection.scalar(text(
                    "SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_jobs_title'::regclass"
                )))
            self.assertNotIn('source_content_hash', table_columns('jobs'))
            self.assertNotIn('match_input_hash', table_columns('profile_job_matches'))
            self.assertIn('ix_jobs_title', job_indexes())
            self.assertNotIn('fillfactor=85', jobs_reloptions())

            command.upgrade(self.config, 'head')
            self.assertIn('source_content_hash', table_columns('jobs'))
            self.assertIn('match_input_hash', table_columns('profile_job_matches'))
            self.assertNotIn('ix_jobs_title', job_indexes())
            self.assertIn('fillfactor=85', jobs_reloptions())

    def test_0051_cleanup_indexes_up_down_up(self):
        from hiring_scraper.app.models import Base

        expected_indexes = {
            'jobs': {'ix_jobs_closed_cleanup'},
            'job_application_deduplication_archive': {'ix_job_application_deduplication_archive_job_id'},
            'job_search_results': {'ix_job_search_results_job_id'},
            'job_search_snapshots': {'ix_job_search_snapshots_cleanup'},
            'scan_runs': {'ix_scan_runs_finished_cleanup', 'ix_scan_runs_feed_http_id'},
            'discovery_runs': {'ix_discovery_runs_finished_cleanup'},
            'application_document_renders': {'ix_application_document_renders_created_at'},
            'application_documents': {'ix_application_documents_ai_created_at'},
            'application_preparation_tasks': {'ix_application_preparation_tasks_job_id'},
            'application_document_preparation_tasks': {
                'ix_app_prep_tasks_finished_cleanup', 'ix_application_document_preparation_tasks_job_id',
            },
            'application_render_tasks': {'ix_app_render_tasks_failed_cleanup'},
        }
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0050_skip_repeated_writes')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def table_indexes(table_name):
                with engine.connect() as connection:
                    return dict(connection.execute(text(
                        "SELECT c.relname, i.indisvalid "
                        "FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_class t ON t.oid = i.indrelid "
                        "JOIN pg_namespace n ON n.oid = t.relnamespace "
                        "WHERE n.nspname = 'public' AND t.relname = :table"
                    ), {'table': table_name}).all())

            for table_name, names in expected_indexes.items():
                self.assertTrue(names.issubset({index.name for index in Base.metadata.tables[table_name].indexes}))
                if table_name != 'job_application_deduplication_archive':
                    self.assertTrue(names.isdisjoint(table_indexes(table_name)))

            with engine.begin() as connection:
                connection.execute(text("""
                    INSERT INTO job_search_snapshots (key, generation, criteria_hash, payload, created_at)
                    VALUES ('test1', 42, '', '{}', now()), ('test2', 42, '', '{}', now())
                """))
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
                with self.assertRaises(IntegrityError):
                    connection.execute(text(
                        'CREATE UNIQUE INDEX CONCURRENTLY ix_job_search_snapshots_cleanup '
                        'ON job_search_snapshots (generation)'
                    ))
            self.assertIs(table_indexes('job_search_snapshots').get('ix_job_search_snapshots_cleanup'), False)

            command.upgrade(self.config, '0051_cleanup_indexes')
            for table_name, names in expected_indexes.items():
                indexes = table_indexes(table_name)
                for name in names:
                    self.assertTrue(indexes.get(name), f'{table_name}.{name} missing or invalid')

            command.downgrade(self.config, '0050_skip_repeated_writes')
            for table_name, names in expected_indexes.items():
                self.assertTrue(names.isdisjoint(table_indexes(table_name)))

            command.upgrade(self.config, 'head')
            for table_name, names in expected_indexes.items():
                indexes = table_indexes(table_name)
                for name in names:
                    self.assertTrue(indexes.get(name), f'{table_name}.{name} missing or invalid after re-upgrade')

    def test_0052_scrape_filter_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0051_cleanup_indexes')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def tables():
                with engine.connect() as connection:
                    return set(connection.execute(text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")).scalars())

            self.assertTrue({'job_filters', 'scrape_filter_progress'}.isdisjoint(tables()))
            command.upgrade(self.config, '0052_scrape_filter')
            self.assertTrue({'job_filters', 'scrape_filter_progress'}.issubset(tables()))
            command.downgrade(self.config, '0051_cleanup_indexes')
            self.assertTrue({'job_filters', 'scrape_filter_progress'}.isdisjoint(tables()))
            command.upgrade(self.config, 'head')
            self.assertTrue({'job_filters', 'scrape_filter_progress'}.issubset(tables()))

    def test_0053_single_profile_up_down_up(self):
        insert = text("INSERT INTO user_profiles (name, preferences, created_at, updated_at) "
                      "VALUES (:name, '{}', now(), now())")
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0052_scrape_filter')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def has_index():
                with engine.connect() as connection:
                    return connection.scalar(text(
                        "SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_user_profiles_single'")) == 1

            def profile_names():
                with engine.connect() as connection:
                    return connection.execute(text('SELECT name FROM user_profiles ORDER BY id')).scalars().all()

            self.assertFalse(has_index())
            with engine.begin() as connection:
                connection.execute(insert, {'name': 'Only profile'})
            command.upgrade(self.config, '0053_single_profile')
            self.assertTrue(has_index())
            with self.assertRaises(IntegrityError), engine.begin() as connection:
                connection.execute(insert, {'name': 'Second profile'})
            self.assertEqual(profile_names(), ['Only profile'])

            command.downgrade(self.config, '0052_scrape_filter')
            self.assertFalse(has_index())
            command.upgrade(self.config, 'head')
            self.assertTrue(has_index())
            self.assertEqual(profile_names(), ['Only profile'])

    def test_0053_refuses_to_upgrade_with_several_profiles_and_keeps_them(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0052_scrape_filter')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)
            with engine.begin() as connection:
                for name in ('First profile', 'Second profile'):
                    connection.execute(text(
                        "INSERT INTO user_profiles (name, preferences, created_at, updated_at) "
                        "VALUES (:name, '{}', now(), now())"), {'name': name})
            with self.assertRaisesRegex(DBAPIError, 'Radius now supports one profile'):
                command.upgrade(self.config, '0053_single_profile')
            with engine.connect() as connection:
                self.assertEqual(connection.execute(text(
                    'SELECT name FROM user_profiles ORDER BY id')).scalars().all(),
                    ['First profile', 'Second profile'])
                self.assertEqual(connection.scalar(text('SELECT version_num FROM alembic_version')),
                                 '0052_scrape_filter')
                self.assertEqual(connection.scalar(text(
                    "SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_user_profiles_single'")), 0)

    def test_0055_backfills_matching_keys_and_survives_downgrade_reupgrade(self):
        from hiring_scraper.app.sheet_matching import match_rows
        from hiring_scraper.auto_apply_sheet import parse_sheet_csv

        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0054_auto_apply')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)
            factory = sessionmaker(engine)
            with engine.begin() as connection:
                connection.execute(text("""
                    INSERT INTO companies (id, source, source_id, name, career_status, discovery_attempt_count)
                    VALUES (1, 'manual', 'c1', 'AuWerk r.e.', 'not_checked', 0)
                """))
                connection.execute(text("""
                    INSERT INTO job_feeds (id, company_id, provider, feed_url, status, enabled, attempt_count)
                    VALUES (1, 1, 'rss', 'https://example.org/feed', 'ok', true, 0)
                """))
                connection.execute(text("""
                    INSERT INTO jobs (id, feed_id, external_id, title, url, is_remote, raw_metadata, enrichment,
                                      first_seen_at, last_seen_at, is_active, missing_complete_scans)
                    VALUES (1, 1, 'j1', 'Produktmanager (m/w/d)', 'https://example.org/jobs/1/?utm_source=test',
                            false, '{"apply_url":"https://example.org/apply/1"}', '{}', now(), now(), true, 0)
                """))
            rows = parse_sheet_csv('Puesto,Empresa,Link\nProduktmanager,AuWerk r.e.,\nOther,Other,https://example.org/apply/1\n')
            for attempt in range(2):
                command.upgrade(self.config, '0055_sheet_match_keys')
                self.assertEqual(list(match_rows(factory, rows, 1).values()), [1, 1])
                with engine.begin() as connection:
                    connection.execute(text('SET LOCAL ROLE hiring_app'))
                    self.assertEqual(connection.scalar(text('SELECT count(*) FROM job_sheet_match_keys')), 3)
                    connection.execute(text('UPDATE job_sheet_match_keys SET job_id = job_id'))
                if attempt == 0:
                    command.downgrade(self.config, '0054_auto_apply')
                    with engine.connect() as connection:
                        self.assertEqual(connection.scalar(text('SELECT count(*) FROM jobs')), 1)
                        self.assertIsNone(connection.scalar(text("SELECT to_regclass('job_sheet_match_keys')")))

    def test_0054_auto_apply_up_down_up(self):
        from hiring_scraper.app.models import Base

        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0053_single_profile')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def query(sql: str, **params) -> set:
                with engine.connect() as connection:
                    return set(connection.scalars(text(sql), params).all())

            def tables() -> set[str]:
                return query("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")

            def cols(table_name: str) -> set[str]:
                return query("SELECT column_name FROM information_schema.columns "
                             "WHERE table_schema = current_schema() AND table_name = :t", t=table_name)

            def idx_def(name: str) -> str:
                return next(iter(query("SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
                                       "AND indexname = :n", n=name)), '')

            expected_tables = {
                'auto_apply_settings', 'external_applications', 'auto_applications', 'auto_apply_send_receipts',
                'auto_apply_notifications', 'auto_apply_notified_jobs', 'auto_apply_inbox_state',
                'auto_apply_inbox_effects', 'application_emails',
            }

            def assert_schema_matches_models(*, at_head: bool) -> None:
                self.assertTrue(expected_tables.issubset(tables()))
                for table_name in (*sorted(expected_tables), 'application_momentum_events'):
                    orm_table = Base.metadata.tables[table_name]
                    expected_cols = set(orm_table.c.keys())
                    if not at_head and table_name == 'auto_apply_settings':
                        expected_cols -= {
                            'form_automation', 'digest_interval_hours', 'digest_last_sent_at', 'digest_last_attempt_at',
                            'require_approval', 'paused_at', 'pause_reason', 'pause_resumed_at', 'manual_recheck',
                        }
                    if not at_head and table_name == 'auto_applications':
                        expected_cols -= {'layout_repair_digest', 'manual_at'}
                    self.assertEqual(cols(table_name), expected_cols, table_name)
                    indexes = query("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                                    "AND tablename = :t", t=table_name)
                    expected_indexes = {index.name for index in orm_table.indexes}
                    if not at_head:
                        expected_indexes -= {
                            'ix_application_emails_job_received',
                            'ix_auto_applications_profile_job_active',
                            'ix_application_momentum_events_profile_type_date',
                        }
                    self.assertTrue(expected_indexes.issubset(indexes), table_name)

            self.assertTrue(expected_tables.isdisjoint(tables()))
            command.upgrade(self.config, '0054_auto_apply')
            assert_schema_matches_models(at_head=False)
            self.assertIn('send_attempted', idx_def('uq_auto_applications_live_vacancy'))
            self.assertNotIn('profile_id', cols('auto_apply_send_receipts'))
            self.assertIn('(account_id, folder, uidvalidity, uid)', idx_def('uq_application_emails_delivery'))
            self.assertIn('sheet_row_key', idx_def('uq_application_momentum_sheet_row'))

            command.downgrade(self.config, '0053_single_profile')
            self.assertTrue(expected_tables.isdisjoint(tables()))
            self.assertFalse({'sheet_row_key', 'source'} & cols('application_momentum_events'))

            command.upgrade(self.config, 'head')
            assert_schema_matches_models(at_head=True)
            command.downgrade(self.config, '0059_country_snapshot_inputs')
            self.assertNotIn('layout_repair_digest', cols('auto_applications'))
            self.assertNotIn('manual_recheck', cols('auto_apply_settings'))
            command.upgrade(self.config, 'head')
            assert_schema_matches_models(at_head=True)

    def test_0068_application_form_answers_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            for revision, present in (('0067_application_directions', False), ('0068_application_form_answers', True)) * 2:
                engine = create_engine(self.target)
                move = command.downgrade if inspect(engine).has_table('application_form_answers') else command.upgrade
                move(self.config, revision)
                engine.dispose()
                engine = create_engine(self.target)
                self.assertEqual(inspect(engine).has_table('application_form_answers'), present)
                self.assertEqual(inspect(engine).has_table('application_apply_urls'), present)
                engine.dispose()

    def test_0067_application_directions_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            for revision, present in (('0066_job_missing_since', False), ('0067_application_directions', True)) * 2:
                engine = create_engine(self.target)
                move = command.downgrade if inspect(engine).has_table('application_directions') else command.upgrade
                move(self.config, revision)
                engine.dispose()
                engine = create_engine(self.target)
                self.assertEqual(inspect(engine).has_table('application_directions'), present)
                engine.dispose()

    def test_0066_missing_since_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            for revision, present in (('0065_employer_posting_websites', False), ('0066_job_missing_since', True)) * 2:
                engine = create_engine(self.target)
                move = command.downgrade if revision.startswith('0065') and inspect(engine).has_table('jobs') else command.upgrade
                move(self.config, revision)
                self.assertEqual('missing_since' in {c['name'] for c in inspect(engine).get_columns('jobs')}, present)
                engine.dispose()

    def test_0064_daily_cap_up_down_up(self):
        def limit():
            with engine.connect() as connection:
                return connection.execute(text('SELECT daily_limit FROM auto_apply_settings')).scalar_one()

        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0063_query_performance_indexes')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)
            with engine.begin() as connection:
                connection.execute(text('INSERT INTO auto_apply_settings (id, daily_limit, updated_at) VALUES (1, 7, now())'))
                connection.execute(text(
                    'INSERT INTO user_profiles (id, name, preferences, created_at, updated_at) '
                    "VALUES (1, 'Fixture', '{}', now(), now())"))
                connection.execute(text(
                    'INSERT INTO auto_applications (profile_id, vacancy_key, channel, target, mode, state, created_at, updated_at) '
                    "SELECT 1, state, 'email', 'x', 'live', state, now(), '2026-01-02T00:00:00Z' "
                    "FROM unnest(ARRAY['needs_manual', 'queued']) AS state"))

            command.upgrade(self.config, '0064_auto_apply_daily_cap')
            self.assertEqual(limit(), 7)
            with engine.begin() as connection:
                self.assertEqual(dict(connection.execute(text(
                    'SELECT state, manual_at = updated_at FROM auto_applications')).all()),
                    {'needs_manual': True, 'queued': None})
                connection.execute(text('UPDATE auto_apply_settings SET daily_limit = 100'))

            command.downgrade(self.config, '0063_query_performance_indexes')
            self.assertEqual(limit(), 25)
            command.upgrade(self.config, '0064_auto_apply_daily_cap')
            self.assertEqual(limit(), 25)

    def test_0065_queues_hiring_employers_without_a_website(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0064_auto_apply_daily_cap')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)
            with engine.begin() as connection:
                connection.execute(text("""
                    INSERT INTO companies (source, source_id, name, website_url, career_status, discovery_attempt_count)
                    SELECT CASE WHEN name = 'map' THEN 'openstreetmap' ELSE 'job_feed_employer' END, name, name,
                           CASE WHEN name = 'known' THEN 'https://known.example/' END, 'not_checked', 0
                      FROM unnest(ARRAY['direct', 'agency', 'inactive', 'known', 'map']) AS name"""))
                connection.execute(text("""
                    INSERT INTO job_feeds (company_id, provider, board_url, feed_url, status, job_count)
                    SELECT min(id), 'arbeitsagentur', 'https://board.example/', 'https://board.example/', 'windowed', 0
                      FROM companies"""))
                connection.execute(text("""
                    INSERT INTO jobs (feed_id, employer_company_id, external_id, title, url, is_active, is_remote,
                                      raw_metadata, first_seen_at, last_seen_at)
                    SELECT (SELECT id FROM job_feeds), id, name, name, 'https://board.example/', name <> 'inactive',
                           false, CASE WHEN name = 'agency' THEN '{"employer_type": "agency"}' ELSE '{}' END::json,
                           now(), now()
                      FROM companies"""))

            def queued():
                with engine.connect() as connection:
                    return dict(connection.execute(text(
                        "SELECT name, homepage_resolution_next_at < now() + interval '14 days' FROM companies "
                        'WHERE posting_evidence_at IS NOT NULL')).all())

            command.upgrade(self.config, '0065_employer_posting_websites')
            self.assertEqual(queued(), {'direct': True})
            command.downgrade(self.config, '0064_auto_apply_daily_cap')
            command.upgrade(self.config, '0065_employer_posting_websites')
            self.assertEqual(queued(), {'direct': True})

    def test_0056_autonomous_forms_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0055_sheet_match_keys')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            with engine.begin() as connection:
                connection.execute(text(
                    'INSERT INTO auto_apply_settings (id, daily_limit) VALUES (1, 50)'
                ))

            command.upgrade(self.config, '0056_autonomous_forms')
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(text(
                        'SELECT daily_limit, form_automation, digest_interval_hours '
                        'FROM auto_apply_settings WHERE id = 1'
                    )).one(),
                    (25, False, 12),
                )

            command.downgrade(self.config, '0055_sheet_match_keys')
            with engine.begin() as connection:
                connection.execute(text('UPDATE auto_apply_settings SET daily_limit = 40 WHERE id = 1'))

            command.upgrade(self.config, '0056_autonomous_forms')
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(text(
                        'SELECT daily_limit, form_automation, digest_interval_hours '
                        'FROM auto_apply_settings WHERE id = 1'
                    )).one(),
                    (25, False, 12),
                )

    def test_0057_auto_apply_quality_controls_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0056_autonomous_forms')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            with engine.begin() as connection:
                connection.execute(text('INSERT INTO auto_apply_settings (id) VALUES (1)'))

            command.upgrade(self.config, '0057_auto_apply_quality_controls')
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(text(
                        'SELECT require_approval, paused_at, pause_reason, pause_resumed_at '
                        'FROM auto_apply_settings WHERE id = 1'
                    )).one(),
                    (False, None, None, None),
                )

            command.downgrade(self.config, '0056_autonomous_forms')
            command.upgrade(self.config, '0057_auto_apply_quality_controls')
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(text(
                        'SELECT require_approval FROM auto_apply_settings WHERE id = 1'
                    )).scalar_one(),
                    False,
                )

    def test_0058_profile_attachments_up_down_up(self):
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0057_auto_apply_quality_controls')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            command.upgrade(self.config, '0058_profile_attachments')
            with engine.connect() as connection:
                self.assertTrue(inspect(connection).has_table('profile_attachments'))

            command.downgrade(self.config, '0057_auto_apply_quality_controls')
            with engine.connect() as connection:
                self.assertFalse(inspect(connection).has_table('profile_attachments'))

            command.upgrade(self.config, '0058_profile_attachments')
            with engine.connect() as connection:
                self.assertTrue(inspect(connection).has_table('profile_attachments'))

    def test_0063_query_performance_indexes_reclaims_search_cache_and_recovers_invalid_index(self):
        expected_indexes = {
            'application_momentum_events': {'ix_application_momentum_events_profile_type_date'},
            'job_analysis_queue': {'ix_job_analysis_queue_similarity_job'},
            'job_search_results': {'ix_job_search_results_snapshot_discovered'},
            'application_documents': {'ix_application_documents_stale'},
            'auto_applications': {'ix_auto_applications_profile_job_active'},
            'application_emails': {'ix_application_emails_job_received'},
        }
        with patch.dict(os.environ, {'DATABASE_URL': self.target}):
            command.upgrade(self.config, '0062_application_motivations')
            engine = create_engine(self.target)
            self.addCleanup(engine.dispose)

            def table_indexes(table_name):
                with engine.connect() as connection:
                    return dict(connection.execute(text(
                        "SELECT c.relname, i.indisvalid "
                        "FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_class t ON t.oid = i.indrelid "
                        "JOIN pg_namespace n ON n.oid = t.relnamespace "
                        "WHERE n.nspname = current_schema() AND t.relname = :table"
                    ), {'table': table_name}).all())

            with engine.begin() as connection:
                company = connection.scalar(text(
                    "INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count) "
                    "VALUES ('test', 'm63', 'Mig63 Co', 'not_checked', 0) RETURNING id"
                ))
                feed = connection.scalar(text(
                    "INSERT INTO job_feeds (company_id, provider, feed_url, status, enabled, attempt_count) "
                    "VALUES (:company, 'rss', 'https://mig63.test/feed', 'parsed', true, 0) RETURNING id"
                ), {'company': company})
                job_ids = list(connection.scalars(text(
                    "INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, enrichment, "
                    "first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                    "SELECT :feed, 'j-' || n, 'Engineer ' || n, 'https://mig63.test/' || n, "
                    "false, '{}', '{}', now(), now(), true, 0 FROM generate_series(1, 2) AS n RETURNING id"
                ), {'feed': feed}))
                connection.execute(text(
                    "INSERT INTO job_search_snapshots (key, generation, criteria_hash, payload, created_at) "
                    "VALUES ('stale-snap', 1, 'h1', '{}', now())"
                ))
                for job_id in job_ids:
                    connection.execute(text(
                        "INSERT INTO job_search_results "
                        "(snapshot_key, job_id, scope, scope_uncertain, posted_rank, discovered_rank, "
                        "title_sort, company_sort, remote_sort) "
                        "VALUES ('stale-snap', :job_id, '{}', false, 1.0, 1.0, 'engineer', 'mig63', false)"
                    ), {'job_id': job_id})

            # Simulate an interrupted prior 0063 run leaving an invalid index on job_search_results.
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
                with self.assertRaises(IntegrityError):
                    connection.execute(text(
                        'CREATE UNIQUE INDEX CONCURRENTLY ix_job_search_results_snapshot_discovered '
                        'ON job_search_results (snapshot_key)'
                    ))
            self.assertIs(
                table_indexes('job_search_results').get('ix_job_search_results_snapshot_discovered'),
                False,
            )

            command.upgrade(self.config, '0063_query_performance_indexes')
            for table_name, names in expected_indexes.items():
                indexes = table_indexes(table_name)
                for name in names:
                    self.assertTrue(indexes.get(name), f'{table_name}.{name} missing or invalid')
            with engine.connect() as connection:
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM job_search_results')), 0)
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM job_search_snapshots')), 0)
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM jobs')), 2)

            # Nearby case: re-running 0063 when ix_job_search_results_snapshot_discovered is already valid
            # preserves live search snapshots while repairing missing later indexes.
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO job_search_snapshots (key, generation, criteria_hash, payload, created_at) "
                    "VALUES ('live-snap', 2, 'h2', '{}', now())"
                ))
                connection.execute(text(
                    "INSERT INTO job_search_results "
                    "(snapshot_key, job_id, scope, scope_uncertain, posted_rank, discovered_rank, "
                    "title_sort, company_sort, remote_sort) "
                    "VALUES ('live-snap', :job_id, '{}', false, 1.0, 1.0, 'engineer', 'mig63', false)"
                ), {'job_id': job_ids[0]})
                connection.execute(text('DROP INDEX ix_application_emails_job_received'))
                connection.execute(text("UPDATE alembic_version SET version_num = '0062_application_motivations'"))

            command.upgrade(self.config, '0063_query_performance_indexes')
            self.assertTrue(table_indexes('application_emails').get('ix_application_emails_job_received'))
            with engine.connect() as connection:
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM job_search_results')), 1)
                self.assertEqual(connection.scalar(text('SELECT count(*) FROM job_search_snapshots')), 1)

            command.downgrade(self.config, '0062_application_motivations')
            for table_name, names in expected_indexes.items():
                self.assertTrue(names.isdisjoint(table_indexes(table_name)), table_name)

            command.upgrade(self.config, '0063_query_performance_indexes')
            for table_name, names in expected_indexes.items():
                indexes = table_indexes(table_name)
                for name in names:
                    self.assertTrue(indexes.get(name), f'{table_name}.{name} missing or invalid')

if __name__ == '__main__':
    unittest.main()
