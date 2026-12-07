"""Only a complete source listing can establish that a posting disappeared."""
import unittest
from datetime import timedelta, timezone
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import discovery_worker, worker
from hiring_scraper.app.applications import close_job_applications, reopen_job_applications
from hiring_scraper.app.models import Base, Company, Job, JobApplication, JobFeed, ScanRun, UserProfile, utcnow
from tests import pg


class JobClosureTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.addCleanup(self.engine.dispose)
        self.now = utcnow()
        with self.factory.begin() as session:
            company = Company(source='test', source_id='closure', name='Example')
            feed = JobFeed(company=company, provider='html_jobs', status='parsed',
                           feed_url='https://example.test/jobs', enabled=True)
            session.add(feed)
            session.flush()
            job = Job(feed=feed, external_id='old', title='Engineer',
                      url='https://example.test/jobs/old', last_seen_at=self.now)
            session.add(job)
            session.flush()
            self.feed_id, self.job_id = feed.id, job.id

    def scan(self, path, jobs, *, complete=True, state='ok', status=200, body=None):
        if path == 'discovery':
            with self.factory.begin() as session:
                reopened_closed_at = {}
                _, touched_job_ids, closed_job_ids = discovery_worker._upsert_jobs(
                    session, session.get(JobFeed, self.feed_id), jobs, complete, self.now,
                    reopened_closed_at=reopened_closed_at)
                if touched_job_ids:
                    def _sync(publish_session):
                        if closed_job_ids:
                            close_job_applications(publish_session, closed_job_ids, self.now)
                        if reopened_closed_at:
                            reopen_job_applications(publish_session, reopened_closed_at, self.now)
                    discovery_worker.refresh_application_matches_for_jobs(
                        session, touched_job_ids,
                        before_publish=_sync if (closed_job_ids or reopened_closed_at) else None,
                    )
                return touched_job_ids
        with self.factory.begin() as session:
            run = ScanRun(feed_id=self.feed_id, status='running')
            session.add(run)
            session.flush()
            run_id = run.id
        with patch.object(worker, 'SessionLocal', self.factory), patch.object(worker, 'utcnow', return_value=self.now):
            worker._persist_result(self.feed_id, run_id, {
                'state': state, 'status': status,
                'parsed_feed': {'jobs': jobs, 'complete': complete} if body is None else None}, body or b'')

    def assert_closure_lifecycle(self, path, remaining):
        # First complete-scan miss stays active (grace period for transient hiccups).
        self.scan(path, remaining)
        with self.factory() as session:
            job = session.get(Job, self.job_id)
            self.assertTrue(job.is_active)
            self.assertIsNone(job.closed_at)
            self.assertEqual(job.missing_complete_scans, 1)
        # Second consecutive complete-scan miss closes the job.
        self.now += timedelta(hours=6)
        closed_time = self.now
        self.scan(path, remaining)
        with self.factory() as session:
            job = session.get(Job, self.job_id)
            self.assertFalse(job.is_active)
            self.assertEqual(job.closed_at.replace(tzinfo=timezone.utc), closed_time)
            self.assertEqual(job.missing_complete_scans, 2)
            active_urls = set(session.scalars(select(Job.url).where(Job.is_active.is_(True))).all())
            self.assertEqual(active_urls, {row['url'] for row in remaining})
        # Repeated scans must preserve when the job first closed.
        self.now += timedelta(hours=6)
        self.scan(path, remaining)
        with self.factory() as session:
            self.assertEqual(session.get(Job, self.job_id).closed_at.replace(tzinfo=timezone.utc),
                             closed_time)
        # Reopening refreshes first_seen_at so the reopened posting resurfaces.
        self.now += timedelta(hours=6)
        reopen_time = self.now
        self.scan(path, [{'id': 'old', 'title': 'Engineer', 'url': 'https://example.test/jobs/old'}])
        with self.factory() as session:
            job = session.get(Job, self.job_id)
            self.assertTrue(job.is_active)
            self.assertIsNone(job.closed_at)
            self.assertEqual(job.missing_complete_scans, 0)
            self.assertEqual(job.first_seen_at.replace(tzinfo=timezone.utc), reopen_time)
            self.assertEqual(session.scalars(select(Job).where(Job.external_id == 'old')).all(), [job])

    def test_feed_scan_closes_missing_job_after_grace_and_reopens_same_job(self):
        self.assert_closure_lifecycle('feed', [
            {'id': 'new', 'title': 'New role', 'url': 'https://example.test/jobs/new'}])

    def test_empty_feed_scan_closes_missing_job(self):
        self.assert_closure_lifecycle('feed', [])

    def test_discovery_closes_missing_job_after_grace_and_reopens_same_job(self):
        self.assert_closure_lifecycle('discovery', [
            {'id': 'new', 'title': 'New role', 'url': 'https://example.test/jobs/new'}])

    def test_empty_discovery_scan_closes_missing_job(self):
        self.assert_closure_lifecycle('discovery', [])

    def assert_journey_closure(self, path):
        stages = {'waiting_for_reply': 'rejected', 'automated_application': 'rejected',
                  'new': 'closed', 'open': 'closed', 'in_gots_hand': 'closed', 'interview': 'closed',
                  'accepted': 'accepted', 'rejected': 'rejected', 'not_interested': 'closed', 'closed': 'closed'}
        # Radius keeps one profile; each stage is tracked on its own posting from the same source.
        listing = [{'id': 'old', 'title': 'Engineer', 'url': 'https://example.test/jobs/old'}]
        stage_by_job = {}
        with self.factory.begin() as session:
            profile = UserProfile(name='Applicant', preferences={})
            session.add(profile)
            session.flush()
            for stage in stages:
                job = Job(feed_id=self.feed_id, external_id=stage, title=f'Engineer {stage}',
                          url=f'https://example.test/jobs/{stage}', last_seen_at=self.now)
                session.add(job)
                session.flush()
                stage_by_job[job.id] = stage
                listing.append({'id': stage, 'title': job.title, 'url': job.url})
                session.add(JobApplication(profile_id=profile.id, job_id=job.id,
                                           status=stage, auto_created=stage == 'new'))
        self.scan(path, [], complete=False)
        with self.factory() as session:
            applications = session.scalars(select(JobApplication)).all()
            self.assertEqual(len(applications), len(stages))
            for application in applications:
                self.assertEqual(application.status, stage_by_job[application.job_id])
                self.assertIsNone(application.previous_status)
        # First complete miss does not close applications yet.
        self.scan(path, [])
        with self.factory() as session:
            for application in session.scalars(select(JobApplication)):
                self.assertEqual(application.status, stage_by_job[application.job_id])
                self.assertIsNone(application.previous_status)
        # Second consecutive complete miss closes applications.
        self.now += timedelta(hours=6)
        self.scan(path, [])
        with self.factory() as session:
            applications = session.scalars(select(JobApplication)).all()
            self.assertEqual(len(applications), len(stages))
            for application in applications:
                old_stage = stage_by_job[application.job_id]
                self.assertEqual(application.status, stages[old_stage])
                self.assertEqual(application.previous_status, old_stage if stages[old_stage] != old_stage else None)
            timestamps = {row.id: row.updated_at for row in applications}
        self.now += timedelta(hours=6)
        self.scan(path, [])
        with self.factory() as session:
            for application in session.scalars(select(JobApplication)):
                self.assertEqual(application.updated_at, timestamps[application.id])
        # Reopening restores auto-closed/auto-rejected applications to their pre-closure stage.
        self.now += timedelta(hours=6)
        self.scan(path, listing)
        with self.factory() as session:
            applications = session.scalars(select(JobApplication)).all()
            self.assertEqual(len(applications), len(stages))
            for application in applications:
                self.assertEqual(application.status, stage_by_job[application.job_id])

    def test_feed_closure_updates_journey_stages(self):
        self.assert_journey_closure('feed')

    def test_discovery_closure_updates_journey_stages(self):
        self.assert_journey_closure('discovery')

    def test_unrecognized_empty_html_pages_do_not_close_jobs(self):
        for body in (b'<h1>Service unavailable</h1><p>Please try again later.</p>',
                     b'<h1>Careers</h1><p>Meet our team.</p>'):
            with self.subTest(body=body):
                self.scan('feed', [], body=body)
                with self.factory() as session:
                    job = session.get(Job, self.job_id)
                    self.assertTrue(job.is_active)
                    self.assertIsNone(job.closed_at)
                    self.assertEqual(job.missing_complete_scans, 0)
                    self.assertEqual(session.get(JobFeed, self.feed_id).status, 'incomplete')

    def test_explicit_empty_html_page_closes_missing_job(self):
        self.scan('feed', [], body=b'<h1>Careers</h1><p>No open positions at this time.</p>')
        with self.factory() as session:
            self.assertTrue(session.get(Job, self.job_id).is_active)
            self.assertEqual(session.get(Job, self.job_id).missing_complete_scans, 1)
            self.assertEqual(session.get(JobFeed, self.feed_id).status, 'complete_empty')
        self.now += timedelta(hours=6)
        self.scan('feed', [], body=b'<h1>Careers</h1><p>No open positions at this time.</p>')
        with self.factory() as session:
            self.assertFalse(session.get(Job, self.job_id).is_active)
            self.assertIsNotNone(session.get(Job, self.job_id).closed_at)
            self.assertEqual(session.get(JobFeed, self.feed_id).status, 'complete_empty')

    def test_incomplete_or_failed_scans_do_not_close_missing_jobs(self):
        for path, options in [
            ('discovery', {'complete': False}),
            ('feed', {'complete': False}),
            ('feed', {'state': 'http_error', 'status': 500}),
            ('feed', {'state': 'http_error', 'status': 404}),
            ('feed', {'state': 'bot_challenge', 'status': 403}),
            ('feed', {'state': 'not_modified', 'status': 304}),
        ]:
            with self.subTest(path=path, options=options):
                self.scan(path, [], **options)
                with self.factory() as session:
                    job = session.get(Job, self.job_id)
                    self.assertTrue(job.is_active)
                    self.assertIsNone(job.closed_at)
                    self.assertEqual(job.missing_complete_scans, 0)

    def test_unchanged_feed_scan_issues_no_job_update_and_changed_field_still_queues(self):
        from sqlalchemy import delete, event
        from hiring_scraper.app.models import MatchDirtyJob, SemanticSearchRefresh

        item = {
            'id': 'old',
            'title': 'Engineer',
            'url': 'https://example.test/jobs/old',
            'description': 'Build reliable services.',
            'location': 'Heidelberg',
        }
        # First scan populates source_content_hash lazily.
        self.scan('feed', [item])
        with self.factory.begin() as session:
            job = session.get(Job, self.job_id)
            self.assertIsNotNone(job.source_content_hash)
            session.execute(delete(MatchDirtyJob))
            session.execute(delete(SemanticSearchRefresh))

        # Second identical scan within 24 hours must issue zero UPDATE jobs and leave queues empty.
        self.now += timedelta(hours=6)
        job_updates = []
        job_locks = []

        def record(_conn, _cursor, statement, *_args):
            sql = statement.lstrip().upper()
            if sql.startswith('UPDATE JOBS'):
                job_updates.append(statement)
            if 'FROM JOBS' in sql and 'FOR UPDATE' in sql:
                job_locks.append(statement)

        event.listen(self.engine, 'before_cursor_execute', record)
        try:
            self.scan('feed', [item])
        finally:
            event.remove(self.engine, 'before_cursor_execute', record)
        self.assertEqual(job_updates, [])
        self.assertEqual(job_locks, [])
        with self.factory() as session:
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [])
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [])

        # After 24+ hours, last_seen_at refreshes once without queueing rematch or semantic refresh.
        self.now += timedelta(hours=25)
        refreshed_at = self.now
        self.scan('feed', [item])
        with self.factory() as session:
            self.assertEqual(session.get(Job, self.job_id).last_seen_at.replace(tzinfo=timezone.utc), refreshed_at)
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [])
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [])

        # A real content edit updates the row and queues rematch + semantic refresh.
        self.now += timedelta(hours=1)
        self.scan('feed', [{**item, 'title': 'Senior Engineer'}])
        with self.factory() as session:
            self.assertEqual(session.get(Job, self.job_id).title, 'Senior Engineer')
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id).where(
                SemanticSearchRefresh.entity_type == 'job')).all(), [self.job_id])


    def test_employer_change_removes_the_feed_company_address(self):
        with self.factory.begin() as session:
            company = session.get(JobFeed, self.feed_id).company
            company.domain = 'example.test'
            company.latitude = 49.0
            company.longitude = 8.4
            company.country_code = 'DE'
            company.location_precision = 'point'
        item = {'id': 'old', 'title': 'Engineer', 'url': 'https://example.test/jobs/old'}
        self.scan('feed', [item])
        with self.factory() as session:
            self.assertEqual(session.get(Job, self.job_id).location_text, 'Company address')
        revised = {**item, 'raw_metadata': {'hiring_organization': {'name': 'Different Employer'}}}
        self.scan('feed', [revised])
        with self.factory() as session:
            job = session.get(Job, self.job_id)
            self.assertNotEqual(job.employer_company_id, job.feed.company_id)
            self.assertIsNotNone(job.employer_company_id)
            self.assertIsNone(job.location_text)
            self.assertEqual(job.locations, [])
            content_hash = job.source_content_hash
        self.scan('feed', [revised])
        with self.factory() as session:
            self.assertEqual(session.get(Job, self.job_id).source_content_hash, content_hash)

    def test_feed_reapplies_source_values_after_another_writer_edits_the_row(self):
        item = {'id': 'old', 'title': 'Engineer', 'url': 'https://example.test/jobs/old'}
        self.scan('feed', [item])
        with self.factory.begin() as session:
            session.get(Job, self.job_id).title = 'Edited elsewhere'
        self.scan('feed', [item])
        with self.factory() as session:
            self.assertEqual(session.get(Job, self.job_id).title, 'Engineer')

    def test_location_only_edit_invalidates_ingestion_hash(self):
        item = {'id': 'old', 'title': 'Engineer', 'url': 'https://example.test/jobs/old',
                'location': 'Heidelberg'}
        self.scan('feed', [item])
        with self.factory.begin() as session:
            job = session.get(Job, self.job_id)
            self.assertIsNotNone(job.source_content_hash)
            job.locations[0].precision = 'changed'
        with self.factory() as session:
            self.assertIsNone(session.get(Job, self.job_id).source_content_hash)

    def test_job_json_uses_scan_time_for_active_jobs_only(self):
        from hiring_scraper.app.search_snapshots import job_json

        item = {'id': 'old', 'title': 'Engineer', 'url': 'https://example.test/jobs/old'}
        self.scan('feed', [item])
        with self.factory() as session:
            first_seen = session.get(Job, self.job_id).last_seen_at
        self.now += timedelta(hours=2)
        self.scan('feed', [item])
        with self.factory.begin() as session:
            job = session.get(Job, self.job_id)
            self.assertEqual(job.last_seen_at, first_seen)
            self.assertEqual(job_json(job)['last_seen_at'], self.now.isoformat())
            job.is_active = False
            self.assertEqual(job_json(job)['last_seen_at'], first_seen.isoformat())


if __name__ == '__main__':
    unittest.main()
