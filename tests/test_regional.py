import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hiring_scraper.regional import RegionalClient, acquire, normalize_job, parse_search


ROW = {'referenznummer': '123-A-S', 'stellenangebotsTitel': 'Project coordinator',
       'firma': 'Example GmbH', 'stellenangebotsBeschreibung': 'Tasks\nCoordinate delivery\n\nRequirements\nGerman B2',
       'arbeitgeberKundennummerHash': 'company-hash',
       'stellenlokationen': [{'adresse': {'ort': 'Heidelberg', 'land': 'DEUTSCHLAND'}, 'breite': 49.4, 'laenge': 8.7}]}


class RegionalParserTests(unittest.TestCase):
    def test_only_explicit_zero_can_omit_the_result_list(self):
        self.assertEqual(parse_search({'maxErgebnisse': 0, 'page': 1})['rows'], [])
        for payload in ({}, {'maxErgebnisse': False}, {'maxErgebnisse': 1},
                        {'maxErgebnisse': 0, 'ergebnisliste': None}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_search(payload)

    def test_observed_and_legacy_shapes_skip_invalid_rows_and_keep_identity(self):
        for key in ['ergebnisliste', 'stellenangebote']:
            result = parse_search({key: [ROW, None, {'titel': 'missing reference'}], 'maxErgebnisse': 10})
            self.assertEqual(len(result['jobs']), 1)
            self.assertEqual(result['invalid_count'], 2)
            self.assertEqual(result['total'], 10)
            self.assertEqual(result['jobs'][0]['external_id'], '123-A-S')
        legacy = normalize_job({'refnr': 'legacy-1', 'titel': 'Legacy', 'arbeitgeber': 'Legacy AG',
                                'arbeitsort': {'ort': 'Mannheim', 'land': 'Deutschland', 'koordinaten': {'lat': '49.49', 'lon': '8.47'}}})
        self.assertEqual(legacy['locations'][0]['latitude'], 49.49)
        self.assertEqual(legacy['locations'][0]['country_code'], 'DE')

    def test_full_text_and_source_metadata_are_preserved(self):
        result = normalize_job({**ROW, '_checked_at': '2026-10-07T06:00:00Z', 'istPrivateArbeitsvermittlung': True,
                                'festgehalt': 55000, 'verguetungsangabe': 'JAHRESGEHALT',
                                'befristetBis': '2028-10-01', 'veroeffentlichungszeitraum': {'bis': '2026-11-01'}})
        self.assertEqual(result['description'], ROW['stellenangebotsBeschreibung'])
        self.assertEqual(result['company_source_id'], 'hash:company-hash')
        self.assertEqual(result['raw_metadata']['employer_type'], 'agency')
        self.assertEqual(result['raw_metadata']['publication_expires_at'], '2026-11-01')
        self.assertEqual(result['raw_metadata']['contract_end'], '2028-10-01')
        self.assertEqual(result['raw_metadata']['source_observed_at'], '2026-10-07T06:00:00Z')
        self.assertIn('55000', result['salary'])
        self.assertNotIn('EUR', result['salary'])

    def test_remote_percentage_is_explicit_and_office_country_is_not_remote_scope(self):
        hybrid = normalize_job({**ROW, 'homeofficemoeglich': True, 'homeofficetyp': 'NACH_VEREINBARUNG'})
        self.assertFalse(hybrid['is_remote'])
        self.assertEqual(hybrid['work_arrangement'], 'hybrid')
        remote = normalize_job({**ROW, 'homeofficemoeglich': True, 'homeofficetyp': 'ANGABE_IN_PROZENT', 'homeofficeprozent': 100})
        self.assertTrue(remote['is_remote'])
        self.assertEqual(remote['work_arrangement'], 'remote')
        self.assertEqual(remote['raw_metadata']['remote_country_codes'], [])
        self.assertIsNone(remote['raw_metadata']['remote_scope_source'])

    def test_malformed_coordinates_never_become_valid_locations(self):
        for latitude, longitude in [('bad', 8), (float('nan'), 8), (91, 8), (49, 181), (True, 8)]:
            result = normalize_job({**ROW, 'stellenlokationen': [{'adresse': {'ort': 'Heidelberg', 'land': 'DEUTSCHLAND'},
                                                                 'breite': latitude, 'laenge': longitude}]})
            self.assertIsNone(result['locations'][0]['latitude'])
            self.assertIsNone(result['locations'][0]['longitude'])


class ScriptedTransport:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.urls = []
    def _raw(self, url, headers):
        self.urls.append(url)
        return next(self.responses)


def ok(payload):
    return {'state': 'ok', 'status': 200, 'checked_at': '2026-10-07T06:00:00Z'}, json.dumps(payload).encode()


class RegionalAcquisitionTests(unittest.TestCase):
    def test_radius_uses_integer_kilometres_without_losing_the_outer_ring(self):
        for radius, expected in [(0, '0'), (35.0, '35'), (35.1, '36'), (200, '200'), (None, None)]:
            with self.subTest(radius=radius), tempfile.TemporaryDirectory() as directory:
                transport = ScriptedTransport([ok({'maxErgebnisse': 0})])
                result = acquire(Path(directory) / 'run', city='Heidelberg', radius_km=radius,
                                 terms=['Project'], client=RegionalClient(transport))
                query = parse_qs(urlsplit(transport.urls[0]).query)
                self.assertEqual(query.get('umkreis', [None])[0], expected)
                self.assertEqual(result['state'], 'complete_selected_search')
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            acquire(Path(directory) / 'run', city='Heidelberg', radius_km=200.1)

    def test_second_scan_rotates_detail_budget_and_never_promotes_summary_metadata(self):
        rows = [{**ROW, 'referenznummer': key, 'aenderungsdatum': '2026-12-01',
                 '_detail_state': 'ok', '_detail_attempt_at': 'invalid'} for key in ('a', 'b')]
        saved = {}
        for expected in ('a', 'b'):
            transport = ScriptedTransport([ok({'ergebnisliste': rows, 'maxErgebnisse': 2}),
                                           ok({**ROW, 'referenznummer': expected})])
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'capture'
                result = acquire(path, terms=['Project'], max_details=1, client=RegionalClient(transport),
                                 load_attempts=lambda refs: saved)
                jobs = json.loads((path / 'snapshot.json').read_text())['jobs']
            self.assertEqual(result['state'], 'partial')
            self.assertEqual(result['detail_count'], 1)
            for job in jobs:
                raw = job['raw_metadata']
                if job['external_id'] == expected:
                    self.assertEqual(raw['verified_change_date'], '2026-12-01')
                    saved[expected] = (raw['detail_attempt_at'], raw['detail_revision'], True)
                else:
                    self.assertNotIn('verified_change_date', raw)
                    self.assertNotIn('detail_attempt_at', raw)

    def test_fixed_host_and_path_reject_arbitrary_urls_without_transport(self):
        transport = ScriptedTransport([])
        client = RegionalClient(transport, max_requests=5, retries=0)
        for url in ['https://example.com/pc/v6/jobs', 'https://rest.arbeitsagentur.de/secret',
                    'http://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs',
                    'https://rest.arbeitsagentur.de:444/jobboerse/jobsuche-service/pc/v6/jobs']:
            with self.assertRaises(ValueError):
                client.request_json(url)
        self.assertEqual(transport.urls, [])

    def test_pagination_detail_failure_and_budget_produce_reusable_partial_snapshot(self):
        transport = ScriptedTransport([ok({'ergebnisliste': [ROW], 'maxErgebnisse': 2}),
                                       ok({'ergebnisliste': [{**ROW, 'referenznummer': '456-B-S'}], 'maxErgebnisse': 2}),
                                       ({'state': 'http_error', 'status': 503}, b'')])
        client = RegionalClient(transport, max_requests=3, retries=1)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / 'fresh'
            result = acquire(out, city='Heidelberg', radius_km=35, terms=['Project'], page_size=1,
                             max_pages=2, max_details=10, client=client)
            self.assertEqual(result['state'], 'partial')
            self.assertEqual(result['requests_used'], 3)
            self.assertEqual(len(json.loads((out/'snapshot.json').read_text())['jobs']), 2)
            self.assertEqual(len(result['searches']), 2)
            self.assertTrue(result['detail_errors'])
            self.assertEqual(parse_qs(urlsplit(transport.urls[1]).query)['page'], ['2'])
            with self.assertRaises(FileExistsError):
                acquire(out, city='Heidelberg', terms=['Project'], client=client)

    def test_retries_evict_cached_failure_and_identity_mismatch_is_not_merged(self):
        transport = ScriptedTransport([({'state': 'http_error', 'status': 503}, b''),
                                       ok({'ergebnisliste': [ROW], 'maxErgebnisse': 1}),
                                       ok({**ROW, 'referenznummer': 'different', 'stellenangebotsBeschreibung': 'wrong vacancy'})])
        client = RegionalClient(transport, max_requests=4, retries=1, retry_delay=0)
        with tempfile.TemporaryDirectory() as directory:
            result = acquire(Path(directory)/'run', city='Heidelberg', terms=['Project'], client=client)
            self.assertEqual(result['requests_used'], 3)
            self.assertEqual(result['detail_errors'][0]['state'], 'identity_mismatch')
            snapshot = json.loads((Path(directory)/'run'/'snapshot.json').read_text())
            self.assertEqual(snapshot['jobs'][0]['description'], ROW['stellenangebotsBeschreibung'])


if __name__ == '__main__':
    unittest.main()

class GoneReferenceTests(unittest.TestCase):
    def _gone(self, answers, refs=('a', 'b', 'c')):
        from hiring_scraper import regional
        asked = []

        class Client:
            def request_json(self, url):
                ref = next(ref for ref in ('control', *refs) if regional._detail_url(ref) == url)
                asked.append(ref)
                status = answers.get(ref, 200)
                return {'state': 'ok' if status == 200 else 'http_error', 'status': status}, None

        return regional.gone_references(refs, control='control', out=None, client=Client()), asked

    def test_only_not_found_answers_count(self):
        self.assertEqual(self._gone({'a': 404, 'c': 410})[0], ['a', 'c'])

    def test_a_failing_control_reference_proves_nothing(self):
        self.assertEqual(self._gone({'control': 404, 'a': 404}), ([], ['control']))

    def test_a_refusal_stops_the_check(self):
        self.assertEqual(self._gone({'a': 404, 'b': 429, 'c': 404}), (['a'], ['control', 'a', 'b']))


class RegionalCountryAndCaptureTests(unittest.TestCase):
    def test_observed_austrian_country_code_is_preserved(self):
        result = normalize_job({**ROW, 'stellenlokationen': [{'adresse': {'ort': 'Vienna', 'land': 'OESTERREICH'}}]})
        self.assertEqual(result['locations'][0]['country_code'], 'AT')

    def test_real_transport_retries_keep_two_immutable_captures(self):
        from hiring_scraper.http import Client
        with tempfile.TemporaryDirectory() as directory:
            transport = Client(Path(directory)/'http', delay=0, max_requests=3)
            client = RegionalClient(transport, max_requests=3, retries=1, retry_delay=0)
            with patch('hiring_scraper.http.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                 patch.object(transport, '_open_pinned_response', side_effect=[
                     (503, {'content-type': 'application/json'}, b'busy'),
                     (200, {'content-type': 'application/json'}, b'{"ergebnisliste": []}')]):
                record, data = client.request_json('https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs?was=Project')
            self.assertEqual(record['state'], 'ok')
            self.assertEqual(data['ergebnisliste'], [])
            captures = sorted((Path(directory)/'http').glob('attempt-*/*.json'))
            self.assertEqual(len(captures), 2)
            self.assertEqual(json.loads(captures[0].read_text())['status'], 503)
            self.assertEqual(json.loads(captures[1].read_text())['status'], 200)
            self.assertEqual(captures[0].with_suffix('.body').read_bytes(), b'busy')

