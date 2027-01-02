import json
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker, undefer

from hiring_scraper import workday
from hiring_scraper.ats import fetch_feed, identify
from hiring_scraper.app import applications, enrichment, worker
from hiring_scraper.app.models import Company, Job, JobFeed, ScanRun, utcnow
from hiring_scraper.http import Client, OriginPacer
from tests import pg

BOARD = 'https://kestrel.wd3.myworkdayjobs.com/Kestrel_Careers'
FEED = 'https://kestrel.wd3.myworkdayjobs.com/wday/cxs/kestrel/Kestrel_Careers/jobs'
DETAIL = 'https://kestrel.wd3.myworkdayjobs.com/wday/cxs/kestrel/Kestrel_Careers/job/'
GERMANY = {'facetParameter': 'locationMainGroup', 'values': [
    {'facetParameter': 'locationHierarchy1', 'descriptor': 'Country', 'values': [
        {'descriptor': 'France', 'id': 'fr-id', 'count': 3}, {'descriptor': 'Germany', 'id': 'de-id', 'count': 2}]}]}


def posting(number, *, title=None, location='Munich'):
    return {'title': title or f'Engineer {number}', 'externalPath': f'/job/{location}/Engineer-{number}_JR{number}',
            'locationsText': location, 'postedOn': 'Posted 3 Days Ago', 'bulletFields': [f'JR{number}']}


def page(rows, total, facets=()):
    return json.dumps({'total': total, 'jobPostings': rows, 'facets': list(facets)}).encode()


def detail(description='You build test benches for our drives.', **info):
    return json.dumps({'jobPostingInfo': {
        'jobDescription': f'<p>{description}</p>', 'location': 'Munich', 'startDate': '2026-12-01',
        'timeType': 'Full time', 'jobReqId': 'JR1',
        'jobRequisitionLocation': {'country': {'descriptor': 'Germany', 'alpha2Code': 'DE'}}, **info,
    }}).encode()


GONE = json.dumps({'errorCode': 'S21', 'httpStatus': 404, 'message': 'not found: Job_Posting_Anchor_ID=X_JR9'}).encode()


class FakeClient:
    def __init__(self, rows, *, facets=(), german=(), details=None, fail_at=None, total=None):
        self.rows, self.facets, self.german = rows, facets, german
        self.details = details or {}
        self.fail_at, self.total = fail_at, total
        self.searches, self.detail_requests = [], []

    def post_feed(self, url, payload):
        assert url == FEED and workday.is_search_payload(payload), (url, payload)
        self.searches.append((payload['offset'], payload['appliedFacets']))
        if len(self.searches) == self.fail_at:
            return {'state': 'http_error', 'status': 429, 'retry_after': '120'}, b''
        rows = self.german if payload['appliedFacets'] else self.rows
        offset = payload['offset']
        total = (len(rows) if self.total is None or payload['appliedFacets'] else self.total) if offset == 0 else 0
        return {'state': 'ok', 'status': 200}, page(rows[offset:offset + 20], total, self.facets)

    def get_feed(self, url, headers=None):
        self.detail_requests.append(url)
        status, body = self.details.get(url, (200, detail()))
        return {'state': 'ok' if status == 200 else 'http_error', 'status': status}, body


def read(client, **options):
    metadata, _ = fetch_feed(client, 'workday', FEED, BOARD, **options)
    return metadata


