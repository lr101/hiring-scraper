"""Company cards and details must not load a national job board to find one employer."""
import unittest

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from hiring_scraper.app import api, job_location_scope, models, search_snapshots
from hiring_scraper.semantic_matching import MODEL_KEY
from tests import pg


def plan_nodes(node):
    yield node
    for child in node.get('Plans', ()):
        yield from plan_nodes(child)


class CompanyQueryCostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg.reset()
        cls.engine = create_engine(pg.url(), connect_args={
            'options': '-c statement_timeout=60000 -c max_parallel_workers_per_gather=0 -c jit=off'})
        with Session(cls.engine) as session:
            board = models.Company(source='cost', source_id='board', name='Board', category='job_board_source')
            employer = models.Company(source='cost', source_id='selected', name='Selected employer')
            other = models.Company(source='cost', source_id='other', name='Other employer')
            feed = models.JobFeed(company=board, provider='rss', status='parsed',
                                  feed_url='https://example.invalid/feed')
            session.add_all([feed, employer, other])
            session.commit()
            cls.board_id, cls.employer_id, cls.other_id, cls.feed_id = board.id, employer.id, other.id, feed.id
        with cls.engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO jobs(feed_id, employer_company_id, external_id, title, url, description,
                                 raw_metadata, enrichment, first_seen_at, last_seen_at, is_active,
                                 is_remote, missing_complete_scans, location_text, germany_candidate,
                                 location_states, location_scope_version)
                SELECT :feed, CASE WHEN g <= 100 THEN :selected ELSE :other END, g::text,
                       'Engineer', 'https://example.invalid/' || g, repeat('Build services. ', 40),
                       '{}', '{}', now(), now(), true, false, 0, 'Berlin', true,
                       ARRAY['Berlin'], :scope_version
                  FROM generate_series(1, 40000) g
            """), {'feed': cls.feed_id, 'selected': cls.employer_id, 'other': cls.other_id,
                     'scope_version': job_location_scope.LOCATION_SCOPE_VERSION})
            connection.execute(text("""
                INSERT INTO semantic_search_documents(entity_type, entity_id, content_hash, model_revision,
                                                      embedding, indexed_at)
                SELECT 'job', id, 'cost', :model, array_fill(0.01::real, ARRAY[384])::vector, now()
                  FROM jobs
            """), {'model': MODEL_KEY})
        with cls.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
            connection.execute(text('VACUUM (ANALYZE)'))

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def measure(self, read, work_mem):
        statements, loaded = [], []

        def capture(_connection, _cursor, statement, parameters, _context, many):
            if not many and statement.lstrip().upper().startswith(('SELECT', 'WITH')):
                statements.append((statement, parameters))

        def loaded_row(_session, instance):
            if isinstance(instance, models.Job):
                loaded.append(instance.id)

        with Session(self.engine) as session:
            session.execute(text(f"SET LOCAL work_mem = '{work_mem}'"))
            event.listen(self.engine, 'before_cursor_execute', capture)
            event.listen(session, 'loaded_as_persistent', loaded_row)
            try:
                result = read(session)
            finally:
                event.remove(self.engine, 'before_cursor_execute', capture)
                event.remove(session, 'loaded_as_persistent', loaded_row)
            # Snapshot publication commits, so restore the requested planner setting.
            session.execute(text(f"SET LOCAL work_mem = '{work_mem}'"))
            plans = [session.connection().exec_driver_sql(
                'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + sql, parameters).scalar_one()[0]['Plan']
                for sql, parameters in statements]
        return result, loaded, [node for plan in plans for node in plan_nodes(plan)]

    def test_company_counts_only_load_jobs_belonging_to_displayed_employers(self):
        counts, loaded, _ = self.measure(
            lambda session: api._unique_active_job_counts(session, [self.board_id, self.employer_id]), '4MB')
        self.assertEqual(counts, {self.board_id: 0, self.employer_id: 100})
        self.assertEqual(len(loaded), 100, 'Company cards loaded unrelated board jobs before discarding them')

    def test_employer_details_do_not_scan_the_job_inventory(self):
        for work_mem in ('4MB', '32MB'):
            with self.subTest(work_mem=work_mem):
                result, loaded, nodes = self.measure(
                    lambda session: api.get_company(self.employer_id, session), work_mem)
                self.assertEqual(result['active_job_count'], 100)
                self.assertEqual(len(result['jobs']), 100)
                self.assertEqual(len(loaded), 100)
                scans = [(node['Relation Name'], node['Actual Rows']) for node in nodes
                         if node.get('Relation Name') == 'jobs' and node.get('Node Type') == 'Seq Scan'
                         and node.get('Actual Loops', 0) > 0]
                self.assertEqual(scans, [], 'Employer details scanned unrelated postings')

    def assert_bounded_job_reads(self, nodes):
        rows = sum((node.get('Actual Rows', 0) + node.get('Rows Removed by Filter', 0))
                   * node.get('Actual Loops', 0)
                   for node in nodes if node.get('Relation Name') == 'jobs')
        self.assertLess(rows, 5000, 'Company-filtered search scanned the shared-board inventory')

    def test_company_search_snapshots_bound_every_scope_to_the_employer(self):
        for work_mem in ('4MB', '32MB'):
            for scope in ('area', 'country', 'state'):
                with self.subTest(work_mem=work_mem, scope=scope):
                    criteria = {
                        'latitude': 52.52, 'longitude': 13.405, 'radius_km': 15, 'place': 'Berlin',
                        'country': 'DE', 'location_scope': 'area_remote', 'state': 'Berlin' if scope == 'state' else None,
                        'employer_country': 'DE' if scope == 'country' else None,
                        'company_id': self.employer_id, 'query': None, 'work_style': 'all',
                        'posting_status': 'open', 'freshness_bucket': work_mem,
                    }

                    def read(session):
                        snapshot = search_snapshots.materialize_search_snapshot(
                            session, [], search_snapshots.search_key(1, criteria), 1, criteria, {None: (0, True)})
                        return snapshot.payload['counts']['source']

                    count, _, nodes = self.measure(read, work_mem)
                    self.assertEqual(count, 100)
                    self.assert_bounded_job_reads(nodes)

    def test_company_semantic_search_does_not_scan_unrelated_jobs(self):
        for work_mem in ('4MB', '32MB'):
            with self.subTest(work_mem=work_mem):
                page, _, nodes = self.measure(lambda session: search_snapshots.semantic_jobs_page(
                    session, [0.01] * 384, latitude=52.52, longitude=13.405, radius_km=15,
                    place='Berlin', country='DE', location_scope='area_remote', work_style='all',
                    company_id=self.employer_id, state=None, employer_country='DE', profile=None,
                    offset=0, limit=10, job_status=None), work_mem)
                self.assertEqual(page['total'], 100)
                self.assertEqual(len(page['items']), 10)
                self.assert_bounded_job_reads(nodes)
