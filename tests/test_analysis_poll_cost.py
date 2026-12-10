"""UI polls must not regex-scan the inventory to count a small eligible queue."""
import unittest

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from hiring_scraper.app import journey, models
from tests import pg


def plan_nodes(node):
    yield node
    for child in node.get('Plans', ()):
        yield from plan_nodes(child)


class AnalysisPollCostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg.reset()
        from sqlalchemy import create_engine
        cls.engine = create_engine(pg.url(), connect_args={
            'options': '-c statement_timeout=60000 -c max_parallel_workers_per_gather=0 -c jit=off'})
        with Session(cls.engine) as session:
            feed = models.JobFeed(company=models.Company(source='cost', source_id='1', name='Employer'),
                                  provider='rss', status='parsed', feed_url='https://example.invalid/feed')
            profile = models.UserProfile(name='Analyst', preferences={})
            session.add_all([feed, profile])
            session.commit()
            cls.profile_id = profile.id
            cls.feed_id = feed.id
        with cls.engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO jobs(feed_id, external_id, title, url, description, raw_metadata, enrichment,
                                 first_seen_at, last_seen_at, is_active, is_remote, missing_complete_scans,
                                 location_text)
                SELECT :feed, g::text, 'Engineer', 'https://example.invalid/' || g,
                       repeat('Build services. ', 40), '{}', '{}', now(), now(), true, false, 0, 'Berlin'
                  FROM generate_series(1, 40000) g
            """), {'feed': cls.feed_id})
            connection.execute(text("""
                INSERT INTO job_locations(job_id, label, country_code)
                SELECT id, 'Berlin', 'DE' FROM jobs
            """))
            connection.execute(text("""
                INSERT INTO job_analysis_queue(job_id, queued_at, priority, similarity, profile_set_hash)
                SELECT id, now(), false, CASE WHEN id <= 100 THEN 0.9 ELSE 0.6 END, 'current' FROM jobs
            """))
        with cls.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
            connection.execute(text('VACUUM (ANALYZE)'))

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def measure(self, read, work_mem, *, unscored=False):
        statements = []

        def capture(_connection, _cursor, statement, parameters, _context, many):
            if not many and statement.lstrip().upper().startswith(('SELECT', 'WITH')):
                statements.append((statement, parameters))

        with Session(self.engine) as session:
            session.execute(text(f"SET LOCAL work_mem = '{work_mem}'"))
            if unscored:
                # Rolled back when this measurement's session closes.
                session.execute(text('UPDATE job_analysis_queue SET similarity = NULL WHERE job_id > 100'))
                session.execute(text('ANALYZE job_analysis_queue'))
            event.listen(self.engine, 'before_cursor_execute', capture)
            try:
                result = read(session, [self.profile_id])
            finally:
                event.remove(self.engine, 'before_cursor_execute', capture)
            plans = [session.connection().exec_driver_sql(
                'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + sql, parameters).scalar_one()[0]['Plan']
                for sql, parameters in statements]
        return result, [node for plan in plans for node in plan_nodes(plan)]

    def test_journey_backlog_looks_up_only_candidate_jobs(self):
        for work_mem in ('4MB', '32MB'):
            with self.subTest(work_mem=work_mem):
                count, nodes = self.measure(journey._analysis_backlog, work_mem)
                self.assertEqual(count, 100)
                scans = [(node['Relation Name'], node['Actual Rows']) for node in nodes
                         if node.get('Relation Name') in ('jobs', 'job_locations')
                         and node.get('Node Type') == 'Seq Scan' and node.get('Actual Loops', 0) > 0]
                self.assertEqual(scans, [], 'Backlog poll scanned the job/location inventory')

    def test_progress_checks_workplaces_only_for_candidates(self):
        for work_mem in ('4MB', '32MB'):
            with self.subTest(work_mem=work_mem):
                progress, nodes = self.measure(journey.analysis_progress, work_mem)
                self.assertEqual(progress['postings']['queued'], 100)
                self.assertEqual(progress['postings']['skipped'], 39900)
                location_rows = sum((node.get('Actual Rows', 0) + node.get('Rows Removed by Filter', 0))
                                    * node.get('Actual Loops', 0)
                                    for node in nodes if node.get('Relation Name') == 'job_locations')
                self.assertLess(location_rows, 1000, 'Progress poll checked workplaces across the inventory')

    def test_progress_leaves_unscored_workplaces_for_preranking(self):
        for work_mem in ('4MB', '32MB'):
            with self.subTest(work_mem=work_mem):
                progress, nodes = self.measure(journey.analysis_progress, work_mem, unscored=True)
                self.assertEqual(progress['postings']['queued'], 100)
                self.assertEqual(progress['postings']['skipped'], 0)
                self.assertEqual(progress['postings']['awaiting_prerank'], 39900)
                location_rows = sum((node.get('Actual Rows', 0) + node.get('Rows Removed by Filter', 0))
                                    * node.get('Actual Loops', 0)
                                    for node in nodes if node.get('Relation Name') == 'job_locations')
                self.assertLess(location_rows, 1000, 'Progress poll classified the entire unscored queue')
