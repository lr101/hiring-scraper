import json
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper import onlyfy, successfactors
from hiring_scraper.app import applications, worker
from hiring_scraper.app.feed_deduplication import canonical_feed_key
from hiring_scraper.app.models import Company, Job, JobFeed, ScanRun, utcnow
from hiring_scraper.ats import fetch_feed, identify, parse_feed
from hiring_scraper.discovery import discover
from hiring_scraper.http import Client, pacing_origin
from tests import pg

SITE = 'https://jobs.acme.example'
SITEMAL = SITE + '/sitemal.xml'
GARDEN = 'https://acme.career.softgarden.de'
ONLYFY = 'https://acme.onlyfy.jobs'
TEXT = 'You build test benches for our power supplies. ' * 8


def rss(*items):
    rows = ''.join(
        f'<item><title>{title} ({place})</title><description>&amp;lt;p&amp;gt;{TEXT}&amp;lt;/p&amp;gt;</description>'
        f'<link>{SITE}/job/{number}/</link><guid>{number}</guid><g:expiration_date>2027-01-30</g:expiration_date>'
        f'<g:location>{place}</g:location></item>' for number, title, place in items)
    return ('<?xml version="1.0"?><rss xmlns:g="http://base.google.com/ns/1.0" version="2.0"><channel>'
            f'<title>Jobs</title>{rows}</channel></rss>').encode()


def many(count):
    return rss(*((n, f'Engineer {n}', 'Mainz, RP, DE, 55116') for n in range(1, count + 1)))


def garden(*numbers, total=None, host=GARDEN):
    return json.dumps({'@type': 'DataFeed', 'numberOfItems': len(numbers) if total is None else total,
                       'dataFeedElement': [{'@type': 'DataFeedItem', 'item': {
                           '@type': 'JobPosting', 'title': f'Engineer {n}', 'url': f'{host}/jobs/{n}/Engineer/',
                           'identifier': {'value': n}, 'description': f'<p>{TEXT}</p>',
                           'jobLocation': {'address': {'addressLocality': 'Mainz', 'addressCountry': 'DE'}},
                       }} for n in numbers]}).encode()


def flight(data):
    middle = len(data) // 2
    return ('<html><body>' + ''.join(
        f'<script>self.__next_f.push({json.dumps([1, part])})</script>' for part in (data[:middle], data[middle:]))
        + '</body></html>').encode()


def onlyfy_page(numbers, *, page=1, pages=1, total=None, stopped=()):
    rows = [{'id': n, 'title': f'Engineer {n}', 'cityName': 'Mainz', 'positionTypeName': 'Vollzeit',
             'publishedAt': '2026-12-01T08:00:00+01:00', 'jobAdUrl': f'{ONLYFY}/job/handle{n}',
             'areApplicationsStopped': n in stopped} for n in numbers]
    listing = {'data': rows, 'errors': [], 'meta': {
        'totalItems': len(rows) if total is None else total, 'currentPage': page, 'totalPages': pages}}
    return flight('5:["$","$L14",null,{"jobsData":' + json.dumps(listing, ensure_ascii=False) + ',"locale":"de"}]\n')


def onlyfy_detail(text=TEXT + 'Größe'):
    return flight(f'9:null\n15:T{len(text.encode()):x},{text}16:["$","meta","1",'
                  '{"name":"description","content":"$15"}]\n')


class SiteClient:
    def __init__(self, bodies, *, moved=None):
        self.bodies, self.moved, self.requests, self.records = bodies, moved or {}, [], []

    def get(self, url):
        self.requests.append(url)
        final = self.moved.get(url, url)
        body = self.bodies.get(final)
        if isinstance(body, int) or body is None:
            return {'url': url, 'final_url': final, 'state': 'http_error', 'status': body or 404}, b''
        return {'url': url, 'final_url': final, 'state': 'ok', 'status': 200, 'content_type': 'text/html'}, body

    def get_site_feed(self, url, headers=None):
        return self.get(url)


