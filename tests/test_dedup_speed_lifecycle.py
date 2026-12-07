"""Cross-board dedup, stable HTML ids, search/embedding speed and worker lifecycle (no database)."""
import os
import signal
import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy.sql.elements import TextClause

from hiring_scraper.app import board_scope, discovery_worker, search_snapshots, semantic_search_worker, worker
from hiring_scraper.app.worker_lifecycle import LeaseHeartbeat, install_stop_handlers
from hiring_scraper.html_jobs import (
    _dedicated_destination, _stabilize_ids, _stable_id, adopt_legacy_external_ids, extract_html_jobs,
)


def posting(job_id, *, title='Senior Backend Engineer (m/w/d)', location='München', posted='2026-11-02',
            employer=7, url=None, locations=()):
    company = SimpleNamespace(id=100 + job_id, category='employer', source='test')
    feed = SimpleNamespace(provider='html_jobs', company_id=company.id, tenant=None, company=company)
    return SimpleNamespace(
        id=job_id, feed_id=job_id, external_id=str(job_id), url=url or f'https://board{job_id}.example/jobs/{job_id}',
        raw_metadata={}, feed=feed, employer_company_id=employer, date_posted=posted, title=title,
        location_text=location, locations=[SimpleNamespace(label=label) for label in locations],
        vacancy_group_id=None, is_active=True, description='x' * job_id)


def shared(left, right):
    return set(board_scope.vacancy_keys(left)) & set(board_scope.vacancy_keys(right))


class CrossBoardVacancyKeyTests(unittest.TestCase):
    def test_location_formatting_and_a_few_days_still_share_a_window_key(self):
        left = posting(1, location='80331 München, Bayern, Deutschland', posted='2026-11-02')
        right = posting(2, location='München', posted='2026-11-05')
        keys = shared(left, right)
        self.assertTrue(keys)
        self.assertTrue(all(key[0] == 'employer-vacancy-window' for key in keys))
        self.assertEqual(len(board_scope.deduplicate_jobs([left, right])), 1)

    def test_structured_location_labels_drive_the_place(self):
        left = posting(1, location=None, locations=['München, DE'])
        right = posting(2, location='München (Hybrid)', posted='2026-11-03')
        self.assertTrue(shared(left, right))

    def test_every_pair_at_most_three_days_apart_shares_and_over_six_never_does(self):
        base = posting(1, posted='2026-01-01')
        for start in range(0, 14):
            first = posting(1, posted=f'2026-01-{1 + start:02d}')
            for gap in range(0, 4):
                second = posting(2, posted=f'2026-01-{1 + start + gap:02d}')
                self.assertTrue(shared(first, second), (start, gap))
            for gap in range(7, 12):
                second = posting(2, posted=f'2026-01-{1 + start + gap:02d}')
                self.assertFalse(shared(first, second), (start, gap))
        self.assertFalse(shared(base, posting(2, posted='2026-03-01')))

    def test_other_city_title_or_employer_stay_separate(self):
        left = posting(1)
        self.assertFalse(shared(left, posting(2, location='Berlin')))
        self.assertFalse(shared(left, posting(2, title='Junior Frontend Engineer (m/w/d)')))
        self.assertFalse(shared(left, posting(2, employer=8)))
        self.assertFalse(shared(left, posting(2, title='Initiativbewerbung')))

    def test_exact_employer_vacancy_key_is_unchanged(self):
        keys = board_scope.vacancy_keys(posting(1, location='München'))
        self.assertIn(('employer-vacancy', 7, 'senior backend engineer m w d', 'munchen', '2026-11-02'), keys)

    def test_missing_or_bad_dates_add_no_window_key(self):
        for posted in (None, '', 'soon', '2026-13-40'):
            keys = board_scope.vacancy_keys(posting(1, posted=posted))
            self.assertFalse([key for key in keys if key[0] == 'employer-vacancy-window'], posted)


