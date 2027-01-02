import hashlib
import ipaddress
import json
import re
import http.client
import socket
import ssl
import time
import zlib
from collections import OrderedDict
from threading import Lock
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler
from hiring_scraper.challenges import is_bot_challenge

UA = 'HiringDiscoveryResearch/0.2 (career discovery feasibility study)'

_SSL_CONTEXT_LOCK = Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None
_DECOMPRESS_CHUNK_BYTES = 32_768
_DNS_CACHE_TTL_SECONDS = 60.0
_DNS_CACHE_MAX_ENTRIES = 256
_KEEPALIVE_POOL_MAX = 4

_FEED_TOKEN = r'[A-Za-z0-9][A-Za-z0-9_.-]*'
_GREENHOUSE_PATH_RE = re.compile(r'/v1/boards/' + _FEED_TOKEN + r'/jobs')
_LEVER_PATH_RE = re.compile(r'/v0/postings/' + _FEED_TOKEN)
_ASHBY_PATH_RE = re.compile(r'/posting-api/job-board/' + _FEED_TOKEN)
_PERSONIO_HOST_RE = re.compile(r'[\w-]+\.jobs\.personio\.(?:de|com)')
_SMARTRECRUITERS_PATH_RE = re.compile(r'/v1/companies/[A-Za-z0-9][A-Za-z0-9_-]{0,127}/postings')
_ARBEITNOW_QUERY_RE = re.compile(r'page=[1-9][0-9]?')
_SHARED_SERVICES = ('myworkdayjobs.com', 'onlyfy.jobs', 'career.softgarden.de')
SITE_FEED_PATHS = frozenset({'/jobs.feed.json', '/sitemal.xml'})
_SMARTRECRUITERS_OFFSET_RE = re.compile(r'0|[1-9][0-9]{0,7}')


def _shared_ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


def _read_bounded_body(response: http.client.HTTPResponse, content_encoding: str, body_limit: int) -> tuple[bytes, bool]:
    encoding = (content_encoding or '').split(',', 1)[0].strip().lower()
    if encoding not in {'gzip', 'x-gzip', 'deflate'}:
        body = response.read(body_limit + 1)
        return body, len(body) <= body_limit

    limit_plus_one = body_limit + 1
    wbits = (16 + zlib.MAX_WBITS) if encoding in {'gzip', 'x-gzip'} else zlib.MAX_WBITS
    decompressor = zlib.decompressobj(wbits)
    out = bytearray()
    compressed_read = 0
    first_chunk = True
    while True:
        remaining_wire = limit_plus_one - compressed_read
        if remaining_wire <= 0:
            return bytes(out) if len(out) > body_limit else b'x' * limit_plus_one, False
        chunk = response.read(min(_DECOMPRESS_CHUNK_BYTES, remaining_wire))
        if not chunk:
            break
        compressed_read += len(chunk)
        remaining_out = limit_plus_one - len(out)
        try:
            piece = decompressor.decompress(chunk, remaining_out)
        except zlib.error:
            if first_chunk and encoding == 'deflate':
                decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                try:
                    piece = decompressor.decompress(chunk, remaining_out)
                except zlib.error as error:
                    raise ValueError('Invalid compressed HTTP response') from error
            else:
                raise ValueError('Invalid compressed HTTP response')
        first_chunk = False
        out.extend(piece)
        if len(out) > body_limit or decompressor.unconsumed_tail:
            return bytes(out[:limit_plus_one]), False
    remaining_out = limit_plus_one - len(out)
    try:
        tail = decompressor.flush(remaining_out)
    except zlib.error as error:
        raise ValueError('Invalid compressed HTTP response') from error
    out.extend(tail)
    if len(out) > body_limit:
        return bytes(out[:limit_plus_one]), False
    return bytes(out), True


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_CAPTURED_RESPONSE_HEADERS = {
    'access-control-allow-credentials', 'access-control-allow-headers',
    'access-control-allow-methods', 'access-control-allow-origin', 'cache-control',
    'cf-mitigated', 'content-encoding', 'content-language', 'content-type',
    'etag', 'expires', 'last-modified', 'location', 'retry-after', 'vary',
}