class IdentityTests(unittest.TestCase):
    def test_boards_and_feeds_are_recognised(self):
        for url, provider, feed in (
                (GARDEN + '/jobs/12/Engineer/', 'softgarden', GARDEN + '/jobs.feed.json'),
                (SITEMAL, 'successfactors', SITEMAL),
                (ONLYFY + '/en/job/abc123', 'onlyfy', ONLYFY + '/de')):
            with self.subTest(url=url):
                self.assertEqual((identify(url)['provider'], identify(url)['feed_url']), (provider, feed))
        self.assertIsNone(identify('https://acme.softgarden.io/de/vacancies')['feed_url'])
        self.assertIsNone(identify('https://career5.successfactors.eu/career?company=acme')['feed_url'])
        for url in ('https://static.onlyfy.jobs/a.js', 'https://acme.example/data/jobs.feed.json',
                    SITEMAL + '?page=2', 'https://user@jobs.acme.example/sitemal.xml'):
            with self.subTest(url=url):
                self.assertIsNone(identify(url))

    def test_successfactors_site_is_recognised_by_its_own_assets_only(self):
        own = '<script src="/platform/js/j2w/j2w.fallbacks.js"></script>'
        self.assertEqual(successfactors.site_feed_url(SITE + '/search/', own), SITEMAL)
        self.assertIsNone(successfactors.site_feed_url(
            'https://acme.example/', f'<script src="{SITE}/platform/js/j2w/j2w.js"></script>'))

    def test_employers_of_one_vendor_share_a_pace(self):
        self.assertEqual(pacing_origin(ONLYFY + '/de'), pacing_origin('https://other.onlyfy.jobs/de'))
        self.assertNotEqual(pacing_origin(SITE), pacing_origin('https://jobs.other.example'))


class SiteFeedRequestTests(unittest.TestCase):
    def _read(self, url, answers):
        with TemporaryDirectory() as directory:
            client = Client(Path(directory), delay=0, persist_captures=False)
            with patch.object(client, '_raw', side_effect=lambda url, *a, **k: answers[url]) as raw:
                metadata, body = client.get_site_feed(url)
        return metadata, body, raw.call_count

    def test_move_to_the_employers_domain_is_followed(self):
        target = 'https://karriere.acme.example/jobs.feed.json'
        metadata, body, _ = self._read(GARDEN + '/jobs.feed.json', {
            GARDEN + '/jobs.feed.json': ({'state': 'http_error', 'status': 301, 'location': target}, b''),
            target: ({'state': 'ok', 'status': 200}, b'{}')})
        self.assertEqual((metadata['final_url'], metadata['state'], body), (target, 'ok', b'{}'))

    def test_other_paths_and_insecure_moves_are_refused(self):
        self.assertEqual(self._read(SITE + '/robots.txt', {})[0]['state'], 'unsupported_api')
        for target in ('http://jobs.acme.example/sitemal.xml', SITE + '/login'):
            metadata, _, calls = self._read(SITEMAL, {
                SITEMAL: ({'state': 'http_error', 'status': 302, 'location': target}, b'')})
            self.assertEqual((metadata['state'], calls), ('unsupported_api', 1))


class SuccessFactorsTests(unittest.TestCase):
    def test_postings_carry_place_country_and_description(self):
        parsed = parse_feed('successfactors', rss(
            (1, 'Engineer (m/w/d)', 'Berlin, BE, DE, 10969'), (2, 'Seller', 'Wien, AT, 1010'),
            (3, 'Remote role', 'Remote')), SITE)
        self.assertEqual([(job['title'], job['locations'][0]) for job in parsed['jobs']], [
            ('Engineer (m/w/d)', {'label': 'Berlin', 'country_code': 'DE'}),
            ('Seller', {'label': 'Wien', 'country_code': 'AT'}), ('Remote role', {'label': 'Remote'})])
        self.assertIn('test benches', parsed['jobs'][0]['description'])
        self.assertNotIn('<p>', parsed['jobs'][0]['description'])
        self.assertTrue(parsed['complete'])

    def test_foreign_links_and_other_documents_are_rejected(self):
        for body in (b'<urlset/>', rss((1, 'Engineer', 'Mainz')).replace(SITE.encode(), b'https://other.example')):
            with self.assertRaises(ValueError):
                parse_feed('successfactors', body, SITE)

    def test_large_feed_is_complete_only_if_the_search_page_confirms_it(self):
        limit = successfactors.SELF_EVIDENT_FEED_SIZE
        search = SITE + '/search/?q='
        for count, page, complete, requests in (
                (limit, None, True, 1),
                (limit + 1, f'Ergebnisse <b>1 – 25</b> von <b>{limit + 1}</b>', True, 2),
                (limit + 1, f'Es werden 1 bis 25 von {limit + 90} Stellen angezeigt', False, 2),
                (limit + 1, 'Suche', False, 2), (0, None, False, 1)):
            with self.subTest(count=count, page=page):
                client = SiteClient({SITEMAL: many(count), search: page.encode() if page else None})
                metadata, _ = fetch_feed(client, 'successfactors', SITEMAL, SITE)
                parsed = metadata['parsed_feed']
                self.assertEqual((len(parsed['jobs']), parsed['complete'], parsed['windowed'], len(client.requests)),
                                 (count, complete, not complete, requests))


