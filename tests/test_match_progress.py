"""Durable, bounded Journey indexing and transactional source invalidation."""
import unittest
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import job_search, models, source_changes
from tests import pg


def _stop_on_first_pause(worker, error):
    """End the worker loop at its first idle/backoff pause, without touching process signal handlers."""
    from contextlib import ExitStack
    import threading
    stack = ExitStack()
    stop = threading.Event()
    stack.enter_context(patch.object(worker, 'STOP', stop))
    stack.enter_context(patch.object(stop, 'wait', side_effect=error))
    stack.enter_context(patch.object(worker, 'install_stop_handlers', lambda *args, **kwargs: False))
    return stack


class MatchProgressTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        models.Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        with self.factory.begin() as session:
            profile = models.UserProfile(name='Developer', preferences={'desired_roles': ['Developer']})
            feed = models.JobFeed(company=models.Company(source='test', source_id='one', name='Employer'),
                                  provider='rss', status='parsed', feed_url='https://example.test/jobs')
            jobs = [models.Job(feed=feed, external_id=str(i), title='Developer',
                               url=f'https://example.test/jobs/{i}', is_remote=True) for i in range(5)]
            session.add_all([profile, *jobs]); session.flush()
            self.profile_id = profile.id
            self.job_ids = [job.id for job in jobs]
            # Ingestion declares new postings, which queues them for matching.
            source_changes.jobs_changed(session, self.job_ids)

    def tearDown(self):
        self.engine.dispose()

    def step(self):
        with patch.object(job_search, 'SessionLocal', self.factory), patch.object(job_search, '_MATCH_WORK_PAGE_SIZE', 2):
            return job_search.refresh_profile_match_indexes_once()

    def test_backfill_commits_bounded_progress_and_survives_restart(self):
        self.assertTrue(self.step())
        with self.factory() as session:
            matches = session.scalars(select(models.ProfileJobMatch)).all()
            self.assertEqual(len(matches), 2)
            self.assertTrue(job_search.profile_match_index_stale(session.get(models.UserProfile, self.profile_id)))
        self.assertTrue(self.step())
        self.assertTrue(self.step())
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(models.ProfileJobMatch)).all()), 5)
            self.assertFalse(job_search.profile_match_index_stale(session.get(models.UserProfile, self.profile_id)))

    def test_source_changes_are_coalesced_transactional_and_drained(self):
        with self.factory() as session:
            session.get(models.Job, self.job_ids[0]).description = 'first edit'
            source_changes.jobs_changed(session, [self.job_ids[0]])
            session.commit()
            first = session.get(models.MatchDirtyJob, self.job_ids[0]).revision
            session.get(models.Job, self.job_ids[0]).description = 'rolled back'
            source_changes.jobs_changed(session, [self.job_ids[0]])
            session.flush(); session.rollback()
            self.assertEqual(session.get(models.MatchDirtyJob, self.job_ids[0]).revision, first)
            session.get(models.Job, self.job_ids[0]).description = 'latest edit'
            source_changes.jobs_changed(session, [self.job_ids[0]])
            session.commit()
            self.assertNotEqual(session.get(models.MatchDirtyJob, self.job_ids[0]).revision, first)
        with patch.object(job_search, 'SessionLocal', self.factory):
            self.assertTrue(job_search.refresh_dirty_job_matches_once())
        with self.factory() as session:
            self.assertEqual(session.scalars(select(models.MatchDirtyJob)).all(), [])
            self.assertEqual(len(session.scalars(select(models.ProfileJobMatch)).all()), 5)

    def test_backfill_rotates_profiles_before_returning_to_large_inventory(self):
        with self.factory.begin() as session:
            second = models.UserProfile(name='Second', preferences={'desired_roles': ['Developer']})
            session.add(second); session.flush(); second_id = second.id
        self.step(); self.step()
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(models.ProfileJobMatch).where(
                models.ProfileJobMatch.profile_id == second_id)).all()), 2)

    def test_worker_advances_local_pages_before_secondary_stages(self):
        from hiring_scraper.app import profile_match_worker
        class EndIteration(BaseException):
            pass
        observed_cursors = []
        def expensive_work():
            with self.factory() as session:
                progress = session.get(models.ProfileMatchProgress, self.profile_id)
                self.assertIsNotNone(progress, 'Local backfill must commit before later stages')
                observed_cursors.append(progress.cursor)
        with patch.object(job_search, 'SessionLocal', self.factory), \
                patch.object(job_search, '_MATCH_WORK_PAGE_SIZE', 2), \
                patch.object(profile_match_worker, 'prepare_once', expensive_work), \
                _stop_on_first_pause(profile_match_worker, EndIteration):
            with self.assertLogs(profile_match_worker.LOG, level='INFO') as logs:
                with self.assertRaises(EndIteration):
                    profile_match_worker.main()
            self.assertFalse(any('ERROR' in line for line in logs.output), logs.output)
        # Preparation ran after the first committed page, and the worker kept
        # draining the backfill without pausing until it was idle.
        self.assertEqual(observed_cursors, [self.job_ids[1]])
        with self.factory() as session:
            self.assertIsNone(session.get(models.ProfileMatchProgress, self.profile_id))
            self.assertEqual(len(session.scalars(select(models.ProfileJobMatch)).all()), 5)

    def test_unrelated_ingestion_does_not_discard_a_verified_page(self):
        original = job_search.match_job
        changed = False
        def match_with_ingestion(*args, **kwargs):
            nonlocal changed
            if not changed:
                changed = True
                with self.factory.begin() as writer:
                    writer.get(models.Job, self.job_ids[-1]).description = 'New unrelated source'
            return original(*args, **kwargs)
        with patch.object(job_search, 'match_job', side_effect=match_with_ingestion):
            self.assertTrue(self.step())
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(models.ProfileJobMatch)).all()), 2)

    def test_changed_batch_source_cannot_publish_stale_scores(self):
        with self.factory() as session:
            def change_source(publish_session):
                publish_session.get(models.Job, self.job_ids[0]).description = 'Changed source'
                publish_session.flush()
            with self.assertRaises(job_search.ProfileIndexChanged):
                job_search._refresh_application_matches_for_jobs(session, [self.job_ids[0]],
                    verify_sources=True, before_publish=change_source)
            session.rollback()
            self.assertEqual(session.scalars(select(models.ProfileJobMatch)).all(), [])
            self.assertIsNotNone(session.get(models.MatchDirtyJob, self.job_ids[0]))

    def test_profile_edit_restarts_checkpoint_and_reconciles_prior_pages(self):
        self.step()
        with self.factory.begin() as session:
            session.get(models.UserProfile, self.profile_id).preferences = {'excluded_terms': ['Developer']}
        self.step(); self.step(); self.step()
        with self.factory() as session:
            self.assertEqual(session.scalars(select(models.ProfileJobMatch)).all(), [])
            self.assertFalse(job_search.profile_match_index_stale(session.get(models.UserProfile, self.profile_id)))

    def test_preference_round_trip_restarts_cleared_pages(self):
        self.step()
        with self.factory.begin() as session:
            session.query(models.MatchDirtyJob).delete()
        for preferences in ({'excluded_terms': ['Developer']}, {'desired_roles': ['Developer']}):
            with self.factory.begin() as session:
                profile = session.get(models.UserProfile, self.profile_id)
                profile.preferences = preferences
                profile.match_index_version = None
                session.flush()
                job_search.clear_profile_match_scores(session, self.profile_id)
        self.step(); self.step(); self.step()
        with self.factory() as session:
            self.assertEqual(set(session.scalars(select(models.ProfileJobMatch.job_id))), set(self.job_ids))
            self.assertFalse(job_search.profile_match_index_stale(session.get(models.UserProfile, self.profile_id)))

    def test_conflicted_backfill_does_not_block_dirty_queue_progress(self):
        from hiring_scraper.app import profile_match_worker
        class EndIteration(BaseException):
            pass
        with patch.object(job_search, 'SessionLocal', self.factory), \
                patch.object(profile_match_worker, 'refresh_profile_match_indexes_once',
                             side_effect=job_search.ProfileIndexChanged('retry page')), \
                _stop_on_first_pause(profile_match_worker, EndIteration), \
                patch.object(profile_match_worker, 'prepare_once', lambda: None):
            with self.assertLogs(profile_match_worker.LOG):
                with self.assertRaises(EndIteration):
                    profile_match_worker.main()
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(models.ProfileJobMatch)).all()), 5)

    def test_steady_dirty_queue_does_not_starve_later_stages_after_backfill_finishes(self):
        from hiring_scraper.app import profile_match_worker
        with patch.object(job_search, 'SessionLocal', self.factory):
            self.assertTrue(job_search.refresh_profile_match_indexes_once())
        class EndIteration(BaseException):
            pass
        events = []
        with patch.object(job_search, 'SessionLocal', self.factory), \
                patch.object(job_search, '_MATCH_WORK_PAGE_SIZE', 2), \
                _stop_on_first_pause(profile_match_worker, EndIteration), \
                patch.object(profile_match_worker, 'prepare_once', lambda: events.append('prepare')):
            with self.assertRaises(EndIteration):
                profile_match_worker.main()
        # Preparation got its turn after the first dirty page; the worker then
        # drained the rest of the queue before its first idle pause.
        self.assertEqual(events, ['prepare'])
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(models.MatchDirtyJob)).all()), 0)

    def test_each_source_and_evidence_event_keeps_a_durable_refresh(self):
        from sqlalchemy import delete
        cases = [
            ('location', [self.job_ids[0]]),
            ('feed', self.job_ids),
            ('company', self.job_ids),
            ('analysis', [self.job_ids[0]]),
            ('closure', [self.job_ids[0]]),
        ]
        for kind, expected in cases:
            with self.subTest(kind=kind):
                with self.factory.begin() as session:
                    session.execute(delete(models.MatchDirtyJob))
                    job = session.get(models.Job, self.job_ids[0])
                    # Each write path pairs its write with the matching declaration.
                    if kind == 'location':
                        job.locations.append(models.JobLocation(label='Berlin', country_code='DE'))
                        source_changes.jobs_changed(session, [job.id])
                    elif kind == 'feed':
                        other = models.Company(source='test', source_id='moved-owner', name='New owner',
                                               country_code='DE')
                        session.add(other)
                        session.flush()
                        job.feed.company_id = other.id
                        source_changes.feeds_changed(session, [job.feed_id])
                    elif kind == 'company':
                        job.feed.company.state = 'Bayern'
                        source_changes.companies_changed(session, [job.feed.company_id])
                    elif kind == 'analysis':
                        session.add(models.JobAnalysis(job_id=job.id, source_hash='source', version='test',
                                                       status='ok', payload={}, attempts=0))
                        source_changes.analysis_changed(session, [job.id])
                    else:
                        job.is_active = False
                        source_changes.jobs_changed(session, [job.id])
                with self.factory() as session:
                    self.assertEqual(session.scalars(select(models.MatchDirtyJob.job_id)
                        .order_by(models.MatchDirtyJob.job_id)).all(), expected)

    def test_unchanged_match_refresh_writes_nothing(self):
        from sqlalchemy import event
        with self.factory.begin() as session:
            job_search._refresh_application_matches_for_jobs(session, self.job_ids, verify_sources=True)
        writes = []

        def record(_conn, _cursor, statement, *_args):
            sql = statement.lstrip().upper()
            if sql.startswith(('INSERT', 'UPDATE', 'DELETE')):
                writes.append(sql)

        event.listen(self.engine, 'before_cursor_execute', record)
        try:
            with self.factory.begin() as session:
                job_search._refresh_application_matches_for_jobs(session, self.job_ids, verify_sources=True)
        finally:
            event.remove(self.engine, 'before_cursor_execute', record)
        self.assertEqual(writes, [], f'Expected zero writes on unchanged match refresh, got: {writes}')

    def test_profile_match_index_rebuild_skips_closed_jobs(self):
        with self.factory.begin() as session:
            closed = session.get(models.Job, self.job_ids[0])
            closed.is_active = False
            profile = session.get(models.UserProfile, self.profile_id)
            profile.match_index_version = None
            session.execute(select(1))
        seen_ids = []
        real_refresh = job_search._refresh_application_matches_for_jobs

        def capture(session, job_ids, **kwargs):
            seen_ids.extend(job_ids)
            return real_refresh(session, job_ids, **kwargs)

        with patch.object(job_search, 'SessionLocal', self.factory), \
                patch.object(job_search, '_refresh_application_matches_for_jobs', side_effect=capture):
            while job_search.refresh_profile_match_indexes_once():
                pass
        self.assertNotIn(self.job_ids[0], seen_ids)
        self.assertEqual(sorted(seen_ids), sorted(self.job_ids[1:]))


    def seed_pair_evidence(self, job_id):
        from hiring_scraper.job_analysis import result_hash

        digest = result_hash('test', {})
        with self.factory.begin() as session:
            session.add(models.JobAnalysis(job_id=job_id, version='test', source_hash='source',
                                           result_hash=digest, status='ok', payload={}))
            session.add(models.MatchEvidence(profile_id=self.profile_id, job_id=job_id, version='same',
                                             analysis_hash=digest, units_hash='same',
                                             payload={'provider': 'reranker', 'points': 31}))

    def test_evidence_output_change_recomputes_match_with_identical_input_hashes(self):
        job_id = self.job_ids[0]
        self.seed_pair_evidence(job_id)

        def match(job, profile, documents, **kwargs):
            payload = documents[('pair', profile.id, job.id)].payload
            return {'eligible': True, 'score': payload['points'], 'tier': 'possible', 'uncertain': False}

        with patch.object(job_search, 'compute_match', side_effect=match):
            with self.factory.begin() as session:
                job_search._refresh_application_matches_for_jobs(session, [job_id], verify_sources=True)
            with self.factory.begin() as session:
                evidence = session.get(models.MatchEvidence, (self.profile_id, job_id))
                evidence.payload = {'provider': 'luna', 'points': 72}
                source_changes.analysis_changed(session, [job_id])
            with self.factory.begin() as session:
                job_search._refresh_application_matches_for_jobs(session, [job_id], verify_sources=True)
                self.assertEqual(session.get(models.ProfileJobMatch, (self.profile_id, job_id)).match_score, 72)

    def test_evidence_output_change_during_matching_prevents_publication(self):
        job_id = self.job_ids[0]
        self.seed_pair_evidence(job_id)

        def replace_evidence(_session):
            with self.factory.begin() as writer:
                writer.get(models.MatchEvidence, (self.profile_id, job_id)).payload = {'provider': 'luna'}
                source_changes.analysis_changed(writer, [job_id])

        with self.factory() as session, self.assertRaises(job_search.ProfileIndexChanged):
            job_search._refresh_application_matches_for_jobs(
                session, [job_id], verify_sources=True, before_publish=replace_evidence)
        with self.factory() as session:
            self.assertIsNone(session.get(models.ProfileJobMatch, (self.profile_id, job_id)))

    def test_unchanged_match_retracts_expired_automatic_new(self):
        from datetime import datetime, timedelta, timezone

        job_id = self.job_ids[0]
        now = datetime.now(timezone.utc)
        with self.factory.begin() as session:
            session.get(models.Job, job_id).raw_metadata = {'validThrough': (now + timedelta(hours=1)).isoformat()}
        with self.factory.begin() as session, patch.object(job_search, 'compute_match', return_value={
            'eligible': True, 'score': 85, 'tier': 'strong', 'uncertain': False,
        }):
            job_search._refresh_application_matches_for_jobs(session, [job_id], verify_sources=True)
        with self.factory() as session:
            self.assertIsNotNone(session.scalar(select(models.JobApplication.id)))

        with patch('hiring_scraper.app.board_scope.datetime', wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(hours=2)
            clock.fromisoformat = datetime.fromisoformat
            with self.factory.begin() as session, patch.object(job_search, 'compute_match', side_effect=AssertionError):
                job_search._refresh_application_matches_for_jobs(session, [job_id], verify_sources=True)
                self.assertIsNone(session.scalar(select(models.JobApplication.id)))
                row = session.get(models.ProfileJobMatch, (self.profile_id, job_id))
                self.assertEqual(row.match_score, 85)

    def test_feed_identity_edit_consolidates_existing_new_rows_without_recomputing(self):
        from sqlalchemy import delete

        first_id, second_id = self.job_ids[:2]
        with self.factory.begin() as session:
            first = session.get(models.Job, first_id)
            first.feed = models.JobFeed(
                company=first.feed.company, provider='greenhouse', tenant='old',
                feed_url='https://example.test/greenhouse', status='parsed',
            )
            first.raw_metadata = {'requisition_id': '42'}
            second = session.get(models.Job, second_id)
            second.feed = models.JobFeed(
                company=models.Company(source='test', source_id='two', name='Second Employer'),
                provider='greenhouse', tenant='shared', feed_url='https://other.example/jobs', status='parsed',
            )
            second.raw_metadata = {'requisition_id': '42'}
        with self.factory.begin() as session, patch.object(job_search, 'compute_match', return_value={
            'eligible': True, 'score': 85, 'tier': 'strong', 'uncertain': False,
        }):
            job_search._refresh_application_matches_for_jobs(session, [first_id, second_id], verify_sources=True)
            session.execute(delete(models.MatchDirtyJob))
        with self.factory.begin() as session:
            self.assertEqual(len(session.scalars(select(models.JobApplication.id)).all()), 2)
            first = session.get(models.Job, first_id)
            first.feed.tenant = 'shared'
            source_changes.feeds_changed(session, [first.feed_id])
        with patch.object(job_search, 'compute_match', side_effect=AssertionError):
            self.assertTrue(job_search.refresh_dirty_job_matches_once(self.factory))
        with self.factory() as session:
            groups = session.scalars(select(models.JobVacancyGroup.vacancy_group_id)
                                     .where(models.JobVacancyGroup.job_id.in_([first_id, second_id]))).all()
            self.assertEqual(groups, [first_id, first_id])
            self.assertEqual(len(session.scalars(select(models.JobApplication.id)).all()), 1)
