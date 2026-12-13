import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from hiring_scraper.app import worker
from hiring_scraper.app.enrichment import preserve_verified_detail
from hiring_scraper.app.models import Company, Job, JobFeed, UserProfile, utcnow
from tests import pg
from hiring_scraper.regional import normalize_job


def row(ref, **fields):
    return {'referenznummer': ref, 'stellenangebotsTitel': 'Analyst', 'firma': 'Labs',
            'aenderungsdatum': '2026-12-01T10:00:00', **fields}


def seed_feed(session):
    session.add(JobFeed(id=1, company=Company(name='Example', source='test', source_id='a'),
                        provider='rss', feed_url='https://example.org/feed', source_revision=7,
                        status='parsed'))
    session.flush()


class FeedDetailsTests(unittest.TestCase):
    def test_summary_does_not_erase_a_verified_description_or_move_it_to_another_employer(self):
        old = normalize_job(row('123', _detail_state='ok', stellenangebotsBeschreibung='Verified work.' * 5))
        job = Job(external_id='123', title=old['title'], url=old['url'], description=old['description'],
                  raw_metadata=old['raw_metadata'])
        for state in ('summary', 'network_error'):
            incoming = normalize_job(row('123', _detail_state=state))
            result = preserve_verified_detail(job, incoming)
            self.assertEqual(result['description'], job.description)
            self.assertIsNone(preserve_verified_detail(job, normalize_job(row('123', firma='Other')))['description'])
            self.assertIsNone(preserve_verified_detail(job, {**incoming, 'title': 'Different'})['description'])
        newer = normalize_job(row('123', _detail_state='ok', stellenangebotsBeschreibung='New details'))
        self.assertEqual(preserve_verified_detail(job, newer)['description'], 'New details')

    def test_default_term_marker_cannot_freeze_old_defaults_or_override_custom_searches(self):
        with patch.object(worker, '_profile_role_lists', return_value=[['Custom']]):
            self.assertIn('Produktmanager Hardware', worker._arbeitsagentur_terms(
                {'uses_default_terms': True, 'terms': ['Old default']}))
            self.assertEqual(worker._arbeitsagentur_terms({'terms': ['My term']}), ('My term',))

    def test_prioritize_unattempted_then_retries_and_refresh_changed_sources(self):
        from hiring_scraper.regional import detail_order
        now = utcnow()
        saved = {k: (now.isoformat(), '2026-12-01T10:00:00', True) for k in ['a', 'b', 'c']}
        saved['d'] = ((now - timedelta(days=8)).isoformat(), '', False)
        saved['e'] = (now.isoformat(), '', False)
        rows = {k: row(k) for k in 'abcdef'}
        rows['b']['aenderungsdatum'] = '2026-12-02T10:00:00'
        self.assertEqual(detail_order(list(rows), rows, saved, now), ['b', 'f', 'd'])

    def test_only_a_confirmed_detail_may_reopen_the_analysis_window(self):
        from hiring_scraper.regional import normalize_job
        for change, state, expected in [('2026-12-01T12:23:15', 'ok', '2026-12-01'),
                                        ('2026-12-01', 'summary', None),
                                        ('2026-13-41', 'ok', None), ('2026-12-01', 'network_error', None)]:
            j = normalize_job(row('abc', aenderungsdatum=change, _detail_state=state,
                                  datumErsteVeroeffentlichung='2025-01-01',
                                  stellenangebotsBeschreibung='The responsibilities of this job.' * 4))
            self.assertEqual(j['date_posted'], '2025-01-01')
            self.assertEqual(j['raw_metadata'].get('verified_change_date'), expected)

    def test_unchanged_summary_keeps_verified_fields_but_a_new_revision_needs_verification(self):
        old = normalize_job(row('123', _detail_state='ok', stellenangebotsBeschreibung='Verified work.' * 5,
                                festgehalt=52000, homeofficemoeglich=True, arbeitszeitVollzeit=True,
                                _detail_attempt_at=utcnow().isoformat()))
        job = Job(external_id='123', title=old['title'], url=old['url'], description=old['description'],
                  raw_metadata=old['raw_metadata'])
        result = preserve_verified_detail(job, normalize_job(row('123')))
        self.assertEqual(result['salary'], '52000')
        self.assertEqual(result['employment_type'], 'full_time')
        self.assertEqual(result['work_arrangement'], 'hybrid')
        self.assertEqual(result['raw_metadata']['verified_change_date'], '2026-12-01')
        changed = preserve_verified_detail(job, normalize_job(row('123', aenderungsdatum='2026-12-02')))
        self.assertNotIn('verified_change_date', changed['raw_metadata'])
        self.assertEqual(changed['raw_metadata']['detail_state'], 'summary')
        self.assertIsNone(changed['salary'])

    def test_busy_database_does_not_discard_search_results(self):
        with patch.object(worker, 'SessionLocal', side_effect=worker.DatabasePoolTimeout('busy')):
            with self.assertLogs(worker.LOG, level='WARNING'):
                self.assertEqual(worker._regional_attempts(1, ['123']), {})

    def test_attempt_cursor_resumes_from_committed_batches_only(self):
        from sqlalchemy.orm import sessionmaker

        factory = sessionmaker(pg.engine(self))
        with factory.begin() as session:
            seed_feed(session)
        refs = [str(i) for i in range(401)]
        insert = Job.__table__.insert()
        values = [dict(feed_id=1, external_id=ref, title='Analyst', url=f'https://example.org/{ref}',
                       raw_metadata={'detail_revision': 'v1', 'detail_state': 'ok'}) for ref in refs]
        with patch.object(worker, 'SessionLocal', factory):
            with factory() as interrupted:
                interrupted.execute(insert, values)
                interrupted.rollback()
            self.assertEqual(worker._regional_attempts(1, refs), {})
            with factory.begin() as session:
                session.execute(insert, values)
            for batch in [refs[:400], refs]:
                self.assertEqual(worker._regional_attempts(1, batch), dict.fromkeys(batch, (None, 'v1', True)))
            self.assertEqual(worker._regional_attempts(2, refs), {})


class SparseFeedTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy.orm import sessionmaker
        from hiring_scraper.app import enrichment
        self.enterContext(patch.dict('os.environ', {'SCRAPE_FILTER': '1'}))
        self.factory = sessionmaker(pg.engine(self))
        self.enterContext(patch.object(enrichment, 'SessionLocal', self.factory))
        with self.factory.begin() as s:
            seed_feed(s)
            s.add(UserProfile(name='Advisor', preferences={'desired_roles': ['Learning Advisor']}))
            s.execute(Job.__table__.insert(), [
                dict(id=i, feed_id=1, external_id=str(i), title='Learning Advisor' if i == 5 else 'Other',
                     url='https://example.org/jobs/' + ('#' if i == 1 else '') + str(i),
                     description='x' * 40 if i == 2 else '',
                     raw_metadata={'detail_enrichment_attempt': {'checked_at': '2099-12-01'}} if i == 3 else {})
                for i in range(1, 60)])

    def test_selects_bounded_due_jobs_only_from_current_feed_and_prioritizes_roles(self):
        from hiring_scraper.app.enrichment import sparse_detail_ids
        self.assertEqual(sparse_detail_ids(1, 7), [5, 4, 6])
        self.assertEqual(sparse_detail_ids(1, 8), [])
        self.assertEqual(sparse_detail_ids(2, 7), [])

    def test_filtered_posting_does_not_consume_a_detail_slot(self):
        from hiring_scraper.app.enrichment import sparse_detail_ids
        from hiring_scraper.app.models import JobFilter
        with self.factory.begin() as s:
            s.add(JobFilter(job_id=5, reason='outside_area', spec_hash='test'))
        self.assertEqual(sparse_detail_ids(1, 7), [4, 6, 7])

    def test_interrupted_detail_resume_retains_commits_and_discards_races(self):
        from sqlalchemy import text
        from hiring_scraper.app import enrichment

        urls = []

        class Client:
            def get(self, url):
                urls.append(url)
                if url.endswith('/4'):
                    raise KeyboardInterrupt
                posting = {'@type': 'JobPosting', 'title': 'Learning Advisor', 'url': url,
                           'description': 'Prepare training materials. ' * 10}
                return {'state': 'ok'}, '<script type="application/ld+json">' + json.dumps(posting) + '</script>'

        with patch('hiring_scraper.app.job_search.refresh_application_matches_for_jobs') as publish:
            publish.side_effect = RuntimeError('interrupt before commit')
            with self.assertRaises(RuntimeError):
                enrichment.enrich_sparse_feed(1, 7, Client())
            from hiring_scraper.app import source_changes
            publish.side_effect = lambda session, ids: source_changes._declare(session, 'job', ids)
            with self.assertRaises(KeyboardInterrupt):
                enrichment.enrich_sparse_feed(1, 7, Client())
            self.assertEqual([url[-1] for url in urls], ['5', '5', '4'])
            self.assertEqual(enrichment.sparse_detail_ids(1, 7), [4, 6, 7])
            class Throttled:
                def get(self, url):
                    return {'state': 'http_error', 'status': 429}, b''

            self.assertEqual(enrichment.enrich_sparse_feed(1, 7, Throttled())['details_attempted'], 1)
            self.assertEqual(enrichment.sparse_detail_ids(1, 7), [6, 7, 8])
            factory = self.factory

            class ChangedSource:
                def get(self, url):
                    with factory.begin() as s:
                        s.execute(text('UPDATE job_feeds SET source_revision=8'))
                    return {'state': 'ok'}, b''

            self.assertEqual(enrichment.enrich_sparse_feed(1, 7, ChangedSource())['details_attempted'], 1)
            self.assertEqual(enrichment.sparse_detail_ids(1, 8), [6, 7, 8])
            with self.factory() as s:
                self.assertIn('training materials', s.get(Job, 5).description)
                self.assertEqual(s.get(Job, 6).raw_metadata, {})


class ScanDetailIsolationTests(unittest.TestCase):
    def test_only_saved_supported_feeds_try_details_and_a_detail_failure_leaves_the_scan_intact(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        feed = SimpleNamespace(provider='rss', source_revision=7)
        db = MagicMock()
        db.return_value.__enter__.return_value.scalars.return_value.first.return_value = feed
        self.enterContext(patch.object(worker, 'SessionLocal', db))
        self.enterContext(patch.object(worker, '_claim_due_feed', return_value=(1, 2, 7, None)))
        self.enterContext(patch.object(worker, 'LeaseHeartbeat'))
        self.enterContext(patch.object(worker, '_request', return_value=({'state': 'not_modified'}, b'')))
        save = self.enterContext(patch.object(worker, '_persist_result', return_value=True))
        failure = self.enterContext(patch.object(worker, '_record_scan_failure'))
        detail = self.enterContext(patch.object(worker, 'enrich_sparse_feed', side_effect=ValueError('bad detail')))
        with self.assertLogs(worker.LOG, level='ERROR'):
            self.assertTrue(worker.scan_once())
        save.assert_called_once()
        detail.assert_called_once_with(1, 7)
        failure.assert_not_called()
        save.return_value = None
        self.assertTrue(worker.scan_once())
        save.return_value = True
        feed.provider = 'arbeitsagentur'
        self.assertTrue(worker.scan_once())
        detail.assert_called_once()