def _resolve_public_addresses(host: str, port: int) -> list[tuple[int, int, int, tuple, str]]:
    if '%' in host:
        raise ValueError('Scoped IP destinations are not accepted')
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        results = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    else:
        if not literal.is_global:
            raise ValueError('Non-public destination rejected')
        family = socket.AF_INET if literal.version == 4 else socket.AF_INET6
        sockaddr = (str(literal), port) if family == socket.AF_INET else (str(literal), port, 0, 0)
        results = [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', sockaddr)]

    addresses = []
    seen = set()
    for family, socktype, proto, _canonname, sockaddr in results:
        address = ipaddress.ip_address(str(sockaddr[0]).split('%', 1)[0])
        if not address.is_global:
            raise ValueError('Non-public destination rejected')
        key = (family, socktype, proto, tuple(sockaddr), str(address))
        if key not in seen:
            seen.add(key)
            addresses.append(key)
    if not addresses:
        raise ValueError('No public destination addresses were returned')
    return addresses


def _connect_public(addresses: list[tuple[int, int, int, tuple, str]], timeout: float,
                    source_address=None) -> socket.socket:
    failures = []
    for family, socktype, proto, sockaddr, expected_ip in addresses:
        connection = socket.socket(family, socktype, proto)
        try:
            connection.settimeout(timeout)
            if source_address is not None:
                connection.bind(source_address)
            connection.connect(sockaddr)
            peer = ipaddress.ip_address(str(connection.getpeername()[0]).split('%', 1)[0])
            if peer != ipaddress.ip_address(expected_ip) or not peer.is_global:
                raise OSError('Connected peer did not match the validated public address')
            return connection
        except OSError as error:
            failures.append(error)
            connection.close()
    if failures:
        raise failures[-1]
    raise OSError('No public destination addresses were available')


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port, addresses, timeout):
        super().__init__(host, port=port, timeout=timeout)
        self._addresses = addresses

    def connect(self):
        self.sock = _connect_public(self._addresses, self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, addresses, timeout):
        super().__init__(host, port=port, timeout=timeout, context=_shared_ssl_context())
        self._addresses = addresses

    def connect(self):
        sock = _connect_public(self._addresses, self.timeout, self.source_address)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def pacing_origin(url: str) -> tuple[str, str]:
    """The origin whose pace and Retry-After a request shares; hosted boards of one vendor share one service."""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    return parts.scheme, next((suffix for suffix in _SHARED_SERVICES if host.endswith('.' + suffix)), host)


