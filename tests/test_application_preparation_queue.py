import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import application_preparation_queue as queue
from hiring_scraper.app import application_preparation_worker as worker
from hiring_scraper.app.models import ApplicationPreparationTask, Company, Job, JobFeed, UserProfile, utcnow
from tests import pg


class ApplicationPreparationQueueTests(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        with self.sessions.begin() as session:
            session.add(UserProfile(id=1, name='Queue'))
            feed = JobFeed(company=Company(source='test', source_id='queue', name='Employer'),
                           provider='rss', feed_url='https://example.test/jobs.xml', status='parsed')
            session.add(feed)
            session.flush()
            session.add_all([Job(id=job_id, feed_id=feed.id, external_id=str(job_id), title='Role',
                                 url=f'https://example.test/{job_id}') for job_id in (2, 3, 4)])
        factory = patch.object(queue, 'SessionLocal', self.sessions)
        factory.start()
        self.addCleanup(factory.stop)

    def test_expired_worker_is_fenced_and_replacement_resumes_checkpoints(self):
        record = queue.enqueue_task(1, 2, 'prepare', {'job_id': 2})
        self.assertEqual(queue.enqueue_task(1, 2, 'prepare', {'job_id': 2})['id'], record['id'])
        key, token, _ = queue._claim()
        expired = queue.Progress(key, token, {})
        expired.checkpoint('draft', {'title': 'Saved work'})
        self.assertIsNone(queue._claim())
        with self.sessions.begin() as session:
            session.get(ApplicationPreparationTask, key).lease_until = utcnow() - timedelta(seconds=1)

        def run(profile_id, request, progress):
            self.assertEqual((profile_id, request), (1, {'job_id': 2}))
            self.assertEqual(progress.load('draft'), {'title': 'Saved work'})
            self.assertTrue(expired.cancelled())
            self.assertFalse(expired._update(finish=True, state='failed'))
            return {'package': 'replacement result'}

        self.assertTrue(queue.process_once(run))
        with self.sessions() as session:
            final = queue.status(session, *key)
        self.assertEqual(final['state'], 'completed')
        self.assertEqual(final['result'], {'package': 'replacement result'})

    def test_old_automatic_tasks_expire_without_affecting_pending_work(self):
        queue.enqueue_task(1, 2, 'prepare', {'job_id': 2}, automatic=True)
        self.assertTrue(queue.process_once(lambda *_: {}))
        queue.enqueue_task(1, 3, 'prepare', {'job_id': 3}, automatic=True)
        with self.sessions.begin() as session:
            for job_id in (2, 3):
                session.get(ApplicationPreparationTask, (1, job_id)).updated_at = utcnow() - timedelta(days=8)
        queue.prune_finished()
        with self.sessions() as session:
            self.assertIsNone(queue.status(session, 1, 2))
            self.assertEqual(queue.status(session, 1, 3)['state'], 'running')

    def test_unclaimed_cancellation_prevents_execution(self):
        record = queue.enqueue_task(1, 2, 'prepare', {'job_id': 2})
        with self.sessions() as session:
            cancelled = queue.cancel(session, 1, 2, record['id'])
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertIsNone(queue._claim())

    def test_claims_your_own_requests_then_top_matches_then_other_automatic_work(self):
        queue.enqueue_task(1, 2, 'prepare', {'job_id': 2}, automatic=True)
        queue.enqueue_task(1, 3, 'prepare', {'job_id': 3}, automatic=True, extra={'top_match': True})
        queue.enqueue_task(1, 4, 'prepare', {'job_id': 4})
        self.assertEqual([queue._claim()[0][1] for _ in range(3)], [4, 3, 2])

    def test_auto_apply_work_does_not_use_up_the_top_match_slots(self):
        queue.enqueue_task(1, 2, 'prepare', {'job_id': 2}, automatic=True)
        with self.sessions() as session:
            self.assertEqual(queue.active_top_matches(session), 0)
        queue.enqueue_task(1, 3, 'prepare', {'job_id': 3}, automatic=True, extra={'top_match': True})
        with self.sessions() as session:
            self.assertEqual(queue.active_top_matches(session), 1)

    def test_second_lane_needs_waiting_work_and_measured_spare_quota(self):
        usage = {'available': True, 'allowed': True}
        calls = []

        def subscription_usage(*, limit_percent):
            calls.append(limit_percent)
            return usage

        now = [0.0]
        quota = worker.SpareQuota(clock=lambda: now[0])
        with patch('hiring_scraper.app.codex_runtime.subscription_usage', subscription_usage), \
                patch.object(worker, 'run', return_value={}):
            queue.enqueue_task(1, 2, 'prepare', {'job_id': 2})
            self.assertFalse(worker.process_extra_once(quota))
            self.assertEqual(calls, [])
            queue._claim()
            self.assertFalse(worker.process_extra_once(quota))
            queue.enqueue_task(1, 3, 'prepare', {'job_id': 3})
            for blocked in ({'available': True, 'allowed': False}, {'available': False, 'allowed': True}):
                usage = blocked
                now[0] += worker.QUOTA_CHECK_SECONDS
                self.assertFalse(worker.process_extra_once(quota))
            usage = {'available': True, 'allowed': True}
            self.assertFalse(worker.process_extra_once(quota))
            now[0] += worker.QUOTA_CHECK_SECONDS
            self.assertTrue(worker.process_extra_once(quota))
        self.assertEqual(calls, [worker.DEFAULT_PARALLEL_QUOTA_PERCENT] * 3)
        with self.sessions() as session:
            self.assertEqual(queue.status(session, 1, 3)['state'], 'completed')
            self.assertEqual(queue.status(session, 1, 2)['state'], 'running')

    def test_unreadable_quota_keeps_one_lane(self):
        with patch('hiring_scraper.app.codex_runtime.subscription_usage', side_effect=RuntimeError):
            self.assertFalse(worker.SpareQuota().check())
