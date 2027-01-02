import json
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper import arbeitnow, germantechjobs, places
from hiring_scraper.app import worker
from hiring_scraper.app.default_job_feeds import ensure_default_job_feeds
from hiring_scraper.app.models import Company, Job, JobFeed, utcnow
from hiring_scraper.http import Client
from tests import pg


def rss(*items, date='Fri, 01 Jan 2027 23:51:32 GMT'):
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>GermanTechJobs</title>' + ''.join(
        f'<item><title><![CDATA[{title}]]></title><link>https://germantechjobs.de/jobs/{slug}?utm_source=rss</link>'
        f'<pubDate>{date}</pubDate><description><![CDATA[<p>Work on {slug}. Mail jobs@acme.de</p>]]></description></item>'
        for slug, title in items) + '</channel></rss>').encode()


def posting_page(title, city, company):
    return f'<html><head><title data-server-head>{title} Job in {city} | {company}</title></head></html>'.encode()


def row(slug, location, *, site='www.arbeitnow.com', **fields):
    return {'slug': slug, 'title': 'Engineer', 'company_name': 'Acme GmbH', 'location': location, 'remote': False,
            'url': f'https://{site}/jobs/companies/acme/{slug}', 'description': '<p>Build <b>tools</b></p>',
            'job_types': ['Permanent', 'Full Time'], 'created_at': 1798880451, 'tags': [], **fields}


def api_page(*rows, more=False):
    return json.dumps({'data': rows, 'links': {'next': 'https://www.arbeitnow.com/api/job-board-api?page=2'
                                               if more else None}, 'meta': {}}).encode()


class BoardClient:
    def __init__(self, bodies):
        self.bodies, self.requests = bodies, []

    def get(self, url):
        self.requests.append(url)
        body = self.bodies.get(url)
        if not isinstance(body, bytes):
            return {'url': url, 'final_url': url, 'state': 'http_error', 'status': body or 404}, b''
        return {'url': url, 'final_url': url, 'state': 'ok', 'status': 200, 'content_type': 'text/html'}, body

    def get_feed(self, url, headers=None):
        return self.get(url)


