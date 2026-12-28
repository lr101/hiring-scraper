import tempfile
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from hiring_scraper.http import Client, OriginPacer, RequestBudget

class HttpTests(unittest.TestCase):
    def test_capture_can_be_disabled_without_changing_response(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, delay=0, persist_captures=False)
            with patch('hiring_scraper.http._resolve_public_addresses', return_value=['8.8.8.8']), patch.object(client, '_open_pinned_response', return_value=(200, {}, b'hello')):
                metadata, body = client.get('https://example.com/jobs')
            self.assertEqual(body, b'hello')
            self.assertEqual(metadata['state'], 'ok')
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_origin_pacer_shares_minimum_spacing_across_client_instances(self):
        pacer=OriginPacer()
        origin=('https','jobs.example')
        with patch('hiring_scraper.http.time.monotonic',side_effect=[10.0,10.0,10.2,10.2]), \
                patch('hiring_scraper.http.time.sleep') as sleep:
            pacer.wait(origin,1.0)
            pacer.wait(origin,1.0)
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0],0.8)

    def test_origin_pacer_does_not_block_an_unrelated_origin_while_waiting(self):
        pacer=OriginPacer()
        slow_origin=('https','slow.example')
        ready_origin=('https','ready.example')
        pacer.last[slow_origin]=9.5
        pacer.last[ready_origin]=9.0
        sleep_entered=Event()
        release_sleep=Event()

        def controlled_sleep(delay):
            self.assertAlmostEqual(delay,0.5)
            sleep_entered.set()
            release_sleep.wait(2)

        with patch('hiring_scraper.http.time.monotonic',return_value=10.0), \
                patch('hiring_scraper.http.time.sleep',side_effect=controlled_sleep):
            with ThreadPoolExecutor(max_workers=2) as pool:
                slow=pool.submit(pacer.wait,slow_origin,1.0)
                self.assertTrue(sleep_entered.wait(1))
                ready=pool.submit(pacer.wait,ready_origin,1.0)
                try:
                    ready.result(timeout=0.25)
                finally:
                    release_sleep.set()
                slow.result(timeout=1)

    def test_shared_request_budget_caps_live_request_claims(self):
        budget=RequestBudget(2)
        self.assertTrue(budget.claim())
        self.assertTrue(budget.claim())
        self.assertFalse(budget.claim())
        self.assertEqual(budget.used,2)

    def test_published_ashby_api_does_not_depend_on_host_robots_endpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            client=Client(folder)
            with patch.object(client,'_raw',return_value=({'state':'ok','status':200},b'{"jobs":[]}')):
                meta,body=client.get_feed('https://api.ashbyhq.com/posting-api/job-board/DeepL')
            self.assertEqual(meta['state'],'ok')
            self.assertEqual(body,b'{"jobs":[]}')

    def test_feed_mode_cannot_fetch_arbitrary_or_write_endpoints(self):
        with tempfile.TemporaryDirectory() as folder:
            client=Client(folder)
            for url in ['https://example.org/private','https://api.ashbyhq.com/jobPosting.list',
                        'https://boards-api.greenhouse.io/v1/boards/a/jobs/123',
                        'https://boards-api.greenhouse.io.evil.example/v1/boards/a/jobs']:
                with self.subTest(url=url): self.assertEqual(client.get_feed(url)[0]['state'],'unsupported_api')

    def test_offline_cache_miss_does_not_attempt_a_live_request(self):
        with tempfile.TemporaryDirectory() as folder:
            client=Client(folder,offline_only=True)
            with patch('hiring_scraper.http.socket.getaddrinfo') as resolve:
                meta,body=client._raw('https://jobs.example/careers')
            resolve.assert_not_called()
            self.assertEqual(meta['state'],'cache_miss')
            self.assertEqual(body,b'')
            self.assertEqual(client.records,[])

    def test_feed_requests_allow_larger_bodies_than_plain_html_requests(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, delay=0, persist_captures=False)
            four_mb = b'x' * (4_000_000)
            with patch('hiring_scraper.http._resolve_public_addresses', return_value=['8.8.8.8']), \
                    patch.object(client, '_open_pinned_response', return_value=(200, {}, four_mb)) as open_resp:
                html_meta, _ = client.get('https://example.com/careers')
                self.assertEqual(html_meta['state'], 'body_too_large')
                feed_meta, feed_body = client.get_feed('https://api.ashbyhq.com/posting-api/job-board/DeepL')
                self.assertEqual(feed_meta['state'], 'ok')
                self.assertEqual(len(feed_body), 4_000_000)
                self.assertEqual(open_resp.call_args.kwargs.get('max_bytes'), Client.FEED_MAX_BODY_BYTES)
            over_feed_cap = b'x' * (Client.FEED_MAX_BODY_BYTES + 1)
            with patch('hiring_scraper.http._resolve_public_addresses', return_value=['8.8.8.8']), \
                    patch.object(client, '_open_pinned_response', return_value=(200, {}, over_feed_cap)):
                too_big_meta, _ = client.get_feed('https://api.ashbyhq.com/posting-api/job-board/HugeCo')
                self.assertEqual(too_big_meta['state'], 'body_too_large')