def json_ld(*postings):
    import json
    scripts = ''.join(f'<script type="application/ld+json">{json.dumps(item)}</script>' for item in postings)
    return f'<html><head><title>Jobs</title></head><body>{scripts}</body></html>'


def job_posting(title, url):
    return {'@context': 'https://schema.org', '@type': 'JobPosting', 'title': title, 'url': url,
            'description': 'Build reliable services for our customers. ' * 5,
            'jobLocation': {'@type': 'Place', 'address': {'addressLocality': 'Berlin', 'addressCountry': 'DE'}}}


class StableHtmlIdTests(unittest.TestCase):
    def test_title_edit_on_a_dedicated_url_keeps_the_id(self):
        url = 'https://example.org/jobs/4711-backend-engineer'
        before = extract_html_jobs(json_ld(job_posting('Backend Engineer', url)), url)['jobs']
        after = extract_html_jobs(json_ld(job_posting('Backend Engineer (m/w/d)', url)), url)['jobs']
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0]['id'], after[0]['id'])
        self.assertNotEqual(before[0]['raw_metadata']['legacy_external_id'],
                            after[0]['raw_metadata']['legacy_external_id'])

    def test_listing_links_and_identity_queries_are_dedicated(self):
        page = 'https://example.org/careers'
        self.assertEqual(_dedicated_destination('https://Example.org/careers?gh_jid=123&utm_source=x', page),
                         'example.org/careers?gh_jid=123')
        self.assertEqual(_dedicated_destination('https://example.org/careers/backend-engineer', page),
                         'example.org/careers/backend-engineer')
        self.assertIsNone(_dedicated_destination('https://example.org/careers', page))
        self.assertIsNone(_dedicated_destination('https://example.org/careers?lang=de', page))
        self.assertIsNone(_dedicated_destination('https://example.org/careers?id=abc', page))
        self.assertIsNone(_dedicated_destination('https://example.org/jobs/apply', page))

    def test_postings_sharing_one_generic_url_keep_title_ids(self):
        url = 'https://example.org/jobs/4711'
        jobs = [{'title': title, 'url': url, 'id': _stable_id(title, url), 'raw_metadata': {}}
                for title in ('Backend Engineer', 'Data Engineer')]
        _stabilize_ids(jobs, 'https://example.org/careers')
        self.assertEqual([job['id'] for job in jobs], [_stable_id(job['title'], url) for job in jobs])
        self.assertTrue(all('legacy_external_id' not in job['raw_metadata'] for job in jobs))
        source = [{'title': 'Backend Engineer', 'url': url + '-x', 'id': 'ats-1', 'raw_metadata': {}}]
        _stabilize_ids(source, 'https://example.org/careers')
        self.assertEqual(source[0]['id'], 'ats-1')
        listing = 'https://example.org/karriere'
        jobs = [{'title': title, 'url': listing, 'id': _stable_id(title, listing), 'raw_metadata': {}}
                for title in ('Backend Engineer', 'Data Engineer')]
        _stabilize_ids(jobs, listing)
        self.assertEqual(len({job['id'] for job in jobs}), 2)
        self.assertTrue(all('legacy_external_id' not in job['raw_metadata'] for job in jobs))

    def test_stored_rows_are_rekeyed_from_their_legacy_id(self):
        old = SimpleNamespace(external_id='old')
        other = SimpleNamespace(external_id='keep')
        current = {'old': old, 'keep': other}
        moved = adopt_legacy_external_ids(current, [
            {'id': 'new', 'raw_metadata': {'legacy_external_id': 'old'}},
            {'id': 'keep2', 'raw_metadata': {'legacy_external_id': 'keep'}},
            {'id': 'keep', 'raw_metadata': {}},
        ])
        self.assertEqual(moved, [('old', 'new')])
        self.assertIs(current['new'], old)
        self.assertEqual(old.external_id, 'new')
        self.assertIs(current['keep'], other)


