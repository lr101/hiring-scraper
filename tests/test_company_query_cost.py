"""Company cards and details must not load a national job board to find one employer."""
import unittest

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from hiring_scraper.app import api, models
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
                                 is_remote, missing_complete_scans)
                SELECT :feed, CASE WHEN g <= 100 THEN :selected ELSE :other END, g::text,
                       'Engineer', 'https://example.invalid/' || g, repeat('Build services. ', 40),
                       '{}', '{}', now(), now(), true, false, 0
                  FROM generate_series(1, 40000) g
            """), {'feed': cls.feed_id, 'selected': cls.employer_id, 'other': cls.other_id})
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
