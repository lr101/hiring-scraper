"""Reader for the public GermanTechJobs RSS feed and the workplace stated on its posting pages."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from .description import description_text

FEED_URL = 'https://germantechjobs.de/rss'
FEED_MAX_BODY_BYTES = 30_000_000
MAX_ITEMS = 4_000
TITLE_LOCATION = 'posting_title'
PAGE_LOCATION = 'posting_page'
_TITLE_RE = re.compile(r'(?P<title>.+) @ (?P<company>.+?) \[(?P<salary>[^\[\]]+)\]')
_PAGE_TITLE_RE = re.compile(r'<title[^>]*>([^<]{1,1000})</title>', re.I)
_PAGE_CITY_RE = re.compile(r'.* Job in (.{2,100}?) \| .+')


def _one_line(value: str | None) -> str:
    return ' '.join((value or '').split())


def _posting_url(value: str | None) -> str | None:
    url = re.match(r'https://germantechjobs\.de/jobs/[^/\s?#]+', (value or '').strip())
    return url[0] if url else None


def _city_in_title(title: str) -> str | None:
    from .app.board_scope import resolve_german_city_centroid

    _, separator, city = title.rpartition(' - ')
    return city if separator and resolve_german_city_centroid(city, 'DE') is not None else None


def set_location(job: dict, city: str, source: str) -> None:
    job['location'] = city
    job['locations'] = [{'label': city, 'country_code': 'DE'}]
    job['raw_metadata'] = {**job['raw_metadata'], 'location_source': source}


def _parse_item(item: ET.Element) -> dict | None:
    url = _posting_url(item.findtext('link'))
    named = _TITLE_RE.fullmatch(_one_line(item.findtext('title')))
    if url is None or named is None:
        return None
    job = {
        'id': url.rpartition('/')[2][:255], 'title': named['title'], 'url': url,
        'description': description_text(item.findtext('description')),
        'raw_metadata': {'source': 'germantechjobs', 'country_code': 'DE',
                         'hiring_organization': {'name': named['company'][:300]}},
    }
    if re.search(r'\d', named['salary']):
        job['salary'] = named['salary']
    try:
        job['date_posted'] = parsedate_to_datetime(item.findtext('pubDate') or '').date().isoformat()
    except ValueError:
        pass
    if city := _city_in_title(named['title']):
        set_location(job, city, TITLE_LOCATION)
    return job


def parse_feed(body: bytes) -> dict:
    """The newest postings. The feed states no total, so a posting it no longer lists is not known to be closed."""
    if re.search(rb'<!\s*(?:DOCTYPE|ENTITY)\b', body, re.I):
        raise ValueError('RSS feeds with DTD or entity declarations are not supported')
    channel = ET.fromstring(body).find('channel')
    items = channel.findall('item') if channel is not None else []
    jobs = [job for item in items[:MAX_ITEMS] if (job := _parse_item(item))]
    if not jobs:
        raise ValueError('Expected GermanTechJobs postings titled "job @ company [salary]"')
    return {'jobs': jobs, 'complete': False, 'windowed': True}


def parse_city(body: bytes) -> str | None:
    """The workplace in a posting page's title, such as "Developer Job in Ulm | Company"."""
    page_title = _PAGE_TITLE_RE.search(body.decode('utf-8', 'replace'))
    city = _PAGE_CITY_RE.fullmatch(_one_line(html.unescape(page_title[1]))) if page_title else None
    return city[1] if city and city[1].casefold() not in {'remote', 'germany', 'deutschland'} else None
