import unittest
import importlib
from datetime import timedelta
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, sessionmaker

from hiring_scraper.app import match_compute
from hiring_scraper.app import api, journey, job_search, models, profiles, source_changes
from tests.model_outputs import analyse_all
from tests import pg


class JobApplicationTests(unittest.TestCase):
    def make_engine(self):
        return pg.engine(self)

    def setUp(self):
        self.engine = self.make_engine()
        pg.create_isolated_schema(self.engine)
        self.session = Session(self.engine)
        self.profile = profiles.create_profile(profiles.ProfileRequest(name='Developer'), self.session)
        company = models.Company(source='test', source_id='employer', name='Employer')
        feed = models.JobFeed(company=company, provider='html_jobs', feed_url='https://example.test/jobs', status='parsed')
        self.jobs = [models.Job(feed=feed, external_id=str(index), title=f'Role {index}',
                               url=f'https://example.test/jobs/{index}', is_remote=True,
                               description='Build team services.')
                     for index in range(8)]
        self.session.add(company)
        self.session.flush()
        source_changes.jobs_changed(self.session, [job.id for job in self.jobs])
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def save(self, job, status='new', profile=None):
        endpoint = getattr(api, 'set_job_application', None)
        self.assertIsNotNone(endpoint, 'Jobs must support saving application status')
        return endpoint((profile or self.profile)['id'], job.id,
                        api.ApplicationRequest(status=status), self.session)

    def overview(self, profile=None, **kwargs):
        endpoint = getattr(api, 'list_job_applications', None)
        self.assertIsNotNone(endpoint, 'Profiles must expose an application overview')
        return endpoint((profile or self.profile)['id'], session=self.session, **kwargs)

    def test_production_journey_returns_saved_roles_before_rebuilding_matches(self):
        self.save(self.jobs[0], 'open')
        page = api.list_applications(profile_ids=str(self.profile['id']),
                                     statuses='all', session=self.session)
        self.assertEqual([item['id'] for item in page['items']], [self.jobs[0].id])
        self.assertEqual(page['counts']['new'], 0)
        self.assertTrue(page['matching_pending'])
        self.assertIsNone(self.session.get(models.UserProfile, self.profile['id']).match_index_version)

    def test_stale_production_journey_uses_stored_ranks_and_matches_only_the_page(self):
        self.save(self.jobs[0], 'open')
        self.save(self.jobs[1], 'open')
        self.session.add_all([
            models.ProfileJobMatch(profile_id=self.profile['id'], job_id=job.id,
                                   match_score=score, match_tier='possible', match_uncertain=False)
            for job, score in zip(self.jobs[:2], [99, 1])])
        self.session.commit()
        with patch.object(match_compute, 'compute_match',
                          side_effect=AssertionError('Fallback cards must not show freshly computed evidence')):
            page = api.list_applications(profile_ids=str(self.profile['id']), statuses='all',
                                         sort='match', offset=0, limit=1, session=self.session)
        self.assertEqual(page['items'][0]['id'], self.jobs[0].id)
        card = page['items'][0]['profile_match']
        self.assertEqual(card, {'score': 99, 'refreshing': True})
        self.assertTrue(page['matching_pending'])

    def test_production_journey_reports_dirty_work_for_a_current_profile(self):
        job_search.ensure_profile_match_indexes(self.session,
            [self.session.get(models.UserProfile, self.profile['id'])])
        self.session.commit()
        pending = api.list_applications(profile_ids=str(self.profile['id']), statuses='all', session=self.session)
        self.assertTrue(pending['matching_pending'])
        self.assertFalse(job_search.profile_match_index_stale(
            self.session.get(models.UserProfile, self.profile['id'])))
        with patch.object(job_search, 'SessionLocal', sessionmaker(bind=self.engine)):
            self.assertTrue(job_search.refresh_dirty_job_matches_once())
        self.session.expire_all()
        ready = api.list_applications(profile_ids=str(self.profile['id']), statuses='all', session=self.session)
        self.assertFalse(ready['matching_pending'])

    def duplicate_job(self, original, *, url=None, metadata=None, **fields):
        feed = models.JobFeed(company=original.feed.company, provider='greenhouse',
            tenant='translated', feed_url='https://example.test/translated', status='parsed')
        duplicate = models.Job(feed=feed, external_id='translated', title='Translated role',
            url=url or original.url + '?utm_source=another-feed', is_remote=True,
            raw_metadata=metadata or {}, **fields)
        self.session.add(duplicate)
        self.session.commit()
        return duplicate

    def journey(self, **kwargs):
        return api.list_applications(profile_ids=str(self.profile['id']),
                                     statuses='all', session=self.session, **kwargs)

    def test_journey_search_matches_every_word_across_title_employer_and_location(self):
        self.jobs[0].title, self.jobs[0].location_text = 'Junior Manager Marketing', 'München'
        self.jobs[1].title, self.jobs[1].raw_metadata = 'Product Owner', {'company_name': 'Juve Verlag'}
        self.jobs[2].title = '100%_Remote Analyst'
        self.session.commit()
        for job, status in zip(self.jobs[:4], ('waiting_for_reply', 'waiting_for_reply', 'open', 'interview')):
            self.save(job, status)
        for query, expected in (('manager münchen', [self.jobs[0]]), ('EMPLOYER marketing', [self.jobs[0]]),
                                ('juve', [self.jobs[1]]), ('100%_', [self.jobs[2]]), ('100%x', []),
                                ('role 3', [self.jobs[3]]), ('manager nowhere', []),
                                ('   ', self.jobs[:4])):
            with self.subTest(query=query):
                page = self.journey(q=query)
                self.assertEqual(sorted(item['id'] for item in page['items']), sorted(job.id for job in expected))
                self.assertEqual(page['total'], len(expected))
                self.assertEqual(sum(page['counts'].values()), len(expected))
        applied_only = api.list_applications(profile_ids=str(self.profile['id']), statuses='waiting_for_reply',
                                             q='employer', session=self.session)
        self.assertEqual(applied_only['counts']['open'], 1)
        self.assertEqual(sorted(item['id'] for item in applied_only['items']),
                         sorted(job.id for job in self.jobs[:2]))

    def test_journey_search_checks_large_journeys_in_bounded_batches(self):
        statements = []
        event.listen(self.engine, 'before_cursor_execute',
                     lambda *args: statements.append(args[2]) if 'concat_ws' in args[2] else None)
        found = journey.journey_search_job_ids(self.session, set(range(1, 2502)), 'role')
        self.assertEqual(found, {job.id for job in self.jobs})
        self.assertEqual(len(statements), 3)
        self.assertEqual(journey.journey_search_job_ids(self.session, {self.jobs[0].id}, ' '.join(
            ['role'] * 50 + ['nowhere'])), set(), 'duplicate words must not crowd out later terms')

    def test_journey_deduplicates_tracking_urls_before_counts_and_pagination(self):
        duplicate = self.duplicate_job(self.jobs[0])
        self.save(self.jobs[0])
        self.save(duplicate)
        self.save(self.jobs[1])
        for sort in ('match', 'posted', 'discovered'):
            with self.subTest(sort=sort):
                first = self.journey(sort=sort, limit=1)
                second = self.journey(sort=sort, offset=1, limit=1)
                third = self.journey(sort=sort, offset=2, limit=1)
                self.assertEqual(first['total'], 2)
                self.assertEqual(first['counts']['new'], 2)
                self.assertEqual({first['items'][0]['id'], second['items'][0]['id']},
                                 {self.jobs[0].id, self.jobs[1].id})
                self.assertEqual(third['items'], [])

    def test_saved_stage_wins_over_new_duplicate_before_status_filtering(self):
        duplicate = self.duplicate_job(self.jobs[0], description='Richer source copy. ' * 100)
        self.save(self.jobs[0], 'interview')
        self.session.add(models.JobApplication(profile_id=self.profile['id'], job_id=duplicate.id,
            status='new', auto_created=True, updated_at=models.utcnow() + timedelta(days=1)))
        self.session.commit()
        page = self.journey()
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['id'], self.jobs[0].id)
        self.assertEqual(page['items'][0]['application']['status'], 'interview')
        new = api.list_applications(profile_ids=str(self.profile['id']), statuses='new', session=self.session)
        self.assertEqual(new['items'], [])
        self.assertEqual(new['total'], 0)
        self.assertEqual(new['counts']['new'], 0)
        self.assertEqual(new['counts']['interview'], 1)
        self.assertEqual(self.session.scalar(select(func.count()).select_from(models.JobApplication)), 2)

    def test_detail_and_save_on_archived_duplicate_use_the_canonical_application(self):
        from hiring_scraper.app.application_deduplication import (
            consolidate_application_duplicates, index_vacancy_identities,
        )

        duplicate = self.duplicate_job(self.jobs[0], description='Richer source copy. ' * 100)
        self.save(self.jobs[0], 'interview')
        index_vacancy_identities(self.session, [self.jobs[0].id, duplicate.id])
        consolidate_application_duplicates(self.session, archive=True)
        self.session.commit()
        self.assertEqual(self.session.scalar(select(func.count()).select_from(models.JobApplication)), 1)

        detail = api.get_job(duplicate.id, self.session, profile_id=self.profile['id'])
        self.assertEqual(detail['application']['status'], 'interview')
        company = api.get_company(self.jobs[0].feed.company_id, self.session,
                                  profile_id=self.profile['id'])
        company_cards = [item for item in company['jobs'] if item.get('application')]
        self.assertEqual(len(company_cards), 1)
        self.assertEqual(company_cards[0]['id'], duplicate.id)
        self.assertEqual(company_cards[0]['application']['status'], 'interview')
        board = pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100,
                              session=self.session, profile_id=self.profile['id'])
        board_cards = [item for item in board['items']
                       if item['id'] in {self.jobs[0].id, duplicate.id}]
        self.assertEqual(len(board_cards), 1)
        self.assertEqual(board_cards[0]['id'], duplicate.id)
        self.assertEqual(board_cards[0]['application']['status'], 'interview')
        saved = self.save(duplicate, 'accepted')
        self.assertEqual(saved['job_id'], self.jobs[0].id)
        self.assertEqual(saved['status'], 'accepted')
        self.assertEqual(self.session.scalar(select(func.count()).select_from(models.JobApplication)), 1)
        journey = self.journey()
        self.assertEqual(journey['total'], 1)
        self.assertEqual(journey['items'][0]['application']['status'], 'accepted')

    def test_save_during_identity_indexing_updates_existing_duplicate_state(self):
        duplicate = self.duplicate_job(self.jobs[0], description='Richer source copy. ' * 100)
        self.save(self.jobs[0], 'interview')
        detail = api.get_job(duplicate.id, self.session, profile_id=self.profile['id'])
        self.assertEqual(detail['application']['status'], 'interview')
        browse = pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100,
                               session=self.session, profile_id=self.profile['id'])
        self.assertEqual(browse['application_counts']['interview'], 1)
        board = pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100,
                              session=self.session, profile_id=self.profile['id'],
                              job_status='interview')
        self.assertEqual([item['id'] for item in board['items']], [duplicate.id])

        saved = self.save(duplicate, 'accepted')

        self.assertEqual(saved['job_id'], self.jobs[0].id)
        self.assertEqual(saved['status'], 'accepted')
        self.assertEqual(self.session.scalar(select(func.count()).select_from(models.JobApplication)), 1)

    def test_first_browse_snapshot_links_retained_copies_before_deduping(self):
        bridge = self.jobs[0]
        bridge.raw_metadata = {'requisition_id': 'bridge-42'}
        bridge.is_active = False
        self.session.commit()
        self.session.add(models.JobApplication(profile_id=self.profile['id'], job_id=bridge.id,
            status='interview', auto_created=False))
        self.session.commit()
        from hiring_scraper.app.application_deduplication import index_vacancy_identities
        index_vacancy_identities(self.session, [bridge.id])
        self.session.commit()
        by_url = self.duplicate_job(bridge, url=bridge.url + '?utm_source=retained-copy')
        feed = models.JobFeed(company=bridge.feed.company, provider='lever', tenant='other-source',
            feed_url='https://example.test/other-translated', status='parsed')
        by_requisition = models.Job(feed=feed, external_id='bridge-copy', title='Translated role',
            url='https://example.test/jobs/bridge-copy', is_remote=True,
            raw_metadata={'requisition_id': 'bridge-42'})
        self.session.add(by_requisition)
        self.session.commit()

        page = pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100,
                             session=self.session, profile_id=self.profile['id'],
                             location_scope='remote')

        retained_cards = [item for item in page['items'] if item['id'] in {by_url.id, by_requisition.id}]
        self.assertEqual(len(retained_cards), 1)
        self.assertEqual(page['application_counts']['interview'], 1)

    def test_index_rebuild_between_grouping_and_page_read_keeps_cards(self):
        self.save(self.jobs[0])
        original = journey.canonical_application_states

        def rebuild_after_grouping(session, profile_ids):
            result = original(session, profile_ids)
            session.query(models.JobApplication).delete(synchronize_session=False)
            session.add(models.JobApplication(id=1000, profile_id=self.profile['id'],
                job_id=self.jobs[0].id, status='new', auto_created=True))
            session.commit()
            return result

        with patch.object(journey, 'canonical_application_states', side_effect=rebuild_after_grouping):
            page = self.journey()
        self.assertEqual(page['total'], 1)
        self.assertEqual([item['id'] for item in page['items']], [self.jobs[0].id])

    def test_journey_preserves_match_posted_and_discovered_sort_order(self):
        now = models.utcnow()
        for index, job in enumerate(self.jobs[:3]):
            job.first_seen_at = now - timedelta(days=index)
            job.date_posted = ['2026-01-01', None, '2026-02-01'][index]
            self.save(job)
            if index != 0:
                self.session.add(models.ProfileJobMatch(profile_id=self.profile['id'], job_id=job.id,
                    match_score=index * 10, match_tier='possible', match_uncertain=False))
        self.session.commit()
        profile = self.session.get(models.UserProfile, self.profile['id'])
        profile.match_index_version = job_search._profile_index_version(profile)
        self.session.commit()
        for sort, expected in [('match', [2, 1, 0]), ('posted', [2, 0, 1]), ('discovered', [0, 1, 2])]:
            with self.subTest(sort=sort):
                self.assertEqual([item['id'] for item in self.journey(sort=sort)['items']],
                                 [self.jobs[index].id for index in expected])

    def test_reappearing_automatic_copy_wins_over_closed_automatic_copy(self):
        duplicate = self.duplicate_job(self.jobs[0])
        self.jobs[0].is_active = False
        self.session.add_all([
            models.JobApplication(profile_id=self.profile['id'], job_id=self.jobs[0].id,
                status='closed', previous_status='new', auto_created=True),
            models.JobApplication(profile_id=self.profile['id'], job_id=duplicate.id,
                status='new', auto_created=True),
        ])
        self.session.commit()
        page = self.journey()
        self.assertEqual(page['items'][0]['id'], duplicate.id)
        self.assertEqual(page['counts']['new'], 1)
        self.assertEqual(page['counts']['closed'], 0)

    def test_latest_saved_decision_is_shared_by_both_application_overviews(self):
        duplicate = self.duplicate_job(self.jobs[0])
        self.save(self.jobs[0], 'open')
        self.save(duplicate, 'not_interested')
        for page in (self.journey(), self.overview()):
            self.assertEqual(page['total'], 1)
            self.assertEqual(page['items'][0]['id'], self.jobs[0].id)
            self.assertEqual(page['counts']['open'], 0)
            self.assertEqual(page['counts']['not_interested'], 1)
        self.assertEqual(self.overview(status='open')['total'], 0)

    def test_undo_to_new_does_not_restore_an_older_duplicate_decision(self):
        duplicate = self.duplicate_job(self.jobs[0])
        self.save(self.jobs[0], 'open')
        self.save(duplicate, 'new')
        self.save(duplicate, 'not_interested')
        api.set_job_application(self.profile['id'], duplicate.id,
            api.ApplicationRequest(status='new', action='undo'), self.session)
        page = self.journey()
        self.assertEqual(page['items'][0]['id'], self.jobs[0].id)
        self.assertEqual(page['items'][0]['application']['status'], 'new')
        self.assertEqual(page['counts']['open'], 0)

    def test_requisition_language_variants_share_one_application(self):
        self.jobs[0].feed.provider = 'greenhouse'
        self.jobs[0].raw_metadata = {'requisition_id': 'req-123'}
        duplicate = self.duplicate_job(self.jobs[0], url='https://example.test/en/jobs/translated',
                                       metadata={'requisition_id': 'req-123'})
        self.save(self.jobs[0], 'interview')
        self.save(duplicate, 'new')
        page = api.list_applications(profile_ids=str(self.profile['id']),
                                     statuses='all', session=self.session)
        self.assertEqual(page['total'], 1)
        self.assertEqual({(item['profile_id'], item['application']['status']) for item in page['items']},
                         {(self.profile['id'], 'interview')})

    def test_same_title_without_vacancy_identity_remains_separate(self):
        self.jobs[0].title = self.jobs[1].title = 'Software engineer'
        self.jobs[0].url = self.jobs[1].url = 'https://example.test/careers'
        self.session.commit()
        self.save(self.jobs[0])
        self.save(self.jobs[1])
        self.assertEqual(self.journey()['total'], 2)

    def test_automatic_matches_deduplicate_after_rebuild_and_across_batches(self):
        duplicate = self.duplicate_job(self.jobs[0], description='Complete role description')
        copies = [models.Job(feed=self.jobs[0].feed, external_id=f'copy-{index}',
            title='Source copy', url=self.jobs[0].url, is_remote=True) for index in range(205)]
        self.session.add_all(copies)
        self.session.commit()
        page = pg.list_applications(self.engine, profile_ids=str(self.profile['id']), statuses='all',
                                    session=self.session)
        self.assertEqual(page['total'], 8)
        self.assertEqual(page['counts']['new'], 8)
        self.assertEqual({item['id'] for item in page['items']},
                         {duplicate.id, *(job.id for job in self.jobs[1:])})
        self.assertEqual(self.journey()['total'], 8)

    def test_transitive_vacancy_identities_merge_existing_groups(self):
        self.jobs[1].feed.provider = 'greenhouse'
        self.jobs[1].raw_metadata = {'requisition_id': 'bridge'}
        self.save(self.jobs[0])
        self.save(self.jobs[1], 'open')
        bridge = self.duplicate_job(self.jobs[0], metadata={'requisition_id': 'bridge'})
        self.save(bridge)
        page = self.journey()
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['id'], self.jobs[1].id)
        self.assertEqual(page['counts']['open'], 1)

    def test_background_rebuild_populates_journey_and_preserves_saved_stages(self):
        self.save(self.jobs[0], 'interview')
        refresh = job_search.refresh_profile_match_indexes_once
        self.session.commit()
        analyse_all(self.engine, drain_rematch=False)
        with patch.object(job_search, 'SessionLocal', sessionmaker(bind=self.engine)):
            self.assertTrue(refresh())
            self.assertFalse(refresh())
            self.assertTrue(job_search.refresh_dirty_job_matches_once())
        self.session.expire_all()
        page = api.list_applications(profile_ids=str(self.profile['id']),
                                     statuses='all', session=self.session)
        self.assertFalse(page['matching_pending'])
        self.assertEqual(page['counts']['interview'], 1)
        self.assertEqual(page['counts']['new'], 7)
        self.assertEqual(page['total'], 8)

    def test_busy_identity_writer_rolls_back_background_work_for_retry(self):
        self.save(self.jobs[0], 'interview')
        saved_job_id = self.jobs[0].id
        self.session.close()
        factory = sessionmaker(bind=self.engine)
        with factory() as session:
            revisions = dict(session.execute(select(models.MatchDirtyJob.job_id,
                                                    models.MatchDirtyJob.revision)).all())
            groups = session.execute(select(models.JobVacancyGroup.job_id,
                                           models.JobVacancyGroup.vacancy_group_id)).all()

        busy = True
        def advisory_result(_connection, _cursor, statement, parameters, _context, _many):
            if 'pg_' in statement and 'advisory' in statement:
                acquired = not (busy and '85793011, 6' in statement)
                return f'SELECT {int(acquired)}', ()
            return statement, parameters

        event.listen(self.engine, 'before_cursor_execute', advisory_result, retval=True)
        try:
            with patch.object(self.engine.dialect, 'name', 'postgresql'), \
                    patch.object(job_search, 'SessionLocal', factory):
                for refresh in (job_search.refresh_dirty_job_matches_once,
                                job_search.refresh_profile_match_indexes_once):
                    with self.subTest(worker=refresh.__name__):
                        with self.assertRaises(job_search.ProfileIndexChanged):
                            refresh()
                        with factory() as session:
                            self.assertEqual(dict(session.execute(select(models.MatchDirtyJob.job_id,
                                models.MatchDirtyJob.revision)).all()), revisions)
                            self.assertEqual(session.scalars(select(models.ProfileJobMatch)).all(), [])
                            self.assertEqual(session.scalars(select(models.ProfileMatchProgress)).all(), [])
                            self.assertIsNone(session.get(models.UserProfile, self.profile['id']).match_index_version)
                            self.assertEqual(session.execute(select(models.JobVacancyGroup.job_id,
                                models.JobVacancyGroup.vacancy_group_id)).all(), groups)
                busy = False
                self.assertTrue(job_search.refresh_dirty_job_matches_once())
                self.assertTrue(job_search.refresh_profile_match_indexes_once())
            with factory() as session:
                self.assertEqual(session.scalars(select(models.MatchDirtyJob)).all(), [])
                saved = session.scalar(select(models.JobApplication).where(
                    models.JobApplication.profile_id == self.profile['id'],
                    models.JobApplication.job_id == saved_job_id))
                self.assertEqual(saved.status, 'interview')
                self.assertEqual(len(session.scalars(select(models.ProfileJobMatch)).all()), 8)
        finally:
            event.remove(self.engine, 'before_cursor_execute', advisory_result)

    def test_repeated_identity_indexing_reads_retained_keys_in_batches(self):
        from hiring_scraper.app.application_deduplication import index_vacancy_identities
        ids = [job.id for job in self.jobs]
        expected = set(ids)
        self.assertEqual(index_vacancy_identities(self.session, ids), expected)
        self.session.commit()
        reads = []
        def record_reads(_connection, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith('SELECT') and any(
                    table in statement for table in ('job_vacancy_identities', 'job_vacancy_groups')):
                reads.append(statement)
        event.listen(self.engine, 'before_cursor_execute', record_reads)
        try:
            self.assertEqual(index_vacancy_identities(self.session, ids), expected)
        finally:
            event.remove(self.engine, 'before_cursor_execute', record_reads)
        self.assertLessEqual(len(reads), 6, 'Unchanged identities should not require per-job lookups')

    def test_every_status_roundtrips_without_creating_duplicate_applications(self):
        for status in ['new', 'open', 'in_gots_hand', 'not_interested', 'waiting_for_reply', 'automated_application', 'interview', 'rejected', 'accepted', 'closed']:
            with self.subTest(status=status):
                saved = self.save(self.jobs[0], status)
                self.session.expire_all()
                self.assertEqual(saved['status'], status)
                self.assertEqual(saved['job_id'], self.jobs[0].id)
                self.assertEqual(saved['profile_id'], self.profile['id'])
                self.assertTrue(saved['updated_at'])
                page = self.overview()
                self.assertEqual(page['total'], 1)
                self.assertEqual(page['items'][0]['application']['status'], status)
                self.assertEqual(page['counts'][status], 1)
        self.assertEqual(self.session.scalar(select(func.count()).select_from(models.JobApplication)), 1)

    def test_filtering_precedes_pagination_and_counts_include_all_statuses(self):
        self.save(self.jobs[0], 'new')
        self.save(self.jobs[1], 'interview')
        self.save(self.jobs[2], 'interview')
        page = self.overview(status='interview', offset=1, limit=1)
        self.assertEqual(page['total'], 2)
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['application']['status'], 'interview')
        self.assertEqual(page['counts'], {'new': 1, 'open': 0, 'not_interested': 0,
                         'in_gots_hand': 0, 'automated_application': 0,
                         'waiting_for_reply': 0, 'interview': 2, 'rejected': 0, 'accepted': 0, 'closed': 0})

    def test_parallel_stages_filter_independently_and_keep_undo_history(self):
        self.save(self.jobs[0], 'new')
        held = self.save(self.jobs[0], 'in_gots_hand')
        self.assertEqual(held['previous_status'], 'new')
        self.save(self.jobs[1], 'open')
        held = self.save(self.jobs[1], 'in_gots_hand')
        self.assertEqual(held['previous_status'], 'open')
        automated = self.save(self.jobs[0], 'automated_application')
        self.assertEqual(automated['previous_status'], 'in_gots_hand')
        self.assertEqual(self.overview(status='in_gots_hand')['total'], 1)
        page = api.list_applications(profile_ids=str(self.profile['id']),
                                     statuses='automated_application', session=self.session)
        self.assertEqual([item['id'] for item in page['items']], [self.jobs[0].id])
        self.assertEqual(page['counts']['in_gots_hand'], 1)
        restored = api.set_job_application(self.profile['id'], self.jobs[0].id,
            api.ApplicationRequest(status='in_gots_hand', action='undo'), self.session)
        self.assertEqual(restored['status'], 'in_gots_hand')
        self.assertEqual(self.overview(status='in_gots_hand')['total'], 2)

    def test_sent_autofill_applications_count_once_across_both_sent_stages(self):
        self.save(self.jobs[0], 'in_gots_hand')
        self.assertEqual(api.get_application_momentum(self.session)['lifetime_applied'], 0)
        self.save(self.jobs[0], 'automated_application')
        self.assertEqual(api.get_application_momentum(self.session)['lifetime_applied'], 1)
        self.save(self.jobs[0], 'waiting_for_reply')
        self.assertEqual(api.get_application_momentum(self.session)['lifetime_applied'], 1)
        self.assertEqual(api.get_application_momentum(self.session)['applied_this_week'], 1)
        self.save(self.jobs[0], 'automated_application')
        self.save(self.jobs[0], 'waiting_for_reply')
        self.assertEqual(api.get_application_momentum(self.session)['lifetime_applied'], 1)

    def test_momentum_counts_a_vacancy_once_after_switching_source_copies(self):
        duplicate = self.duplicate_job(self.jobs[0])
        self.save(self.jobs[0], 'waiting_for_reply')
        self.save(duplicate, 'automated_application')

        momentum = api.get_application_momentum(self.session)
        self.assertEqual(momentum['lifetime_applied'], 1)
        self.assertEqual(momentum['applied_this_week'], 1)
        self.assertEqual(self.session.scalar(select(func.count()).select_from(
            models.ApplicationMomentumEvent).where(
                models.ApplicationMomentumEvent.event_type == 'applied')), 1)

    def test_closed_expired_and_out_of_scope_applications_remain_in_overview(self):
        self.save(self.jobs[0], 'waiting_for_reply')
        self.jobs[0].is_active = False
        self.jobs[0].raw_metadata = {'validThrough': '2000-01-01'}
        self.jobs[0].is_remote = False
        self.session.commit()
        page = self.overview()
        self.assertEqual(page['total'], 1)
        self.assertFalse(page['items'][0]['is_active'])
        self.assertTrue(page['items'][0]['expired'])
        self.assertEqual(page['items'][0]['company_name'], 'Employer')

    def test_tracking_is_visible_in_board_and_detail_without_changing_vacancy_status(self):
        before = api.get_job(self.jobs[0].id, self.session, profile_id=self.profile['id'])
        self.assertIsNone(before.get('application'))
        self.save(self.jobs[0], 'rejected')
        detail = api.get_job(self.jobs[0].id, self.session, profile_id=self.profile['id'])
        board = pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100,
                              session=self.session, profile_id=self.profile['id'])
        item = next(item for item in board['items'] if item['id'] == self.jobs[0].id)
        self.assertEqual(detail['application'], item['application'])
        self.assertEqual(detail['application']['status'], 'rejected')
        self.assertTrue(detail['is_active'])

    def test_explore_hides_journey_jobs_and_ranks_by_stored_match(self):
        pid = self.profile['id']
        self.save(self.jobs[0], 'open')
        self.save(self.jobs[1], 'not_interested')
        # Two postings of one vacancy: tracking either hides both.
        self.session.add_all([models.JobVacancyGroup(job_id=self.jobs[6].id, vacancy_group_id=self.jobs[6].id),
                              models.JobVacancyGroup(job_id=self.jobs[7].id, vacancy_group_id=self.jobs[6].id)])
        self.session.commit()
        self.save(self.jobs[7], 'interview')
        self.session.add_all([
            models.ProfileJobMatch(profile_id=pid, job_id=self.jobs[3].id, match_score=40, match_tier='possible',
                                   match_uncertain=False, explanation={'score': 40, 'matched_skills': ['SQL']}),
            models.ProfileJobMatch(profile_id=pid, job_id=self.jobs[5].id, match_score=85, match_tier='recommended',
                                   match_uncertain=False, explanation={'score': 85, 'matched_skills': ['Python', 'APIs']}),
        ])
        self.session.commit()

        def board(**kwargs):
            return pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100,
                                session=self.session, profile_id=pid, location_scope='remote', **kwargs)

        everything = board()
        self.assertEqual(everything['total'], board(journey='any')['total'], 'the default still lists every job')
        self.assertGreaterEqual(everything['total'], 7)
        outside = board(journey='outside', sort='match')
        ids = [item['id'] for item in outside['items']]
        self.assertNotIn(self.jobs[0].id, ids, 'a job in any Journey stage is hidden')
        self.assertNotIn(self.jobs[1].id, ids, 'dismissed jobs count as tracked too')
        self.assertFalse({self.jobs[6].id, self.jobs[7].id} & set(ids), 'a vacancy twin of a tracked job is hidden')
        self.assertEqual(outside['total'], 4)
        self.assertEqual(ids[:2], [self.jobs[5].id, self.jobs[3].id], 'scored jobs first, best first')
        cards = {item['id']: item.get('profile_match') for item in outside['items']}
        self.assertEqual(cards[self.jobs[5].id], {'score': 85, 'fit_tier': 'recommended', 'matched_skills': ['Python', 'APIs']})
        self.assertNotIn('profile_match', next(item for item in outside['items'] if item['id'] == self.jobs[2].id),
                         'unscored jobs carry no score instead of an invented one')
        # Without a profile there is no Journey to hide and nothing to rank by.
        anonymous = pg.list_jobs(self.engine, 49, 8, 35, None, None, None, 0, 100, session=self.session,
                                 location_scope='remote', journey='outside', sort='match')
        self.assertEqual(anonymous['total'], everything['total'])
        self.assertNotIn('profile_match', anonymous['items'][0])

    def test_untracked_jobs_are_not_silently_added_to_overview(self):
        page = self.overview()
        self.assertEqual(page['total'], 0)
        self.assertEqual(page['items'], [])
        self.assertEqual(sum(page['counts'].values()), 0)

    def test_invalid_status_and_missing_resources_are_rejected(self):
        self.assertIsNotNone(getattr(api, 'ApplicationRequest', None), 'Status payload must be validated')
        for value in ['applied', '', None, 'NEW']:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                api.ApplicationRequest(status=value)
        for profile_id, job_id in [(99999, self.jobs[0].id), (self.profile['id'], 99999)]:
            with self.subTest(profile_id=profile_id), self.assertRaises(HTTPException) as error:
                api.set_job_application(profile_id, job_id, api.ApplicationRequest(status='open'), self.session)
            self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            self.overview(profile={'id': 99999})
        self.assertEqual(error.exception.status_code, 404)

    def test_deleting_profile_cleans_up_tracking_but_preserves_job(self):
        self.save(self.jobs[0], 'accepted')
        profiles.delete_profile(self.profile['id'], self.session)
        self.assertEqual(self.session.scalar(select(func.count()).select_from(models.JobApplication)), 0)
        self.assertIsNotNone(self.session.get(models.Job, self.jobs[0].id))

    def test_new_tracking_of_an_inactive_job_uses_closed_stage(self):
        self.jobs[0].is_active = False
        self.session.commit()
        saved = self.save(self.jobs[0], 'new')
        self.assertEqual(saved['status'], 'closed')
        page = api.list_applications(profile_ids=str(self.profile['id']), statuses='closed', session=self.session)
        self.assertEqual([item['id'] for item in page['items']], [self.jobs[0].id])

    def test_inactive_jobs_cannot_reenter_active_journey_stages(self):
        targets = {'new': 'closed', 'open': 'closed', 'in_gots_hand': 'closed',
                   'not_interested': 'closed', 'interview': 'closed', 'closed': 'closed',
                   'waiting_for_reply': 'rejected', 'automated_application': 'rejected'}
        for job, (requested, expected) in zip(self.jobs, targets.items()):
            job.is_active = False
            self.session.commit()
            self.assertEqual(self.save(job, requested)['status'], expected)
        self.assertEqual(api.get_application_momentum(self.session)['lifetime_applied'], 2)

    def test_stale_new_tracking_preserves_closed_jobs_completed_outcomes(self):
        for job, status in zip(self.jobs, ['accepted', 'rejected']):
            self.save(job, status)
            job.is_active = False
            self.session.commit()
            self.assertEqual(self.save(job, 'new')['status'], status)


