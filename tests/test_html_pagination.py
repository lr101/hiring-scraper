import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import applications, worker
from hiring_scraper.app.models import Company, Job, JobFeed, ScanRun, utcnow
from hiring_scraper.ats import fetch_feed
from hiring_scraper.discovery import discover
from hiring_scraper.feed_pages import PAGINATED_KEY, is_continuation, is_filtered_view
from hiring_scraper.html_jobs import extract_html_jobs
from tests import pg

HOST = 'https://acme.example'
LISTING = HOST + '/karriere/jobs'
ROLES = ('Senior Engineer', 'Product Designer', 'Sales Manager', 'Data Analyst', 'Marketing Manager',
         'Projektleiter Hochbau', 'Software Developer', 'HR Manager')


def page(*numbers, links=''):
    cards = ''.join(f'<article><a href="/jobs/{n}">{ROLES[n]}</a><p>Vollzeit in Mainz. Jetzt bewerben.</p></article>'
                    for n in numbers)
    return f'<h1>Karriere</h1><h2>Offene Stellen</h2>{cards}<nav class="pagination">{links}</nav>'


def link(query, label='Weiter', rel=''):
    return f'<a href="{query}" rel="{rel}">{label}</a>'


class SiteClient:
    def __init__(self, pages, failures=()):
        self.pages, self.failures, self.requests, self.records = pages, dict(failures), [], []

    def get(self, url):
        self.requests.append(url)
        if url in self.failures:
            return {'url': url, 'final_url': url, 'state': 'http_error', 'status': self.failures[url]}, b''
        body = self.pages.get(url)
        if body is None:
            return {'url': url, 'final_url': url, 'state': 'ok', 'status': 200}, b'<h1>Stelle</h1>'
        return {'url': url, 'final_url': url, 'state': 'ok', 'status': 200, 'content_type': 'text/html'}, body.encode()


def read(pages, failures=(), **options):
    client = SiteClient(pages, failures)
    metadata, _ = fetch_feed(client, 'html_jobs', LISTING, LISTING, **options)
    return metadata, client


def numbers(metadata):
    return sorted(int(job['url'].rsplit('/', 1)[1]) for job in metadata['parsed_feed']['jobs'])


class PageIdentityTests(unittest.TestCase):
    def test_numbered_pages_of_one_listing(self):
        for url in ('?seite=2', '?page=2', '?tx_jobs[currentPage]=2&cHash=abc', '/page/2/', '?offset=20'):
            with self.subTest(url=url):
                self.assertTrue(is_continuation(LISTING + url, LISTING))
                self.assertFalse(is_continuation(LISTING, LISTING + url))
        for url in ('?seite=2&ort=mainz', '/2', '?job_id=2', '?seite=zwei'):
            with self.subTest(url=url):
                self.assertFalse(is_continuation(LISTING + url, LISTING))

    def test_only_search_filters_make_a_filtered_view(self):
        self.assertTrue(is_filtered_view(LISTING + '?ort=mainz&category[]=it', LISTING))
        for url in ('?mandant=2', '?ort=mainz&id=7', '', '/it?ort=mainz'):
            with self.subTest(url=url):
                self.assertFalse(is_filtered_view(LISTING + url, LISTING))

    def test_numbered_links_show_that_a_page_is_not_the_whole_listing(self):
        first = extract_html_jobs(page(0, 1, links=link('?seite=1', '1') + link('?seite=2', '2')), LISTING)
        self.assertEqual((first['next_url'], first['complete']), (LISTING + '?seite=2', False))
        last = extract_html_jobs(page(2, 3, links=link('?seite=1', '1') + link('?seite=2', '2')), LISTING + '?seite=2')
        self.assertIsNone(last['next_url'])
        single = extract_html_jobs(page(0, 1, links='<a href="/?p=123">Senior Engineer</a>'), LISTING)
        self.assertEqual((single['next_url'], single['complete']), (None, True))


class PaginationTests(unittest.TestCase):
    def test_following_pages_are_read_but_never_make_the_result_complete(self):
        metadata, client = read({
            LISTING: page(0, 1, links=link('?seite=2')), LISTING + '?seite=2': page(2, 3, links=link('?seite=3')),
            LISTING + '?seite=3': page(4)})
        self.assertEqual(client.requests, [LISTING, LISTING + '?seite=2', LISTING + '?seite=3'])
        self.assertEqual(numbers(metadata), [0, 1, 2, 3, 4])
        parsed = metadata['parsed_feed']
        self.assertEqual((parsed['complete'], parsed['windowed']), (False, True))
        self.assertTrue(all(job['raw_metadata'][PAGINATED_KEY] for job in parsed['jobs']))

    def test_single_page_listing_stays_complete(self):
        metadata, client = read({LISTING: page(0, 1)})
        self.assertEqual((len(client.requests), metadata['parsed_feed']['complete']), (1, True))
        self.assertNotIn(PAGINATED_KEY, metadata['parsed_feed']['jobs'][0]['raw_metadata'])

    def test_replayed_foreign_and_looping_pages_stop(self):
        replayed, client = read({LISTING: page(0, 1, links=link('?seite=2')),
                                 LISTING + '?seite=2': page(0, 1, links=link('?seite=3'))})
        self.assertEqual((numbers(replayed), len(client.requests)), ([0, 1], 2))
        foreign, client = read({LISTING: page(0, 1, links=link('https://other.example/jobs?seite=2'))})
        self.assertEqual(len(client.requests), 1)
        self.assertFalse(foreign['parsed_feed']['complete'])
        looping, client = read({LISTING: page(0, 1, links=link('?seite=2')),
                                LISTING + '?seite=2': page(2, links=link('?seite=2', rel='next'))})
        self.assertEqual((numbers(looping), len(client.requests)), ([0, 1, 2], 2))

    def test_page_cap(self):
        pages = {LISTING: page(0, links=link('?seite=2')), LISTING + '?seite=2': page(1, links=link('?seite=3')),
                 LISTING + '?seite=3': page(2)}
        at_limit, _ = read(pages, page_limit=3)
        beyond, client = read(pages, page_limit=2)
        self.assertEqual((numbers(at_limit), at_limit['pagination']['error']), ([0, 1, 2], None))
        self.assertEqual((numbers(beyond), len(client.requests)), ([0, 1], 2))
        self.assertIn('cap', beyond['pagination']['error'])

    def test_failed_page_keeps_earlier_jobs_and_is_retried(self):
        metadata, _ = read({LISTING: page(0, 1, links=link('?seite=2'))}, {LISTING + '?seite=2': 503})
        self.assertEqual(numbers(metadata), [0, 1])
        self.assertFalse(metadata['parsed_feed']['windowed'])


