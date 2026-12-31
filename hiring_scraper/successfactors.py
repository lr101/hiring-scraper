"""Reader for the public job feed of employer-hosted SAP SuccessFactors career sites."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from .description import description_text

FEED_PATH = '/sitemal.xml'
SELF_EVIDENT_FEED_SIZE = 500
_SITE_ASSET_RE = re.compile(r'''(?:src|href)\s*=\s*["']/platform/(?:js|css)/j2w/''', re.I)
_GOOGLE = '{http://base.google.com/ns/1.0}'
_TAG_RE = re.compile(r'<[^>]+>')
_TOTAL_RE = re.compile(r'\b\d[\d.,]*\s*(?:–|-|bis|to)\s*\d[\d.,]*\s+(?:von|of)\s+(\d[\d.,]*)', re.I)


def site_feed_url(page_url: str, source: str) -> str | None:
    """The feed of the SuccessFactors career site that served this page, if one did."""
    parts = urlsplit(page_url)
    if parts.scheme != 'https' or not parts.hostname or not _SITE_ASSET_RE.search(source):
        return None
    return f'https://{parts.hostname}{FEED_PATH}'


def _place(label: str) -> tuple[str, str | None]:
    parts = [part.strip() for part in label.split(',') if part.strip()]
    if len(parts) > 1 and re.search(r'\d', parts[-1]):
        parts.pop()
    country = parts.pop().upper() if len(parts) > 1 and re.fullmatch(r'[A-Za-z]{2}', parts[-1]) else None
    if country and len(parts) > 1 and re.fullmatch(r'[A-Z]{2,3}', parts[-1]):
        parts.pop()
    return ', '.join(parts), country


def parse_feed(body, board_url: str) -> dict:
    root = ET.fromstring(body)
    channel = root.find('channel')
    if root.tag != 'rss' or channel is None:
        raise ValueError('Expected a SuccessFactors job feed')
    host = urlsplit(board_url).hostname
    jobs = {}
    items = channel.findall('item')
    for item in items:
        job_id, title, url = (' '.join((item.findtext(tag) or '').split()) for tag in ('guid', 'title', 'link'))
        parts = urlsplit(url)
        if not job_id or not title or parts.scheme != 'https' or parts.hostname != host:
            raise ValueError('Missing SuccessFactors job ID, title or same-site URL')
        source_location = ' '.join((item.findtext(_GOOGLE + 'location') or '').split())
        label, country = _place(source_location)
        job = {'id': job_id, 'title': title.removesuffix(f'({source_location})').strip() or title,
               'url': url, 'location': label}
        if label:
            job['locations'] = [{'label': label, **({'country_code': country} if country else {})}]
        if description := description_text(html.unescape(item.findtext('description') or '')):
            job['description'] = description
        if department := ' '.join((item.findtext(_GOOGLE + 'job_function') or '').split()):
            job['department'] = department
        jobs[job_id] = job
    self_evident = 0 < len(jobs) <= SELF_EVIDENT_FEED_SIZE
    return {'jobs': list(jobs.values()), 'complete': self_evident, 'windowed': not self_evident}


def reported_total(body) -> int | None:
    """The number of open jobs that the site's own search page states."""
    source = body.decode('utf-8', 'replace') if isinstance(body, bytes) else body
    match = _TOTAL_RE.search(' '.join(html.unescape(_TAG_RE.sub(' ', source)).split()))
    return int(re.sub(r'\D', '', match[1])) if match else None


def confirm_inventory(client, parsed: dict, board_url: str, *, pace=None) -> dict:
    """Compare a large feed with the search total, because the feed itself does not say if it was cut off."""
    if parsed['complete'] or not parsed['jobs']:
        return parsed
    search_url = board_url.rstrip('/') + '/search/?q='
    if pace:
        pace(search_url)
    metadata, body = client.get(search_url)
    total = reported_total(body) if metadata.get('state') == 'ok' else None
    complete = total is not None and total <= len(parsed['jobs'])
    return {**parsed, 'complete': complete, 'windowed': not complete}