class WorkdayFeedTests(unittest.TestCase):
    def test_career_and_job_pages_resolve_to_the_public_search(self):
        for url in (BOARD, BOARD + '/', BOARD.replace('/Kestrel', '/en-US/Kestrel'),
                    BOARD + '/job/Munich/Engineer_JR1', BOARD.replace('/Kestrel', '/de-DE/Kestrel') + '/job/M/E_JR1'):
            with self.subTest(url=url):
                self.assertEqual(identify(url), {'provider': 'workday', 'tenant': 'kestrel',
                                                 'board_url': BOARD, 'feed_url': FEED})

    def test_pages_without_a_career_site_are_not_boards(self):
        for url in ('https://kestrel.wd3.myworkdayjobs.com/', 'https://kestrel.wd3.myworkdayjobs.com/en-US',
                    'https://kestrel.wd3.myworkdayjobs.com/wday/cxs/kestrel/Site/jobs',
                    'https://www.myworkdayjobs.com/Site', 'https://kestrel.wd3.myworkdayjobs.com.evil.example/Site'):
            with self.subTest(url=url):
                self.assertIsNone(identify(url))

    def test_small_board_is_read_completely(self):
        client = FakeClient([posting(number) for number in range(1, 24)])
        parsed = read(client)['parsed_feed']
        self.assertEqual(client.searches, [(0, {}), (20, {})])
        self.assertEqual((len(parsed['jobs']), parsed['complete'], parsed['windowed']), (23, True, False))
        self.assertEqual({key: parsed['jobs'][0][key] for key in ('id', 'title', 'url', 'location')}, {
            'id': 'JR1', 'title': 'Engineer 1', 'url': BOARD + '/job/Munich/Engineer-1_JR1', 'location': 'Munich'})

    def test_international_board_reads_only_german_postings_and_never_counts_as_complete(self):
        german = [posting(1), {**posting(2), 'locationsText': '3 Locations'}]
        client = FakeClient([posting(n, location='Paris') for n in range(3, 6)] + german, facets=[GERMANY], german=german)
        parsed = read(client)['parsed_feed']
        self.assertEqual(client.searches, [(0, {}), (0, {'locationHierarchy1': ['de-id']})])
        self.assertEqual((parsed['complete'], parsed['windowed']), (False, True))
        self.assertEqual([job['locations'] for job in parsed['jobs']],
                         [[{'label': 'Munich', 'country_code': 'DE'}], [{'label': 'Germany', 'country_code': 'DE'}]])

    def test_board_whose_country_list_lacks_germany_stops_after_one_request(self):
        facets = [{'facetParameter': 'locationCountry', 'values': [
            {'descriptor': 'France', 'id': 'a', 'count': 4}, {'descriptor': 'Spain', 'id': 'b', 'count': 1}]}]
        client = FakeClient([posting(n) for n in range(30)], facets=facets)
        parsed = read(client)['parsed_feed']
        self.assertEqual(len(client.searches), 1)
        self.assertEqual(parsed, {'jobs': [], 'complete': False, 'windowed': True})

    def test_large_board_without_countries_uses_its_german_cities(self):
        facets = [{'facetParameter': 'locations', 'values': [
            {'descriptor': 'Mannheim', 'id': 'ma', 'count': 1}, {'descriptor': 'Basel, Switzerland', 'id': 'bs', 'count': 60}]}]
        client = FakeClient([posting(n) for n in range(61)], facets=facets, german=[posting(1, location='Mannheim')])
        parsed = read(client, page_limit=2)['parsed_feed']
        self.assertEqual(client.searches[-1], (0, {'locations': ['ma']}))
        self.assertEqual((len(parsed['jobs']), parsed['complete'], parsed['windowed']), (1, False, True))

    def test_page_cap_is_exact(self):
        rows = [posting(n) for n in range(41)]
        at_limit = read(FakeClient(rows[:40]), page_limit=2)['parsed_feed']
        self.assertEqual((len(at_limit['jobs']), at_limit['complete']), (40, True))
        client = FakeClient(rows)
        beyond = read(client, page_limit=2)['parsed_feed']
        self.assertEqual((len(client.searches), len(beyond['jobs'])), (2, 40))
        self.assertEqual((beyond['complete'], beyond['windowed']), (False, True))

    def test_capped_total_is_never_complete(self):
        rows = [posting(n) for n in range(2000)]
        parsed = read(FakeClient(rows), page_limit=100)['parsed_feed']
        self.assertFalse(parsed['complete'])

    def test_failed_or_repeated_pages_keep_what_was_read_without_claiming_completeness(self):
        rows = [posting(n) for n in range(45)]
        failed = read(FakeClient(rows, fail_at=3))
        self.assertEqual((failed['state'], len(failed['parsed_feed']['jobs'])), ('ok', 40))
        self.assertEqual((failed['parsed_feed']['complete'], failed['parsed_feed']['windowed']), (False, False))
        repeated = read(FakeClient(rows[:20] + rows[:20], total=40))
        self.assertEqual((repeated['parsed_feed']['complete'], repeated['parsed_feed']['windowed']), (False, False))
        self.assertIn('no progress', repeated['pagination']['error'])

    def test_unreadable_rows_prevent_a_complete_result(self):
        parsed = read(FakeClient([posting(1), {'bulletFields': []}]))['parsed_feed']
        self.assertEqual((len(parsed['jobs']), parsed['complete'], parsed['windowed']), (1, False, True))
        self.assertIn('schema_error', read(FakeClient([{'bulletFields': []}])))

    def test_empty_board_is_complete_and_a_throttled_board_is_not(self):
        self.assertTrue(read(FakeClient([]))['parsed_feed']['complete'])
        self.assertNotIn('parsed_feed', read(FakeClient([posting(1)], fail_at=1)))

    def test_client_posts_only_the_public_search(self):
        payload = workday.search_payload(0)
        with tempfile.TemporaryDirectory() as directory:
            client = Client(directory, delay=0)
            with patch.object(client, '_raw', return_value=({'state': 'ok', 'status': 200}, b'{}')) as raw:
                self.assertEqual(client.post_feed(FEED, payload)[0]['state'], 'ok')
                self.assertEqual(client.get_feed(DETAIL + 'Munich/Engineer_JR1')[0]['state'], 'ok')
                self.assertEqual(raw.call_count, 2)
                for url, body in ((FEED + '?a=1', payload), (FEED.replace('https', 'http'), payload),
                                  (FEED.replace('/cxs/kestrel/', '/cxs/other/'), payload),
                                  ('https://example.org/wday/cxs/kestrel/S/jobs', payload),
                                  (FEED, {**payload, 'limit': 100}), (FEED, {**payload, 'offset': 2000}),
                                  (FEED, {**payload, 'extra': 1})):
                    with self.subTest(url=url, body=body):
                        self.assertEqual(client.post_feed(url, body)[0]['state'], 'unsupported_api')
                self.assertEqual(client.get_feed(DETAIL + '../../apply')[0]['state'], 'unsupported_api')
                self.assertEqual(raw.call_count, 2)

    def test_searches_are_posted_separately_and_one_throttled_employer_pauses_all_workday_boards(self):
        pacer = OriginPacer()
        with tempfile.TemporaryDirectory() as directory:
            client = Client(directory, delay=0, origin_pacer=pacer)
            responses = [(200, {}, b'first'), (200, {}, b'second'), (429, {'retry-after': '120'}, b'')]
            with patch('hiring_scraper.http._resolve_public_addresses', return_value=['8.8.8.8']), \
                    patch.object(client, '_open_pinned_response', side_effect=responses) as send:
                self.assertEqual(client.post_feed(FEED, workday.search_payload(0))[1], b'first')
                self.assertEqual(client.post_feed(FEED, workday.search_payload(20))[1], b'second')
                self.assertEqual(json.loads(send.call_args.kwargs['payload'])['offset'], 20)
                self.assertEqual(client.post_feed(FEED, workday.search_payload(40))[0]['status'], 429)
                other = FEED.replace('kestrel', 'walder')
                self.assertEqual(client.post_feed(other, workday.search_payload(0))[0]['state'], 'origin_backoff')
                self.assertEqual(send.call_count, 3)