class GermanTechJobsParserTests(unittest.TestCase):
    def test_job_employer_salary_and_title_city_are_separated(self):
        jobs = germantechjobs.parse_feed(rss(
            ('Acme-Dev', 'Developer\n (m/w/d) @ Acme & Söhne GmbH [55.000 - 75.000 €]'),
            ('Beta-Ops', 'Ops - Support - Mönchengladbach @ Beta AG [? - ? €]'),
            ('Gamma-Lead', 'Lead - Remote @ Gamma SE [80.000 €]')))['jobs']
        self.assertEqual([(job['id'], job['title'], job['raw_metadata']['hiring_organization']['name'],
                           job.get('salary'), job.get('location')) for job in jobs], [
            ('Acme-Dev', 'Developer (m/w/d)', 'Acme & Söhne GmbH', '55.000 - 75.000 €', None),
            ('Beta-Ops', 'Ops - Support - Mönchengladbach', 'Beta AG', None, 'Mönchengladbach'),
            ('Gamma-Lead', 'Lead - Remote', 'Gamma SE', '80.000 €', None)])
        self.assertEqual(jobs[0]['url'], 'https://germantechjobs.de/jobs/Acme-Dev')
        self.assertEqual(jobs[0]['date_posted'], '2027-01-01')

    def test_only_a_plain_city_at_the_end_of_a_title_is_a_workplace(self):
        for ending, expected in (('Berlin (m/w/d)', 'Berlin'), ('Weiden in der Oberpfalz', 'Weiden in der Oberpfalz'),
                                 ('Essen, Trinken & Freizeit', None), ('Berlin, London', None), ('SAP', None)):
            with self.subTest(ending=ending):
                job = germantechjobs.parse_feed(rss(('x', f'Developer - {ending} @ Acme [1 €]')))['jobs'][0]
                self.assertEqual(job.get('location'), expected)

    def test_unusable_items_are_skipped_but_an_unknown_format_is_an_error(self):
        foreign = rss(('Acme', 'Developer @ Acme [1 €]')).replace(b'</channel>', (
            b'<item><title>Ad @ Other [1]</title><link>https://ads.example/jobs/x</link></item></channel>'))
        self.assertEqual(len(germantechjobs.parse_feed(foreign)['jobs']), 1)
        for body in (rss(), rss(('Acme', 'Developer at Acme')), b'<!DOCTYPE x><rss/>', b'<html></html>'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                germantechjobs.parse_feed(body)

    def test_extreme_values_do_not_lose_other_postings(self):
        body = rss(('Long', f'{"x" * 1001} @ Acme [{"1" * 501}]')).replace(b'Jan 2027', b'Jan 99999999999')
        job = germantechjobs.parse_feed(body)['jobs'][0]
        self.assertEqual((len(job['title']), len(job['salary'])), (1000, 500))
        self.assertNotIn('date_posted', job)

    def test_a_foreign_workplace_is_not_marked_as_german(self):
        for city, country in (('Paris, France', 'FR'), ('5020 Salzburg', 'AT'), ('Zürich', 'CH'), ('Reutte', None), ('Wien oder München', None),
                              ('Ulm', 'DE')):
            job = {'raw_metadata': {}}
            germantechjobs.set_location(job, city, germantechjobs.PAGE_LOCATION)
            self.assertEqual(job['locations'][0].get('country_code'), country)

    def test_the_posting_page_states_the_workplace(self):
        for title, city, expected in (('Job in Transit Planner', 'Ulm', 'Ulm'), ('Dev', 'Frankfurt am Main', 'Frankfurt am Main'),
                                      ('Dev', 'Remote', 'Remote')):
            self.assertEqual(germantechjobs.parse_city(posting_page(title, city, 'Acme &amp; Co')), expected)
        self.assertIsNone(germantechjobs.parse_city(b'<title>GermanTechJobs</title>'))


class ArbeitnowTests(unittest.TestCase):
    def read(self, *pages, **options):
        client = BoardClient({f'{arbeitnow.FEED_URL}?page={n}': body for n, body in enumerate(pages, 1)})
        metadata, _ = arbeitnow.fetch_board(client, **options)
        return metadata, client

    def test_only_known_german_workplaces_are_kept(self):
        for label in ('Munich', 'München, Bayern, Deutschland', 'Walldorf', 'Berlin Office (Hybrid)', 'Germany Remote',
                      'Darmstadt, DE', '10115 Berlin', 'Berlin / München', 'Kehl, Baden-Württemberg', 'Frankfurt a.M.',
                      'Freiburg i. Br.', 'Eschborn bei Frankfurt', 'Bayern', 'Deutschlandweit', 'Lindenberg im Allgäu',
                      'Remote, Berlin', 'Hybrid / München', '10115, Berlin', 'Berlin, BE', 'Munich, BY', 'Frankfurt am Main, HE'):
            with self.subTest(label=label):
                self.assertEqual(places.workplace_country(label), 'DE')
        for label in ('London', 'Amsterdam', 'Zurich', 'Paris, France', 'Vienna', 'Salzburg', 'Remote, London', 'Remote, Hybrid', 'Brussels, BE', 'Berlin, NH', 'Homeoffice', 'Remote (EU)', ''):
            with self.subTest(label=label):
                self.assertNotEqual(places.workplace_country(label), 'DE')

    def test_foreign_sites_and_repeated_postings_are_left_out(self):
        metadata, client = self.read(
            api_page(row('a', 'Berlin'), row('b', 'Berlin', site='www.arbeitnow.co.uk'), row('c', 'London'), more=True),
            api_page(row('a', 'Berlin'), row('d', 'Ulm'), {'slug': 'broken'}, {**row('e', 'Ulm'), 'url': 'https://[x/jobs/e'}))
        parsed = metadata['parsed_feed']
        self.assertEqual([job['id'] for job in parsed['jobs']], ['a', 'd'])
        self.assertEqual((parsed['complete'], parsed['windowed'], metadata['pagination']['outside_germany']), (False, True, 2))
        job = parsed['jobs'][0]
        self.assertEqual((job['employment_type'], job['date_posted'], job['locations']),
                         ('Full Time', '2027-01-02', [{'label': 'Berlin', 'country_code': 'DE'}]))

    def test_pages_are_capped_and_a_failed_page_keeps_earlier_postings(self):
        pages = [api_page(row(str(n), 'Berlin'), more=True) for n in range(4)]
        metadata, client = self.read(*pages, page_limit=3)
        self.assertEqual((len(client.requests), len(metadata['parsed_feed']['jobs'])), (3, 3))
        metadata, _ = self.read(pages[0], page_limit=3)
        self.assertEqual((len(metadata['parsed_feed']['jobs']), metadata['parsed_feed']['windowed']), (1, False))
        self.assertIn('schema_error', self.read(b'{"data": {}}')[0])
        self.assertEqual(self.read()[0]['status'], 404)


class BoardDownloadTests(unittest.TestCase):
    def fetch(self, url, size):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(directory, persist_captures=False, delay=0)

            def respond(_url, _addresses, _headers, max_bytes=None, payload=None):
                return 200, {'content-type': 'application/xml'}, b'x' * min(size, max_bytes + 1)

            with (patch.object(client, '_resolve_addresses', return_value=[()]),
                  patch.object(client, '_open_pinned_response', respond)):
                return client.get_feed(url)[0]['state']

    def test_only_the_large_board_may_exceed_the_normal_feed_size(self):
        limit = germantechjobs.FEED_MAX_BODY_BYTES
        self.assertEqual(self.fetch(germantechjobs.FEED_URL, limit), 'ok')
        self.assertEqual(self.fetch(germantechjobs.FEED_URL, limit + 1), 'body_too_large')
        self.assertEqual(self.fetch(f'{arbeitnow.FEED_URL}?page=1', Client.FEED_MAX_BODY_BYTES + 1), 'body_too_large')

    def test_other_addresses_on_the_boards_are_refused(self):
        for url in ('https://germantechjobs.de/rss?x=1', 'https://germantechjobs.de/api/internal/x',
                    f'{arbeitnow.FEED_URL}?page=1&x=2', f'{arbeitnow.FEED_URL}?page=0',
                    'https://www.arbeitnow.com/api/other?page=1'):
            with self.subTest(url=url):
                self.assertEqual(self.fetch(url, 1), 'unsupported_api')


class BoardScanTests(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        self.factory = sessionmaker(engine, expire_on_commit=False)

    def scan(self, provider, bodies):
        with self.factory.begin() as session:
            for feed in session.scalars(select(JobFeed)):
                feed.next_scan_at = utcnow() - timedelta(minutes=1) if feed.provider == provider else None
        client = BoardClient(bodies)
        with (patch.object(worker, 'SessionLocal', self.factory), patch.object(worker, '_pace_origin'),
              patch.object(worker, 'Client', return_value=client)):
            self.assertTrue(worker.scan_once())
        with self.factory() as session:
            feed = session.scalar(select(JobFeed).where(JobFeed.provider == provider))
            self.assertEqual(feed.status, 'windowed', feed.last_error)
            return client.requests, {job.external_id: job for job in session.scalars(
                select(Job).where(Job.feed_id == feed.id))}

    def load_defaults(self):
        with self.factory.begin() as session:
            ensure_default_job_feeds(session)
            self.assertEqual(ensure_default_job_feeds(session), 0)

    def test_workplaces_are_read_once_and_unlisted_postings_stay_open(self):
        self.load_defaults()
        base = 'https://germantechjobs.de/jobs/'
        titles = {slug: f'Developer {slug}' for slug in 'abc'}
        pages = {**{base + slug: posting_page(titles[slug], 'Ulm', 'Acme GmbH') for slug in 'ab'}, base + 'c': 500}

        def read(slugs, **options):
            feed = rss(*((slug, f'{titles[slug]} @ Acme GmbH [50.000 €]') for slug in slugs), **options)
            return self.scan('germantechjobs', {germantechjobs.FEED_URL: feed, **pages})

        with patch.object(worker, 'LOCATIONS_PER_SCAN', 2):
            requests, jobs = read('abc')
            self.assertEqual(len(requests), 3)
            pages[base + 'c'] = posting_page(titles['c'], 'Kehl', 'Acme GmbH')
            requests, jobs = read('abc', date='Sat, 02 Jan 2027 23:51:32 GMT')
            self.assertLessEqual(len(requests), 3)
            requests, jobs = read('abc')
            self.assertEqual(requests, [germantechjobs.FEED_URL])
        self.assertEqual({slug: job.location_text for slug, job in jobs.items()}, {'a': 'Ulm', 'b': 'Ulm', 'c': 'Kehl'})
        self.assertEqual({job.date_posted for job in jobs.values()}, {'2027-01-01'})
        _, jobs = read('a')
        self.assertTrue(all(job.is_active for job in jobs.values()))

    def test_new_postings_are_added_in_batches_and_the_feed_is_asked_again_until_done(self):
        self.load_defaults()
        base = 'https://germantechjobs.de/jobs/'
        feed = rss(*((slug, f'Developer {slug} @ Acme GmbH [1 €]') for slug in 'abc'))
        bodies = {germantechjobs.FEED_URL: feed, base + 'a': posting_page('Developer a', 'Remote', 'Acme GmbH'),
                  base + 'c': posting_page('Developer c', 'Paris, France', 'Acme GmbH')}
        sent = []

        def get_feed(client, url, headers=None):
            sent.append(headers)
            metadata, body = client.get(url)
            return {**metadata, 'etag': 'v1'}, body

        with (patch.object(worker, 'NEW_BOARD_POSTINGS_PER_SCAN', 2), patch.object(BoardClient, 'get_feed', get_feed)):
            requests, jobs = self.scan('germantechjobs', bodies)
            self.assertEqual((set(jobs), len(requests)), ({'a', 'b'}, 3))
            requests, jobs = self.scan('germantechjobs', bodies)
            self.assertNotIn(base + 'a', requests)
            self.assertNotIn(base + 'b', requests)
            self.scan('germantechjobs', bodies)
        self.assertEqual(sent, [None, None, {'If-None-Match': 'v1'}])
        self.assertTrue(jobs['a'].is_remote)
        self.assertIsNone(jobs['b'].location_text)
        self.assertNotIn('c', jobs)

    def test_a_posting_found_to_be_abroad_is_not_added(self):
        self.load_defaults()
        base = 'https://germantechjobs.de/jobs/'
        _, jobs = self.scan('germantechjobs', {
            germantechjobs.FEED_URL: rss(('a', 'Developer @ Acme GmbH [1 €]'), ('b', 'Developer @ Acme GmbH [1 €]')),
            base + 'a': posting_page('Developer', 'Zürich', 'Acme GmbH'),
            base + 'b': posting_page('Developer', 'Ulm', 'Acme GmbH')})
        self.assertEqual(set(jobs), {'b'})

    def test_named_employers_are_queued_for_their_own_website(self):
        self.load_defaults()
        self.scan('arbeitnow', {f'{arbeitnow.FEED_URL}?page=1': api_page(
            row('a', 'Ulm', description='Mail jobs@acme.de'))})
        with self.factory() as session:
            employer = session.scalar(select(Company).where(Company.name == 'Acme GmbH'))
            self.assertIsNotNone(employer.posting_evidence_at)


if __name__ == '__main__':
    unittest.main()