class SoftgardenTests(unittest.TestCase):
    def test_feed_shares_its_identity_with_one_found_through_a_link(self):
        url = GARDEN + '/jobs.feed.json'
        self.assertEqual(canonical_feed_key(provider='softgarden', feed_url=url),
                         canonical_feed_key(provider='schema_org', feed_url=url))
        client = SiteClient({url: garden(1)})
        client.get = None
        client.get_site_feed = lambda url, headers=None: ({'state': 'ok', 'status': 200}, garden(1))
        self.assertEqual(fetch_feed(client, 'schema_org', url, GARDEN)[0]['state'], 'ok')

    def test_feed_is_complete_only_with_as_many_jobs_as_it_states(self):
        whole, cut = parse_feed('softgarden', garden(1, 2), GARDEN), parse_feed('softgarden', garden(1, total=2), GARDEN)
        self.assertEqual((whole['complete'], cut['complete']), (True, False))
        self.assertEqual((whole['jobs'][0]['id'], whole['jobs'][0]['locations'][0]['country_code']), ('1', 'DE'))
        self.assertIn('test benches', whole['jobs'][0]['description'])


class OnlyfyTests(unittest.TestCase):
    def _read(self, bodies, **options):
        client = SiteClient(bodies)
        return fetch_feed(client, 'onlyfy', ONLYFY + '/de', ONLYFY, **options)[0], client

    def test_all_pages_are_read_and_stopped_postings_left_out(self):
        metadata, _ = self._read({
            ONLYFY + '/de': onlyfy_page([1, 2], pages=2, total=3), ONLYFY + '/de?page=2': onlyfy_page(
                [3], page=2, pages=2, total=3, stopped={3})})
        parsed = metadata['parsed_feed']
        self.assertEqual(([job['id'] for job in parsed['jobs']], parsed['complete']), (['1', '2'], True))
        self.assertEqual((parsed['jobs'][0]['date_posted'], parsed['jobs'][0]['location']), ('2026-12-01', 'Mainz'))

    def test_page_cap_failed_page_and_wrong_total_never_look_complete(self):
        pages = {ONLYFY + '/de': onlyfy_page([1], pages=2, total=2),
                 ONLYFY + '/de?page=2': onlyfy_page([2], page=2, pages=2, total=2)}
        for bodies, limit, expected in (
                (pages, 2, (2, True, False)), (pages, 1, (1, False, True)),
                ({**pages, ONLYFY + '/de?page=2': 503}, 2, (1, False, False)),
                ({**pages, ONLYFY + '/de?page=2': pages[ONLYFY + '/de']}, 2, (1, False, False)),
                ({ONLYFY + '/de': onlyfy_page([1], total=2)}, 2, (1, False, False))):
            with self.subTest(limit=limit, expected=expected):
                parsed = self._read(bodies, page_limit=limit)[0]['parsed_feed']
                self.assertEqual((len(parsed['jobs']), parsed['complete'], parsed['windowed']), expected)

    def test_changed_page_format_is_an_error_not_an_empty_board(self):
        metadata, _ = self._read({ONLYFY + '/de': b'<html><h1>Jobs</h1></html>'})
        self.assertIn('schema_error', metadata)
        self.assertNotIn('parsed_feed', metadata)

    def test_description_is_read_to_its_stated_length(self):
        description = onlyfy.parse_detail(onlyfy_detail())['description']
        self.assertTrue(description.startswith('You build') and description.endswith('Größe'))
        self.assertIsNone(onlyfy.parse_detail(onlyfy_detail('Jobs')))
        self.assertIsNone(onlyfy.parse_detail(b'<html></html>'))