class NativeAtsDeferralTests(unittest.TestCase):
    def test_native_set_covers_structured_providers(self):
        for provider in ('greenhouse', 'lever', 'ashby', 'personio', 'smartrecruiters', 'recruitee'):
            self.assertIn(provider, discovery_worker.NATIVE_ATS_PROVIDERS)
        self.assertNotIn('html_jobs', discovery_worker.NATIVE_ATS_PROVIDERS)

    def test_html_jobs_with_ats_twins_do_not_defer(self):
        native = [{'title': 'Backend Engineer (m/w/d)', 'url': 'https://boards.greenhouse.io/x/jobs/1'},
                  {'title': 'Sales', 'url': 'https://x.example/jobs/sales',
                   'raw_metadata': {'careers_url': 'https://x.example/o/sales'}}]
        self.assertTrue(discovery_worker.native_jobs_cover_html(
            [('Backend Engineer (w/m/d)', 'https://x.example/karriere#1'),
             ('Vertrieb', 'https://x.example/o/sales')], native))
        self.assertFalse(discovery_worker.native_jobs_cover_html(
            [('Existing role', 'https://x.example/jobs/role')], native))

    def test_defer_only_with_uncovered_active_html_jobs(self):
        session = MagicMock()
        session.execute.return_value.all.return_value = []
        self.assertFalse(discovery_worker._defer_native_feed(session, 1, []))
        session.execute.return_value.all.return_value = [('Existing role', 'https://x.example/jobs/1')]
        self.assertTrue(discovery_worker._defer_native_feed(session, 1, [{'title': 'Other', 'url': 'https://a/b'}]))
        self.assertFalse(discovery_worker._defer_native_feed(
            session, 1, [{'title': 'Existing role', 'url': 'https://a/b'}]))


class IncrementalSemanticPageTests(unittest.TestCase):
    def test_each_page_iteration_scores_only_the_new_chunk(self):
        chunks = [[SimpleNamespace(id=start + index, semantic_distance=0.1) for index in range(size)]
                  for start, size in ((0, 1000), (1000, 1000), (2000, 500))]
        added = []

        class Recorder:
            def __init__(self, *args):
                pass

            def add(self, _session, ids):
                added.append(list(ids))

            def result(self):
                return [], 0, {}

        def execute(statement, *args, **kwargs):
            result = MagicMock()
            result.all.return_value = [] if isinstance(statement, TextClause) or not chunks else chunks.pop(0)
            return result

        session = MagicMock()
        session.scalar.return_value = 2500
        session.execute.side_effect = execute
        session.scalars.return_value.all.return_value = []
        with patch.object(search_snapshots, '_ScopedWinners', Recorder):
            search_snapshots.semantic_jobs_page(
                session, [0.0] * 384, latitude=49.0, longitude=8.4, radius_km=25,
                place='Karlsruhe', country='de', location_scope='area', work_style='any',
                company_id=None, state=None, employer_country=None, profile=None,
                offset=0, limit=20, job_status=None)
        self.assertEqual([len(ids) for ids in added], [1000, 1000, 500])
        flattened = [value for ids in added for value in ids]
        self.assertEqual(len(flattened), len(set(flattened)))

    def test_accumulator_matches_one_shot_grouping(self):
        jobs = {index: SimpleNamespace(id=index, is_active=True, description='d' * index, locations=[],
                                       raw_metadata={}, key=index % 3) for index in range(1, 10)}

        def scalars(statement):
            ids = sorted(statement.compile().params.values())[0]
            result = MagicMock()
            result.unique.return_value.all.return_value = [jobs[value] for value in ids]
            return result

        session = MagicMock()
        session.scalars.side_effect = scalars
        with patch.object(search_snapshots, '_search_scope', return_value={'eligible': True}), \
                patch.object(search_snapshots, 'vacancy_keys', side_effect=lambda job: [('k', job.key)]):
            args = (49.0, 8.4, 25, 'Karlsruhe', 'de', 'area', None, None)
            whole = search_snapshots._scoped_candidate_winners(session, list(range(1, 10)), *args)
            streamed = search_snapshots._ScopedWinners(*args)
            for chunk in ([1, 2, 3], [4, 5, 6], [7, 8, 9]):
                streamed.add(session, chunk)
        self.assertEqual(whole, streamed.result())
        self.assertEqual([job_id for job_id, _scope in whole[0]], [7, 8, 9])