class PublicCrawlTests(unittest.TestCase):
    def test_follows_public_redirect_without_robots_request(self):
        records = {'https://example.org/': ({'status': 302, 'state': 'http_error', 'location': '/jobs'}, b''),
                   'https://example.org/jobs': ({'status': 200, 'state': 'ok'}, b'Jobs')}
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder)
            def request(url):
                self.assertIn(url, records)
                return records[url]
            with patch.object(client, '_raw', side_effect=request):
                meta, body = client.get('https://example.org/')
            self.assertEqual(body, b'Jobs')
            self.assertEqual(meta['final_url'], 'https://example.org/jobs')
            self.assertEqual(meta['access_mode'], 'public_http')

    def test_a_crawl_keeps_only_its_recent_bodies(self):
        pages = {f'https://example.org/{index}': b'x' * 2_900_000 for index in range(5)}
        pages['https://example.org/huge'] = b'y' * (Client.DEFAULT_MAX_BODY_BYTES + 1)

        def respond(url, addresses, headers=None, max_bytes=None):
            return 200, {'content-type': 'text/html'}, pages[url]

        client = Client('/nonexistent', delay=0, persist_captures=False)
        with patch('hiring_scraper.http._resolve_public_addresses', return_value=['93.184.216.34']), \
                patch.object(client, '_open_pinned_response', side_effect=respond):
            for url in pages:
                client.get(url)
            meta, body = client.get('https://example.org/huge')
        self.assertEqual((meta['state'], body), ('body_too_large', b''))
        self.assertLessEqual(sum(len(body) for _, body in client.cache.values()), Client.MAX_CACHE_BYTES)
        self.assertIn('https://example.org/4', client.cache)
        self.assertNotIn('https://example.org/0', client.cache)

    def test_private_destination_rejection_remains_active(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, delay=0)
            with patch('hiring_scraper.http.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('127.0.0.1', 80))]):
                meta, body = client.get('http://localhost/private')
            self.assertEqual(meta['state'], 'network_error')
            self.assertIn('Non-public', meta['error'])
            self.assertEqual(body, b'')

    def test_dns_result_is_pinned_and_the_connected_peer_is_verified(self):
        from hiring_scraper.http import _connect_public, _resolve_public_addresses

        class FakeSocket:
            def __init__(self, *args):
                self.args = args
                self.connected_to = None
                self.closed = False
            def settimeout(self, value):
                self.timeout = value
            def connect(self, address):
                self.connected_to = address
            def getpeername(self):
                return ('8.8.8.8', 443)
            def close(self):
                self.closed = True

        with patch('hiring_scraper.http.socket.getaddrinfo',
                   side_effect=[[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                                  '', ('8.8.8.8', 443))], AssertionError('DNS was resolved twice')]) as resolve, \
                patch('hiring_scraper.http.socket.socket', side_effect=FakeSocket) as create_socket:
            addresses = _resolve_public_addresses('jobs.example', 443)
            connection = _connect_public(addresses, 4)

        resolve.assert_called_once_with('jobs.example', 443, type=socket.SOCK_STREAM)
        create_socket.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        self.assertEqual(connection.connected_to, ('8.8.8.8', 443))

    def test_pinned_transport_rejects_a_peer_that_differs_from_the_validated_address(self):
        from hiring_scraper.http import _connect_public

        class ReboundSocket:
            def settimeout(self, _value):
                pass
            def connect(self, _address):
                pass
            def getpeername(self):
                return ('10.0.0.5', 443)
            def close(self):
                pass

        addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                      ('8.8.8.8', 443), '8.8.8.8')]
        with patch('hiring_scraper.http.socket.socket', return_value=ReboundSocket()):
            with self.assertRaisesRegex(OSError, 'peer did not match'):
                _connect_public(addresses, 4)

    def test_client_passes_only_resolved_numeric_targets_to_transport(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, delay=0)
            with patch('hiring_scraper.http.socket.getaddrinfo',
                       return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                                      '', ('1.1.1.1', 443))]) as resolve, \
                    patch.object(client, '_open_pinned_response',
                                 return_value=(200, {'content-type': 'text/html'}, b'ok')) as open_response:
                metadata, body = client._raw('https://jobs.example/careers')

        self.assertEqual(metadata['state'], 'ok')
        self.assertEqual(body, b'ok')
        resolve.assert_called_once()
        self.assertEqual(open_response.call_args.args[1][0][3], ('1.1.1.1', 443))

    def test_retry_after_pauses_other_clients_on_same_origin_only(self):
        pacer = OriginPacer()
        with tempfile.TemporaryDirectory() as folder:
            first = Client(folder+'/one', origin_pacer=pacer, delay=0)
            second = Client(folder+'/two', origin_pacer=pacer, delay=0)
            with patch('hiring_scraper.http.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('8.8.8.8', 443))]), patch.object(first, '_open_pinned_response', return_value=(429, {'retry-after': '120'}, b'Busy')), patch('hiring_scraper.http.time.monotonic', return_value=10.0):
                self.assertEqual(first._raw('https://example.org/jobs')[0]['status'], 429)
                meta, body = second._raw('https://example.org/another')
                self.assertEqual(meta['state'], 'origin_backoff')
                self.assertEqual(meta['retry_after_seconds'], 120)
                self.assertEqual(body, b'')
                self.assertIsNone(pacer.backoff_remaining(('https', 'other.example')))

    def test_pacer_forgets_idle_origins_but_keeps_active_backoff(self):
        pacer = OriginPacer()
        clock = [1000.0]
        with patch('hiring_scraper.http.time.monotonic', side_effect=lambda: clock[0]), \
                patch('hiring_scraper.http.time.sleep'):
            for index in range(pacer.PRUNE_EVERY - 1):
                pacer.wait(('https', f'site{index}.example'), 0)
            pacer.defer(('https', 'busy.example'), '3600')
            pacer.wait(('https', 'fresh.example'), 0)
            self.assertEqual(len(pacer._origin_locks), pacer.PRUNE_EVERY)
            clock[0] += pacer.PRUNE_IDLE_SECONDS + 1
            for _ in range(pacer.PRUNE_EVERY):
                pacer.wait(('https', 'fresh.example'), 0)
            self.assertEqual(set(pacer._origin_locks), {('https', 'fresh.example')})
            self.assertEqual(set(pacer.last), {('https', 'fresh.example')})
            self.assertIsNotNone(pacer.backoff_remaining(('https', 'busy.example')))

    def test_queued_origin_request_observes_cooldown_set_while_waiting(self):
        network_started, release_network = Event(), Event()
        queued, release_queue = Event(), Event()
        pacer = OriginPacer()
        def open_response(*args, **kwargs):
            network_started.set()
            release_network.wait(2)
            return 429, {'retry-after': '120'}, b'Busy'
        def sleep(delay):
            queued.set()
            release_queue.wait(2)
        with tempfile.TemporaryDirectory() as folder:
            first = Client(folder+'/first', origin_pacer=pacer, delay=1)
            second = Client(folder+'/second', origin_pacer=pacer, delay=1)
            with patch('hiring_scraper.http.time.monotonic',return_value=10.0), patch('hiring_scraper.http.time.sleep',side_effect=sleep), patch('hiring_scraper.http.socket.getaddrinfo',return_value=[(2,1,6,'',('8.8.8.8',443))]), patch.object(first,'_open_pinned_response',side_effect=lambda *args, **kwargs: open_response()), patch.object(second,'_open_pinned_response',side_effect=AssertionError('Request sent during cooldown')):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    a=pool.submit(first._raw,'https://example.org/a')
                    self.assertTrue(network_started.wait(1))
                    b=pool.submit(second._raw,'https://example.org/b')
                    try:
                        self.assertTrue(queued.wait(1))
                        release_network.set()
                        self.assertEqual(a.result(timeout=1)[0]['status'],429)
                        release_queue.set()
                        self.assertEqual(b.result(timeout=1)[0]['state'],'origin_backoff')
                    finally:
                        release_network.set();release_queue.set()


class HttpEfficiencyTests(unittest.TestCase):
    def test_gzip_and_deflate_responses_are_decompressed_and_zip_bombs_are_bounded(self):
        import gzip
        import io
        import zlib
        from hiring_scraper.http import _read_bounded_body

        class FakeResponse:
            def __init__(self, payload: bytes):
                self._buf = io.BytesIO(payload)
            def read(self, n=-1):
                return self._buf.read(n)

        plain = b'<html><body>' + b'Software Engineer (m/w/d) Karlsruhe ' * 500 + b'</body></html>'
        gz = gzip.compress(plain)
        self.assertLess(len(gz) * 10, len(plain))
        body, ok = _read_bounded_body(FakeResponse(gz), 'gzip', 100_000)
        self.assertTrue(ok)
        self.assertEqual(body, plain)

        deflated = zlib.compress(plain)
        body, ok = _read_bounded_body(FakeResponse(deflated), 'deflate', 100_000)
        self.assertTrue(ok)
        self.assertEqual(body, plain)

        raw_deflated = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_payload = raw_deflated.compress(plain) + raw_deflated.flush()
        body, ok = _read_bounded_body(FakeResponse(raw_payload), 'deflate', 100_000)
        self.assertTrue(ok)
        self.assertEqual(body, plain)

        bomb = gzip.compress(b'A' * 500_000)
        self.assertLess(len(bomb), 5_000)
        body, ok = _read_bounded_body(FakeResponse(bomb), 'gzip', 4096)
        self.assertFalse(ok)
        self.assertEqual(len(body), 4097)

    def test_https_connections_share_ssl_context_and_client_caches_dns_per_instance(self):
        from hiring_scraper.http import _PinnedHTTPSConnection, _shared_ssl_context

        addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ('8.8.8.8', 443), '8.8.8.8')]
        first_conn = _PinnedHTTPSConnection('jobs.example', 443, addresses, 5)
        second_conn = _PinnedHTTPSConnection('jobs.example', 443, addresses, 5)
        self.assertIs(first_conn._context, _shared_ssl_context())
        self.assertIs(first_conn._context, second_conn._context)

        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, delay=0, persist_captures=False)
            with patch('hiring_scraper.http.socket.getaddrinfo',
                       return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                                      '', ('1.1.1.1', 443))]) as resolve, \
                    patch.object(client, '_open_pinned_response',
                                 return_value=(200, {'content-type': 'text/html'}, b'ok')):
                client.get('https://jobs.example/one')
                client.get('https://jobs.example/two')
            resolve.assert_called_once()

    def test_keepalive_connection_is_reused_and_stale_socket_retries_once(self):
        import http.client

        class FakeResponse:
            def __init__(self, payload: bytes, *, will_close: bool = False):
                self._payload = payload
                self.status = 200
                self.will_close = will_close
            def getheaders(self):
                return [('Content-Type', 'text/html')]
            def read(self, n=-1):
                return self._payload[:n] if n >= 0 else self._payload

        created = []

        class FakeConn:
            def __init__(self, host, port, addresses, timeout):
                self.sock = object()
                self.requests = 0
                self.closed = False
                self.fail_next = False
                created.append(self)
            def request(self, method, path, headers=None):
                self.requests += 1
                if self.fail_next:
                    self.fail_next = False
                    raise http.client.RemoteDisconnected('stale keep-alive')
            def getresponse(self):
                return FakeResponse(b'ok')
            def close(self):
                self.closed = True
                self.sock = None

        addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ('8.8.8.8', 443), '8.8.8.8')]
        with tempfile.TemporaryDirectory() as folder:
            client = Client(folder, delay=0, persist_captures=False)
            with patch('hiring_scraper.http._PinnedHTTPSConnection', FakeConn):
                status1, _, body1 = client._open_pinned_response('https://jobs.example/a', addresses)
                status2, _, body2 = client._open_pinned_response('https://jobs.example/b', addresses)
                self.assertEqual((status1, body1, status2, body2), (200, b'ok', 200, b'ok'))
                self.assertEqual(len(created), 1)
                self.assertEqual(created[0].requests, 2)
                created[0].fail_next = True
                status3, _, body3 = client._open_pinned_response('https://jobs.example/c', addresses)
                self.assertEqual((status3, body3), (200, b'ok'))
                self.assertEqual(len(created), 2)
                self.assertTrue(created[0].closed)
            client.close()
            self.assertTrue(created[1].closed)
