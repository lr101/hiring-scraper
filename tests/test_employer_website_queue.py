import itertools
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import discovery_worker, employers
from hiring_scraper.app.models import Company, Job, JobFeed, JobLocation, utcnow
from tests import pg

LEAD = 'Bewerbung an jobs@acme-pumpen.de'


class EmployerWebsiteQueueTests(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        self.factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        self.search = None
        for target in (patch.object(discovery_worker, 'SessionLocal', self.factory),
                       patch.object(discovery_worker, '_HOMEPAGE_TURNS', itertools.cycle(('postings', 'map'))),
                       patch.object(discovery_worker, 'configured_website_search', lambda: self.search),
                       patch.object(employers, 'configured_website_search', lambda: self.search)):
            target.start()
            self.addCleanup(target.stop)
        with self.factory.begin() as session:
            board = Company(source='manual', source_id='board', name='Arbeitsagentur', category='job_board_source')
            session.add(board)
            session.flush()
            session.add(JobFeed(company_id=board.id, provider='arbeitsagentur', feed_url='https://board.example/',
                                board_url='https://board.example/', status='windowed'))

    def ingest(self, description, *, external_id='1', employer_type='unverified_employer', name='Acme Pumpen GmbH'):
        data = {'description': description, 'locations': [{'label': 'Kehl, 77694', 'country_code': 'DE'}],
                'raw_metadata': {'hiring_organization': {'name': name}, 'employer_type': employer_type}}
        with self.factory.begin() as session:
            feed = session.scalar(select(JobFeed))
            company = employers.upsert_job_employer(session, feed, data)
            session.add(Job(feed_id=feed.id, external_id=external_id, title='Techniker', url='https://board.example/1',
                            description=description, raw_metadata=data['raw_metadata'],
                            employer_company_id=company.id, is_active=True,
                            locations=[JobLocation(label='Kehl, 77694', country_code='DE')]))
            return company.id

    def company(self, company_id):
        with self.factory() as session:
            return session.get(Company, company_id)

    def make_due(self, company_id):
        with self.factory.begin() as session:
            session.get(Company, company_id).homepage_resolution_next_at = utcnow() - timedelta(minutes=1)

    def claim(self, company_id):
        self.make_due(company_id)
        claim = discovery_worker._claim_due_homepage_resolution()
        self.assertEqual(claim[0], company_id)
        return claim

    def resolve(self, claim, website=None, during=None):
        seen = []

        def resolver(candidates, **_options):
            seen.extend(candidates)
            if during:
                during()
            if website:
                candidates[0].update(website_url=website, domain='acme-pumpen.de',
                                     domain_match_method='posting_email_verified_page',
                                     domain_evidence_url=website + 'impressum')
            return candidates

        with patch.object(discovery_worker, 'resolve_missing_company_websites', side_effect=resolver):
            discovery_worker._process_homepage_resolution(claim)
        return seen

    def test_a_posting_lead_becomes_a_website_that_is_crawled_next(self):
        company_id = self.ingest(LEAD)
        queued = self.company(company_id)
        self.assertIsNotNone(queued.posting_evidence_at)
        self.assertLessEqual(queued.homepage_resolution_next_at, utcnow() + timedelta(days=1))

        candidate, = self.resolve(self.claim(company_id), 'https://acme-pumpen.de/')
        self.assertEqual(candidate['posting_leads'], (('posting_email', 'https://acme-pumpen.de/'),))
        self.assertEqual(candidate['tags']['addr:city'], 'Kehl')
        company = self.company(company_id)
        self.assertEqual((company.website_url, company.domain_match_method),
                         ('https://acme-pumpen.de/', 'posting_email_verified_page'))
        self.assertLessEqual(company.next_discovery_at, utcnow())
        self.assertIsNone(company.posting_evidence_at)

    def test_only_usable_evidence_is_queued(self):
        self.assertIsNone(self.company(self.ingest('Kein Kontakt', name='Ohne GmbH')).posting_evidence_at)
        self.assertIsNone(self.company(self.ingest(LEAD, external_id='2', employer_type='agency',
                                                   name='Vermittler GmbH')).posting_evidence_at)
        self.search = object()
        self.assertIsNotNone(self.company(self.ingest('Kein Kontakt', external_id='3',
                                                      name='Suche GmbH')).homepage_resolution_next_at)

    def test_new_postings_neither_reset_attempts_nor_break_a_running_lease(self):
        company_id = self.ingest(LEAD)
        claim = self.claim(company_id)
        self.resolve(claim, 'https://acme-pumpen.de/', during=lambda: self.ingest(LEAD, external_id='2'))
        self.assertEqual(self.company(company_id).website_url, 'https://acme-pumpen.de/')

        other = self.ingest('jobs@beta-technik.de', external_id='3', name='Beta Technik GmbH')
        self.resolve(self.claim(other))
        retry_at = self.company(other).homepage_resolution_next_at
        self.ingest('jobs@beta-technik.de', external_id='4', name='Beta Technik GmbH')
        self.assertEqual((self.company(other).homepage_resolution_attempts,
                          self.company(other).homepage_resolution_next_at), (1, retry_at))

    def test_a_website_saved_meanwhile_is_not_overwritten(self):
        company_id = self.ingest(LEAD)

        def save_manually():
            with self.factory.begin() as session:
                session.get(Company, company_id).website_url = 'https://manual.example/'

        self.resolve(self.claim(company_id), 'https://acme-pumpen.de/', during=save_manually)
        self.assertEqual(self.company(company_id).website_url, 'https://manual.example/')

    def test_an_interrupted_attempt_is_claimed_again_and_its_late_result_ignored(self):
        company_id = self.ingest(LEAD)
        lost = self.claim(company_id)
        self.assertIsNone(discovery_worker._claim_due_homepage_resolution())
        with self.factory.begin() as session:
            session.get(Company, company_id).homepage_resolution_lease_until = utcnow() - timedelta(seconds=1)
        current = discovery_worker._claim_due_homepage_resolution()
        self.resolve(lost, 'https://late.example/')
        self.assertIsNone(self.company(company_id).website_url)
        self.resolve(current, 'https://acme-pumpen.de/')
        self.assertEqual(self.company(company_id).website_url, 'https://acme-pumpen.de/')

    def test_without_evidence_the_attempt_is_returned_until_a_posting_names_a_site(self):
        company_id = self.ingest('Kein Kontakt')
        with self.factory.begin() as session:
            session.get(Company, company_id).posting_evidence_at = utcnow()
        self.assertEqual(self.resolve(self.claim(company_id)), [])
        company = self.company(company_id)
        self.assertEqual((company.homepage_resolution_attempts, company.homepage_resolution_next_at,
                          company.posting_evidence_at), (0, None, None))
        self.ingest(LEAD, external_id='2')
        self.assertIsNotNone(self.company(company_id).homepage_resolution_next_at)

    def test_a_new_lead_is_scheduled_after_the_first_posting_closed(self):
        company_id = self.ingest(LEAD)
        self.resolve(self.claim(company_id))
        with self.factory.begin() as session:
            session.scalar(select(Job)).is_active = False
        self.assertEqual(self.resolve(self.claim(company_id)), [])
        self.assertIsNone(self.company(company_id).homepage_resolution_next_at)
        self.ingest(LEAD, external_id='2')
        company = self.company(company_id)
        self.assertEqual(company.homepage_resolution_attempts, 1)
        self.assertIsNotNone(company.homepage_resolution_next_at)

    def test_hiring_employers_and_mapped_companies_take_turns(self):
        due = utcnow() - timedelta(days=30)
        with self.factory.begin() as session:
            session.add_all(Company(source='openstreetmap', source_id=str(index), name=f'Map {index}',
                                    homepage_source_tags={'email': 'a@b.de'}, homepage_resolution_next_at=due)
                            for index in range(3))
        employers_due = {self.ingest(LEAD), self.ingest('a@beta.de', external_id='2', name='Beta GmbH')}
        for company_id in employers_due:
            self.make_due(company_id)
        claimed = [discovery_worker._claim_due_homepage_resolution()[0] in employers_due for _ in range(5)]
        self.assertEqual(claimed, [True, False, True, False, False])


if __name__ == '__main__':
    unittest.main()
