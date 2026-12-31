"""Reader for public onlyfy career pages, whose job data is embedded in each server-rendered page."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .description import description_text

HOST_RE = re.compile(r'([a-z0-9][a-z0-9-]*)\.onlyfy\.jobs', re.I)
_NON_TENANTS = frozenset({'api', 'app', 'static', 'cdn', 'www', 'assets', 'content'})
_CHUNK_RE = re.compile(r'self\.__next_f\.push\((\[1,\s*".*?"\])\)</script>', re.S)
_JOB_PATH_RE = re.compile(r'(?:/[a-z]{2})?/job/([a-z0-9]{4,64})/?', re.I)
_DESCRIPTION_RE = re.compile(r'"name":"description","content":("(?:[^"\\]|\\.)*")')
MIN_DESCRIPTION_CHARS = 200


class Board:
    def __init__(self, tenant: str):
        self.tenant = tenant.casefold()
        self.board_url = f'https://{self.tenant}.onlyfy.jobs'
        self.feed_url = self.board_url + '/de'

    def detail_url(self, job_url: str) -> str | None:
        parts = urlsplit(job_url or '')
        match = _JOB_PATH_RE.fullmatch(parts.path)
        if not match or f'https://{parts.netloc.casefold()}' != self.board_url:
            return None
        return f'{self.feed_url}/job/{match[1]}'


def board_from_page(url: str) -> Board | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except (TypeError, ValueError):
        return None
    match = HOST_RE.fullmatch(parts.hostname or '')
    if (not match or match[1].casefold() in _NON_TENANTS or parts.scheme not in {'http', 'https'}
            or parts.username or parts.password or port not in (None, 443)):
        return None
    return Board(match[1])


def board_from_feed(url: str) -> Board | None:
    board = board_from_page(url)
    return board if board is not None and board.feed_url == url else None


def _embedded_data(body) -> str:
    source = body.decode('utf-8', 'replace') if isinstance(body, bytes) else body
    return ''.join(json.loads(chunk)[1] for chunk in _CHUNK_RE.findall(source))


def parse_page(body, board: Board) -> dict:
    """The jobs on one page, how many postings it lists in total, and how many pages there are."""
    data = _embedded_data(body)
    start = data.find('"jobsData":')
    if start < 0:
        raise ValueError('Expected onlyfy job data')
    listing, _ = json.JSONDecoder().raw_decode(data, start + len('"jobsData":'))
    rows, meta = (listing.get('data'), listing.get('meta')) if isinstance(listing, dict) else (None, None)
    if (not isinstance(rows, list) or not isinstance(meta, dict) or listing.get('errors')
            or any(type(meta.get(key)) is not int for key in ('totalItems', 'currentPage', 'totalPages'))):
        raise ValueError('Expected a complete onlyfy job list')
    jobs, ids = [], set()
    for row in rows:
        title, url = (row.get('title'), row.get('jobAdUrl')) if isinstance(row, dict) else (None, None)
        if (not isinstance(title, str) or not title.strip() or type(row.get('id')) is not int
                or not isinstance(url, str) or board.detail_url(url) is None):
            raise ValueError('Missing onlyfy job ID, title or public URL')
        job_id = str(row['id'])
        ids.add(job_id)
        if row.get('areApplicationsStopped') is True:
            continue
        city, kind, published = (value.strip() if isinstance(value := row.get(key), str) else ''
                                 for key in ('cityName', 'positionTypeName', 'publishedAt'))
        job = {'id': job_id, 'title': title.strip(), 'url': url, 'location': city}
        if city:
            job['locations'] = [{'label': city}]
        if kind:
            job['employment_type'] = kind
        if published:
            job['date_posted'] = published[:10]
        jobs.append(job)
    return {'jobs': jobs, 'ids': ids, 'total': meta['totalItems'], 'page': meta['currentPage'],
            'pages': meta['totalPages']}


def fetch_board(client, feed_url: str, *, page_limit: int, pace=None):
    """Read every result page; the read is ``complete`` only if it found as many postings as onlyfy reports."""
    board = board_from_feed(feed_url)
    if board is None:
        return {'url': feed_url, 'state': 'unsupported_api', 'error': 'Expected a public onlyfy career page'}, b''
    pagination = {'complete': False, 'page_limit': page_limit, 'pages': [], 'error': None}
    first, first_body = None, b''
    jobs, seen, capped = {}, set(), False
    for number in range(1, page_limit + 1):
        url = feed_url if number == 1 else f'{feed_url}?page={number}'
        if pace:
            pace(url)
        try:
            metadata, body = client.get(url)
        except (OSError, ValueError, TypeError) as error:
            metadata, body = {'state': 'network_error', 'error': str(error)}, b''
        pagination['pages'].append({'page': number, 'state': metadata.get('state'), 'status': metadata.get('status')})
        if metadata.get('state') != 'ok':
            if first is None:
                return metadata, body
            pagination['error'] = 'onlyfy continuation failed: ' + str(metadata.get('error') or metadata.get('status'))
            break
        if first is None:
            first, first_body = {**metadata, 'pagination': pagination}, body
        try:
            page = parse_page(body, board)
            if page['page'] != number:
                raise ValueError('onlyfy returned another page than requested')
        except (ValueError, TypeError) as error:
            pagination['error'] = str(error)
            if number == 1:
                return {**first, 'schema_error': str(error)}, body
            break
        seen |= page['ids']
        jobs.update((job['id'], job) for job in page['jobs'])
        if number >= page['pages']:
            pagination['complete'] = len(seen) == page['total']
            if not pagination['complete']:
                pagination['error'] = 'onlyfy listed another number of jobs than it reported'
            break
    else:
        capped = True
        pagination['error'] = 'onlyfy page cap reached'
    first['parsed_feed'] = {'jobs': list(jobs.values()), 'complete': pagination['complete'], 'windowed': capped}
    return first, first_body


def fetch_detail(client, url: str):
    return client.get(url)


def parse_detail(body) -> dict | None:
    """The posting's full text, which onlyfy publishes as the page description."""
    try:
        data = _embedded_data(body)
        match = _DESCRIPTION_RE.search(data)
        text = json.loads(match[1]) if match else ''
    except (ValueError, TypeError):
        return None
    if reference := re.fullmatch(r'\$([0-9a-f]+)', text):
        chunk = re.search(rf'(?:^|\n|\W){reference[1]}:T([0-9a-f]+),', data)
        if chunk is None:
            return None
        text = data[chunk.end():].encode()[:int(chunk[1], 16)].decode('utf-8', 'ignore')
    description = description_text(text)
    return {'description': description} if description and len(description) >= MIN_DESCRIPTION_CHARS else None


def add_detail(job: dict, detail: dict, detail_url: str) -> None:
    job['description'] = detail['description']
    job['raw_metadata'] = {**(job.get('raw_metadata') or {}), 'description_method': 'verified_detail_html',
                           'description_evidence_url': detail_url}
