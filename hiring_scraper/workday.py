"""Reader for the public JSON job search behind Workday career sites."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit

from .description import description_text

PAGE_SIZE = 20
RESULT_CAP = 2000
MAX_LOCATION_FACETS = 60
HOST_RE = re.compile(r'([a-z0-9][a-z0-9_-]*)\.wd[0-9]+\.myworkdayjobs\.com', re.I)
SITE = r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}'
_JOBS_PATH_RE = re.compile(rf'/wday/cxs/({SITE})/({SITE})/jobs')
_DETAIL_PATH_RE = re.compile(rf'/wday/cxs/{SITE}/{SITE}/job/[A-Za-z0-9%_.~!$&\'()*+,;=:@/-]+')
_LOCALE_RE = re.compile(r'[a-z]{2}(?:-[A-Z]{2})?')
_NON_SITE_SEGMENTS = frozenset({'wday', 'login', 'job', 'jobs', 'assets', 'static'})
_JOB_ID_RE = re.compile(r'_([A-Za-z]{0,8}[_-]?\d[A-Za-z0-9-]*)$')
_MANY_LOCATIONS_RE = re.compile(r'\d+\s+(?:Locations?|Standorte?)', re.I)
DETAIL_METHOD = 'verified_detail_json'


@dataclass(frozen=True)
class Board:
    host: str
    tenant: str
    site: str

    @property
    def board_url(self) -> str:
        return f'https://{self.host}/{self.site}'

    @property
    def feed_url(self) -> str:
        return f'https://{self.host}/wday/cxs/{self.tenant}/{self.site}/jobs'

    def detail_url(self, job_url: str) -> str | None:
        prefix = self.board_url + '/job/'
        if not isinstance(job_url, str) or not job_url.startswith(prefix):
            return None
        return f'https://{self.host}/wday/cxs/{self.tenant}/{self.site}/job/{job_url[len(prefix):]}'


def _plain_https(parts) -> bool:
    try:
        port = parts.port
    except ValueError:
        return False
    return parts.scheme == 'https' and not parts.username and not parts.password and port in (None, 443)


def board_from_page(url: str) -> Board | None:
    parts = urlsplit(url)
    host = (parts.hostname or '').casefold()
    match = HOST_RE.fullmatch(host)
    if not match or parts.scheme not in {'http', 'https'}:
        return None
    segments = [segment for segment in parts.path.split('/') if segment]
    if len(segments) > 1 and _LOCALE_RE.fullmatch(segments[0]):
        segments = segments[1:]
    if (not segments or not re.fullmatch(SITE, segments[0]) or segments[0].casefold() in _NON_SITE_SEGMENTS
            or re.fullmatch(r'[a-z]{2}-[A-Z]{2}', segments[0])):
        return None
    return Board(host, match[1], segments[0])


def board_from_feed(url: str) -> Board | None:
    if not isinstance(url, str) or re.search(r'[\s\x00-\x1f\x7f]', url):
        return None
    parts = urlsplit(url)
    host = (parts.hostname or '').casefold()
    match, path = HOST_RE.fullmatch(host), _JOBS_PATH_RE.fullmatch(parts.path)
    if (not match or not path or not _plain_https(parts) or parts.query or parts.fragment
            or path[1].casefold() != match[1].casefold()):
        return None
    return Board(host, path[1], path[2])


def is_detail_url(url: str) -> bool:
    parts = urlsplit(url)
    return bool(_plain_https(parts) and HOST_RE.fullmatch((parts.hostname or '').casefold())
                and _DETAIL_PATH_RE.fullmatch(parts.path) and not parts.query and not parts.fragment
                and '..' not in unquote(parts.path).split('/'))


def search_payload(offset: int, facets: dict[str, list[str]] | None = None) -> dict:
    return {'appliedFacets': facets or {}, 'limit': PAGE_SIZE, 'offset': offset, 'searchText': ''}


def is_search_payload(payload) -> bool:
    if not isinstance(payload, dict) or set(payload) != {'appliedFacets', 'limit', 'offset', 'searchText'}:
        return False
    facets, offset = payload['appliedFacets'], payload['offset']
    return (payload['limit'] == PAGE_SIZE and payload['searchText'] == '' and type(offset) is int
            and 0 <= offset < RESULT_CAP and isinstance(facets, dict)
            and all(isinstance(name, str) and isinstance(ids, list) and len(ids) <= MAX_LOCATION_FACETS
                    and all(isinstance(value, str) for value in ids) for name, ids in facets.items()))


@dataclass
class Page:
    total: int
    rows: int
    jobs: list[dict]
    facets: list = field(default_factory=list)


def _job_id(path: str) -> str:
    segment = unquote(path).rstrip('/').rsplit('/', 1)[-1]
    match = _JOB_ID_RE.search(segment)
    return match[1] if match else segment


def parse_page(body, board: Board, *, in_germany: bool = False) -> Page:
    data = json.loads(body)
    if not isinstance(data, dict) or type(data.get('total')) is not int or data['total'] < 0:
        raise ValueError('Expected a Workday job search result')
    rows = data.get('jobPostings')
    if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
        raise ValueError('Expected a bounded list of Workday postings')
    jobs = []
    for row in rows:
        title = row.get('title') if isinstance(row, dict) else None
        path = row.get('externalPath') if isinstance(row, dict) else None
        if (not isinstance(title, str) or not title.strip() or not isinstance(path, str)
                or not path.startswith('/job/') or '..' in path.split('/')):
            continue
        job = {'id': _job_id(path), 'title': title.strip(),
               'url': board.board_url + quote(unquote(path), safe="/%!$&'()*+,;=:@~._-"), 'location': ''}
        text = row.get('locationsText')
        text = text.strip() if isinstance(text, str) else ''
        if _MANY_LOCATIONS_RE.fullmatch(text):
            text = ''
        if text or in_germany:
            job['location'] = text or 'Germany'
            job['locations'] = [{'label': job['location'], **({'country_code': 'DE'} if in_germany else {})}]
        jobs.append(job)
    if rows and not jobs:
        raise ValueError('No Workday posting has a title and a public path')
    facets = data.get('facets')
    return Page(data['total'], len(rows), jobs, facets if isinstance(facets, list) else [])


def _facet_groups(facets):
    pending = [(facet, 0) for facet in facets]
    while pending:
        facet, depth = pending.pop(0)
        if not isinstance(facet, dict) or not isinstance(facet.get('values'), list):
            continue
        name = facet.get('facetParameter')
        values = [value for value in facet['values'] if isinstance(value, dict)]
        leaves = [value for value in values if isinstance(value.get('id'), str)
                  and isinstance(value.get('descriptor'), str)]
        if isinstance(name, str) and leaves:
            yield name, leaves
        if depth < 3:
            pending.extend((value, depth + 1) for value in values)


@dataclass(frozen=True)
class Scope:
    facets: dict[str, list[str]]
    count: int | None = None


NO_GERMAN_JOBS = Scope({}, 0)


def country_scope(facets) -> Scope | None:
    """The board's Germany filter, ``NO_GERMAN_JOBS`` if its country list has none, or ``None`` if unknown."""
    from .html_jobs import _country_code

    without_germany = False
    for name, values in _facet_groups(facets):
        countries = [_country_code(value['descriptor']) if len(value['descriptor'].strip()) > 2 else None
                     for value in values]
        if 'DE' in countries:
            value = values[countries.index('DE')]
            count = value.get('count')
            return Scope({name: [value['id']]}, count if type(count) is int else None)
        without_germany = without_germany or (len(values) > 1 and all(countries))
    return NO_GERMAN_JOBS if without_germany else None