@contextmanager
def fake_session_local(session):
    factory = MagicMock()
    factory.begin.return_value.__enter__.return_value = session
    factory.return_value.__enter__.return_value = session
    with patch.object(semantic_search_worker, 'SessionLocal', factory):
        yield factory


class SemanticIndexerTests(unittest.TestCase):
    def test_job_text_is_bounded_and_keeps_facts_after_a_long_description(self):
        job = SimpleNamespace(title='Engineer', description='lorem ' * 4000, location_text='Karlsruhe',
                              employment_type='full_time', schedule=None, work_arrangement='hybrid',
                              department=None, seniority='senior')
        value = semantic_search_worker._job_text(job)
        self.assertLessEqual(len(value), semantic_search_worker.JOB_TEXT_CHARS)
        self.assertTrue(value.startswith('passage: Job title: Engineer. description: lorem'))
        self.assertIn('location: Karlsruhe', value)
        self.assertIn('seniority: senior', value)
        short = SimpleNamespace(title='Engineer', description=None, location_text=None, employment_type=None,
                                schedule=None, work_arrangement=None, department=None, seniority=None)
        self.assertEqual(semantic_search_worker._job_text(short), 'passage: Job title: Engineer')

    def test_claim_leases_the_batch_with_one_update(self):
        session = MagicMock()
        session.execute.return_value.all.return_value = [('job', 1), ('job', 2), ('company', 3)]
        with fake_session_local(session):
            token, rows = semantic_search_worker._claim_refreshes()
        self.assertEqual(rows, [('job', 1), ('job', 2), ('company', 3)])
        updates = [call.args[0] for call in session.execute.call_args_list
                   if str(call.args[0]).startswith('UPDATE')]
        self.assertEqual(len(updates), 1)
        self.assertIn('IN', str(updates[0]))

    def test_delete_refreshes_is_one_statement(self):
        session = MagicMock()
        semantic_search_worker._delete_refreshes(session, [('job', 1), ('job', 2)], 'token')
        self.assertEqual(session.execute.call_count, 1)
        self.assertTrue(str(session.execute.call_args.args[0]).startswith('DELETE'))
        semantic_search_worker._delete_refreshes(session, [], 'token')
        self.assertEqual(session.execute.call_count, 1)

    def test_cursor_resumes_from_database_once_and_persists_progress(self):
        session = MagicMock()
        session.scalar.return_value = 1234
        with patch.dict(semantic_search_worker._backfill_cursor, {'company': 0, 'job': 0}), \
                patch.object(semantic_search_worker, '_backfill_loaded', set()):
            semantic_search_worker._resume_backfill_cursor(session, 'job')
            self.assertEqual(semantic_search_worker._backfill_cursor['job'], 1234)
            session.scalar.return_value = 1
            semantic_search_worker._resume_backfill_cursor(session, 'job')
            self.assertEqual(semantic_search_worker._backfill_cursor['job'], 1234)
            with patch.object(semantic_search_worker, '_persist_backfill_cursor') as persist, \
                    patch.object(semantic_search_worker, '_has_pending_refreshes', return_value=True):
                semantic_search_worker._commit_backfill_progress([('job', 5)], {'job': (5000, False)})
                semantic_search_worker._commit_backfill_progress([('job', 5)], {'job': (5000, False)})
            persist.assert_called_once_with('job', 5000)
            self.assertEqual(semantic_search_worker._backfill_cursor['job'], 5000)

    def test_cursor_resume_degrades_without_the_runtime_column(self):
        from sqlalchemy.exc import ProgrammingError
        session = MagicMock()
        session.scalar.side_effect = ProgrammingError('SELECT', {}, Exception('missing column'))
        with patch.dict(semantic_search_worker._backfill_cursor, {'company': 0, 'job': 7}), \
                patch.object(semantic_search_worker, '_backfill_loaded', set()), \
                self.assertLogs(semantic_search_worker.LOG, level='WARNING'):
            semantic_search_worker._resume_backfill_cursor(session, 'job')
            self.assertEqual(semantic_search_worker._backfill_cursor['job'], 7)

    def test_runtime_column_is_declared(self):
        from hiring_scraper.app import database
        from hiring_scraper.app.models import SemanticSearchIndexState
        self.assertIn('backfill_cursor', SemanticSearchIndexState.__table__.c)
        self.assertIsNone(SemanticSearchIndexState.__table__.c.backfill_cursor.default)
        self.assertTrue(any('backfill_cursor' in sql and 'IF NOT EXISTS' in sql for sql in database.RUNTIME_COLUMNS))

    def test_index_loop_stops_between_batches(self):
        stop = threading.Event()
        calls = []

        def batch():
            calls.append(1)
            stop.set()
            return True

        with patch.object(semantic_search_worker, 'process_index_batch', side_effect=batch):
            semantic_search_worker._index_loop(stop)
        self.assertEqual(calls, [1])


