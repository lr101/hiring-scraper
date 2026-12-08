"""The profile's deterministic filters apply when postings are scraped (scrape_filter)."""
import unittest
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    discovery_worker, job_analysis_worker, job_search, models, scrape_filter, source_changes, worker,
)
from hiring_scraper.app.models import utcnow
from tests import pg

DESCRIPTION = 'Build Python services.\nExperience with PostgreSQL.'
AREA = {'latitude': 49.0069, 'longitude': 8.4037, 'radius_km': 25, 'city': 'Karlsruhe', 'country_code': 'DE'}


def _posting(external_id, title, label, country, *, latitude=None, longitude=None, remote=False):
    return {
        'id': external_id, 'title': title, 'url': f'https://example.test/jobs/{external_id}',
        'description': DESCRIPTION, 'location': label, 'is_remote': remote,
        'locations': [{'label': label, 'country_code': country, 'latitude': latitude, 'longitude': longitude}],
    }


NEAR = _posting('near', 'Backend Developer', 'Karlsruhe', 'DE', latitude=49.01, longitude=8.40)
FAR = _posting('far', 'Backend Developer', 'Hamburg', 'DE', latitude=53.55, longitude=9.99)
SALES = _posting('sales', 'Sales Manager', 'Karlsruhe', 'DE', latitude=49.01, longitude=8.40)
PARIS = _posting('paris', 'Backend Developer', 'Paris, France', 'FR', latitude=48.86, longitude=2.35)


class ScrapeFilterTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        models.Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        self.addCleanup(self.engine.dispose)
        self.now = utcnow()
        with self.factory.begin() as session:
            profile = models.UserProfile(name='Developer', preferences={
                'desired_roles': ['Backend Developer'], 'excluded_terms': ['Sales'], 'search_area': dict(AREA),
                'matching_defaults': {'min_match_score': 0, 'include_unknown': True},
            })
            feed = models.JobFeed(company=models.Company(source='test', source_id='c', name='Employer'),
                                  provider='html_jobs', status='parsed', feed_url='https://example.test/jobs',
                                  enabled=True)
            session.add_all([profile, feed])
            session.flush()
            self.profile_id, self.feed_id = profile.id, feed.id
        self.patches = [patch.object(job_search, 'SessionLocal', self.factory)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def scan(self, postings, *, complete=True, path='feed'):
        if path == 'discovery':
            with self.factory.begin() as session:
                _, touched, _ = discovery_worker._upsert_jobs(
                    session, session.get(models.JobFeed, self.feed_id), postings, complete, self.now,
                    reopened_closed_at={})
                discovery_worker.refresh_application_matches_for_jobs(session, touched)
            return
        with self.factory.begin() as session:
            run = models.ScanRun(feed_id=self.feed_id, status='running')
            session.add(run)
            session.flush()
            run_id = run.id
        with patch.object(worker, 'SessionLocal', self.factory), patch.object(worker, 'utcnow', return_value=self.now):
            worker._persist_result(self.feed_id, run_id, {
                'state': 'ok', 'status': 200, 'parsed_feed': {'jobs': postings, 'complete': complete}}, b'')

    def ids(self):
        with self.factory() as session:
            return {job.external_id: job.id for job in session.scalars(select(models.Job))}

    def verdicts(self):
        with self.factory() as session:
            return {external_id: reason for external_id, reason in session.execute(
                select(models.Job.external_id, models.JobFilter.reason).join(
                    models.JobFilter, models.JobFilter.job_id == models.Job.id))}

    def queued(self):
        with self.factory() as session:
            return set(session.scalars(select(models.Job.external_id).join(
                models.JobAnalysisQueue, models.JobAnalysisQueue.job_id == models.Job.id)))

    def matched(self):
        with self.factory() as session:
            return set(session.scalars(select(models.Job.external_id).join(
                models.ProfileJobMatch, models.ProfileJobMatch.job_id == models.Job.id)))

    def drain_matches(self):
        while job_search.refresh_dirty_job_matches_once():
            pass

    def reconcile(self):
        steps = 0
        while scrape_filter.reconcile_once(self.factory):
            steps += 1
            self.assertLess(steps, 20)
        return steps

    def set_area(self, **changes):
        with self.factory.begin() as session:
            profile = session.get(models.UserProfile, self.profile_id)
            profile.preferences = {**profile.preferences, 'search_area': {**AREA, **changes}}
            source_changes.profile_changed(session, self.profile_id, career_facts_changed=False)

    def test_feed_scan_stores_only_relevant_work_and_skips_derived_work_for_filtered_postings(self):
        for path in ('feed', 'discovery'):
            with self.subTest(path=path):
                with self.factory.begin() as session:
                    session.execute(models.Job.__table__.delete())
                self.scan([NEAR, FAR, SALES, PARIS], path=path)
                # Tier 1: a new posting that works only abroad is never stored.
                self.assertEqual(set(self.ids()), {'near', 'far', 'sales'})
                # Tier 2: stored postings the profile hides are marked and skip analysis.
                self.assertEqual(self.verdicts(), {'far': 'outside_area', 'sales': 'gated_out'})
                self.assertEqual(self.queued(), {'near'})
                self.drain_matches()
                self.assertEqual(self.matched(), {'near'})

    def test_dropped_foreign_posting_still_counts_as_seen_and_stored_ones_are_kept(self):
        with self.factory.begin() as session:
            stored = models.Job(feed_id=self.feed_id, external_id='paris', title='Backend Developer',
                                url='https://example.test/jobs/paris', description=DESCRIPTION)
            session.add(stored)
        # A stored foreign posting is updated (and marked), never dropped or closed.
        self.scan([NEAR, PARIS])
        self.scan([NEAR, PARIS])
        with self.factory() as session:
            job = session.scalar(select(models.Job).where(models.Job.external_id == 'paris'))
            self.assertTrue(job.is_active)
            self.assertEqual(job.missing_complete_scans, 0)
        self.assertEqual(self.verdicts(), {'paris': 'foreign_only'})

    def test_widening_and_narrowing_the_area_rechecks_stored_postings_in_the_background(self):
        self.scan([NEAR, FAR])
        self.reconcile()  # Initial sweep: nothing changes.
        self.drain_matches()
        self.assertEqual(self.verdicts(), {'far': 'outside_area'})
        far_id = self.ids()['far']
        self.set_area(radius_km=1000)
        self.assertGreater(self.reconcile(), 0)
        self.assertEqual(self.verdicts(), {})
        # The widened posting is fresh, so it enters the analysis queue and is rematched.
        self.assertEqual(self.queued(), {'near', 'far'})
        with self.factory() as session:
            self.assertIsNotNone(session.get(models.MatchDirtyJob, far_id))
        self.drain_matches()
        self.assertEqual(self.matched(), {'near', 'far'})

        # Narrow again: the untouched automatic entry and queue row go, user stages stay.
        with self.factory.begin() as session:
            session.add(models.JobApplication(profile_id=self.profile_id, job_id=self.ids()['near'],
                                              status='open'))
        self.set_area(radius_km=1, latitude=53.55, longitude=9.99, city='Hamburg')
        self.reconcile()
        self.assertEqual(self.verdicts(), {'near': 'outside_area'})
        # The user saved the near posting: it keeps its queue row and match.
        self.assertEqual(self.queued(), {'near', 'far'})
        self.drain_matches()
        self.assertEqual(self.matched(), {'near', 'far'})
        with self.factory() as session:
            self.assertEqual(session.scalar(select(models.JobApplication.status).where(
                models.JobApplication.job_id == self.ids()['near'])), 'open')

    def test_narrowing_drops_queue_rows_and_matches_of_untouched_postings(self):
        self.scan([NEAR, FAR])
        self.set_area(radius_km=1000)
        self.reconcile()
        self.drain_matches()
        self.assertEqual(self.matched(), {'near', 'far'})
        self.set_area()
        self.reconcile()
        self.assertEqual(self.verdicts(), {'far': 'outside_area'})
        self.assertEqual(self.queued(), {'near'})
        self.drain_matches()
        self.assertEqual(self.matched(), {'near'})

    def test_idle_reconcile_is_cheap_and_unrelated_profile_edits_do_not_sweep(self):
        self.scan([NEAR, FAR])
        self.reconcile()
        self.assertFalse(scrape_filter.reconcile_once(self.factory))
        with self.factory.begin() as session:
            profile = session.get(models.UserProfile, self.profile_id)
            profile.preferences = {**profile.preferences, 'phone': '+49 721 000'}
            source_changes.profile_changed(session, self.profile_id, presentation_only=True)
        with patch.object(scrape_filter, '_changes', side_effect=AssertionError('swept')):
            self.assertFalse(scrape_filter.reconcile_once(self.factory))
            self.assertFalse(scrape_filter.reconcile_once(self.factory))

    def test_country_wide_search_area_is_not_a_radius(self):
        self.set_area(search_scope='country')
        self.scan([NEAR, FAR])
        self.assertEqual(self.verdicts(), {})

    def test_filter_can_be_switched_off(self):
        with patch.dict('os.environ', {'SCRAPE_FILTER': '0'}):
            self.scan([NEAR, FAR, PARIS])
        self.assertEqual(set(self.ids()), {'near', 'far', 'paris'})
        self.assertEqual(self.verdicts(), {})

    def test_analysis_worker_start_does_not_requeue_filtered_postings(self):
        self.scan([NEAR, FAR])
        with self.factory.begin() as session:
            session.add(models.JobAnalysisQueue(job_id=self.ids()['far'], queued_at=self.now))
        with patch.object(job_analysis_worker, 'SessionLocal', self.factory):
            job_analysis_worker.reconcile_queues()
        # The stray row of the filtered posting is pruned and not re-inserted.
        self.assertEqual(self.queued(), {'near'})

    def test_switching_the_filter_off_and_on_rechecks_stored_postings(self):
        self.scan([NEAR, FAR])
        self.reconcile()
        far_id = self.ids()['far']
        with patch.dict('os.environ', {'SCRAPE_FILTER': '0'}):
            with self.factory() as session:
                # Stored verdicts stop hiding postings at once.
                self.assertEqual(job_search._filtered_without_user_state(session, [far_id]), set())
            self.assertGreater(self.reconcile(), 0)
            self.assertEqual(self.verdicts(), {})
        self.assertGreater(self.reconcile(), 0)
        self.assertEqual(self.verdicts(), {'far': 'outside_area'})

    def spec_hashes(self):
        with self.factory() as session:
            return {external_id: spec for external_id, spec in session.execute(
                select(models.Job.external_id, models.JobFilter.spec_hash).join(
                    models.JobFilter, models.JobFilter.job_id == models.Job.id))}

    def test_company_edit_rechecks_location_verdicts_in_the_background(self):
        self.scan([NEAR, FAR, SALES])
        self.reconcile()
        current = self.spec_hashes()['far']
        with self.factory.begin() as session:
            company_id = session.get(models.JobFeed, self.feed_id).company_id
            source_changes.companies_changed(session, [company_id])
        # Only location verdicts are marked; the verdict still applies until re-checked.
        self.assertEqual(self.spec_hashes(), {'far': scrape_filter.RECHECK_MARK, 'sales': current})
        self.assertEqual(self.verdicts(), {'far': 'outside_area', 'sales': 'gated_out'})
        self.assertGreater(self.reconcile(), 0)
        self.assertEqual(self.spec_hashes(), {'far': current, 'sales': current})
        self.assertEqual(self.verdicts(), {'far': 'outside_area', 'sales': 'gated_out'})
        self.assertFalse(scrape_filter.reconcile_once(self.factory))

    def test_verdict_committed_under_an_older_spec_is_rechecked_after_the_sweep(self):
        self.scan([NEAR, FAR])
        self.reconcile()
        far_id = self.ids()['far']
        self.set_area(radius_km=1000)
        self.reconcile()
        self.assertEqual(self.verdicts(), {})
        # An ingestion that loaded the old area commits its verdict after the sweep.
        with self.factory.begin() as session:
            session.add(models.JobFilter(job_id=far_id, reason='outside_area', spec_hash='old-spec'))
        self.assertGreater(self.reconcile(), 0)
        self.assertEqual(self.verdicts(), {})
        with self.factory() as session:
            self.assertIsNotNone(session.get(models.MatchDirtyJob, far_id))

    def test_row_deleted_by_cleanup_between_planning_and_locking_is_stored_anew(self):
        for path in ('feed', 'discovery'):
            with self.subTest(path=path):
                with self.factory.begin() as session:
                    session.execute(models.Job.__table__.delete())
                    session.add(models.Job(feed_id=self.feed_id, external_id='near', title='Backend Developer',
                                           url='https://example.test/jobs/near', description=DESCRIPTION,
                                           is_active=False, closed_at=self.now))
                real_reserve = models.reserve_job_source_rows

                def cleanup_first(session, job_ids):
                    with self.factory.begin() as other:
                        other.execute(models.Job.__table__.delete().where(models.Job.id.in_(list(job_ids))))
                    return real_reserve(session, job_ids)

                with patch.object(models, 'reserve_job_source_rows', cleanup_first), \
                        patch.object(discovery_worker, 'reserve_job_source_rows', cleanup_first):
                    self.scan([NEAR], path=path)
                with self.factory() as session:
                    job = session.scalar(select(models.Job).where(models.Job.external_id == 'near'))
                    self.assertIsNotNone(job)
                    self.assertTrue(job.is_active)


class DropNewPostingTests(unittest.TestCase):
    def fields(self, label, country, *, remote=False):
        return ({'title': 'Developer', 'location_text': label, 'is_remote': remote,
                 'work_arrangement': 'remote' if remote else None, 'raw_metadata': {}},
                [{'label': label, 'country_code': country}])

    def test_only_postings_that_work_only_abroad_are_dropped(self):
        self.assertTrue(scrape_filter.drop_new_posting(*self.fields('Paris, France', 'FR'), country='DE'))
        self.assertFalse(scrape_filter.drop_new_posting(*self.fields('Karlsruhe', 'DE'), country='DE'))
        self.assertFalse(scrape_filter.drop_new_posting(*self.fields('Somewhere', None), country='DE'))
        self.assertFalse(scrape_filter.drop_new_posting(*self.fields('Remote', None, remote=True), country='DE'))
        self.assertFalse(scrape_filter.drop_new_posting(*self.fields('Paris, France', 'FR'), country=''))
        # Remote work restricted to a region the parser cannot resolve is kept.
        europe = ({'title': 'Developer', 'location_text': 'Remote', 'is_remote': True, 'work_arrangement': 'remote',
                   'raw_metadata': {'applicantLocationRequirements': {'@type': 'Country', 'name': 'Europe'}}}, [])
        self.assertFalse(scrape_filter.drop_new_posting(*europe, country='DE'))
        france_only = ({'title': 'Developer', 'location_text': 'Remote', 'is_remote': True,
                        'work_arrangement': 'remote', 'raw_metadata': {'remote_country_codes': ['FR']}}, [])
        self.assertTrue(scrape_filter.drop_new_posting(*france_only, country='DE'))
        with patch.dict('os.environ', {'INGEST_SKIP_FOREIGN_ONLY': '0'}):
            self.assertFalse(scrape_filter.drop_new_posting(*self.fields('Paris, France', 'FR'), country='DE'))


if __name__ == '__main__':
    unittest.main()