class RegionalBoundsTests(unittest.TestCase):
    def test_detail_path_rejects_extra_segments(self):
        client = RegionalClient(ScriptedTransport([]), max_requests=1)
        with self.assertRaises(ValueError):
            client.request_json('https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails/a/../../other')

    def test_search_page_cap_marks_partial_even_without_http_errors(self):
        client = RegionalClient(ScriptedTransport([ok({'ergebnisliste': [ROW], 'maxErgebnisse': 999})]), max_requests=2, retries=0)
        with tempfile.TemporaryDirectory() as directory:
            result = acquire(Path(directory)/'run', city='Heidelberg', terms=['Project'], max_pages=1,
                             page_size=1, max_details=0, client=client)
        self.assertEqual(result['state'], 'partial')
        self.assertTrue(result['searches'][0]['truncated'])
        self.assertEqual(result['unique_summaries'], 1)

    def test_bot_challenge_stops_search_without_retrying_or_fetching_more_pages(self):
        transport = ScriptedTransport([
            ({'state': 'ok', 'status': 403, 'checked_at': '2026-10-07T06:00:00Z'},
             b'<html><title>Verify you are human</title></html>'),
            ok({'ergebnisliste': [ROW], 'maxErgebnisse': 1}),
        ])
        client = RegionalClient(transport, max_requests=5, retries=3, retry_delay=0)
        with tempfile.TemporaryDirectory() as directory:
            result = acquire(Path(directory) / 'run', city='Heidelberg', terms=['Project'],
                             client=client)
        self.assertEqual(result['stop_reason'], 'bot_challenge')
        self.assertEqual(result['requests_used'], 1)
        self.assertEqual(len(transport.urls), 1)

    def test_unknown_search_shape_is_partial_and_error_is_saved(self):
        client = RegionalClient(ScriptedTransport([ok({'unexpected': []})]), max_requests=2, retries=0)
        with tempfile.TemporaryDirectory() as directory:
            result = acquire(Path(directory)/'run', city='Heidelberg', terms=['Project'], client=client)
            snapshot = json.loads((Path(directory)/'run'/'snapshot.json').read_text())
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['searches'][0]['state'], 'invalid_response')
        self.assertEqual(snapshot['jobs'], [])


