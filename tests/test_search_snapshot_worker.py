import unittest


class SearchSnapshotWorkerTests(unittest.TestCase):
    def test_queued_refresh_runs_during_full_backfill_batches(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from sqlalchemy import func, select
        from sqlalchemy.orm import Session

        from hiring_scraper.app import search_snapshot_worker as worker, search_snapshots
        from hiring_scraper.app.models import Company, Job, JobFeed, JobSearchRefresh, JobSearchSnapshot
        from tests import pg

        engine = pg.engine(self)
        with Session(engine) as session:
            feed = JobFeed(
                company=Company(source='test', source_id='backlog', name='Employer'),
                provider='rss', feed_url='https://backlog.example/feed', status='parsed',
            )
            session.add_all([
                Job(feed=feed, external_id=str(i), title='Engineer', url=f'https://backlog.example/{i}')
                for i in range(5)
            ])
            session.commit()
            search_snapshots.enqueue_search_snapshot_refresh(session, {
                'latitude': None, 'longitude': None, 'radius_km': None, 'place': None,
                'country': 'DE', 'location_scope': 'area_remote', 'state': None,
                'employer_country': 'DE', 'company_id': None, 'query': None,
                'work_style': 'all', 'posting_status': 'open',
            })

        class StopWorker(Exception):
            pass

        clock = SimpleNamespace(monotonic=Mock(side_effect=[0.0, 1.0, StopWorker()]))
        with (
            pg.patched_session_local(engine),
            patch.object(worker, 'time', clock),
            patch.object(worker, 'BACKFILL_BATCH_SIZE', 2),
            patch.object(search_snapshots, '_SEARCH_SNAPSHOT_REFRESH_DELAY_SECONDS', 0),
            self.assertRaises(StopWorker),
        ):
            worker.main()

        with Session(engine) as session:
            self.assertGreater(session.scalar(select(func.count()).select_from(Job).where(
                Job.location_scope_version.is_(None)
            )), 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(JobSearchRefresh)), 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(JobSearchSnapshot)), 1)

    def test_prewarm_pass_skips_existing_requests_and_current_snapshots(self):
        from unittest.mock import patch

        from sqlalchemy import delete, event
        from sqlalchemy.orm import Session

        from hiring_scraper.app import search_snapshots as snapshots
        from hiring_scraper.app.models import JobSearchRefresh, JobSearchSnapshot, UserProfile, utcnow
        from tests import pg

        engine = pg.engine(self)
        now = utcnow()
        bucket = int(now.timestamp() // snapshots.SEARCH_SNAPSHOT_FRESHNESS_BUCKET_SECONDS)
        with Session(engine) as session:
            profile = UserProfile(name='Developer', preferences={
                'search_area': {'latitude': 49.0, 'longitude': 8.4, 'city': 'Karlsruhe'},
            })
            session.add(profile)
            session.commit()
            criteria = snapshots._profile_area_criteria(profile, bucket)
            generation = snapshots.search_generation(session)

        writes = []

        def capture(_conn, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
                writes.append(statement)

        with pg.patched_session_local(engine), patch.object(snapshots, 'utcnow', return_value=now):
            self.assertGreater(snapshots.prewarm_profile_location_snapshots_once(), 0)
            event.listen(engine, 'before_cursor_execute', capture)
            try:
                self.assertEqual(snapshots.prewarm_profile_location_snapshots_once(), 0)
                self.assertEqual(writes, [])
            finally:
                event.remove(engine, 'before_cursor_execute', capture)

            with Session(engine) as session:
                session.execute(delete(JobSearchRefresh))
                for area in criteria:
                    session.add(JobSearchSnapshot(
                        key=snapshots.search_key(generation, area),
                        generation=generation, criteria_hash=snapshots._search_criteria_hash(area),
                        payload={"criteria": area}, created_at=now, is_prewarmed=True,
                    ))
                session.commit()
            event.listen(engine, 'before_cursor_execute', capture)
            try:
                self.assertEqual(snapshots.prewarm_profile_location_snapshots_once(), 0)
                self.assertEqual(writes, [])
            finally:
                event.remove(engine, 'before_cursor_execute', capture)

    def test_country_prewarm_coalesces_generation_changes_until_next_interval(self):
        from datetime import timedelta
        from unittest.mock import patch
        from sqlalchemy import delete, select
        from sqlalchemy.orm import Session
        from hiring_scraper.app import search_snapshots as snapshots
        from hiring_scraper.app.models import ConfiguredLocation, JobSearchRefresh, JobSearchSnapshot, utcnow
        from tests import pg

        engine = pg.engine(self)
        now = utcnow()
        with Session(engine) as session:
            session.add(ConfiguredLocation(label='Germany', search_scope='country', latitude=49, longitude=8))
            session.commit()
        with pg.patched_session_local(engine), patch.object(snapshots, 'utcnow', return_value=now) as clock:
            count = snapshots.prewarm_profile_location_snapshots_once()
            self.assertGreater(count, 0)
            with Session(engine) as session:
                for i, area in enumerate(session.scalars(select(JobSearchRefresh.criteria))):
                    session.add(JobSearchSnapshot(
                        key=f'prior-{i}', generation=0, criteria_hash=snapshots._search_criteria_hash(area),
                        payload={'criteria': area}, created_at=now, is_prewarmed=True))
                session.execute(delete(JobSearchRefresh))
                session.commit()
            self.assertEqual(snapshots.prewarm_profile_location_snapshots_once(), 0)
            clock.return_value = now + timedelta(minutes=16)
            self.assertEqual(snapshots.prewarm_profile_location_snapshots_once(), count)

    def test_completed_country_snapshot_survives_slow_rebuild_and_reuses_only_unchanged_jobs(self):
        from datetime import timedelta
        from unittest.mock import patch
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        from hiring_scraper.app import search_snapshots as snapshots
        from hiring_scraper.app.models import Company, Job, JobFeed, JobSearchResult, JobSearchSnapshot, utcnow
        from tests import pg

        engine = pg.engine(self)
        criteria = dict(latitude=None, longitude=None, radius_km=None, place=None, country='DE',
                        location_scope='area_remote', state=None, employer_country='DE', company_id=None,
                        query=None, work_style='all', posting_status='open', profiles=[])
        now = utcnow()
        with Session(engine) as session:
            feed = JobFeed(company=Company(name='Example', country_code='DE', source='test', source_id='de'),
                           provider='rss', status='parsed', feed_url='https://example.test/jobs')
            for n in range(2):
                session.add(Job(feed=feed, external_id=str(n), title=f'Product manager {n}',
                                url=f'https://example.test/{n}', location_text='Berlin, Deutschland'))
            session.flush()
            jobs = list(session.scalars(select(Job).order_by(Job.id)))
            for job in jobs:
                job.source_content_hash = str(job.id)
            session.commit()
            snapshots.materialize_search_snapshot(session, [], 'old', 1, criteria, {}, is_prewarmed=True)
            saved = session.get(JobSearchSnapshot, 'old')
            saved.created_at = now - timedelta(minutes=45)
            session.commit()
            self.assertEqual(snapshots.latest_stale_snapshot(session, 2, criteria).key, 'old')
            self.assertIsNone(snapshots.latest_stale_snapshot(session, 2, {**criteria, 'query': 'other'}))
            self.assertEqual(len(session.scalars(select(JobSearchResult)).all()), 2)
            jobs[1].title = 'Different title'
            session.commit()
        with Session(engine) as session, patch.object(snapshots, '_search_scope',
                                                       side_effect=RuntimeError('interrupt')):
            with self.assertRaises(RuntimeError):
                snapshots.materialize_search_snapshot(session, [], 'new', 2, criteria, {}, preserve_snapshot_key='old')
        with Session(engine) as session, patch.object(snapshots, '_search_scope', wraps=snapshots._search_scope) as scope:
            self.assertIsNone(session.get(JobSearchSnapshot, 'new'))
            self.assertEqual(snapshots.latest_stale_snapshot(session, 2, criteria).key, 'old')
            snapshots.materialize_search_snapshot(session, [], 'new', 2, criteria, {}, preserve_snapshot_key='old')
            self.assertEqual(scope.call_count, 1)
        with Session(engine) as session:
            newest = snapshots.latest_stale_snapshot(session, 2, criteria)
            self.assertEqual(newest.key, 'new')
            self.assertEqual(set(session.scalars(select(JobSearchResult.title_sort).where(
                JobSearchResult.snapshot_key == 'new'))), {'product manager 0', 'different title'})