class DiscoveryTests(unittest.TestCase):
    def test_site_that_moved_to_the_employers_domain_becomes_one_feed(self):
        site = 'https://karriere.acme.example'
        cards = ''.join(f'<article><a href="/jobs/{n}/Engineer/">Software Engineer {n}</a><p>Vollzeit in Mainz</p></article>'
                        for n in (1, 2))
        client = SiteClient({
            'https://acme.example/': f'<a href="{GARDEN}/">Karriere</a><a href="{site}/">Karriere Jobs</a>'.encode(),
            site + '/': f'<h1>Karriere</h1><h2>Offene Stellen</h2>{cards}<a href="/jobs.feed.json">Feed</a>'.encode(),
            site + '/jobs.feed.json': garden(1, 2, host=site)},
            moved={GARDEN + '/jobs.feed.json': site + '/jobs.feed.json', GARDEN + '/': site + '/'})
        result = discover({'name': 'Acme', 'website': 'https://acme.example/'}, client)
        self.assertEqual([(board['provider'], board['feed_url'], board['job_count'], board['complete'])
                          for board in result['boards']], [('schema_org', site + '/jobs.feed.json', 2, True)])

    def test_site_without_a_feed_is_still_read_as_html(self):
        page = ('<h1>Karriere</h1><h2>Offene Stellen</h2><article><a href="/jobs/1/Engineer/">Software Engineer</a>'
                '<p>Vollzeit in Mainz</p></article>').encode()
        client = SiteClient({'https://acme.example/': f'<a href="{GARDEN}/">Karriere</a>'.encode(), GARDEN + '/': page})
        result = discover({'name': 'Acme', 'website': 'https://acme.example/'}, client)
        self.assertIn(('html_jobs', 'parsed'), {(b['provider'], b['feed_state']) for b in result['boards']})


@patch.object(applications, 'JOB_CLOSE_MIN_MISSING_HOURS', 0)
class OnlyfyScanTests(unittest.TestCase):
    def test_descriptions_are_read_once_and_jobs_close_after_two_complete_reads(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory.begin() as session:
            session.add(company := Company(source='test', source_id='acme', name='Acme'))
            session.flush()
            session.add(feed := JobFeed(company_id=company.id, provider='onlyfy', feed_url=ONLYFY + '/de',
                                        board_url=ONLYFY, status='parsed', enabled=True))
            session.flush()
            feed_id = feed.id

        def scan(numbers):
            with factory.begin() as session:
                session.get(JobFeed, feed_id).next_scan_at = utcnow() - timedelta(minutes=1)
            client = SiteClient({ONLYFY + '/de': onlyfy_page(numbers), **{
                f'{ONLYFY}/de/job/handle{n}': onlyfy_detail() for n in numbers}})
            with (patch.object(worker, 'SessionLocal', factory), patch.object(worker, '_pace_origin'),
                  patch.object(worker, 'enrich_sparse_feed'), patch.object(worker, 'Client', return_value=client)):
                self.assertTrue(worker.scan_once())
            with factory() as session:
                self.assertEqual(session.scalars(select(ScanRun.status).order_by(ScanRun.id.desc())).first(), 'parsed')
                return client.requests, {job.external_id: (job.is_active, job.description or '')
                                         for job in session.scalars(select(Job))}

        requests, jobs = scan([1, 2])
        self.assertEqual(len(requests), 3)
        self.assertIn('test benches', jobs['1'][1])
        requests, jobs = scan([1])
        self.assertEqual((len(requests), jobs['2'][0]), (1, True))
        self.assertIn('test benches', jobs['1'][1])
        _, jobs = scan([1])
        self.assertEqual((jobs['1'][0], jobs['2'][0]), (True, False))


if __name__ == '__main__':
    unittest.main()