class RegionalProfileTermsTests(unittest.TestCase):
    def test_profile_roles_become_bounded_deduplicated_terms(self):
        from hiring_scraper.regional import DEFAULT_TERMS, profile_search_terms
        terms = profile_search_terms([['Data Engineer', ' data  engineer ', 'Analytics Lead'],
                                      None, 'Projektleiter', ['Analytics lead', 42]])
        self.assertEqual(terms, ('Data Engineer', 'Analytics Lead', 'Projektleiter'))
        self.assertEqual(profile_search_terms([], default=DEFAULT_TERMS), DEFAULT_TERMS)
        self.assertEqual(profile_search_terms([[' ', None]]), DEFAULT_TERMS)
        self.assertEqual(len(profile_search_terms([[f'Role {index}' for index in range(40)]])), 20)

    def test_feed_terms_prefer_configuration_then_profiles_then_defaults(self):
        from hiring_scraper.app import worker
        from hiring_scraper.regional import DEFAULT_TERMS
        directions = patch.object(worker, '_profile_directions', return_value=[])
        directions.start()
        self.addCleanup(directions.stop)
        with patch.object(worker, '_profile_role_lists', return_value=[['Data Engineer'], ['Analyst']]) as roles:
            self.assertEqual(worker._arbeitsagentur_terms({'terms': ['Fixed']}), ('Fixed',))
            roles.assert_not_called()
            self.assertEqual(worker._arbeitsagentur_terms({}), ('Data Engineer', 'Analyst'))
        with patch.object(worker, '_profile_role_lists', return_value=[]):
            self.assertEqual(worker._arbeitsagentur_terms({}), DEFAULT_TERMS)