def _german_place(label: str) -> bool:
    from .html_jobs import _label_country
    from .places import is_municipality, parse_places

    country = _label_country(label)
    return country == 'DE' or country is None and any(is_municipality(place) for place in parse_places(label))


def city_scope(facets) -> Scope | None:
    for name, values in _facet_groups(facets):
        if 'location' not in name.casefold():
            continue
        ids = [value['id'] for value in values if _german_place(value['descriptor'])]
        if ids:
            return Scope({name: ids[:MAX_LOCATION_FACETS]})
    return None


def fetch_board(client, feed_url: str, board_url: str, *, page_limit: int, pace=None):
    """Read a board; only an unfiltered read that returned every posting is ``complete``."""
    board = board_from_feed(feed_url)
    if board is None or board != board_from_page(board_url):
        return {'url': feed_url, 'state': 'unsupported_api', 'error': 'Expected a public Workday job search URL'}, b''
    pagination = {'complete': False, 'page_limit': page_limit, 'pages': [], 'error': None}

    def request(offset, facets):
        if pace:
            pace(feed_url)
        try:
            metadata, body = client.post_feed(feed_url, search_payload(offset, facets))
        except (OSError, ValueError, TypeError) as error:
            metadata, body = {'state': 'network_error', 'error': str(error)}, b''
        pagination['pages'].append({'offset': offset, 'filtered': bool(facets),
                                    **{key: metadata[key] for key in ('state', 'status') if key in metadata}})
        return metadata, body

    metadata, body = request(0, {})
    if metadata.get('state') != 'ok':
        return metadata, body
    metadata = {**metadata, 'pagination': pagination}
    try:
        first = parse_page(body, board)
        if first.total == 0 and first.rows:
            raise ValueError('Workday reported no total for its first page')
    except (ValueError, TypeError) as error:
        metadata['schema_error'] = pagination['error'] = str(error)
        return metadata, body

    def result(jobs, *, complete=False, windowed=False):
        pagination['complete'] = complete
        metadata['parsed_feed'] = {'jobs': jobs, 'complete': complete, 'windowed': windowed}
        return metadata, body

    fits = first.total <= page_limit * PAGE_SIZE and first.total < RESULT_CAP
    country = country_scope(first.facets)
    if country is NO_GERMAN_JOBS:
        return result([], windowed=True)
    filtered_by_country = country is not None and (not fits or country.count is None or country.count < first.total)
    scope = country if filtered_by_country else None if fits else city_scope(first.facets)
    page, facets = first, {}
    if scope is not None:
        facets = scope.facets
        page = None

    jobs: dict[str, dict] = {}
    total, offset, skipped = first.total, 0, 0
    for _ in range(page_limit):
        if page is None:
            page_metadata, page_body = request(offset, facets)
            if page_metadata.get('state') != 'ok':
                pagination['error'] = 'Workday continuation failed: ' + str(
                    page_metadata.get('error') or page_metadata.get('status') or page_metadata.get('state'))
                return result(list(jobs.values()))
            try:
                page = parse_page(page_body, board, in_germany=filtered_by_country)
            except (ValueError, TypeError) as error:
                pagination['error'] = 'Workday continuation schema error: ' + str(error)
                return result(list(jobs.values()))
            if offset == 0:
                total = page.total
        known = len(jobs)
        for job in page.jobs:
            jobs.setdefault(job['id'], job)
        skipped += page.rows - len(page.jobs)
        offset += page.rows
        repeated = page.rows and len(jobs) == known
        if offset >= total and not repeated:
            break
        if repeated or not page.rows:
            pagination['error'] = 'Workday pagination made no progress before the reported total'
            return result(list(jobs.values()))
        page = None
    else:
        pagination['error'] = 'Workday page cap reached; read the newest postings only'
    exhaustive = scope is None and fits and offset >= total and len(jobs) == total and not skipped
    return result(list(jobs.values()), complete=exhaustive, windowed=not exhaustive)


