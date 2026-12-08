"""Non-PostgreSQL checks for ingestion throughput, worker pools and discovery slots."""
import importlib.util
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from hiring_scraper import ats
from hiring_scraper.app import discovery_worker, profile_match_worker, search_snapshots, worker
from hiring_scraper.app.models import Company, Job, JobAnalysis, JobSearchRefresh, utcnow


def _load_entrypoint():
    path = Path(__file__).resolve().parents[1] / 'docker' / 'entrypoint.py'
    spec = importlib.util.spec_from_file_location('radius_entrypoint_throughput', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OriginPacingTests(unittest.TestCase):
    def setUp(self):
        worker._LAST_ORIGIN_REQUEST.clear()

    def test_pacing_one_origin_does_not_block_other_origins(self):
        """A sleeping origin must not hold the shared lock other origins need."""
        with patch.object(worker, 'REQUEST_DELAY_SECONDS', 0.6):
            worker._pace_origin('https://slow.example/a')
            started = threading.Event()

            def pace_slow_again():
                started.set()
                worker._pace_origin('https://slow.example/b')

            thread = threading.Thread(target=pace_slow_again)
            thread.start()
            started.wait(1)
            time.sleep(0.05)
            begin = time.monotonic()
            worker._pace_origin('https://fast.example/a')
            elapsed = time.monotonic() - begin
            thread.join(2)
        self.assertLess(elapsed, 0.2)

    def test_same_origin_requests_reserve_consecutive_slots(self):
        sleeps = []
        with patch.object(worker, 'REQUEST_DELAY_SECONDS', 5.0), \
                patch.object(worker.time, 'monotonic', return_value=100.0), \
                patch.object(worker.time, 'sleep', side_effect=sleeps.append):
            for _ in range(3):
                worker._pace_origin('https://same.example/x')
        self.assertEqual(sleeps, [5.0, 10.0])


class ExpectedPartialFeedTests(unittest.TestCase):
    def test_inherently_partial_sources(self):
        self.assertTrue(ats.expected_partial_feed('telekom', 'https://careers.telekom.com/de/jobs'))
        self.assertTrue(ats.expected_partial_feed('personio', 'https://acme.jobs.personio.de/job/42'))
        self.assertTrue(ats.expected_partial_feed('html_jobs', 'https://acme.softgarden.io/de/vacancies'))
        self.assertFalse(ats.expected_partial_feed('personio', 'https://acme.jobs.personio.de/'))
        self.assertFalse(ats.expected_partial_feed('html_jobs', 'https://acme.example/jobs'))
        self.assertFalse(ats.expected_partial_feed('greenhouse', None))

    def test_parsers_flag_capped_and_scoped_results(self):
        body = (b'<workzag-jobs><position><id>42</id><name>A</name></position>'
                b'<position><id>9</id><name>B</name></position></workzag-jobs>')
        parsed = ats.parse_feed('personio', body, 'https://acme.jobs.personio.de/job/42')
        self.assertEqual([job['id'] for job in parsed['jobs']], ['42'])
        self.assertFalse(parsed['complete'])
        self.assertTrue(parsed['expected_partial'])


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def _raw(self, url, headers=None):
        self.calls.append((url, dict(headers or {})))
        return self.responses.pop(0)

    def get(self, url):  # pragma: no cover - must not be used with validators
        raise AssertionError('conditional requests must not fall back to client.get')


class ConditionalGetTests(unittest.TestCase):
    HEADERS = {'If-None-Match': '"v1"', 'If-Modified-Since': 'Wed, 01 Jan 2026 00:00:00 GMT'}

    def test_html_and_rss_feeds_send_validators(self):
        for provider in ('html_jobs', 'rss', 'schema_org', 'external_html', 'telekom'):
            client = FakeClient([({'state': 'not_modified', 'status': 304}, b'')])
            metadata, _body = ats.fetch_feed(client, provider, 'https://acme.example/jobs',
                                             'https://acme.example/jobs', conditional_headers=self.HEADERS)
            self.assertEqual(metadata['status'], 304, provider)
            self.assertEqual(client.calls, [('https://acme.example/jobs', self.HEADERS)], provider)

    def test_redirects_are_followed_with_validators(self):
        client = FakeClient([
            ({'state': 'http_error', 'status': 301, 'location': '/careers'}, b''),
            ({'state': 'ok', 'status': 200}, b'<html></html>'),
        ])
        metadata, _body = ats.fetch_feed(client, 'html_jobs', 'https://acme.example/jobs',
                                         'https://acme.example/jobs', conditional_headers=self.HEADERS)
        self.assertEqual(metadata['final_url'], 'https://acme.example/careers')
        self.assertEqual(metadata['redirect_chain'], ['https://acme.example/jobs', 'https://acme.example/careers'])
        self.assertTrue(all(headers == self.HEADERS for _url, headers in client.calls))

    def test_without_validators_the_plain_client_get_is_used(self):
        client = MagicMock()
        client.get.return_value = ({'state': 'ok', 'status': 200}, b'')
        ats.fetch_feed(client, 'html_jobs', 'https://acme.example/jobs', 'https://acme.example/jobs',
                       conditional_headers={})
        client.get.assert_called_once_with('https://acme.example/jobs')


class GoneFeedTests(unittest.TestCase):
    def _session(self, rows):
        session = MagicMock()
        session.execute.return_value.all.return_value = rows
        return session

    def _rows(self, statuses, oldest_hours):
        now = utcnow()
        step = oldest_hours / max(1, len(statuses) - 1)
        return [SimpleNamespace(http_status=status, started_at=now - timedelta(hours=oldest_hours - index * step))
                for index, status in enumerate(statuses)]

    def test_consecutive_gone_responses_over_the_span_pause_the_feed(self):
        feed, run = SimpleNamespace(id=1), SimpleNamespace(id=9)
        rows = self._rows([404] * (worker.GONE_FEED_CONSECUTIVE_SCANS - 1), worker.GONE_FEED_MIN_SPAN_HOURS + 1)
        self.assertTrue(worker._feed_is_gone(self._session(rows), feed, run, 410, utcnow()))

    def test_short_streaks_mixed_statuses_and_other_errors_do_not_pause(self):
        feed, run = SimpleNamespace(id=1), SimpleNamespace(id=9)
        count = worker.GONE_FEED_CONSECUTIVE_SCANS - 1
        span = worker.GONE_FEED_MIN_SPAN_HOURS + 1
        self.assertFalse(worker._feed_is_gone(self._session(self._rows([404] * (count - 1), span)),
                                              feed, run, 404, utcnow()))
        self.assertFalse(worker._feed_is_gone(self._session(self._rows([404] * (count - 1) + [200], span)),
                                              feed, run, 404, utcnow()))
        self.assertFalse(worker._feed_is_gone(self._session(self._rows([404] * count, 1)),
                                              feed, run, 404, utcnow()))
        session = self._session(self._rows([404] * count, span))
        self.assertFalse(worker._feed_is_gone(session, feed, run, 500, utcnow()))
        session.execute.assert_not_called()

    def test_pause_disables_the_feed_and_explains_why(self):
        feed = SimpleNamespace(id=1, feed_url='https://gone.example/jobs', enabled=True, status='failed',
                               last_error=None, next_scan_at=utcnow(), lease_until=utcnow(),
                               pending_search_scopes=None)
        run = SimpleNamespace(finished_at=None, status='running', http_status=None, error=None)
        with self.assertLogs(worker.LOG, level='WARNING'):
            worker._pause_gone_feed(feed, run, 410, utcnow())
        self.assertFalse(feed.enabled)
        self.assertEqual(feed.status, 'gone')
        self.assertIsNone(feed.next_scan_at)
        self.assertEqual(run.status, 'gone')
        self.assertIn('410', feed.last_error)


class ArbeitsagenturThrottleTests(unittest.TestCase):
    def _request(self, manifest, jobs):
        import json

        def fake_acquire(capture_dir, **_kwargs):
            capture_dir.mkdir(parents=True)
            (capture_dir / 'snapshot.json').write_text(json.dumps({'jobs': jobs}))
            return manifest

        feed = SimpleNamespace(id=1, source_config={'terms': ['Fixed']}, source_revision=1)
        with patch('hiring_scraper.regional.acquire', side_effect=fake_acquire):
            return worker._request_arbeitsagentur(feed, {'search_scope': 'radius', 'city': 'Bonn'})

    def test_throttle_without_jobs_reschedules_after_retry_after(self):
        metadata, _body = self._request({'state': 'throttled', 'stop_reason': 'throttled',
                                         'retry_after_seconds': 120.4}, [])
        self.assertEqual((metadata['state'], metadata['status'], metadata['retry_after']), ('http_error', 429, '120'))

    def test_throttle_with_jobs_keeps_a_windowed_capture(self):
        row = {'external_id': 'r1', 'title': 'Engineer', 'url': 'https://example.test/r1'}
        metadata, _body = self._request({'state': 'throttled', 'stop_reason': 'throttled'}, [row])
        self.assertEqual(metadata['state'], 'ok')
        self.assertTrue(metadata['parsed_feed']['windowed'])
        self.assertFalse(metadata['parsed_feed']['complete'])


class RuntimeIndexTests(unittest.TestCase):
    def _ddl(self, table, name):
        index = next(index for index in table.indexes if index.name == name)
        return str(CreateIndex(index).compile(dialect=postgresql.dialect()))

    def test_models_declare_hot_path_indexes(self):
        self.assertIn('lower(domain)', self._ddl(Company.__table__, 'ix_companies_lower_domain'))
        self.assertIn('(source_hash)', self._ddl(JobAnalysis.__table__, 'ix_job_analyses_source_hash'))
        ddl = self._ddl(Job.__table__, 'ix_jobs_feed_description_md5')
        self.assertIn('feed_id, md5(description)', ddl)
        self.assertIn('WHERE description IS NOT NULL', ddl)

    def test_runtime_schema_is_idempotent_and_matches_models(self):
        from hiring_scraper.app import database
        names = {name for name, _sql in database.RUNTIME_INDEXES}
        self.assertEqual(names, {'ix_companies_lower_domain', 'ix_job_analyses_source_hash',
                                 'ix_jobs_feed_description_md5'})
        for _name, sql in database.RUNTIME_INDEXES:
            self.assertIn('IF NOT EXISTS', sql)
            self.assertIn('CONCURRENTLY', sql)
        self.assertTrue(all('IF NOT EXISTS' in sql for sql in database.RUNTIME_COLUMNS))
        self.assertIn('failure_count', JobSearchRefresh.__table__.c)
        self.assertIn('interactive', JobSearchRefresh.__table__.c)

    def test_invalid_leftover_index_is_rebuilt(self):
        from hiring_scraper.app import database
        connection = MagicMock()
        connection.execute.return_value.scalar.return_value = False
        database._ensure_concurrent_index(connection, 'ix_demo', 'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_demo ON t (c)')
        statements = [str(call.args[0]) for call in connection.execute.call_args_list]
        self.assertIn('DROP INDEX CONCURRENTLY IF EXISTS ix_demo', statements)
        self.assertEqual(statements[-1], 'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_demo ON t (c)')


class ContainerPoolTests(unittest.TestCase):
    def test_discovery_pool_covers_its_threads_and_stack_stays_under_max_connections(self):
        entrypoint = _load_entrypoint()
        with patch.dict('os.environ', {}, clear=False):
            for name in ('CAREER_DISCOVERY_WORKERS', 'HOMEPAGE_RESOLUTION_SLOTS'):
                __import__('os').environ.pop(name, None)
            discovery = entrypoint._worker_pool('discovery_worker')
            self.assertGreaterEqual(int(discovery['HIRING_DB_POOL_SIZE']), discovery_worker.MAX_CRAWL_WORKERS + 1)
            total = 0
            for module in entrypoint.WORKER_MODULES:
                pool = entrypoint._worker_pool(module)
                total += int(pool['HIRING_DB_POOL_SIZE']) + int(pool['HIRING_DB_MAX_OVERFLOW'])
            total += int(entrypoint.API_POOL['HIRING_DB_POOL_SIZE']) + int(entrypoint.API_POOL['HIRING_DB_MAX_OVERFLOW'])
        self.assertLessEqual(total, 85)

    def test_discovery_pool_follows_configured_worker_count(self):
        entrypoint = _load_entrypoint()
        with patch.dict('os.environ', {'CAREER_DISCOVERY_WORKERS': '16', 'HOMEPAGE_RESOLUTION_SLOTS': '2'}):
            self.assertEqual(entrypoint._worker_pool('discovery_worker')['HIRING_DB_POOL_SIZE'], '19')
        with patch.dict('os.environ', {'CAREER_DISCOVERY_WORKERS': 'bogus'}):
            self.assertEqual(entrypoint._worker_pool('discovery_worker')['HIRING_DB_POOL_SIZE'], '10')


class HomepageSlotTests(unittest.TestCase):
    def _run(self, *, homepage_claims, max_workers=8, slots=1):
        processed = {'company': [], 'homepage': []}
        companies = iter(range(100))
        homepages = iter(homepage_claims)
        with patch.object(discovery_worker, 'HOMEPAGE_RESOLUTION_SLOTS', slots), \
                patch.object(discovery_worker, '_prepare_cycle', return_value=None), \
                patch.object(discovery_worker, '_claim_campaign_companies', return_value=[]), \
                patch.object(discovery_worker, '_claim_due_companies',
                             side_effect=lambda limit: [(next(companies), 1) for _ in range(limit)]), \
                patch.object(discovery_worker, '_claim_due_homepage_resolution',
                             side_effect=lambda: next(homepages, None)), \
                patch.object(discovery_worker, '_process_claimed_company',
                             side_effect=lambda claim: processed['company'].append(claim)), \
                patch.object(discovery_worker, '_process_homepage_resolution',
                             side_effect=lambda claim: processed['homepage'].append(claim)):
            self.assertTrue(discovery_worker.process_batch(max_workers=max_workers))
        return processed

    def test_homepage_resolution_is_not_starved_by_a_career_backlog(self):
        processed = self._run(homepage_claims=[('home', 1, 't')])
        self.assertEqual(processed['homepage'], [('home', 1, 't')])
        self.assertEqual(len(processed['company']), 7)

    def test_unused_reserved_slot_returns_to_career_work(self):
        processed = self._run(homepage_claims=[])
        self.assertEqual(processed['homepage'], [])
        self.assertEqual(len(processed['company']), 8)


class ProfileMatchPacingTests(unittest.TestCase):
    def _loop(self, index_results, dirty_results):
        sleeps = []

        class FakeStop:
            def is_set(self):
                return False

            def wait(self, timeout):
                sleeps.append(timeout)
                return False

        with patch.object(profile_match_worker, 'STOP', FakeStop()), \
                patch.object(profile_match_worker, 'install_stop_handlers'), \
                patch.object(profile_match_worker, 'refresh_profile_match_indexes_once',
                             side_effect=[*index_results, KeyboardInterrupt]), \
                patch.object(profile_match_worker, 'refresh_dirty_job_matches_once', side_effect=dirty_results), \
                patch.object(profile_match_worker, 'prepare_once'), \
                patch.object(profile_match_worker.scrape_filter, 'reconcile_once', return_value=False), \
                patch.object(profile_match_worker.cleanup, 'cleanup_once', return_value={}):
            with self.assertRaises(KeyboardInterrupt):
                profile_match_worker.main()
        return sleeps

    def test_active_backfill_runs_without_idle_sleep(self):
        self.assertEqual(self._loop([True, True], [False, False]), [])

    def test_idle_and_failed_cycles_sleep(self):
        self.assertEqual(len(self._loop([False], [False])), 1)
        with self.assertLogs(profile_match_worker.LOG, level='WARNING'):
            self.assertEqual(len(self._loop([True], [RuntimeError('boom')])), 1)


class SnapshotRetryTests(unittest.TestCase):
    def test_retry_delay_is_exponential_and_capped(self):
        delays = [search_snapshots.search_refresh_retry_delay(n) for n in range(1, 12)]
        self.assertEqual(delays[:4], [5.0, 10.0, 20.0, 40.0])
        self.assertTrue(all(later >= earlier for earlier, later in zip(delays, delays[1:])))
        self.assertEqual(delays[-1], search_snapshots._SEARCH_SNAPSHOT_RETRY_MAX_SECONDS)

    def test_claim_prefers_interactive_requests(self):
        session = MagicMock()
        session.scalars.return_value.first.return_value = None
        factory = MagicMock()
        factory.begin.return_value.__enter__.return_value = session
        with patch.object(search_snapshots, 'SessionLocal', factory):
            search_snapshots._claim_search_snapshot_refresh()
        statement = session.scalars.call_args.args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        order = sql.split('ORDER BY', 1)[1]
        self.assertLess(order.index('interactive DESC'), order.index('requested_at'))

    def test_failed_refresh_backs_off_and_counts_failures(self):
        session = MagicMock()
        session.execute.return_value.rowcount = 0
        factory = MagicMock()
        factory.begin.return_value.__enter__.return_value = session
        with patch.object(search_snapshots, 'SessionLocal', factory):
            search_snapshots._finish_search_snapshot_refresh('key', 'token', utcnow(), retry=True)
        statements = [call.args[0] for call in session.execute.call_args_list]
        self.assertTrue(str(statements[0]).startswith('DELETE FROM job_search_snapshot_refreshes'))
        self.assertIn('failure_count >=', str(statements[0]))
        update = str(statements[1].compile(dialect=postgresql.dialect()))
        self.assertIn('failure_count=(job_search_snapshot_refreshes.failure_count +', update)
        self.assertIn('CASE', update)


if __name__ == '__main__':
    unittest.main()