class OriginPacer:
    PRUNE_EVERY = 1024
    PRUNE_IDLE_SECONDS = 600.0

    def __init__(self):
        self.last: dict[tuple[str, str], float] = {}
        self._locks_guard = Lock()
        self._backoff = {}
        self._origin_locks: dict[tuple[str, str], Lock] = {}
        self._since_prune = 0

    def _prune(self, now: float) -> None:
        for origin in [origin for origin, until in self._backoff.items() if until <= now]:
            del self._backoff[origin]
        for origin, lock in list(self._origin_locks.items()):
            if (origin not in self._backoff and not lock.locked() and
                    now - self.last.get(origin, 0.0) > self.PRUNE_IDLE_SECONDS):
                del self._origin_locks[origin]
                self.last.pop(origin, None)

    def wait(self, origin: tuple[str, str], delay: float) -> None:
        with self._locks_guard:
            self._since_prune += 1
            if self._since_prune >= self.PRUNE_EVERY:
                self._since_prune = 0
                self._prune(time.monotonic())
        while True:
            with self._locks_guard:
                origin_lock = self._origin_locks.setdefault(origin, Lock())
            origin_lock.acquire()
            with self._locks_guard:
                current = self._origin_locks.get(origin) is origin_lock
            if current:
                break
            origin_lock.release()
        try:
            remaining = self.backoff_remaining(origin)
            if remaining is not None:
                return remaining
            now = time.monotonic()
            wait = delay - (now - self.last.get(origin, 0.0))
            if wait > 0:
                time.sleep(wait)
            remaining = self.backoff_remaining(origin)
            if remaining is not None:
                return remaining
            self.last[origin] = time.monotonic()
        finally:
            origin_lock.release()

    def defer(self, origin, retry_after=None):
        seconds = 60.0
        if retry_after:
            try:
                seconds = max(1.0, float(retry_after))
            except (ValueError, TypeError):
                try:
                    moment = parsedate_to_datetime(retry_after)
                    if moment.tzinfo is None:
                        moment = moment.replace(tzinfo=timezone.utc)
                    seconds = max(1.0, (moment - datetime.now(timezone.utc)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    pass
        if seconds != seconds or seconds == float('inf'):
            seconds = 60.0
        with self._locks_guard:
            self._backoff[origin] = max(self._backoff.get(origin, 0), time.monotonic() + seconds)

    def backoff_remaining(self, origin):
        with self._locks_guard:
            until = self._backoff.get(origin)
            if until is None:
                return None
            remaining = until - time.monotonic()
        return remaining if remaining > 0 else None


class RequestBudget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self.lock = Lock()

    def claim(self) -> bool:
        with self.lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True

class Client:
    def __init__(self, out, timeout=12, delay=1.0, max_requests=300, cache_from=None, user_agent=UA,
                 origin_pacer: OriginPacer | None = None, request_budget: RequestBudget | None = None,
                 offline_only=False, persist_captures=True):
        self.out = Path(out)
        self.persist_captures = persist_captures
        if persist_captures:
            self.out.mkdir(parents=True, exist_ok=True)
        self.timeout, self.delay, self.max_requests = timeout, delay, max_requests
        self.user_agent = user_agent
        self.origin_pacer = origin_pacer
        self.request_budget = request_budget
        self.offline_only = offline_only
        self.cache, self.last, self.records = {}, {}, []
        self.used = set()
        self._fetched: dict[str, int] = {}
        self._fetched_bytes = 0
        self._dns_cache: OrderedDict[tuple[str, int], tuple[float, list]] = OrderedDict()
        self._connections: OrderedDict[tuple, http.client.HTTPConnection] = OrderedDict()
        if cache_from:
            for path in Path(cache_from).glob('*.json'):
                record = json.loads(path.read_text())
                body = path.with_suffix('.body').read_bytes()
                if hashlib.sha256(body).hexdigest() != record['sha256']:
                    raise ValueError('Corrupt cache capture: '+str(path))
                self.cache[record['url']] = ({**record,'reused_from':str(path)},body)

    DEFAULT_MAX_BODY_BYTES = 3_000_000
    MAX_CACHE_BYTES = 8_000_000
    FEED_MAX_BODY_BYTES = 15_000_000

    def close(self) -> None:
        while self._connections:
            _, connection = self._connections.popitem(last=False)
            try:
                connection.close()
            except OSError:
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _resolve_addresses(self, host: str, port: int) -> list[tuple[int, int, int, tuple, str]]:
        key = (host.lower(), port)
        now = time.monotonic()
        cached = self._dns_cache.get(key)
        if cached is not None and now - cached[0] < _DNS_CACHE_TTL_SECONDS:
            self._dns_cache.move_to_end(key)
            return cached[1]
        addresses = _resolve_public_addresses(host, port)
        self._dns_cache[key] = (now, addresses)
        self._dns_cache.move_to_end(key)
        while len(self._dns_cache) > _DNS_CACHE_MAX_ENTRIES:
            self._dns_cache.popitem(last=False)
        return addresses

    def _open_pinned_response(self, url, addresses, request_headers=None, max_bytes=None, payload=None):
        body_limit = self.DEFAULT_MAX_BODY_BYTES if max_bytes is None else max(1, int(max_bytes))
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        connection_type = _PinnedHTTPSConnection if parts.scheme == 'https' else _PinnedHTTPConnection
        path = parts.path or '/'
        if parts.query:
            path += '?' + parts.query
        headers = {
            'Host': parts.netloc,
            'User-Agent': self.user_agent,
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
        }
        headers.update(request_headers or {})
        headers['Host'] = parts.netloc
        pool_key = (parts.scheme, parts.hostname, port, tuple(addresses))

        for attempt in range(2):
            reused = False
            connection = self._connections.pop(pool_key, None)
            if connection is not None and connection.sock is not None:
                reused = True
            else:
                if connection is not None:
                    connection.close()
                connection = connection_type(parts.hostname, port, addresses, self.timeout)
            keep_alive = False
            try:
                if payload is None:
                    connection.request('GET', path, headers=headers)
                else:
                    connection.request('POST', path, body=payload, headers=headers)
                response = connection.getresponse()
                response_headers = {}
                for name, value in response.getheaders():
                    key = name.casefold()
                    if key in _CAPTURED_RESPONSE_HEADERS:
                        response_headers[key] = value
                body, fully_read = _read_bounded_body(
                    response, response_headers.get('content-encoding', ''), body_limit,
                )
                keep_alive = fully_read and not response.will_close and connection.sock is not None
                return response.status, response_headers, body
            except (OSError, http.client.HTTPException):
                connection.close()
                if reused and attempt == 0:
                    continue
                raise
            finally:
                if keep_alive:
                    self._connections[pool_key] = connection
                    self._connections.move_to_end(pool_key)
                    while len(self._connections) > _KEEPALIVE_POOL_MAX:
                        _, evicted = self._connections.popitem(last=False)
                        try:
                            evicted.close()
                        except OSError:
                            pass
                else:
                    try:
                        connection.close()
                    except OSError:
                        pass

    def _raw(self, url, request_headers=None, *, max_bytes=None, payload: bytes | None = None):
        body_limit = self.DEFAULT_MAX_BODY_BYTES if max_bytes is None else max(1, int(max_bytes))
        cache_key = url if payload is None else f'{url}#{hashlib.sha256(payload).hexdigest()}'
        if cache_key in self.cache:
            record, body = self.cache[cache_key]
            if cache_key not in self.used:
                self.used.add(cache_key)
                self.records.append(record)
                key = record['capture']
                if self.persist_captures:
                    (self.out/(key+'.body')).write_bytes(body)
                    (self.out/(key+'.json')).write_text(json.dumps(record,indent=2)+'\n')
            return record, body
        if self.offline_only:
            return {'url': url, 'state': 'cache_miss'}, b''
        origin = pacing_origin(url)
        remaining = self.origin_pacer.backoff_remaining(origin) if self.origin_pacer is not None else None
        if remaining is not None:
            return {'url':url, 'state':'origin_backoff', 'retry_after_seconds':remaining}, b''
        record = {'url':url, 'checked_at':datetime.now(timezone.utc).isoformat(), 'user_agent':self.user_agent}
        body = b''
        start = time.monotonic()
        try:
            if len(self.records) >= self.max_requests:
                return {'url':url, 'state':'request_budget_exhausted'}, body
            p = urlsplit(url)
            if p.scheme not in {'https','http'} or not p.hostname or p.username or p.password:
                raise ValueError('Only public HTTP(S) URLs without credentials are accepted')
            if self.request_budget is not None and not self.request_budget.claim():
                return {'url':url,'state':'request_budget_exhausted'}, body
            addresses = self._resolve_addresses(p.hostname, p.port or (443 if p.scheme=='https' else 80))
            origin = pacing_origin(url)
            if self.origin_pacer is not None:
                remaining = self.origin_pacer.wait(origin,self.delay)
                if remaining is not None:
                    return {'url':url, 'state':'origin_backoff', 'retry_after_seconds':remaining}, b''
            else:
                time.sleep(max(0, self.last.get(origin,0)+self.delay-time.monotonic()))
            headers = dict(request_headers or {})
            options = {}
            if max_bytes is not None:
                options['max_bytes'] = body_limit
            if payload is not None:
                options['payload'] = payload
            status, response_headers, body = self._open_pinned_response(url, addresses, headers, **options)
            record.update(status=status, content_type=response_headers.get('content-type',''),
                          etag=response_headers.get('etag'), last_modified=response_headers.get('last-modified'),
                          cf_mitigated=response_headers.get('cf-mitigated'),
                          retry_after=response_headers.get('retry-after'),
                          location=response_headers.get('location'), headers=response_headers,
                          bytes=len(body),
                          state='not_modified' if status==304 else
                                'body_too_large' if len(body)>body_limit else
                                'ok' if status==200 else 'http_error')
            if self.origin_pacer is not None and status in {429, 503}:
                self.origin_pacer.defer(origin, record.get('retry_after'))
            if self.origin_pacer is None:
                self.last[origin] = time.monotonic()
        except (OSError, ValueError, http.client.HTTPException) as error:
            record.update(state='network_error', error=str(error))
        if record.get('state') == 'body_too_large':
            body = b''
        record.update(elapsed_seconds=round(time.monotonic()-start,3), sha256=hashlib.sha256(body).hexdigest())
        key = hashlib.sha256(cache_key.encode()).hexdigest()[:20]
        record['capture'] = key
        if self.persist_captures:
            (self.out/(key+'.body')).write_bytes(body)
            (self.out/(key+'.json')).write_text(json.dumps(record,indent=2)+'\n')
        self.records.append(record)
        self.used.add(cache_key)
        self.cache[cache_key] = (record,body)
        self._remember_fetched(cache_key, len(body))
        return record,body

    def _remember_fetched(self, url: str, size: int) -> None:
        self._fetched_bytes += size - self._fetched.pop(url, 0)
        self._fetched[url] = size
        while self._fetched_bytes > self.MAX_CACHE_BYTES and len(self._fetched) > 1:
            oldest = next(iter(self._fetched))
            self._fetched_bytes -= self._fetched.pop(oldest)
            self.cache.pop(oldest, None)

    def get(self, url):
        chain=[]
        for _ in range(6):
            record,body=self._raw(url)
            chain.append(url)
            if is_bot_challenge(body, record.get('cf_mitigated')):
                return {**record, 'state': 'bot_challenge',
                        'error': 'The source returned a bot or CAPTCHA challenge.',
                        'final_url': url, 'redirect_chain': chain}, body
            if record.get('status') in {301,302,303,307,308} and record.get('location'):
                url=urljoin(url,record['location'])
                continue
            return {**record,'final_url':url,'redirect_chain':chain,
                    'access_mode':'public_http'},body
        return {'url':url,'state':'redirect_limit','redirect_chain':chain},b''

    def get_feed(self, url, conditional_headers=None):
        p = urlsplit(url)
        host = p.hostname or ''
        from .ats import _recruitee_host
        from .germantechjobs import FEED_MAX_BODY_BYTES as GERMANTECHJOBS_MAX_BODY_BYTES, FEED_URL as GERMANTECHJOBS_FEED_URL
        from .workday import is_detail_url
        smartrecruiters_public = False
        smartrecruiters_route = (host == 'api.smartrecruiters.com'
                                 and _SMARTRECRUITERS_PATH_RE.fullmatch(p.path)
                                 and not p.fragment)
        if smartrecruiters_route:
            try:
                pairs = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True)
                query = dict(pairs)
                smartrecruiters_public = (
                    len(query) == len(pairs) and set(query) == {'limit', 'offset', 'destination'}
                    and query.get('limit') == '100' and query.get('destination') == 'PUBLIC'
                    and _SMARTRECRUITERS_OFFSET_RE.fullmatch(query.get('offset', '')) is not None
                )
            except ValueError:
                smartrecruiters_public = False
        allowed = (
            host == 'boards-api.greenhouse.io' and _GREENHOUSE_PATH_RE.fullmatch(p.path) or
            host in {'api.lever.co','api.eu.lever.co'} and _LEVER_PATH_RE.fullmatch(p.path) or
            host == 'api.ashbyhq.com' and _ASHBY_PATH_RE.fullmatch(p.path) or
            _PERSONIO_HOST_RE.fullmatch(host) and p.path == '/xml' or
            _recruitee_host(host) and p.path == '/api/feeds/offers.xml' and not p.query and not p.fragment or
            is_detail_url(url) or
            url == GERMANTECHJOBS_FEED_URL or
            host == 'www.arbeitnow.com' and p.path == '/api/job-board-api' and
            _ARBEITNOW_QUERY_RE.fullmatch(p.query) and not p.fragment or
            smartrecruiters_public
        )
        if p.scheme != 'https' or p.username or p.password or p.port not in (None,443) or not allowed:
            return {'url':url,'state':'unsupported_api'},b''
        body_limit = GERMANTECHJOBS_MAX_BODY_BYTES if url == GERMANTECHJOBS_FEED_URL else self.FEED_MAX_BODY_BYTES
        record, body = self._raw(url, conditional_headers, max_bytes=body_limit)
        if is_bot_challenge(body, record.get('cf_mitigated')):
            return {**record, 'state': 'bot_challenge',
                    'error': 'The source returned a bot or CAPTCHA challenge.',
                    'final_url': url}, body
        return {**record,'final_url':url,'access_mode':'documented_public_feed'}, body

    def get_site_feed(self, url, conditional_headers=None):
        """Read the public feed a career site serves at a well-known path, following moves to another host."""
        chain, path = [], urlsplit(url).path
        for _ in range(4):
            p = urlsplit(url)
            if (path not in SITE_FEED_PATHS or p.path != path or p.scheme != 'https' or p.query or p.fragment
                    or p.username or p.password or p.port not in (None, 443)):
                return {'url': url, 'state': 'unsupported_api', 'redirect_chain': chain}, b''
            record, body = self._raw(url, conditional_headers, max_bytes=self.FEED_MAX_BODY_BYTES)
            chain.append(url)
            if is_bot_challenge(body, record.get('cf_mitigated')):
                return {**record, 'state': 'bot_challenge',
                        'error': 'The source returned a bot or CAPTCHA challenge.',
                        'final_url': url, 'redirect_chain': chain}, body
            if record.get('status') in {301, 302, 303, 307, 308} and record.get('location'):
                url = urljoin(url, record['location'])
                continue
            return {**record, 'final_url': url, 'redirect_chain': chain, 'access_mode': 'public_site_feed'}, body
        return {'url': url, 'state': 'redirect_limit', 'redirect_chain': chain}, b''

    def post_feed(self, url, payload):
        from .workday import board_from_feed, is_search_payload

        if board_from_feed(url) is None or not is_search_payload(payload):
            return {'url': url, 'state': 'unsupported_api'}, b''
        record, body = self._raw(url, {'Accept': 'application/json', 'Content-Type': 'application/json'},
                                 max_bytes=self.FEED_MAX_BODY_BYTES, payload=json.dumps(payload).encode())
        if is_bot_challenge(body, record.get('cf_mitigated')):
            return {**record, 'state': 'bot_challenge',
                    'error': 'The source returned a bot or CAPTCHA challenge.', 'final_url': url}, body
        return {**record, 'final_url': url, 'access_mode': 'public_job_search'}, body
