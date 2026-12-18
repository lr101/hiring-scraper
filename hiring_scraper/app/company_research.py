from __future__ import annotations

import logging
import re
import tempfile
import time
from collections import OrderedDict
from html.parser import HTMLParser
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from hiring_scraper import pages
from hiring_scraper.app.company_identity import company_domain, is_hosted_job_site, website_domain
from hiring_scraper.http import Client

logger = logging.getLogger(__name__)

_CACHE_MAX_SIZE = 256
_CACHE_TTL_SECONDS = 24 * 3600
_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()
_CACHE_LOCK = Lock()

_MAX_BRIEF_CHARS = 2400
_PAGE_BRIEF_CHARS = 800
_PRODUCT_RE = re.compile(
    r'produkte?|products?|l(?:ö|oe)sungen|solutions?|leistungen|services?|portfolio|sortiment|'
    r'kollektion\w*|collections?|marken|brands?|technolog\w*|angebot\w*|what-we-do|was-wir-tun|'
    r'programm\w*|projekt\w*|projects?|mission|pr(?:ä|ae)vention|engagement|beratung|themen|aufgaben',
    re.I,
)
_CAREER_RE = re.compile(r'karriere|career|jobs?|stellen|bewerb|apply|vacanc', re.I)
_SKIP_TAGS = frozenset({'script', 'style', 'noscript', 'svg', 'nav', 'footer', 'header', 'form', 'template', 'iframe'})
_HEADING_TAGS = frozenset({'h1', 'h2'})
_BLOCK_TAGS = frozenset({'p', 'li', 'div', 'section', 'article', 'h1', 'h2', 'h3', 'dd', 'blockquote'})
_COOKIE_NOISE_RE = re.compile(
    r'\b(?:cookies?|datenschutz|privacy\s+policy|einwilligung|consent|akzeptieren|'
    r'alle\s+ablehnen|cookie[- ]?einstellungen|impressum|nutzungsbedingungen)\b',
    re.I,
)


def _normalize_homepage_url(raw_url: str | None) -> str:
    if not raw_url or not isinstance(raw_url, str):
        return ''
    text = raw_url.strip()
    if not text:
        return ''
    if '://' not in text and '.' in text and ' ' not in text:
        text = 'https://' + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return ''
    if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
        return ''
    cleaned = urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or '/', '', ''))
    if is_hosted_job_site(cleaned):
        return ''
    host = website_domain(cleaned)
    if any(host == social or host.endswith('.' + social) for social in pages.SOCIAL):
        return ''
    return cleaned


def employer_metadata(job: Any) -> tuple[str, str]:
    employer = getattr(job, 'employer_company', None)
    feed = getattr(job, 'feed', None)
    source_company = getattr(feed, 'company', None) if feed is not None else None
    is_board_source = bool(
        source_company is not None and (getattr(source_company, 'category', None) or '') == 'job_board_source'
    )
    company = employer or (source_company if not is_board_source else None)

    raw_metadata = getattr(job, 'raw_metadata', None)
    organization = raw_metadata.get('hiring_organization') if isinstance(raw_metadata, dict) else None
    org_url = organization.get('url') if isinstance(organization, dict) else None

    website = ''
    for candidate in (
        getattr(company, 'website_url', None) if company is not None else None,
        f"https://{getattr(company, 'domain', '')}" if company is not None and getattr(company, 'domain', None) else None,
        org_url,
    ):
        website = _normalize_homepage_url(candidate)
        if website:
            break
    if not website:
        job_url = getattr(job, 'url', None) or ''
        normalized_job_url = _normalize_homepage_url(job_url)
        if normalized_job_url:
            root_domain = company_domain(normalized_job_url)
            if root_domain:
                website = _normalize_homepage_url(f'https://{root_domain}/')

    parts: list[str] = []
    if company is not None:
        category = (getattr(company, 'category', None) or '').strip()
        if category and category != 'job_board_source':
            parts.append(f'Industry/category: {category}')
        emp_count = getattr(company, 'employee_count', None)
        if isinstance(emp_count, int) and emp_count > 0:
            parts.append(f'Size: approx. {emp_count:,} employees')
        loc_bits = [
            bit.strip()
            for bit in (
                getattr(company, 'location_label', None) or '',
                getattr(company, 'state', None) or '',
                getattr(company, 'country_code', None) or '',
            )
            if isinstance(bit, str) and bit.strip()
        ]
        dedup_loc = list(dict.fromkeys(loc_bits))
        if dedup_loc:
            parts.append(f'Location/HQ: {", ".join(dedup_loc[:3])}')
    if website:
        parts.append(f'Website: {website}')
    return ' | '.join(parts), website