def fetch_detail(client, url: str):
    return client.get_feed(url)


def parse_detail(body) -> dict | None:
    """The description, places and dates from one posting's public detail response."""
    from .ats import _arrangement, _iso_date
    from .html_jobs import _country_code, _label_country

    try:
        data = json.loads(body)
        info = data['jobPostingInfo']
        description = description_text(info['jobDescription'])
    except (KeyError, TypeError, ValueError):
        return None
    if not description:
        return None
    requisition = info.get('jobRequisitionLocation')
    countries = [source.get('country') for source in (requisition, info) if isinstance(source, dict)]
    country = next((code for item in countries if isinstance(item, dict)
                    if (code := _country_code(item.get('alpha2Code')) or _country_code(item.get('descriptor')))), None)
    labels = [info.get('location'), *(info.get('additionalLocations') or [])]
    locations = []
    for index, label in enumerate(labels):
        if not isinstance(label, str) or not label.strip():
            continue
        code = country if index == 0 else _label_country(label)
        locations.append({'label': label.strip(), **({'country_code': code} if code else {})})
    text = {key: info[key].strip() for key in ('timeType', 'startDate', 'remoteType', 'jobReqId')
            if isinstance(info.get(key), str) and info[key].strip()}
    arrangement = _arrangement(text.get('remoteType'))
    return {'description': description, 'locations': locations,
            'employment_type': text.get('timeType'), 'date_posted': _iso_date(text.get('startDate')),
            'work_arrangement': arrangement, 'is_remote': True if arrangement == 'remote' else None,
            'requisition_id': text.get('jobReqId')}


def add_detail(job: dict, detail: dict, detail_url: str) -> None:
    in_germany = any(row.get('country_code') == 'DE' for row in job.get('locations') or ())
    locations = list(detail['locations'])
    if in_germany and not any(row.get('country_code') == 'DE' for row in locations):
        locations.append({'label': 'Germany', 'country_code': 'DE'})
    job.update({key: detail[key] for key in ('description', 'employment_type', 'date_posted', 'work_arrangement',
                                             'is_remote') if detail[key] is not None})
    if locations:
        job['locations'] = locations
        job['location'] = '; '.join(row['label'] for row in locations)
    raw = {'description_method': DETAIL_METHOD, 'description_evidence_url': detail_url,
           'requisition_id': detail['requisition_id']}
    job['raw_metadata'] = {**(job.get('raw_metadata') or {}),
                           **{key: value for key, value in raw.items() if value is not None}}


def is_posting_gone(metadata: dict, body) -> bool:
    """Whether Workday itself answered that this posting no longer exists."""
    if metadata.get('status') != 404:
        return False
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return False
    return (isinstance(data, dict) and data.get('errorCode') == 'S21'
            and str(data.get('message') or '').casefold().startswith('not found'))
