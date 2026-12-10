"""Browsing capture attaches sources to a company without expanding profile scope."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from hiring_scraper.app import api
from hiring_scraper.app.models import Base, Company, JobFeed
from tests import pg


class CompanySourceCaptureTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine, autoflush=False, expire_on_commit=False)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def company(self, domain=None, website_url=None, name='Acme', **extra):
        company = Company(source='test', source_id=str(self.count(Company)), name=name,
                          domain=domain, website_url=website_url, **extra)
        self.session.add(company)
        self.session.commit()
        return company

    def count(self, model):
        return self.session.scalar(select(func.count()).select_from(model))

    def feed(self, url='https://careers.acme.example/jobs', **extra):
        request = api.ManagedFeedCreate(feed_url=url, provider='auto', track_company=True, **extra)
        return api.create_managed_feed(request, self.session)

    def test_careers_subdomain_reuses_company_by_normalized_domain(self):
        company = self.company(domain='WWW.Acme.Example', website_url='https://www.acme.example/')
        result = self.feed(company_name='A different display name')
        self.assertEqual(result['company_id'], company.id)
        self.assertFalse(result['company_created'])
        self.assertEqual(self.count(Company), 1)
        self.assertEqual(company.name, 'Acme')
        self.assertIsNotNone(company.next_discovery_at)
        self.assertIsNotNone(self.session.get(JobFeed, result['id']).next_scan_at)

    def test_legacy_website_without_domain_is_reused(self):
        company = self.company(website_url='https://WWW.Acme.Example/about')
        result = self.feed()
        self.assertEqual(result['company_id'], company.id)
        self.assertEqual(self.count(Company), 1)
        self.assertEqual(company.domain, 'acme.example')

    def test_new_company_is_tracked_and_repeat_capture_is_idempotent(self):
        first = self.feed(company_name='Acme')
        company = self.session.get(Company, first['company_id'])
        self.assertTrue(first['company_created'])
        self.assertEqual(company.domain, 'acme.example')
        self.assertFalse(company.crawl_paused)
        self.assertIsNotNone(company.next_discovery_at)
        repeated = self.feed(company_name='Acme renamed')
        self.assertTrue(repeated['already_tracked'])
        another = self.feed('https://www.acme.example/careers', company_name='Another name')
        self.assertEqual(another['company_id'], company.id)
        self.assertEqual(self.count(Company), 1)
        self.assertEqual(self.count(JobFeed), 2)

    def test_same_name_on_different_domains_does_not_merge_companies(self):
        first = self.feed('https://acme.example/jobs', company_name='Acme')
        second = self.feed('https://other-acme.example/jobs', company_name='Acme')
        self.assertNotEqual(first['company_id'], second['company_id'])

    def test_hosted_ats_uses_explicit_employer_domain_and_auto_detects_feed(self):
        company = self.company(domain='acme.example', website_url='https://acme.example/')
        result = self.feed('https://jobs.lever.co/acme', website_url='https://www.acme.example/')
        self.assertEqual(result['company_id'], company.id)
        self.assertEqual(result['provider'], 'lever')
        self.assertEqual(company.domain, 'acme.example')
        self.assertEqual(self.count(Company), 1)

    def test_shared_ats_host_keeps_tenants_separate_without_employer_website(self):
        first = self.feed('https://jobs.lever.co/acme')
        second = self.feed('https://jobs.lever.co/another')
        repeated = self.feed('https://jobs.lever.co/acme')
        self.assertNotEqual(first['company_id'], second['company_id'])
        self.assertEqual(first['company_id'], repeated['company_id'])
        for result in (first, second):
            company = self.session.get(Company, result['company_id'])
            self.assertIsNone(company.domain)
            self.assertIsNone(company.website_url)

    def test_tracking_preserves_manually_chosen_career_url(self):
        company = self.company(domain='acme.example', career_url='https://acme.example/chosen',
                               career_url_manual=True)
        self.feed()
        self.assertEqual(company.career_url, 'https://acme.example/chosen')

    def test_hosted_company_can_be_enriched_with_its_website_later(self):
        first = self.feed('https://jobs.lever.co/acme')
        second = self.feed('https://jobs.lever.co/acme', website_url='https://acme.example/')
        self.assertEqual(first['company_id'], second['company_id'])
        self.assertEqual(self.count(Company), 1)
        company = self.session.get(Company, first['company_id'])
        self.assertEqual(company.domain, 'acme.example')
        self.assertIsNotNone(company.next_discovery_at)

    def test_individually_saved_company_can_later_be_tracked(self):
        company = self.company(domain='acme.example', website_url='https://acme.example/',
                               category='job_posting', crawl_paused=True)
        result = self.feed('https://acme.example/jobs')
        self.assertEqual(result['company_id'], company.id)
        self.assertEqual(self.count(Company), 1)
        self.assertEqual(company.category, 'manual_company')
        self.assertFalse(company.crawl_paused)
        company.crawl_paused = True
        self.session.commit()
        self.feed('https://acme.example/jobs')
        self.assertTrue(company.crawl_paused, 'A later deliberate pause must be preserved')

    def test_overlapping_captures_reuse_company_and_feed(self):
        barrier = Barrier(2)

        def overlap_company_inserts(connection, cursor, statement, parameters, context, executemany):
            if statement.lower().startswith('insert into companies '):
                barrier.wait(timeout=5)

        event.listen(self.engine, 'before_cursor_execute', overlap_company_inserts)

        def capture():
            with Session(self.engine, autoflush=False) as session:
                return api.create_managed_feed(api.ManagedFeedCreate(
                    feed_url='https://acme.example/jobs', track_company=True), session)

        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(capture) for _ in range(2)]
                results = [future.result(timeout=15) for future in futures]
            self.assertEqual(self.count(Company), 1)
            self.assertEqual(self.count(JobFeed), 1)
            self.assertEqual(sum(result['already_tracked'] for result in results), 1)
        finally:
            event.remove(self.engine, 'before_cursor_execute', overlap_company_inserts)