class _BriefHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.meta_descriptions: list[str] = []
        self.headings: list[str] = []
        self.paragraphs: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip_depth = 0
        self._in_title = False
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._text_buf: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_buf: list[str] = []

    def _flush_text(self) -> None:
        if not self._text_buf:
            return
        chunk = ' '.join(''.join(self._text_buf).split())
        self._text_buf.clear()
        if len(chunk) >= 35 and not _COOKIE_NOISE_RE.search(chunk):
            self.paragraphs.append(chunk)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        if tag == 'meta':
            name = (attr_map.get('name') or attr_map.get('property') or '').casefold()
            content = ' '.join(attr_map.get('content', '').split())
            if name in {'description', 'og:description'} and content and content not in self.meta_descriptions:
                self.meta_descriptions.append(content)
            return
        if tag == 'a' and attr_map.get('href'):
            self._anchor_href = attr_map['href']
            self._anchor_buf = [attr_map.get('aria-label') or attr_map.get('title') or '']
        if tag in _SKIP_TAGS:
            self._flush_text()
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == 'title':
            self._in_title = True
        elif tag in _HEADING_TAGS:
            self._flush_text()
            self._in_heading = True
            self._heading_buf = []
        elif tag in _BLOCK_TAGS:
            self._flush_text()

    def handle_endtag(self, tag: str) -> None:
        if tag == 'a' and self._anchor_href is not None:
            label = ' '.join(''.join(self._anchor_buf).split())
            self.links.append((self._anchor_href, label))
            self._anchor_href = None
            self._anchor_buf = []
        if tag in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == 'title':
            self._in_title = False
        elif tag in _HEADING_TAGS:
            heading = ' '.join(''.join(self._heading_buf).split())
            self._heading_buf = []
            self._in_heading = False
            if 4 <= len(heading) <= 180 and not _COOKIE_NOISE_RE.search(heading):
                self.headings.append(heading)
        elif tag in _BLOCK_TAGS:
            self._flush_text()

    def handle_data(self, data: str) -> None:
        if self._anchor_href is not None:
            self._anchor_buf.append(data)
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_heading:
            self._heading_buf.append(data)
        else:
            self._text_buf.append(data)


def _decode_html(body: bytes) -> str:
    for encoding in ('utf-8', 'latin-1'):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode('utf-8', errors='replace')


def extract_page_brief(html_bytes: bytes, base_url: str, *, max_chars: int = 1000) -> tuple[str, str | None]:
    brief, links = _page_brief(html_bytes, base_url, max_chars=max_chars)
    return brief, links['about']