class DiscoveryFoldingTests(unittest.TestCase):
    def _boards(self, pages):
        result = discover({'name': 'Acme', 'website': HOST + '/'}, SiteClient(pages))
        return {board['feed_url']: board for board in result['boards']}

    def test_result_pages_and_covered_searches_do_not_become_feeds(self):
        links = link('?seite=2') + link('?ort=mainz', 'Stellenangebote Mainz')
        boards = self._boards({
            HOST + '/': f'<a href="{LISTING}?ort=mainz">Karriere Mainz</a><a href="{LISTING}">Karriere Jobs</a>',
            LISTING: page(0, 1, links=links), LISTING + '?seite=2': page(2, 3), LISTING + '?ort=mainz': page(0, 1)})
        self.assertEqual(set(boards), {LISTING})
        self.assertEqual({job['url'] for job in boards[LISTING]['jobs']} >= {HOST + '/jobs/0', HOST + '/jobs/1'}, True)
        self.assertTrue(all(job['raw_metadata'][PAGINATED_KEY] for job in boards[LISTING]['jobs']))

    def test_search_with_jobs_the_listing_lacks_keeps_its_feed(self):
        boards = self._boards({
            HOST + '/': f'<a href="{LISTING}">Karriere Jobs</a><a href="{LISTING}?ort=mainz">Karriere Mainz</a>',
            LISTING: page(0, 1), LISTING + '?ort=mainz': page(0, 5, 6)})
        self.assertEqual(set(boards), {LISTING, LISTING + '?ort=mainz'})


@patch.object(applications, 'JOB_CLOSE_MIN_MISSING_HOURS', 0)
class PaginatedScanTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.addCleanup(self.engine.dispose)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        with self.factory.begin() as session:
            company = Company(source='test', source_id='acme', name='Acme')
            session.add(company)
            session.flush()
            feed = JobFeed(company_id=company.id, provider='html_jobs', feed_url=LISTING, board_url=LISTING,
                           status='parsed', enabled=True)
            session.add(feed)
            session.flush()
            self.feed_id = feed.id
        for target in (patch('hiring_scraper.app.worker.SessionLocal', self.factory),
                       patch.object(worker, '_pace_origin'), patch.object(worker, 'enrich_sparse_feed')):
            target.start()
            self.addCleanup(target.stop)

    def _scan(self, pages, failures=()):
        with self.factory.begin() as session:
            session.get(JobFeed, self.feed_id).next_scan_at = utcnow() - timedelta(minutes=1)
        client = SiteClient(pages, failures)
        with patch.object(worker, 'Client', return_value=client):
            self.assertTrue(worker.scan_once())
        with self.factory() as session:
            run = session.scalars(select(ScanRun).order_by(ScanRun.id.desc())).first()
            jobs = {int(job.url.rsplit('/', 1)[1]): job.is_active for job in session.scalars(select(Job))}
            return run.status, jobs, client

    def test_listing_that_loses_its_page_links_does_not_close_later_pages(self):
        pages = {LISTING: page(0, 1, links=link('?seite=2')), LISTING + '?seite=2': page(2, 3)}
        status, jobs, _ = self._scan(pages)
        self.assertEqual((status, jobs), ('windowed', {0: True, 1: True, 2: True, 3: True}))
        for _ in range(3):
            status, jobs, _ = self._scan({LISTING: page(0, 1)})
        self.assertEqual((status, jobs), ('parsed', {0: True, 1: True, 2: True, 3: True}))

    def test_unlisted_job_closes_after_its_own_page_is_gone_twice(self):
        self._scan({LISTING: page(0, 1, links=link('?seite=2')), LISTING + '?seite=2': page(2, 3)})
        later = {LISTING: page(0, links=link('?seite=2')), LISTING + '?seite=2': page(3)}
        gone = {HOST + '/jobs/1': 404, HOST + '/jobs/2': 503}
        _, jobs, _ = self._scan(later, gone)
        self.assertEqual(jobs, {0: True, 1: True, 2: True, 3: True})
        _, jobs, _ = self._scan(later, gone)
        self.assertEqual(jobs, {0: True, 1: False, 2: True, 3: True})

    def test_checks_of_unlisted_jobs_are_bounded(self):
        self._scan({LISTING: page(0, 1, 2, links=link('?seite=2')), LISTING + '?seite=2': page(3, 4)})
        with patch.object(worker, 'GONE_CHECKS_PER_SCAN', 2):
            _, _, client = self._scan({LISTING: page(0, links=link('?seite=2')), LISTING + '?seite=2': page(1)})
        self.assertEqual(len(client.requests), 4)


if __name__ == '__main__':
    unittest.main()