class LegacyStageMigrationTests(unittest.TestCase):
    setUp = JobApplicationTests.setUp
    tearDown = JobApplicationTests.tearDown
    save = JobApplicationTests.save

    def make_engine(self):
        return pg.isolated_engine(self)

    def legacy_application_table(self):
        for job in self.jobs:
            self.session.refresh(job)
        self.session.close()
        with self.engine.begin() as connection:
            connection.exec_driver_sql('DROP TABLE job_applications')
            connection.exec_driver_sql("""CREATE TABLE job_applications (
                id SERIAL PRIMARY KEY, profile_id INTEGER NOT NULL REFERENCES user_profiles(id) ON DELETE CASCADE,
                job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                status VARCHAR(24) NOT NULL, previous_status VARCHAR(24),
                auto_created BOOLEAN NOT NULL DEFAULT false,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL, updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
                CONSTRAINT uq_job_application_profile_job UNIQUE (profile_id, job_id),
                CONSTRAINT ck_job_application_status CHECK (status IN
                    ('new','open','not_interested','waiting_for_reply','interview','rejected','accepted'))
            )""")
            connection.exec_driver_sql('CREATE INDEX ix_job_applications_profile_status ON job_applications (profile_id,status)')
            connection.exec_driver_sql('CREATE INDEX ix_job_applications_job_id ON job_applications (job_id)')
        self.session = Session(self.engine)

    def closed_stage_upgrade_fixture(self):
        self.legacy_application_table()
        previous_migration = importlib.import_module('hiring_scraper.app.migrations.versions.0029_parallel_application_stages')
        self.session.commit()
        with self.engine.begin() as connection, patch.object(previous_migration, 'op', Operations(MigrationContext.configure(connection))):
            previous_migration.upgrade()
        for job, status in zip(self.jobs[:5], ['waiting_for_reply', 'open', 'accepted', 'rejected', 'automated_application']):
            self.save(job, status)
            self.session.get(models.Job, job.id).is_active = False
            self.session.flush()
        self.session.commit()

    def assert_closed_stage_upgrade(self):
        self.session.expire_all()
        states = {row.job_id: (row.status, row.previous_status) for row in self.session.scalars(select(models.JobApplication))}
        self.assertEqual(states, {
            self.jobs[0].id: ('rejected', 'waiting_for_reply'), self.jobs[1].id: ('closed', 'open'),
            self.jobs[2].id: ('accepted', None), self.jobs[3].id: ('rejected', None),
            self.jobs[4].id: ('rejected', 'automated_application')})

    def test_alembic_closed_stage_upgrade_and_downgrade_preserve_tracking(self):
        self.closed_stage_upgrade_fixture()
        migration = importlib.import_module('hiring_scraper.app.migrations.versions.0030_closed_application_stage')
        self.session.commit()
        with self.engine.begin() as connection, patch.object(migration, 'op', Operations(MigrationContext.configure(connection))):
            migration.upgrade()
        self.assert_closed_stage_upgrade()
        self.session.commit()
        with self.engine.begin() as connection, patch.object(migration, 'op', Operations(MigrationContext.configure(connection))):
            migration.downgrade()
        self.session.expire_all()
        row = self.session.scalar(select(models.JobApplication).where(models.JobApplication.job_id == self.jobs[1].id))
        self.assertEqual(row.status, 'open')

    def test_alembic_upgrade_and_downgrade_preserve_parallel_stage_records(self):
        self.legacy_application_table()
        self.save(self.jobs[0], 'open')
        migration = importlib.import_module('hiring_scraper.app.migrations.versions.0029_parallel_application_stages')
        self.session.commit()
        with self.engine.begin() as connection, patch.object(migration, 'op', Operations(MigrationContext.configure(connection))):
            migration.upgrade()
        self.save(self.jobs[0], 'in_gots_hand')
        self.save(self.jobs[0], 'automated_application')
        self.session.commit()
        with self.engine.begin() as connection, patch.object(migration, 'op', Operations(MigrationContext.configure(connection))):
            migration.downgrade()
        self.session.expire_all()
        row = self.session.scalar(select(models.JobApplication))
        self.assertEqual((row.status, row.previous_status), ('waiting_for_reply', 'open'))
