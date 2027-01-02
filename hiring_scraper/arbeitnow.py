"""Reader for the public Arbeitnow job API, keeping only postings whose workplace is known to be in Germany."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import places
from .description import description_text

FEED_URL = 'https://www.arbeitnow.com/api/job-board-api'
PAGE_LIMIT = 10
GERMAN_SITE = 'https://www.arbeitnow.com/'
_POSTING_URL_RE = re.compile(r'https://www\.arbeitnow\.(?:com|co\.uk|[a-z]{2})/jobs/\S+')
_WORKPLACE_NOISE_RE = re.compile(r'\([^)]*\)|\b(?:office|büro|hq|headquarters|hybrid|remote|onsite)\b', re.I)
_EMPLOYMENT_RE = re.compile(r'full.?time|vollzeit|part.?time|teilzeit|intern|prakti|student|ausbildung|freelance', re.I)


def german_workplace(label: str) -> bool:
    from .app.board_scope import location_text_countries, resolve_german_city_centroid

    countries = location_text_countries(label)
    if countries:
        return 'DE' in countries
    city = ' '.join(_WORKPLACE_NOISE_RE.sub(' ', label).split()).strip(' ,-–/')
    return bool(city) and (resolve_german_city_centroid(city) is not None or places.is_municipality(city))


def _parse_row(row: dict) -> dict | None:
    values = {key: row.get(key) for key in ('slug', 'title', 'company_name', 'url')}
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        return None
    if not _POSTING_URL_RE.fullmatch(values['url']):
        return None
    location = row.get('location') if isinstance(row.get('location'), str) else ''
    job = {
        'id': values['slug'][:255], 'title': ' '.join(values['title'].split()), 'url': values['url'],
        'description': description_text(row.get('description')), 'is_remote': row.get('remote') is True,
        'location': ' '.join(location.split())[:300],
        'raw_metadata': {'source': 'arbeitnow', 'hiring_organization': {'name': values['company_name'].strip()[:300]}},
    }
    types = row.get('job_types') if isinstance(row.get('job_types'), list) else []
    if kind := next((value for value in types if isinstance(value, str) and _EMPLOYMENT_RE.search(value)), None):
        job['employment_type'] = kind[:100]
    created = row.get('created_at')
    if isinstance(created, int) and 0 < created < 4_102_444_800:
        job['date_posted'] = datetime.fromtimestamp(created, timezone.utc).date().isoformat()
    return job


def parse_page(body: bytes) -> tuple[list[dict], bool]:
    """Every posting on one page, including those of sister sites abroad, and whether another page follows."""
    page = json.loads(body)
    if not isinstance(page, dict) or not isinstance(page.get('data'), list) or not isinstance(page.get('links'), dict):
        raise ValueError('Expected an Arbeitnow job list')
    jobs = [job for row in page['data'] if isinstance(row, dict) and (job := _parse_row(row))]
    if page['data'] and not jobs:
        raise ValueError('Expected Arbeitnow postings with an ID, title, company and public URL')
    return jobs, bool(page['links'].get('next'))


def fetch_board(client, *, page_limit: int = PAGE_LIMIT, pace=None) -> tuple[dict, bytes]:
    """Read the newest pages. The result is a window of a longer list, so it never shows that a posting closed."""
    pagination = {'complete': False, 'page_limit': page_limit, 'pages': [], 'error': None, 'outside_germany': 0}
    first, first_body, jobs, seen = None, b'', [], set()
    for number in range(1, page_limit + 1):
        url = f'{FEED_URL}?page={number}'
        if pace:
            pace(url)
        metadata, body = client.get_feed(url)
        pagination['pages'].append({'page': number, 'state': metadata.get('state'), 'status': metadata.get('status')})
        if metadata.get('state') != 'ok':
            if first is None:
                return metadata, body
            pagination['error'] = f'Arbeitnow page {number} failed: {metadata.get("error") or metadata.get("state")}'
            break
        if first is None:
            first, first_body = {**metadata, 'pagination': pagination}, body
        try:
            page_jobs, more = parse_page(body)
        except ValueError as error:
            if number == 1:
                return {**first, 'schema_error': str(error)}, body
            pagination['error'] = str(error)
            break
        for job in page_jobs:
            if job['id'] in seen:
                continue
            seen.add(job['id'])
            if not job['url'].startswith(GERMAN_SITE) or not german_workplace(job['location']):
                pagination['outside_germany'] += 1
                continue
            job['locations'] = [{'label': job['location'], 'country_code': 'DE'}]
            job['raw_metadata']['country_code'] = 'DE'
            jobs.append(job)
        if not more:
            break
    return {**first, 'parsed_feed': {'jobs': jobs, 'complete': False, 'windowed': pagination['error'] is None}}, first_body