@patch.object(applications, 'JOB_CLOSE_MIN_MISSING_HOURS', 0)
class WorkdayScanTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.addCleanup(self.engine.dispose)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        with self.factory.begin() as session:
            company = Company(source='test', source_id='kestrel', name='Kestrel Werke')
            session.add(company)
            session.flush()
            feed = JobFeed(company_id=company.id, provider='workday', feed_url=FEED, board_url=BOARD,
                           status='parsed', enabled=True)
            session.add(feed)
            session.flush()
            self.feed_id = feed.id
        for target in (worker, enrichment):
            factory = patch.object(target, 'SessionLocal', self.factory)
            factory.start()
            self.addCleanup(factory.stop)
        pace = patch.object(worker, '_pace_origin')
        pace.start()
        self.addCleanup(pace.stop)

    def _scan(self, client):
        with self.factory.begin() as session:
            session.get(JobFeed, self.feed_id).next_scan_at = utcnow() - timedelta(minutes=1)
        with patch.object(worker, 'Client', return_value=client):
            self.assertTrue(worker.scan_once())
        with self.factory() as session:
            run = session.scalars(select(ScanRun).order_by(ScanRun.id.desc())).first()
            self.assertIn(run.status, {'parsed', 'windowed', 'windowed_empty', 'incomplete'}, run.error)
            return run.status

    def _jobs(self):
        with self.factory() as session:
            return {job.external_id: job for job in session.scalars(
                select(Job).options(undefer(Job.source_content_hash))).all()}

    def test_descriptions_are_read_once_and_kept_on_later_scans(self):
        rows = [posting(1), posting(2)]
        self.assertEqual(self._scan(first := FakeClient(rows)), 'parsed')
        self.assertEqual(len(first.detail_requests), 2)
        job = self._jobs()['JR1']
        self.assertIn('test benches', job.description)
        self.assertEqual((job.date_posted, job.employment_type), ('2026-12-01', 'Full time'))
        self._scan(again := FakeClient(rows))
        self.assertEqual(again.detail_requests, [])
        kept = self._jobs()['JR1']
        self.assertEqual((kept.description, kept.date_posted, kept.employment_type, kept.source_content_hash),
                         (job.description, job.date_posted, job.employment_type, job.source_content_hash))

    def test_details_are_bounded_per_scan_and_resume(self):
        rows = [posting(n) for n in range(worker.DETAILS_PER_SCAN + 3)]
        self._scan(first := FakeClient(rows))
        self.assertEqual(len(first.detail_requests), worker.DETAILS_PER_SCAN)
        self.assertEqual(len(self._jobs()), len(rows))
        self._scan(second := FakeClient(rows))
        self.assertEqual(len(second.detail_requests), 3)
        self.assertTrue(all(job.description for job in self._jobs().values()))

    def test_throttled_details_stop_without_losing_the_listing(self):
        rows = [posting(1), posting(2)]
        busy = {DETAIL + f'Munich/Engineer-{n}_JR{n}': (429, b'') for n in (1, 2)}
        self._scan(client := FakeClient(rows, details=busy))
        self.assertEqual(len(client.detail_requests), 1)
        self.assertEqual(set(self._jobs()), {'JR1', 'JR2'})

    def test_filtered_scan_closes_only_postings_workday_confirms_as_gone_twice(self):
        german = [posting(1), posting(2), posting(3)]
        foreign = [posting(9, location='Paris')]
        self.assertEqual(self._scan(FakeClient(german + foreign, facets=[GERMANY], german=german)), 'windowed')
        self.assertEqual(set(self._jobs()), {'JR1', 'JR2', 'JR3'})
        details = {DETAIL + 'Munich/Engineer-2_JR2': (404, GONE), DETAIL + 'Munich/Engineer-3_JR3': (404, b'<html>')}
        left = {'facets': [GERMANY], 'german': german[:1], 'details': details}
        self._scan(FakeClient(german + foreign, **left))
        jobs = self._jobs()
        self.assertEqual([(jobs[key].is_active, jobs[key].missing_complete_scans) for key in ('JR1', 'JR2', 'JR3')],
                         [(True, 0), (True, 1), (True, 0)])
        self._scan(FakeClient(german + foreign, **left))
        jobs = self._jobs()
        self.assertEqual([jobs[key].is_active for key in ('JR1', 'JR2', 'JR3')], [True, False, True])


if __name__ == '__main__':
    unittest.main()
