import json
import os
import re
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import discovery_worker
from tests import pg
from tests.perf_baseline import assert_within_baselines

SMALL, LARGE = 3000, 40000
GROWTH_FACTOR, GROWTH_SLACK = 1.5, 2000


class DiscoveryClaimCostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg.reset()
        cls.engine = create_engine(pg.url(), pool_size=4, max_overflow=4,
                                   connect_args={'options': '-c statement_timeout=60000 '
                                                             '-c max_parallel_workers_per_gather=0 '
                                                             '-c effective_cache_size=512MB -c work_mem=4MB '
                                                             '-c random_page_cost=4 -c jit=off'})
        cls.factory = sessionmaker(cls.engine, autoflush=False, expire_on_commit=False)
        cls.stack = ExitStack()
        cls.stack.enter_context(patch.object(discovery_worker, 'SessionLocal', cls.factory))
        with cls.engine.begin() as connection:
            for table in ('companies', 'discovery_job_companies', 'discovery_jobs', 'discovery_runs'):
                connection.execute(text(f'ALTER TABLE {table} SET (autovacuum_enabled = false)'))
            cls.job_id = connection.execute(text("""
                INSERT INTO discovery_jobs(kind, label, latitude, longitude, radius_km, status, created_at,
                                           stage, search_scope, candidate_total, processed_count)
                VALUES ('manual', 'Germany', 51, 10, 500, 'running', now(), 'career_page_discovery',
                        'country', 0, 0) RETURNING id""")).scalar_one()
        cls.costs = {}
        cls.add_companies(1, SMALL)
        cls.costs[SMALL] = cls.measure()
        cls.add_companies(SMALL + 1, LARGE)
        cls.costs[LARGE] = cls.measure()

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()
        cls.engine.dispose()

    @classmethod
    def add_companies(cls, first, last):
        with cls.engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO companies(source, source_id, name, website_url, domain, career_status,
                                      next_discovery_at, crawl_priority, crawl_paused, country_code,
                                      discovery_attempt_count, size_evidence, irrelevant_checks,
                                      homepage_resolution_attempts, career_url_manual)
                SELECT 'cost', g::text, 'Company ' || g,
                       'https://c' || (CASE WHEN g % 10 = 1 THEN g % 50 ELSE g END) || '.example/',
                       'c' || (CASE WHEN g % 10 = 1 THEN g % 50 ELSE g END) || '.example', 'checked',
                       CASE WHEN g <= 300 THEN now() - g * interval '1 minute'
                            ELSE now() + (g % 30 + 1) * interval '1 day' END, g % 97, g % 5 = 0, 'DE',
                       0, '{}', 0, 0, false
                FROM generate_series(CAST(:first AS integer), CAST(:last AS integer)) g"""),
                {'first': first, 'last': last})
            connection.execute(text("""
                INSERT INTO discovery_job_companies(discovery_job_id, company_id, status)
                SELECT :job, id, 'queued' FROM companies
                WHERE source = 'cost' AND source_id::integer BETWEEN :first AND :last
                  AND source_id::integer % 12 = 0"""), {'job': cls.job_id, 'first': first, 'last': last})
            connection.execute(text("""
                UPDATE discovery_jobs SET candidate_total =
                    (SELECT count(*) FROM discovery_job_companies WHERE discovery_job_id = :job)
                WHERE id = :job"""), {'job': cls.job_id})
            connection.execute(text("""
                INSERT INTO companies(source, source_id, name, career_status, crawl_priority, crawl_paused,
                                      country_code, discovery_attempt_count, size_evidence, irrelevant_checks,
                                      homepage_resolution_attempts, career_url_manual, homepage_source_tags,
                                      homepage_resolution_next_at)
                SELECT 'cost-homepage', g::text, 'Office ' || g, 'unknown', g % 89, false, 'DE', 0, '{}', 0,
                       g % 2, false, '{"name": "Office"}',
                       CASE WHEN g <= 200 THEN now() - g * interval '1 minute'
                            ELSE now() + (g % 60 + 1) * interval '1 day' END
                FROM generate_series(CAST(:first AS integer), CAST(:last AS integer)) g
                WHERE g % 3 = 0"""), {'first': first, 'last': last})
            connection.execute(text("""
                UPDATE companies SET posting_evidence_at = now()
                WHERE source = 'cost-homepage' AND source_id::integer BETWEEN :first AND :last
                  AND source_id::integer % 2 = 0"""), {'first': first, 'last': last})
        with cls.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
            connection.execute(text('SET default_statistics_target = 1000'))
            for table in ('companies', 'discovery_job_companies', 'discovery_jobs'):
                connection.execute(text(f'VACUUM (ANALYZE) {table}'))

    @classmethod
    def measure(cls):
        now = discovery_worker.utcnow()
        costs = {}
        for name, sql in (('due window', discovery_worker._DUE_COMPANY_SQL),
                          ('country window', discovery_worker._COUNTRY_CAMPAIGN_SQL)):
            costs[name] = cls.buffers(sql, {'now': now, 'window': discovery_worker.CLAIM_WINDOW, 'limit': 16})
        for queue, sql in discovery_worker._HOMEPAGE_QUEUES.items():
            costs[f'homepage {queue}'] = cls.buffers(sql, {
                'now': now, 'max_attempts': discovery_worker.HOMEPAGE_RESOLUTION_MAX_ATTEMPTS,
                'window': discovery_worker.HOMEPAGE_CLAIM_WINDOW})
        statements = []

        def record(_connection, _cursor, statement, parameters, _context, many):
            if not many and statement.lstrip().upper().startswith('SELECT'):
                statements.append((statement, parameters))

        event.listen(cls.engine, 'before_cursor_execute', record)
        try:
            with patch.dict(discovery_worker._PAUSED_SWEEP, {'next_at': 0.0}), \
                    patch.dict(discovery_worker._COUNTRY_QUEUE_CURSOR, {}, clear=True):
                discovery_worker._claim_campaign_companies(8)
            discovery_worker._claim_due_companies(8)
            discovery_worker._claim_due_homepage_resolution()
        finally:
            event.remove(cls.engine, 'before_cursor_execute', record)
        costs['claim batch'] = sum(cls.buffers(statement, parameters, raw_sql=True)
                                   for statement, parameters in statements)
        return costs

    @classmethod
    def buffers(cls, statement, parameters, *, raw_sql=False):
        if not raw_sql:
            statement = re.sub(r':(\w+)\b', r'%(\1)s', statement)
        raw = cls.engine.raw_connection()
        try:
            cursor = raw.cursor()
            cursor.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + statement, parameters)
            plan = cursor.fetchone()[0]
            plan = json.loads(plan) if isinstance(plan, str) else plan
            top = plan[0]['Plan']
            return int(top.get('Shared Hit Blocks', 0)) + int(top.get('Shared Read Blocks', 0))
        finally:
            raw.rollback()
            raw.close()

    def test_discovery_claims_do_not_grow_with_the_inventory(self):
        if os.getenv('RADIUS_IDLE_COST_REPORT') == '1':
            for name, small in self.costs[SMALL].items():
                print(f'{name:16} {small:>7} -> {self.costs[LARGE][name]:>7} buffers', file=sys.stderr)
        failures = [f'{name}: {small} -> {self.costs[LARGE][name]} buffers'
                    for name, small in self.costs[SMALL].items()
                    if self.costs[LARGE][name] > small * GROWTH_FACTOR + GROWTH_SLACK]
        self.assertEqual(failures, [], '\n'.join(failures))
        self.assertTrue(all(self.costs[LARGE].values()), 'every claim query was measured')

    def test_claim_costs_stay_at_their_baselines(self):
        assert_within_baselines(self, {
            f"postgres.discovery_claim.{name.replace(' ', '_')}.{size}_companies.buffers": (buffers, 'buffers')
            for size in (SMALL, LARGE) for name, buffers in self.costs[size].items()})


if __name__ == '__main__':
    unittest.main()
