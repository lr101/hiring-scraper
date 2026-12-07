"""Semantic search backfill stays bounded on PostgreSQL; use a disposable TEST_POSTGRES_URL."""
import unittest
from unittest.mock import patch

from sqlalchemy import event, select, text
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import semantic_search_worker as worker
from hiring_scraper.app.models import (
    Company, Job, JobFeed, SemanticSearchDocument, SemanticSearchIndexState, SemanticSearchRefresh,
)
from hiring_scraper.semantic_matching import MODEL_KEY
from tests import pg


class FakeEmbedder:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        if self.fail:
            raise RuntimeError('model crashed')
        return [[0.01] * worker.DIMENSIONS for _ in texts]


class SemanticBackfillTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self, connect_args={'options': '-c statement_timeout=5000'})
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self.patches = [
            patch.object(worker, 'SessionLocal', self.factory),
            patch.object(worker, 'BACKFILL_WINDOW', 100),
            patch.object(worker, 'INDEX_BATCH_SIZE', 8),
            patch.dict(worker._backfill_cursor, {'company': 0, 'job': 0}),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()

    def seed(self, jobs, spacing=1):
        """Create rows as if they predate the semantic index."""
        with self.factory.begin() as session:
            company = Company(source='test', source_id='c', name='Employer',
                              website_url='https://example.test/', career_status='unknown')
            feed = JobFeed(company=company, provider='rss', feed_url='https://example.test/feed', status='ok')
            session.add(feed)
            session.flush()
            session.add_all(Job(id=(index + 1) * spacing, feed_id=feed.id, external_id=str(index),
                                title=f'Engineer {index}', url=f'https://example.test/{index}')
                            for index in range(jobs))
        with self.factory.begin() as session:
            # Database triggers queue new rows; these must look like pre-index inventory.
            session.execute(text('DELETE FROM semantic_search_refreshes'))

    def indexed(self, entity_type):
        with self.factory() as session:
            return set(session.scalars(select(SemanticSearchDocument.entity_id).where(
                SemanticSearchDocument.entity_type == entity_type,
                SemanticSearchDocument.model_revision == MODEL_KEY)))

    def complete(self, entity_type):
        with self.factory() as session:
            return bool(session.scalar(select(SemanticSearchIndexState.backfill_complete).where(
                SemanticSearchIndexState.entity_type == entity_type,
                SemanticSearchIndexState.model_revision == MODEL_KEY)))

    def drain(self, limit=200):
        for _ in range(limit):
            if not worker.process_index_batch():
                return
        self.fail('backfill did not finish')

    def test_backfill_indexes_sparse_ids_across_windows_then_stops_scanning(self):
        # Gaps wider than one window must not end the pass early.
        self.seed(30, spacing=370)
        with patch.object(worker, '_embedder', FakeEmbedder()):
            self.drain()
            with self.factory() as session:
                job_ids = set(session.scalars(select(Job.id)))
            self.assertEqual(self.indexed('job'), job_ids)
            self.assertEqual(len(self.indexed('company')), 1)
            self.assertTrue(self.complete('job'))
            self.assertTrue(self.complete('company'))

            statements = []
            listener = lambda *args: statements.append(args[2])
            event.listen(self.engine, 'before_cursor_execute', listener)
            try:
                self.assertFalse(worker.process_index_batch())
            finally:
                event.remove(self.engine, 'before_cursor_execute', listener)
        self.assertFalse([sql for sql in statements if 'FROM jobs' in sql],
                         'A completed backfill must not rescan the job inventory')

    def test_failed_embedding_does_not_skip_rows(self):
        self.seed(5)
        with patch.object(worker, '_embedder', FakeEmbedder(fail=True)):
            with self.assertRaises(RuntimeError):
                worker.process_index_batch()
        self.assertFalse(self.complete('job'))
        with patch.object(worker, '_embedder', FakeEmbedder()):
            self.drain()
        self.assertEqual(len(self.indexed('job')), 5)

    def test_queued_rows_are_left_to_the_refresh_queue(self):
        self.seed(3)
        with self.factory.begin() as session:
            first = session.scalar(select(Job.id).order_by(Job.id))
            session.add(SemanticSearchRefresh(entity_type='job', entity_id=first))
        with patch.object(worker, '_embedder', FakeEmbedder()):
            self.drain()
        self.assertEqual(len(self.indexed('job')), 3)
        with self.factory() as session:
            self.assertIsNone(session.scalar(select(SemanticSearchRefresh.entity_id)))

    def test_company_inventory_and_semantic_refresh_on_real_edits(self):
        with self.factory.begin() as session:
            no_site = Company(source='osm', source_id='1', name='Local Bakery', career_status='not_checked')
            paused = Company(source='osm', source_id='2', name='Paused GmbH',
                             website_url='https://paused.example/', crawl_paused=True, career_status='not_checked')
            board = Company(source='osm', source_id='3', name='Job Board',
                            website_url='https://board.example/', category='job_board_source',
                            career_status='not_checked')
            live = Company(source='osm', source_id='4', name='Live Employer',
                           website_url='https://live.example/', career_status='not_checked')
            session.add_all([no_site, paused, board, live])
            session.flush()
            ids = {'no_site': no_site.id, 'paused': paused.id, 'board': board.id, 'live': live.id}
        with self.factory() as session:
            queued = set(session.scalars(select(SemanticSearchRefresh.entity_id).where(
                SemanticSearchRefresh.entity_type == 'company')).all())
            self.assertEqual(queued, set(ids.values()))

        with self.factory.begin() as session:
            session.execute(text('DELETE FROM semantic_search_refreshes WHERE entity_id = :id'),
                            {'id': ids['no_site']})

        embedder = FakeEmbedder()
        with patch.object(worker, '_embedder', embedder):
            self.drain()
        self.assertEqual(self.indexed('company'), set(ids.values()))
        calls_after_initial = embedder.calls

        # A no-op UPDATE on embedded columns must neither delete the vector nor queue a refresh.
        with self.factory.begin() as session:
            session.execute(text("UPDATE companies SET name = name WHERE id = :id"), {'id': ids['live']})
        with self.factory() as session:
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [])
            self.assertEqual(self.indexed('company'), set(ids.values()))

        # A real edit removes the previous vector until the worker replaces it.
        with self.factory.begin() as session:
            session.execute(text("UPDATE companies SET name = 'Live Employer AG' WHERE id = :id"),
                            {'id': ids['live']})
        with self.factory() as session:
            self.assertEqual(self.indexed('company'), set(ids.values()) - {ids['live']})
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [ids['live']])

        # Re-queuing with unchanged content_hash skips embedding and upserting.
        with patch.object(worker, '_embedder', embedder):
            self.drain()
        self.assertGreater(embedder.calls, calls_after_initial)
        calls_before_noop = embedder.calls
        with self.factory.begin() as session:
            session.add(SemanticSearchRefresh(entity_type='company', entity_id=ids['live']))
        with patch.object(worker, '_embedder', embedder):
            self.assertTrue(worker.process_index_batch())
        self.assertEqual(embedder.calls, calls_before_noop)
        with self.factory() as session:
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [])

        # Crawl metadata is independent of the embedded text.
        with self.factory.begin() as session:
            session.execute(text("UPDATE companies SET website_url = 'https://bakery.example/' WHERE id = :id"),
                            {'id': ids['no_site']})
        with self.factory() as session:
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [])

    def test_job_refresh_removes_stale_vector_only_when_embedding_inputs_change(self):
        self.seed(1)
        with patch.object(worker, '_embedder', FakeEmbedder()):
            self.drain()
        with self.factory.begin() as session:
            session.execute(text("UPDATE jobs SET is_remote = NOT is_remote, title = title WHERE id = 1"))
        with self.factory() as session:
            self.assertEqual(self.indexed('job'), {1})
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [])
        with self.factory.begin() as session:
            session.execute(text("UPDATE jobs SET department = 'Engineering' WHERE id = 1"))
        with self.factory() as session:
            self.assertEqual(self.indexed('job'), set())
            self.assertEqual(session.scalars(select(SemanticSearchRefresh.entity_id)).all(), [1])


    def test_edit_during_embedding_cannot_restore_stale_vector(self):
        self.seed(1)
        with self.factory.begin() as session:
            session.add(SemanticSearchRefresh(entity_type='job', entity_id=1))

        class EditingEmbedder(FakeEmbedder):
            def encode(inner, texts):
                with self.factory.begin() as session:
                    session.execute(text("UPDATE jobs SET title = 'New text' WHERE id = 1"))
                return super().encode(texts)

        with patch.object(worker, '_embedder', EditingEmbedder()):
            self.assertTrue(worker.process_index_batch())
        self.assertEqual(self.indexed('job'), set())
        with patch.object(worker, '_embedder', FakeEmbedder()):
            self.drain()
        self.assertEqual(self.indexed('job'), {1})


if __name__ == '__main__':
    unittest.main()