class RegionalThrottleTests(unittest.TestCase):
    URL = 'https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs?was=Project'

    def test_short_retry_after_is_waited_out(self):
        sleeps = []
        transport = ScriptedTransport([({'state': 'http_error', 'status': 429, 'retry_after': '7'}, b''),
                                       ok({'ergebnisliste': []})])
        client = RegionalClient(transport, max_requests=5, retries=2, sleep=sleeps.append)
        record, payload = client.request_json(self.URL)
        self.assertEqual(record['state'], 'ok')
        self.assertEqual(payload, {'ergebnisliste': []})
        self.assertEqual(sleeps, [7.0])

    def test_long_retry_after_or_origin_backoff_stops_without_hammering(self):
        sleeps = []
        transport = ScriptedTransport([({'state': 'http_error', 'status': 429, 'retry_after': '120'}, b'')])
        client = RegionalClient(transport, max_requests=5, retries=2, sleep=sleeps.append)
        record, payload = client.request_json(self.URL)
        self.assertIsNone(payload)
        self.assertEqual(record['state'], 'throttled')
        self.assertEqual(record['retry_after_seconds'], 120.0)
        self.assertEqual((sleeps, len(transport.urls)), ([], 1))

    def test_pacer_refusal_spends_no_budget(self):
        transport = ScriptedTransport([({'state': 'origin_backoff', 'retry_after_seconds': 55.0}, b'')])
        client = RegionalClient(transport, max_requests=5, retries=2, sleep=lambda _s: None)
        record, _payload = client.request_json(self.URL)
        self.assertEqual(record['state'], 'throttled')
        self.assertEqual(client.used, 0)

    def test_real_client_origin_backoff_after_503_is_respected(self):
        from hiring_scraper.http import Client, OriginPacer
        sleeps = []
        with tempfile.TemporaryDirectory() as directory:
            transport = Client(Path(directory)/'http', delay=0, max_requests=3, origin_pacer=OriginPacer())
            client = RegionalClient(transport, max_requests=3, retries=2, sleep=sleeps.append)
            with patch('hiring_scraper.http.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]), \
                 patch.object(transport, '_open_pinned_response',
                              return_value=(503, {'content-type': 'application/json'}, b'busy')) as opened:
                record, payload = client.request_json(self.URL)
        self.assertIsNone(payload)
        self.assertEqual(record['state'], 'throttled')
        self.assertGreater(record['retry_after_seconds'], 30)
        self.assertEqual((opened.call_count, sleeps), (1, []))

    def test_throttled_search_stops_remaining_terms_and_keeps_summaries(self):
        transport = ScriptedTransport([ok({'ergebnisliste': [ROW], 'maxErgebnisse': 1}),
                                       ({'state': 'http_error', 'status': 429, 'retry_after': '600'}, b'')])
        client = RegionalClient(transport, max_requests=10, retries=1, sleep=lambda _s: None)
        with tempfile.TemporaryDirectory() as directory:
            result = acquire(Path(directory)/'run', terms=['One', 'Two', 'Three'], max_details=0, client=client)
            snapshot = json.loads((Path(directory)/'run'/'snapshot.json').read_text())
        self.assertEqual(result['state'], 'throttled')
        self.assertEqual(result['retry_after_seconds'], 600.0)
        self.assertEqual(len(transport.urls), 2)
        self.assertEqual(len(snapshot['jobs']), 1)
