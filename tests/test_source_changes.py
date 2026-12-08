"""Write paths declare source changes; the detector reports any they forget."""
import unittest
from unittest.mock import patch

from sqlalchemy import select

from hiring_scraper.app import search_snapshots, source_changes
from hiring_scraper.app.models import (
    Company, Job, JobAnalysis, JobFeed, MatchDirtyJob, UserProfile,
)
from hiring_scraper.job_analysis import VERSION, job_lines, source_hash
from tests import pg


class SourceChangesTests(unittest.TestCase):
    def setUp(self):
        self.factory = pg.factory(self)
        with self.factory.begin() as session:
            feed = JobFeed(company=Company(source='test', source_id='c', name='Employer'),
                           provider='rss', feed_url='https://example.test/jobs', status='parsed')
            self.profile = UserProfile(name='Developer', preferences={'skills': ['Python']})
            job = Job(feed=feed, external_id='1', title='Developer', url='https://example.test/1',
                      description='You will build and operate reliable Python services.', is_remote=True)
            session.add_all([feed, self.profile, job])
            session.flush()
            self.job_id, self.profile_id, self.feed_id = job.id, self.profile.id, feed.id

    def application_write(self):
        """Pretend a flush comes from application code, which strict mode verifies."""
        return patch.object(source_changes, '_from_test_code', return_value=False)

    def test_undeclared_application_write_fails_in_strict_mode(self):
        with self.application_write(), self.factory() as session:
            session.get(Job, self.job_id).title = 'Renamed'
            with self.assertRaisesRegex(RuntimeError, 'undeclared source changes job:'):
                session.commit()

    def test_declared_write_commits_and_queues_rematch(self):
        with self.application_write(), self.factory() as session:
            session.get(Job, self.job_id).title = 'Renamed'
            source_changes.jobs_changed(session, [self.job_id])
            session.commit()
        with self.factory() as session:
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])

    def test_undeclared_write_is_logged_not_raised_in_production(self):
        with self.application_write(), patch.object(source_changes, 'strict', return_value=False), \
                self.assertLogs(source_changes.LOG, 'ERROR') as logs, self.factory() as session:
            session.get(JobFeed, self.feed_id).tenant = 'changed'
            session.commit()
        self.assertIn('feed:', logs.output[0])

    def test_declarations_publish_one_search_generation_at_commit(self):
        with self.factory() as session:
            before = search_snapshots.search_generation(session)
        with self.factory() as session:
            source_changes.feeds_changed(session, [self.feed_id])
            source_changes.companies_changed(session, [])
            session.commit()
        with self.factory() as session:
            self.assertGreater(search_snapshots.search_generation(session), before)

    def test_savepoints_neither_publish_early_nor_discard_outer_declarations(self):
        with self.factory() as session:
            before = search_snapshots.search_generation(session)
        published = []
        real_finish = source_changes.finish

        def finish(session):
            published.append(session.in_nested_transaction())
            real_finish(session)

        with self.application_write(), patch.object(source_changes, 'finish', finish), \
                self.factory() as session:
            session.get(Job, self.job_id).title = 'Renamed'
            source_changes.jobs_changed(session, [self.job_id])
            with session.begin_nested():  # released savepoint: no early publication
                session.execute(select(1))
            self.assertEqual(published, [])
            try:
                with session.begin_nested():  # e.g. a deferred hold_profiles(wait=False)
                    raise RuntimeError('savepoint rolled back')
            except RuntimeError:
                pass
            session.commit()
        self.assertEqual(published, [False])
        with self.factory() as session:
            self.assertGreater(search_snapshots.search_generation(session), before)
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])

    def test_deleting_a_profile_is_fully_declared(self):
        from hiring_scraper.app import profiles
        with self.factory() as session, patch('hiring_scraper.app.codex_runtime._root',
                                              return_value=__import__('pathlib').Path(self.tmp())):
            self.assertEqual(profiles.delete_profile(self.profile_id, session), {'deleted': True})
        with self.factory() as session:
            self.assertIsNone(session.get(UserProfile, self.profile_id))

    def tmp(self):
        import tempfile
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name

    def test_jobs_changed_marks_only_changed_analyses_stale_and_keeps_them_usable(self):
        with self.factory.begin() as session:
            job = session.get(Job, self.job_id)
            lines = job_lines({'title': job.title, 'description': job.description, 'raw_metadata': job.raw_metadata})
            session.add(JobAnalysis(job_id=job.id, version=VERSION, source_hash=source_hash(lines), status='ok',
                                    payload={'lines': lines, 'duties': [], 'requirements': []}))
        with self.factory() as session:
            # Unchanged inputs keep the analysis current.
            source_changes.jobs_changed(session, [self.job_id])
            session.commit()
            self.assertEqual(session.scalar(select(JobAnalysis.status)), 'ok')
            session.get(Job, self.job_id).description = 'You will coordinate clinical trials across several hospital sites.'
            source_changes.jobs_changed(session, [self.job_id])
            session.commit()
            # The old analysis stays in use (refreshing) until the worker replaces it.
            row = session.scalar(select(JobAnalysis))
            self.assertEqual(row.status, 'stale')
            self.assertTrue(row.payload['lines'])

    def test_published_analysis_must_be_declared(self):
        with self.application_write(), self.factory() as session:
            session.add(JobAnalysis(job_id=self.job_id, version=VERSION, source_hash='x', status='ok', payload={}))
            with self.assertRaises(RuntimeError):
                session.commit()
        with self.application_write(), self.factory() as session:
            session.add(JobAnalysis(job_id=self.job_id, version=VERSION, source_hash='x', status='ok', payload={}))
            source_changes.analysis_changed(session, [self.job_id])
            session.commit()
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])

    def test_changed_career_facts_restart_the_profile_index(self):
        with self.factory.begin() as session:
            session.get(UserProfile, self.profile_id).match_index_version = 'current'
        with self.factory() as session:
            source_changes.profile_changed(session, self.profile_id, career_facts_changed=True)
            session.commit()
            self.assertIsNone(session.get(UserProfile, self.profile_id).match_index_version)

    def test_tracked_values_ignore_bookkeeping_fields(self):
        with self.factory() as session:
            company = session.scalar(select(Company))
            before = source_changes.tracked_values(company)
            company.crawl_priority = 99
            self.assertEqual(source_changes.tracked_values(company), before)
            company.name = 'Renamed'
            self.assertNotEqual(source_changes.tracked_values(company), before)

    def test_analysis_and_profile_changed_do_not_bump_search_generation(self):
        from hiring_scraper.app.models import JobSearchRefresh
        with self.factory() as session:
            before = search_snapshots.search_generation(session)
        with self.application_write(), self.factory() as session:
            session.add(JobAnalysis(job_id=self.job_id, version=VERSION, source_hash='h', status='ok', payload={}))
            source_changes.analysis_changed(session, [self.job_id])
            session.commit()
        with self.factory() as session:
            self.assertEqual(search_snapshots.search_generation(session), before)
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])

        # Updating a profile's search area queues its own prewarm without bumping global generation.
        with self.application_write(), self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            profile.preferences = {
                **(profile.preferences or {}),
                'search_area': {
                    'city': 'Berlin', 'latitude': 52.52, 'longitude': 13.405,
                    'radius_km': 25, 'country_code': 'DE',
                },
            }
            source_changes.profile_changed(session, self.profile_id)
            session.commit()
        with self.factory() as session:
            self.assertEqual(search_snapshots.search_generation(session), before)
            refreshes = session.scalars(select(JobSearchRefresh)).all()
            self.assertTrue(refreshes)
            self.assertTrue(all(row.prewarm for row in refreshes))

    def test_feed_identity_edits_queue_active_jobs_but_bookkeeping_and_name_edits_do_not(self):
        with self.factory.begin() as session:
            feed = session.get(JobFeed, self.feed_id)
            closed_job = Job(feed=feed, external_id='closed', title='Old role',
                             url='https://example.test/closed', is_active=False)
            session.add(closed_job)
            session.flush()
            closed_id = closed_job.id

        for field, value in (('provider', 'greenhouse'), ('tenant', 'acme')):
            with self.subTest(field=field):
                with self.application_write(), self.factory.begin() as session:
                    feed = session.get(JobFeed, self.feed_id)
                    setattr(feed, field, value)
                    source_changes.feeds_changed(session, [self.feed_id])
                with self.factory.begin() as session:
                    self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])
                    session.delete(session.get(MatchDirtyJob, self.job_id))

        with self.application_write(), self.factory() as session:
            feed = session.get(JobFeed, self.feed_id)
            feed.source_revision += 1
            source_changes.feeds_changed(session, [self.feed_id])
            feed.company.name = 'Renamed GmbH'
            feed.company.domain = 'renamed.example'
            source_changes.companies_changed(session, [feed.company_id])
            session.commit()
        with self.factory() as session:
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [])

        # Match-relevant company edit queues only active jobs, not closed ones.
        with self.application_write(), self.factory() as session:
            feed = session.get(JobFeed, self.feed_id)
            feed.company.country_code = 'DE'
            source_changes.companies_changed(session, [feed.company_id])
            session.commit()
        with self.factory() as session:
            self.assertEqual(session.scalars(select(MatchDirtyJob.job_id)).all(), [self.job_id])
            self.assertNotIn(closed_id, session.scalars(select(MatchDirtyJob.job_id)).all())

    def test_non_text_job_edit_preserves_queue_similarity(self):
        from hiring_scraper.app.models import JobAnalysisQueue
        with self.factory.begin() as session:
            session.add(JobAnalysisQueue(
                job_id=self.job_id,
                similarity=0.89,
                raw_similarity=0.85,
                profile_set_hash='profile-hash',
            ))
        with self.application_write(), self.factory() as session:
            job = session.get(Job, self.job_id)
            job.salary = '80.000 EUR'
            job.date_posted = '2026-12-01'
            source_changes.jobs_changed(session, [self.job_id])
            session.commit()
        with self.factory() as session:
            row = session.get(JobAnalysisQueue, self.job_id)
            self.assertEqual(row.similarity, 0.89)
            self.assertEqual(row.raw_similarity, 0.85)
            self.assertEqual(row.profile_set_hash, 'profile-hash')

        # Editing the title resets cached similarity so pre-rank re-scores it.
        with self.application_write(), self.factory() as session:
            job = session.get(Job, self.job_id)
            job.title = 'Principal Platform Engineer'
            source_changes.jobs_changed(session, [self.job_id])
            session.commit()
        with self.factory() as session:
            row = session.get(JobAnalysisQueue, self.job_id)
            self.assertIsNone(row.similarity)
            self.assertIsNone(row.raw_similarity)
            self.assertIsNone(row.profile_set_hash)


if __name__ == '__main__':
    unittest.main()