def _page_brief(html_bytes: bytes, base_url: str, *, max_chars: int) -> tuple[str, dict[str, str | None]]:
    parser = _BriefHTMLParser()
    try:
        parser.feed(_decode_html(html_bytes[:400_000]))
        parser.close()
    except Exception:
        return '', {'about': None, 'products': None}
    parser._flush_text()

    parts: list[str] = []
    title = ' '.join(''.join(parser.title_parts).split())
    if title and not _COOKIE_NOISE_RE.search(title):
        parts.append(title)
    for desc in parser.meta_descriptions[:1]:
        if not _COOKIE_NOISE_RE.search(desc) and desc not in parts:
            parts.append(desc)
    for heading in dict.fromkeys(parser.headings):
        if heading not in parts and len(parts) < 5:
            parts.append(heading)
    for para in dict.fromkeys(parser.paragraphs):
        if para in parts:
            continue
        parts.append(para)
        if sum(len(item) for item in parts) >= max_chars:
            break

    brief = ' | '.join(parts)
    if len(brief) > max_chars:
        brief = brief[: max_chars - 1].rsplit(' ', 1)[0].rstrip(' ,;:|') + '…'

    base_host = website_domain(base_url)
    base_clean = pages.clean_url(base_url, base_url) or base_url
    about_url: str | None = None
    product_url: str | None = None
    best_score = best_product = 0
    for href, label in parser.links:
        resolved = pages.clean_url(base_url, href)
        if not resolved or resolved == base_clean:
            continue
        if website_domain(resolved) != base_host:
            continue
        path = urlsplit(resolved).path.casefold()
        if pages.NON_CAREER_PATH.search(path) and not pages.ABOUT.search(path):
            continue
        score = 0
        if pages.ABOUT.search(path):
            score += 3
        if pages.ABOUT.search(label):
            score += 2
        if re.search(r'(?:^|/)(?:about(?:-us)?|ueber-uns|über-uns|unternehmen|company)/?$', path):
            score += 2
        if score > best_score:
            best_score = score
            about_url = resolved
        if _CAREER_RE.search(path) or _CAREER_RE.search(label) or pages.ABOUT.search(path):
            continue
        product_score = 2 * bool(_PRODUCT_RE.search(path)) + bool(_PRODUCT_RE.search(label))
        if product_score > best_product:
            best_product = product_score
            product_url = resolved
    return brief, {'about': about_url, 'products': product_url}


def _fetch_brief(client: Any, url: str) -> str:
    record, body = client.get(url)
    content_type = str(record.get('content_type') or '').casefold()
    if record.get('state') != 'ok' or not body or not ('html' in content_type or not content_type):
        return ''
    brief, _ = _page_brief(body, str(record.get('final_url') or url), max_chars=_PAGE_BRIEF_CHARS)
    return brief


def research_company_brief(
    website_url: str | None,
    *,
    company_name: str = '',
    client_factory: Any = None,
) -> str:
    normalized = _normalize_homepage_url(website_url)
    if not normalized:
        return ''
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(normalized)
        if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
            _CACHE.move_to_end(normalized)
            return cached[1]

    snippets: list[str] = []
    try:
        client = (
            client_factory()
            if client_factory is not None
            else Client(
                Path(tempfile.gettempdir()) / 'radius-company-research',
                timeout=5,
                delay=0.2,
                max_requests=6,
                persist_captures=False,
            )
        )
        record, body = client.get(normalized)
        content_type = str(record.get('content_type') or '').casefold()
        if record.get('state') == 'ok' and body and ('html' in content_type or not content_type):
            final_url = str(record.get('final_url') or normalized)
            home_brief, links = _page_brief(body, final_url, max_chars=_PAGE_BRIEF_CHARS)
            if home_brief:
                snippets.append(f'Homepage ({final_url}): {home_brief}')
            # Products first: what the company sells is what a cover letter can engage with.
            seen = {home_brief}
            for key, label in (('products', 'Products page'), ('about', 'About page')):
                url = links[key]
                if url and url != final_url:
                    try:
                        page = _fetch_brief(client, url)
                    except Exception as exc:
                        logger.debug('Secondary company research skipped for %s (%s): %s', company_name or normalized, url, exc)
                        continue
                    if page and page not in seen:
                        seen.add(page)
                        snippets.append(f'{label} ({url}): {page}')
    except Exception as exc:
        logger.debug('Company research skipped for %s (%s): %s', company_name or normalized, normalized, exc)
        return ''

    combined = '\n'.join(snippets).strip()
    if len(combined) > _MAX_BRIEF_CHARS:
        combined = combined[: _MAX_BRIEF_CHARS - 1].rsplit(' ', 1)[0].rstrip(' ,;:|') + '…'

    with _CACHE_LOCK:
        _CACHE[normalized] = (now, combined)
        _CACHE.move_to_end(normalized)
        while len(_CACHE) > _CACHE_MAX_SIZE:
            _CACHE.popitem(last=False)
    return combined