class LifecycleTests(unittest.TestCase):
    def test_heartbeat_renews_until_stopped(self):
        beats = []
        with LeaseHeartbeat(lambda: beats.append(1) or True, 0.01, name='test') as heartbeat:
            deadline = time.monotonic() + 2
            while len(beats) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
        count = len(beats)
        time.sleep(0.05)
        self.assertGreaterEqual(count, 3)
        self.assertEqual(len(beats), count)
        self.assertFalse(heartbeat.lost)

    def test_heartbeat_survives_errors_and_stops_when_lease_is_lost(self):
        results = iter([RuntimeError('db blip'), False])

        def renew():
            value = next(results)
            if isinstance(value, Exception):
                raise value
            return value

        heartbeat = LeaseHeartbeat(renew, 0.01, name='test')
        with self.assertLogs('hiring_scraper.worker_lifecycle', level='WARNING'):
            heartbeat.start()
            deadline = time.monotonic() + 2
            while not heartbeat.lost and time.monotonic() < deadline:
                time.sleep(0.01)
            heartbeat.stop()
        self.assertTrue(heartbeat.lost)

    def test_stop_handlers_only_install_in_the_main_thread_and_set_the_event(self):
        stop = threading.Event()
        installed = []
        thread = threading.Thread(target=lambda: installed.append(install_stop_handlers(stop)))
        thread.start()
        thread.join()
        self.assertEqual(installed, [False])
        previous = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            self.assertTrue(install_stop_handlers(stop, name='test', grace_seconds=0))
            os.kill(os.getpid(), signal.SIGTERM)
            deadline = time.monotonic() + 2
            while not stop.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(stop.is_set())
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def test_stop_signal_exits_within_the_grace_period_even_when_work_hangs(self):
        import subprocess
        import sys
        import textwrap
        script = textwrap.dedent('''
            import os, signal, threading, time
            from hiring_scraper.app.worker_lifecycle import install_stop_handlers
            stop = threading.Event()
            install_stop_handlers(stop, name="hung worker", grace_seconds=0.5)
            os.kill(os.getpid(), signal.SIGTERM)
            # A database call stuck behind a slow disk never returns.
            threading.Event().wait(30)
        ''')
        started = time.monotonic()
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn(b'did not stop within', result.stderr)

    def test_stop_deadline_fires_when_the_signal_lands_inside_the_events_lock(self):
        import subprocess
        import sys
        import textwrap
        # The main thread holds the stop event's condition lock when SIGTERM
        # arrives; a handler that called stop.set() itself would deadlock.
        script = textwrap.dedent('''
            import os, signal, threading
            from hiring_scraper.app.worker_lifecycle import install_stop_handlers
            stop = threading.Event()
            install_stop_handlers(stop, name="locked worker", grace_seconds=0.5)
            with stop._cond:
                os.kill(os.getpid(), signal.SIGTERM)
                threading.Event().wait(30)
        ''')
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b'did not stop within', result.stderr)

    def test_backoff_stretches_idle_polls_and_database_failures(self):
        from hiring_scraper.app.worker_lifecycle import Backoff
        backoff = Backoff(3, idle_max=30, failure_max=120)
        idle = [backoff.idle() for _ in range(10)]
        self.assertEqual(idle[0], 3)
        self.assertEqual(idle[-1], 30)
        self.assertEqual(idle, sorted(idle))
        failures = [backoff.failure() for _ in range(10)]
        self.assertLessEqual(failures[0], 3 * 1.25)
        self.assertGreaterEqual(failures[-1], 120 * 0.75)
        backoff.reset()
        self.assertEqual(backoff.idle(), 3)
        # Days of idling or an outage never overflow the exponent.
        self.assertEqual([backoff.idle() for _ in range(5000)][-1], 30)
        self.assertLessEqual([backoff.failure() for _ in range(5000)][-1], 120 * 1.25)

    def test_feed_worker_drains_after_the_current_scan(self):
        stop = threading.Event()
        scans = []

        def scan():
            scans.append(1)
            stop.set()
            return True

        with patch.object(worker, 'ensure_default_job_feeds', return_value=0), \
                patch.object(worker, 'scan_once', side_effect=scan):
            worker.run_forever(stop)
        self.assertEqual(scans, [1])

    def test_discovery_worker_drains_after_the_current_batch(self):
        stop = threading.Event()
        batches = []

        def batch(**_kwargs):
            batches.append(1)
            stop.set()
            return True

        with patch.object(discovery_worker, 'process_batch', side_effect=batch):
            discovery_worker.run_forever(stop)
        self.assertEqual(batches, [1])

    def test_feed_scan_heartbeats_only_while_fetching(self):
        feed = SimpleNamespace(source_revision=3, provider='greenhouse')
        session = MagicMock()
        session.scalars.return_value.first.return_value = feed
        factory = MagicMock()
        factory.return_value.__enter__.return_value = session
        order = []

        class Heartbeat:
            def __init__(self, renew, interval, name):
                self.renew = renew

            def __enter__(self):
                order.append('start')

            def __exit__(self, *_exc):
                order.append('stop')

        with patch.object(worker, '_claim_due_feed', return_value=(1, 2, 3, None)), \
                patch.object(worker, 'SessionLocal', factory), \
                patch.object(worker, 'LeaseHeartbeat', Heartbeat), \
                patch.object(worker, '_request', side_effect=lambda *a, **k: order.append('fetch') or ({}, b'')), \
                patch.object(worker, '_persist_result', side_effect=lambda *a, **k: order.append('persist')):
            self.assertTrue(worker.scan_once())
        self.assertEqual(order, ['start', 'fetch', 'stop', 'persist'])

    def test_lease_renewal_reports_a_lost_lease(self):
        session = MagicMock()
        factory = MagicMock()
        factory.begin.return_value.__enter__.return_value = session
        for module, renew in ((worker, lambda: worker._renew_feed_lease(1, 2, 3)),
                              (discovery_worker, lambda: discovery_worker._renew_discovery_lease(1, 2))):
            with patch.object(module, 'SessionLocal', factory):
                session.execute.return_value.rowcount = 1
                self.assertTrue(renew())
                session.execute.return_value.rowcount = 0
                self.assertFalse(renew())
            statement = str(session.execute.call_args.args[0])
            self.assertTrue(statement.startswith('UPDATE'))
            self.assertIn('EXISTS', statement)


if __name__ == '__main__':
    unittest.main()
