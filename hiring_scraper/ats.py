import html
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .description import description_text
from .onlyfy import board_from_page as onlyfy_board_from_page
from .successfactors import FEED_PATH as SUCCESSFACTORS_FEED_PATH
from .feed_pages import PAGINATED_KEY, canonical_page_url, is_continuation, single_posting_page

SMARTRECRUITERS_PAGE_LIMIT = 25
LEVER_PAGE_LIMIT = 25
HTML_LISTING_PAGE_LIMIT = 10
WORKDAY_PAGE_LIMIT = 25
ONLYFY_PAGE_LIMIT = 25
SITE_FEED_PROVIDERS = frozenset({'softgarden', 'successfactors'})
SOFTGARDEN_FEED_PATH = '/jobs.feed.json'


def _env_page_limit(name: str, default: int) -> int:
    raw = os.getenv(name, '').strip()
    if not raw:
        return default
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return default


def smartrecruiters_page_limit() -> int:
    return _env_page_limit('SMARTRECRUITERS_PAGE_LIMIT', SMARTRECRUITERS_PAGE_LIMIT)


def lever_page_limit() -> int:
    return _env_page_limit('LEVER_PAGE_LIMIT', LEVER_PAGE_LIMIT)


def html_listing_page_limit() -> int:
    return _env_page_limit('HTML_LISTING_PAGE_LIMIT', HTML_LISTING_PAGE_LIMIT)


def workday_page_limit() -> int:
    return _env_page_limit('WORKDAY_PAGE_LIMIT', WORKDAY_PAGE_LIMIT)


def onlyfy_page_limit() -> int:
    return _env_page_limit('ONLYFY_PAGE_LIMIT', ONLYFY_PAGE_LIMIT)


_SOFTGARDEN_SITE = re.compile(r'([a-z0-9-]+)\.career\.softgarden\.de', re.I)
_SOFTGARDEN_HOST = re.compile(r'[a-z0-9-]+\.softgarden\.(?:io|de)', re.I)
_SINGLE_REQUEST_HTML_PROVIDERS = frozenset({'schema_org', 'html_jobs', 'external_html', 'rss', 'telekom'})
PAGINATED_HTML_PROVIDERS = frozenset({'html_jobs', 'external_html'})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def expected_partial_feed(provider, board_url):
    if provider == 'telekom':
        return True
    try:
        parts = urlsplit(board_url or '')
    except (TypeError, ValueError):
        return False
    if provider == 'personio':
        return re.fullmatch(r'/job/\d+/?', parts.path or '') is not None
    if provider in {'html_jobs', 'external_html', 'browser_html'}:
        return _SOFTGARDEN_HOST.fullmatch(parts.hostname or '') is not None
    return False


def _get_conditional(client, url, headers):
    raw = getattr(client, '_raw', None)
    if not headers or raw is None:
        return client.get(url)
    from .challenges import is_bot_challenge
    chain = []
    for _ in range(6):
        record, body = raw(url, headers)
        chain.append(url)
        if is_bot_challenge(body, record.get('cf_mitigated')):
            return {**record, 'state': 'bot_challenge',
                    'error': 'The source returned a bot or CAPTCHA challenge.',
                    'final_url': url, 'redirect_chain': chain}, body
        if record.get('status') in _REDIRECT_STATUSES and record.get('location'):
            url = urljoin(url, record['location'])
            continue
        return {**record, 'final_url': url, 'redirect_chain': chain, 'access_mode': 'public_http'}, body
    return {'url': url, 'state': 'redirect_limit', 'redirect_chain': chain}, b''


def _smartrecruiters_feed_parts(feed_url, board_url):
    if not isinstance(feed_url, str) or re.search(r'[\s\x00-\x1f\x7f]', feed_url):
        raise ValueError('Whitespace or control characters in SmartRecruiters URL')
    try:
        parts = urlsplit(feed_url)
        port = parts.port
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except (ValueError, TypeError) as error:
        raise ValueError('Invalid SmartRecruiters public postings URL') from error
    route = re.fullmatch(r'/v1/companies/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/postings', parts.path)
    board = urlsplit(board_url)
    board_route = re.fullmatch(r'/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?', board.path)
    query = dict(pairs)
    if (parts.scheme != 'https' or parts.hostname != 'api.smartrecruiters.com' or parts.username or parts.password
            or port not in (None, 443) or parts.fragment or not route or not board_route
            or board.scheme != 'https' or board.hostname != 'careers.smartrecruiters.com'
            or board.port not in (None, 443) or board.username or board.password or board.query or board.fragment
            or route[1].casefold() != board_route[1].casefold()
            or len(query) != len(pairs) or set(query) != {'limit', 'offset', 'destination'}
            or query.get('destination') != 'PUBLIC'
            or query.get('limit') != '100'
            or not re.fullmatch(r'0|[1-9][0-9]*', query.get('offset', ''))):
        raise ValueError('Expected an exact public SmartRecruiters postings URL for this tenant')
    return parts, query


def _fetch_smartrecruiters_pages(client, feed_url, board_url, first_metadata, first_body, request, parts, query,
                                 *, page_limit: int | None = None):
    limit = smartrecruiters_page_limit() if page_limit is None else max(1, int(page_limit))
    metadata = dict(first_metadata)
    pagination = {'complete': False, 'page_limit': limit, 'pages': [], 'error': None}
    metadata['pagination'] = pagination
    jobs, seen = [], set()
    current_url, page_meta, page_body = feed_url, first_metadata, first_body
    expected_total = None
    drifted = False
    offset = 0
    for page_index in range(limit):
        evidence = {key: page_meta[key] for key in ('state', 'status', 'capture') if key in page_meta}
        evidence['url'] = current_url
        pagination['pages'].append(evidence)
        if page_meta.get('state') != 'ok' or page_meta.get('status') == 304:
            pagination['error'] = 'SmartRecruiters continuation failed: ' + str(page_meta.get('error') or page_meta.get('state'))
            break
        try:
            parsed = parse_feed('smartrecruiters', page_body, board_url)
            data = json.loads(page_body)
            if data['offset'] != offset:
                raise ValueError('SmartRecruiters offset did not match the requested page')
            if expected_total is None:
                expected_total = data['totalFound']
            elif data['totalFound'] != expected_total:
                drifted = True
                expected_total = data['totalFound']
                pagination['total_found_drifted'] = True
        except (ValueError, TypeError, KeyError) as error:
            pagination['error'] = 'SmartRecruiters schema error: ' + str(error)
            if page_index == 0:
                metadata['schema_error'] = str(error)
            break
        page_jobs = parsed['jobs']
        evidence['items'] = len(page_jobs)
        if expected_total > offset and not page_jobs:
            pagination['error'] = 'SmartRecruiters pagination made no progress before totalFound'
            break
        new_jobs = [job for job in page_jobs if job['id'] not in seen]
        if page_jobs and not new_jobs:
            pagination['error'] = 'SmartRecruiters duplicate IDs or non-progress during offset enumeration'
            break
        if not drifted and len(new_jobs) != len(page_jobs):
            pagination['error'] = 'SmartRecruiters duplicate IDs or non-progress during offset enumeration'
            break
        for job in new_jobs:
            seen.add(job['id'])
            jobs.append(job)
        if offset + len(page_jobs) >= expected_total:
            pagination['complete'] = True
            break
        if not drifted and len(jobs) > expected_total:
            pagination['error'] = 'SmartRecruiters returned more jobs than totalFound'
            break
        if page_index == limit - 1:
            pagination['error'] = 'SmartRecruiters pagination page cap reached'
            break
        offset += len(page_jobs)
        next_query = {**query, 'offset': str(offset)}
        current_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(next_query), ''))
        try:
            page_meta, page_body = request(current_url)
        except (OSError, ValueError, TypeError) as error:
            page_meta, page_body = {'state': 'network_error', 'error': str(error)}, b''
    metadata['parsed_feed'] = {'jobs': jobs, 'complete': pagination['complete']}
    return metadata, first_body


def _html_feed_result(extraction, body, board_url):
    from .html_jobs import main_reading

    complete = extraction['complete']
    if not main_reading(extraction['jobs']):
        text = body.decode('utf-8', 'replace') if isinstance(body, bytes) else str(body)
        if not re.search(r'no (?:current |open )?(?:job|position|vacanc)|keine (?:offenen? )?stellen|keine jobs',
                         text, re.I):
            complete = False
    if not complete and single_posting_page(board_url, extraction):
        return {'jobs': extraction['jobs'], 'complete': False, 'expected_partial': True}
    return {'jobs': extraction['jobs'], 'complete': complete}


def _follow_html_listing(metadata, body, board_url, request, *, page_limit):
    """Read a listing's following pages. A paginated read is ``windowed``: it never closes jobs by omission."""
    from .html_jobs import extract_html_jobs, main_reading

    try:
        extraction = extract_html_jobs(body, board_url)
    except (ValueError, TypeError):
        return metadata
    metadata = {**metadata, 'parsed_feed': _html_feed_result(extraction, body, board_url)}
    next_url = extraction.get('next_url')
    if not next_url or metadata['parsed_feed'].get('expected_partial') or not main_reading(extraction['jobs']):
        return metadata
    jobs = {str(job['id']): job for job in extraction['jobs']}
    urls = {canonical_page_url(job.get('url')) for job in extraction['jobs']}
    pagination = {'complete': False, 'page_limit': page_limit, 'pages': [], 'error': None}
    metadata['pagination'] = pagination
    visited = {canonical_page_url(url) for url in (board_url, metadata.get('final_url')) if url}
    windowed = True
    for _ in range(page_limit - 1):
        if canonical_page_url(next_url) in visited:
            pagination['error'] = 'The listing linked back to a page that was already read'
            break
        visited.add(canonical_page_url(next_url))
        try:
            page_metadata, page_body = request(next_url)
        except (OSError, ValueError, TypeError) as error:
            page_metadata, page_body = {'state': 'network_error', 'error': str(error)}, b''
        final_url = page_metadata.get('final_url') or next_url
        pagination['pages'].append({'url': final_url, 'state': page_metadata.get('state'),
                                    'status': page_metadata.get('status')})
        if page_metadata.get('state') != 'ok':
            pagination['error'] = 'Listing continuation failed: ' + str(
                page_metadata.get('error') or page_metadata.get('status') or page_metadata.get('state'))
            windowed = False
            break
        if not is_continuation(final_url, board_url):
            pagination['error'] = 'The next page redirected away from the listing'
            break
        try:
            extraction = extract_html_jobs(page_body, final_url)
        except (ValueError, TypeError) as error:
            pagination['error'] = 'Listing continuation could not be read: ' + str(error)
            windowed = False
            break
        added = 0
        for job in main_reading(extraction['jobs']):
            url = canonical_page_url(job.get('url'))
            if url is None or url in urls or url in visited or str(job['id']) in jobs:
                continue
            urls.add(url)
            jobs[str(job['id'])] = job
            added += 1
        if not added:
            pagination['error'] = 'The next page repeated the same jobs'
            break
        next_url = extraction.get('next_url')
        if not next_url:
            pagination['complete'] = True
            break
    else:
        pagination['error'] = 'Listing page cap reached'
    for job in jobs.values():
        job['raw_metadata'] = {**(job.get('raw_metadata') or {}), PAGINATED_KEY: True}
    metadata['parsed_feed'] = {'jobs': list(jobs.values()), 'complete': False, 'windowed': windowed}
    return metadata


def fetch_feed(client, provider, feed_url, board_url, *, conditional_headers=None, pace=None, page_limit=None):
    if provider == 'workday':
        from .workday import fetch_board
        return fetch_board(client, feed_url, board_url, pace=pace,
                           page_limit=workday_page_limit() if page_limit is None else max(1, int(page_limit)))
    if provider == 'onlyfy':
        from .onlyfy import fetch_board
        return fetch_board(client, feed_url, pace=pace,
                           page_limit=onlyfy_page_limit() if page_limit is None else max(1, int(page_limit)))
    if provider == 'arbeitnow':
        from .arbeitnow import PAGE_LIMIT, fetch_board
        return fetch_board(client, pace=pace, page_limit=PAGE_LIMIT if page_limit is None else max(1, int(page_limit)))
    query = None
    partial = False
    smartrecruiters_parts = smartrecruiters_query = None
    if provider == 'lever':
        try:
            if not isinstance(feed_url, str) or re.search(r'[\s\x00-\x1f\x7f]', feed_url):
                raise ValueError('Whitespace or control characters in Lever URL')
            parts = urlsplit(feed_url)
            if (parts.scheme != 'https' or parts.hostname not in {'api.lever.co', 'api.eu.lever.co'}
                    or parts.username or parts.password or parts.port not in (None, 443)
                    or parts.fragment or not re.fullmatch(r'/v0/postings/[A-Za-z0-9][A-Za-z0-9_.-]*', parts.path)
                    or re.search(r'%(?![0-9a-fA-F]{2})', parts.query)):
                raise ValueError('Expected an exact-host public Lever postings URL')
            pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
            query = dict(pairs)
            if len(query) != len(pairs) or any(not key or not value for key, value in pairs):
                raise ValueError('Ambiguous or empty Lever query value')
            for key in ('limit', 'skip'):
                if key in query and not re.fullmatch(r'0|[1-9][0-9]*', query[key]):
                    raise ValueError('Invalid Lever ' + key)
            if query.get('limit') == '0' or ('mode' in query and query['mode'] != 'json'):
                raise ValueError('Invalid Lever mode or limit')
            partial = (query.get('mode') != 'json' or query.get('limit') != '100'
                       or query.get('skip', '0') != '0'
                       or bool(set(query) - {'mode', 'limit', 'skip'}))
        except (ValueError, TypeError) as error:
            return {'url': feed_url, 'state': 'unsupported_api', 'error': str(error)}, b''
    elif provider == 'smartrecruiters':
        try:
            smartrecruiters_parts, smartrecruiters_query = _smartrecruiters_feed_parts(feed_url, board_url)
            if smartrecruiters_query['offset'] != '0':
                raise ValueError('A SmartRecruiters scan must start at offset zero')
        except (ValueError, TypeError) as error:
            return {'url': feed_url, 'state': 'unsupported_api', 'error': str(error)}, b''

    def request(url, headers=None):
        if pace:
            pace(url)
        if provider == 'browser_html':
            from .browser import render_public_page
            return render_public_page(client, url)
        if provider in SITE_FEED_PROVIDERS or (
                provider == 'schema_org' and urlsplit(url).path == SOFTGARDEN_FEED_PATH
                and urlsplit(url).scheme == 'https'):
            return client.get_site_feed(url, headers)
        if provider in _SINGLE_REQUEST_HTML_PROVIDERS:
            return _get_conditional(client, url, headers)
        return client.get_feed(url, headers) if headers else client.get_feed(url)

    metadata, body = request(feed_url, conditional_headers)
    if provider in PAGINATED_HTML_PROVIDERS:
        if metadata.get('state') != 'ok' or metadata.get('status') == 304:
            return metadata, body
        limit = html_listing_page_limit() if page_limit is None else max(1, int(page_limit))
        return _follow_html_listing(metadata, body, board_url, request, page_limit=limit), body
    if provider == 'successfactors':
        if metadata.get('state') != 'ok' or metadata.get('status') == 304:
            return metadata, body
        from .successfactors import confirm_inventory
        try:
            parsed = parse_feed(provider, body, metadata.get('final_url') or board_url)
        except ValueError as error:
            return {**metadata, 'schema_error': str(error)}, body
        return {**metadata, 'parsed_feed': confirm_inventory(client, parsed, board_url, pace=pace)}, body
    if provider == 'smartrecruiters':
        if metadata.get('state') != 'ok' or metadata.get('status') == 304:
            return metadata, body
        return _fetch_smartrecruiters_pages(client, feed_url, board_url, metadata, body, request,
                                             smartrecruiters_parts, smartrecruiters_query,
                                             page_limit=page_limit)
    if provider != 'lever' or metadata.get('state') != 'ok' or metadata.get('status') == 304:
        return metadata, body
    limit = lever_page_limit() if page_limit is None else max(1, int(page_limit))
    metadata = dict(metadata)
    pagination = {'complete': False, 'page_limit': limit, 'pages': [], 'error': None}
    metadata['pagination'] = pagination
    jobs, seen = [], set()
    current_url, page_meta, page_body = feed_url, metadata, body
    for page_index in range(limit):
        evidence = {key: page_meta[key] for key in ('state', 'status', 'capture') if key in page_meta}
        evidence['url'] = current_url
        pagination['pages'].append(evidence)
        if page_meta.get('state') != 'ok' or page_meta.get('status') == 304:
            pagination['error'] = 'Lever continuation failed: ' + str(page_meta.get('error') or page_meta.get('state'))
            break
        try:
            parsed = parse_feed(provider, page_body, board_url)
            for row, job in zip(json.loads(page_body), parsed['jobs']):
                job_id = row.get('id')
                if (not isinstance(job_id, (str, int)) or isinstance(job_id, bool)
                        or not str(job_id).strip()):
                    raise ValueError('Expected a stable Lever job ID')
                if not isinstance(job['title'], str) or not job['title'].strip():
                    raise ValueError('Expected a nonblank Lever job title')
                if not isinstance(job['url'], str):
                    raise ValueError('Expected a Lever job URL string')
                job_url = urlsplit(job['url'])
                if job_url.scheme not in {'http', 'https'} or not job_url.hostname:
                    raise ValueError('Expected an HTTP(S) Lever job URL with a host')
                if job.get('location') is None:
                    job['location'] = ''
                elif not isinstance(job['location'], str):
                    raise ValueError('Expected a Lever job location string or null')
                categories = row.get('categories') or {}
                for field in ('department', 'team', 'commitment'):
                    value = categories.get(field)
                    if value is not None and not isinstance(value, str):
                        raise ValueError('Expected a Lever ' + field + ' string or null')
                for field in ('description', 'department', 'employment_type', 'schedule',
                              'seniority', 'date_posted', 'salary', 'work_arrangement'):
                    value = job.get(field)
                    if value is not None and not isinstance(value, str):
                        raise ValueError('Expected a normalized Lever ' + field + ' string or null')
        except (ValueError, TypeError) as error:
            if page_index == 0:
                pagination['error'] = 'Lever schema error: ' + str(error)
                metadata['schema_error'] = str(error)
                return metadata, body
            pagination['error'] = 'Lever continuation schema error: ' + str(error)
            break
        evidence['items'] = len(parsed['jobs'])
        duplicate = False
        for job in parsed['jobs']:
            if job['id'] in seen:
                duplicate = True
            else:
                seen.add(job['id'])
                jobs.append(job)
        if duplicate:
            pagination['error'] = 'Lever duplicate IDs or non-progress during offset enumeration'
            break
        if partial:
            pagination['error'] = 'Lever URL represents a partial or filtered board scan'
            break
        if len(parsed['jobs']) > 100:
            pagination['error'] = 'Lever response exceeded the requested page limit'
            break
        if len(parsed['jobs']) < 100:
            pagination['complete'] = True
            break
        if page_index == limit - 1:
            pagination['error'] = 'Lever pagination page cap reached'
            break
        next_query = {**query, 'skip': str((page_index + 1) * 100)}
        current_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(next_query), ''))
        try:
            page_meta, page_body = request(current_url)
        except (OSError, ValueError, TypeError) as error:
            page_meta, page_body = {'state': 'network_error', 'error': str(error)}, b''
    metadata['parsed_feed'] = {'jobs': jobs, 'complete': pagination['complete']}
    return metadata, body


def _plain_text(value):
    if not isinstance(value, str) or not value.strip():
        return None
    value = re.sub(r"<[^>]*>", " ", html.unescape(value))
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


def _arrangement(value):
    text = " ".join(str(value or "").strip().casefold().split())
    if "hybrid" in text:
        return "hybrid"
    if any(marker in text for marker in ("remote", "work from home", "telecommute")) and not re.search(r"remote (?:options?|available)", text):
        return "remote"
    if any(marker in text for marker in ("on-site", "onsite", "on site", "office-based", "vor ort")):
        return "onsite"
    return None


def _add_metadata(job, values):
    metadata = {}
    for key, value in values.items():
        if isinstance(value, str):
            value = value.strip()
            if not value:
                continue
        elif value is None or value == [] or value == {}:
            continue
        job[key] = value
        if key not in {"description", "work_arrangement", "is_remote", "employment_type", "schedule",
                       "department", "seniority", "date_posted", "salary", "locations"}:
            metadata[key] = value
    if metadata:
        job["raw_metadata"] = metadata


def _personio_description(row):
    parts = []
    for node in row.findall("./jobDescriptions/jobDescription"):
        name = " ".join((node.findtext("name") or "").split())
        value = node.findtext("value")
        if value is None:
            value = "".join(node.itertext())
        cleaned = description_text(value)
        if cleaned and name and not cleaned.startswith("## "):
            cleaned = "## " + name + "\n" + cleaned
        if cleaned:
            parts.append(cleaned)
    return "\n\n".join(parts) or None


def _iso_date(value):
    if isinstance(value, (int, float)):
        from datetime import datetime, timezone
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        return value[:10] if value.strip() else None
    return None


def _xml_name(element):
    return element.tag.rsplit('}', 1)[-1].casefold() if isinstance(element.tag, str) else ''


def _xml_child(element, names):
    names = {name.casefold() for name in names}
    return next((child for child in list(element) if _xml_name(child) in names), None)


def _xml_child_text(element, names):
    child = _xml_child(element, names)
    if child is None:
        return None
    value = ''.join(child.itertext()).strip()
    return value or None


def _rss_date(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value.strip())
        except (TypeError, ValueError, OverflowError):
            return value[:80]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def _rss_hiring_organization(entry, feed_url):
    organization_node = _xml_child(entry, {
        'hiringorganization', 'hiring_organization', 'employer', 'company', 'organization',
    })
    name = None
    url = None
    careers_url = None
    if organization_node is not None:
        name = (_xml_child_text(organization_node, {'name', 'legalname', 'title'}) or
                (organization_node.text or '').strip())
        url = _xml_child_text(organization_node, {'url', 'website', 'homepage', 'sameas'})
        careers_url = _xml_child_text(organization_node, {'careersurl', 'careerurl', 'joburl'})
        if not url:
            url = organization_node.attrib.get('url') or organization_node.attrib.get('href')
    if not name:
        name = _xml_child_text(entry, {
            'companyname', 'employername', 'organizationname', 'hiringorganizationname',
        })
    url = url or _xml_child_text(entry, {'companyurl', 'employerurl', 'organizationurl'})
    careers_url = careers_url or _xml_child_text(entry, {'careersurl', 'careerurl', 'jobboardurl'})
    organization = {}
    clean_name = _plain_text(name.strip()) if name and name.strip() else None
    if clean_name:
        organization['name'] = clean_name[:300]
    for key, value in (('url', url), ('careers_url', careers_url)):
        if not value:
            continue
        try:
            absolute = urljoin(feed_url, value.strip())
            parts = urlsplit(absolute)
        except (AttributeError, TypeError, ValueError):
            continue
        if parts.scheme in {'http', 'https'} and parts.hostname and not parts.username and not parts.password:
            organization[key] = absolute[:2000]
    return organization or None


def _parse_rss(body, feed_url):
    if re.search(rb'<!\s*(?:DOCTYPE|ENTITY)\b', body, re.I):
        raise ValueError('RSS feeds with DTD or entity declarations are not supported')
    root = ET.fromstring(body)
    root_name = _xml_name(root)
    if root_name == 'feed':
        entries = [child for child in list(root) if _xml_name(child) == 'entry']
    elif root_name == 'rss':
        channel = _xml_child(root, {'channel'})
        if channel is None:
            raise ValueError('Expected an RSS channel')
        entries = [child for child in list(channel) if _xml_name(child) == 'item']
    elif root_name == 'rdf':
        entries = [child for child in list(root) if _xml_name(child) == 'item']
    else:
        raise ValueError('Expected an RSS, RDF or Atom feed')

    jobs = []
    for entry in entries:
        title = _plain_text(_xml_child_text(entry, {'title'}))
        link_nodes = [child for child in list(entry) if _xml_name(child) == 'link']
        link_node = next((child for child in link_nodes
                          if child.attrib.get('href') and child.attrib.get('rel', 'alternate') == 'alternate'), None)
        if link_node is None:
            link_node = next((child for child in link_nodes
                              if child.attrib.get('rel', '').casefold() != 'self'
                              and (child.attrib.get('href') or ''.join(child.itertext()).strip())), None)
        link_value = None
        if link_node is not None:
            link_value = link_node.attrib.get('href') or ''.join(link_node.itertext()).strip()
        identifier = _xml_child_text(entry, {'guid', 'id'})
        try:
            identifier_url = identifier if identifier and urlsplit(identifier).scheme in {'http', 'https'} else ''
            if not link_value and not identifier_url:
                continue
            job_url = urljoin(feed_url, link_value or identifier_url)
            parts = urlsplit(job_url)
        except ValueError:
            continue
        if (not title or parts.scheme not in {'http', 'https'} or not parts.hostname
                or parts.username or parts.password):
            continue

        raw_identifier = identifier or job_url
        external_id = raw_identifier.strip()
        if len(external_id) > 255:
            external_id = 'rss:' + hashlib.sha256(external_id.encode('utf-8')).hexdigest()

        description_source = _xml_child_text(entry, {'description', 'summary', 'content', 'encoded'})
        description = description_text(description_source)
        if description:
            description = description[:4000]
        location = _plain_text(_xml_child_text(entry, {'location', 'city', 'locality', 'joblocation', 'job_location'}))
        postal_code = None
        if not location and description:
            match = re.search(r'\b(?:Ort|Standort|Arbeitsort)\s*:\s*([^|;\n]+)', description, re.I)
            location = match.group(1).strip() if match else None
        if location:
            match = re.fullmatch(r'(\d{5})\s+(.+)', location.strip())
            if match:
                postal_code, location = match.group(1), match.group(2).strip()
        date_value = _xml_child_text(entry, {'pubdate', 'published', 'updated', 'date'})
        categories = []
        for child in list(entry):
            if _xml_name(child) == 'category':
                category = child.attrib.get('term') or ''.join(child.itertext()).strip()
                if category:
                    categories.append(category)
        metadata = {'source': 'rss', 'source_feed_url': feed_url,
                    'source_item_id': identifier, 'categories': categories or None,
                    'postal_code': postal_code}
        organization = _rss_hiring_organization(entry, feed_url)
        if organization:
            metadata['hiring_organization'] = organization
        if location:
            metadata['location_source'] = 'rss_item'
        job = {'id': external_id, 'title': title, 'url': job_url,
               'raw_metadata': {key: value for key, value in metadata.items() if value is not None}}
        if description:
            job['description'] = description
        if date_value:
            job['date_posted'] = _rss_date(date_value)
        if location:
            job['location'] = location
            job['locations'] = [{'label': location, 'country_code': 'DE'}]
        jobs.append(job)

    return {'jobs': jobs, 'complete': False, 'windowed': True}


def _recruitee_host(host):
    return (bool(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.recruitee\.com', host))
            and host.split('.')[0] not in {'api', 'app', 'static', 'cdn', 'www', 'assets'})


def _recruitee_url(value):
    if not isinstance(value, str) or re.search(r'[\s\x00-\x1f\x7f\\]', value):
        raise ValueError('Invalid Recruitee URL')
    parts = urlsplit(value)
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
            or parts.port not in (None, 443) or parts.query or parts.fragment
            or not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}', parts.hostname)):
        raise ValueError('Expected an unambiguous public HTTPS Recruitee URL')
    return parts


def _lever_description(row):
    parts = [description_text(row.get('description') or row.get('descriptionPlain'))]
    for item in row.get('lists') or []:
        if not isinstance(item, dict):
            continue
        heading = " ".join(str(item.get('text') or '').split())
        content = item.get('content')
        if isinstance(content, str) and content.strip() and not re.search(r'<li\b', content, re.I):
            content = '<ul>' + content + '</ul>'
        body = description_text(content)
        if body:
            parts.append(('## ' + heading + '\n' if heading else '') + body)
    parts.append(description_text(row.get('additional') or row.get('additionalPlain')))
    return '\n\n'.join(part for part in parts if part) or None


def _recruitee_description(row):
    sections = []
    for key in ('description', 'requirements'):
        value = row.findtext(key) or ''
        value = re.sub(r'<(script|style)\b[^>]*>.*?</\1\s*>', '', value, flags=re.I | re.S)
        value = re.sub(r'<li\b[^>]*>\s*(?:<p\b[^>]*>)?', '\n- ', value, flags=re.I)
        value = re.sub(r'</?(?:p|h[1-6]|ul|ol|div|li)\b[^>]*>|<br\b[^>]*>', '\n', value, flags=re.I)
        value = html.unescape(re.sub(r'<[^>]*>', '', value))
        lines = [' '.join(line.split()) for line in value.splitlines() if line.strip()]
        if lines:
            sections.append('\n'.join(lines))
    return '\n\n'.join(sections) or None


def _parse_recruitee(body, board_url):
    board = _recruitee_url(board_url)
    if not _recruitee_host(board.hostname) or board.path not in ('', '/'):
        raise ValueError('Expected the canonical Recruitee tenant board')
    text = body.decode('utf-8-sig') if isinstance(body, bytes) else body
    if re.search(r'<!DOCTYPE|<!ENTITY', text, re.I):
        raise ValueError('Unexpected Recruitee XML declaration')
    root = ET.fromstring(text)
    if root.tag != 'offers' or root.attrib or (root.text or '').strip():
        raise ValueError('Expected complete Recruitee offers XML')
    fields = set('id slug title description requirements highlight location country city country_code state_code postal_code remote hybrid on_site department employment_type_code category experience_code education_code salary tags min_hours max_hours min_hours_per_week max_hours_per_week company_name careers_url apply_url mailbox_email created_at updated_at published_at close_at locations'.split())
    jobs, seen, slugs = [], set(), set()
    for row in root:
        if (row.tag != 'offer' or row.attrib or (row.text or '').strip() or (row.tail or '').strip()
                or any(node.tag not in fields or node.attrib or (node.tail or '').strip() for node in row)
                or len({node.tag for node in row}) != len(row)):
            raise ValueError('Unexpected Recruitee offer schema or pagination')
        for node in row:
            if node.tag not in {'locations', 'salary', 'tags'} and len(node):
                raise ValueError('Expected scalar Recruitee field')
            if node.tag in {'locations', 'salary', 'tags'}:
                allowed = {'locations': {'location'}, 'salary': {'min', 'max', 'currency', 'period'}, 'tags': {'tag'}}[node.tag]
                if (node.text or '').strip() or any(child.tag not in allowed or child.attrib or (child.tail or '').strip() for child in node):
                    raise ValueError('Unexpected Recruitee collection')
                for child in node:
                    if node.tag == 'locations':
                        location_fields = {'id', 'country_code', 'state_code', 'country', 'state', 'name', 'street', 'postal_code', 'city', 'note'}
                        if ((child.text or '').strip() or len({field.tag for field in child}) != len(child)
                                or any(field.tag not in location_fields or field.attrib or len(field) or (field.tail or '').strip() for field in child)):
                            raise ValueError('Unexpected Recruitee location')
                    elif len(child):
                        raise ValueError('Expected scalar Recruitee collection item')
        values = {node.tag: (node.text or '').strip() for node in row}
        job_id, slug, title = (values.get(key, '') for key in ('id', 'slug', 'title'))
        if not re.fullmatch(r'[1-9][0-9]*', job_id) or job_id in seen or slug in slugs or not title or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', slug):
            raise ValueError('Missing or ambiguous Recruitee job identity')
        seen.add(job_id)
        slugs.add(slug)
        careers = _recruitee_url(values.get('careers_url'))
        apply = _recruitee_url(values.get('apply_url'))
        if (careers.path != '/o/' + slug or apply.path != careers.path + '/c/new'
                or careers.hostname != apply.hostname
                or (careers.hostname.endswith('.recruitee.com') and careers.hostname != board.hostname)):
            raise ValueError('Recruitee job URLs disagree with their tenant or slug')
        for flag in ('remote', 'hybrid', 'on_site'):
            if values.get(flag, '') not in ('', 'true', 'false'):
                raise ValueError('Unexpected Recruitee work arrangement flag')
        close_at_iso = None
        if values.get('close_at'):
            close_at_raw = values['close_at']
            try:
                if re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC', close_at_raw):
                    parsed_close = datetime.strptime(close_at_raw, '%Y-%m-%d %H:%M:%S UTC').replace(tzinfo=timezone.utc)
                    close_at_iso = parsed_close.isoformat()
                elif re.fullmatch(r'\d{4}-\d{2}-\d{2}', close_at_raw):
                    datetime.strptime(close_at_raw, '%Y-%m-%d')
                    close_at_iso = close_at_raw
                else:
                    parsed_close = datetime.fromisoformat(close_at_raw.replace('Z', '+00:00'))
                    if parsed_close.tzinfo is None:
                        parsed_close = parsed_close.replace(tzinfo=timezone.utc)
                    close_at_iso = parsed_close.isoformat()
            except ValueError as error:
                raise ValueError('Invalid Recruitee close_at timestamp') from error
        if re.search(r'\binitiativ(?:bewerbung(?:en)?|application)\b', title, re.I) or re.fullmatch(
                r'(?:initiative|unsolicited|general|speculative|open)\s+application(?:\s*\([^)]*\))?|(?:join (?:our )?)?talent (?:pool|community|network)(?:\s*\([^)]*\))?', title, re.I):
            continue
        locations = []
        for source in [row, *row.findall('./locations/location')]:
            label, country = (source.findtext('city') or '').strip(), (source.findtext('country_code') or '').strip()
            if country and not re.fullmatch(r'[A-Z]{2}', country):
                raise ValueError('Invalid Recruitee country code')
            if label:
                location = {'label': label, **({'country_code': country} if country else {})}
                if location not in locations:
                    locations.append(location)
        arrangement = next((name for flag, name in [('hybrid', 'hybrid'), ('remote', 'remote'), ('on_site', 'onsite')]
                            if values.get(flag) == 'true'), None)
        date = values.get('published_at')
        if date:
            date = datetime.strptime(date, '%Y-%m-%d %H:%M:%S UTC').date().isoformat()
        job = {'id': job_id, 'title': title, 'url': 'https://' + board.hostname + '/o/' + slug,
               'location': values.get('location') or values.get('city') or ''}
        _add_metadata(job, {
            'description': _recruitee_description(row), 'locations': locations or None,
            'department': values.get('department'), 'employment_type': values.get('employment_type_code'),
            'date_posted': date, 'work_arrangement': arrangement,
            'is_remote': arrangement == 'remote' if arrangement else None,
            **({'valid_through': close_at_iso} if close_at_iso else {}),
            **{key: values.get(key) for key in ('careers_url', 'apply_url', 'company_name', 'country', 'country_code', 'remote', 'hybrid', 'on_site')},
        })
        jobs.append(job)
    return {'jobs': jobs, 'complete': True}


def identify(url):
    p = urlsplit(url)
    host = (p.hostname or '').lower()
    greenhouse_embeds = {'boards.greenhouse.io', 'boards.eu.greenhouse.io'}
    if re.search(r'\.(js|css|png|jpg|svg|woff2?)(?:$)', p.path, re.I) and not (host in greenhouse_embeds and p.path.startswith('/embed/')):
        return None
    parts = p.path.strip('/').split('/')
    tenant = parts[0]
    provider = feed = board = None
    gh_job_id = parse_qs(p.query).get('gh_jid', [''])[0]
    if (host == 'careers.telekom.com' and p.scheme == 'https' and not p.username and not p.password
            and p.port in (None, 443) and not p.fragment
            and re.fullmatch(r'/(de|en)/jobs/?', p.path)):
        try:
            filters = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        if (len(filters) > 1 or any(key != 'location' or not value.strip() or
                                  re.search(r'[\x00-\x1f\x7f]', value) for key, value in filters)):
            return None
        provider, tenant = 'telekom', host
        locale = parts[0]
        board = f'https://{host}/{locale}/jobs'
        feed = f'https://{host}/api/jobs-proxy/keyword_search?locale={locale}'
        if filters:
            feed += '&'+urlencode(filters)
    elif re.fullmatch(r'[0-9]+',gh_job_id or '') and re.search(r'apply|application|bewerbung',p.path,re.I):
        provider = 'greenhouse'
        tenant = None
        board = f'{p.scheme}://{p.netloc}'
    elif host == 'boards-api.greenhouse.io' and len(parts) >= 4 and parts[:2] == ['v1','boards']:
        tenant = parts[2]
        if re.fullmatch(r'[\w-]+', tenant):
            provider = 'greenhouse'
            board = f'https://job-boards.greenhouse.io/{tenant}'
            feed = f'https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs?content=true'
    elif host in greenhouse_embeds | {'job-boards.greenhouse.io', 'job-boards.eu.greenhouse.io'}:
        if tenant == 'embed':
            tenant = parse_qs(p.query).get('for', [''])[0]
        if tenant and re.fullmatch(r'[\w-]+', tenant):
            provider = 'greenhouse'
            board_host = 'job-boards.eu.greenhouse.io' if host == 'job-boards.eu.greenhouse.io' else 'job-boards.greenhouse.io'
            board = f'https://{board_host}/{tenant}'
            feed = f'https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs?content=true'
    elif host in {'jobs.lever.co', 'jobs.eu.lever.co'} and re.fullmatch(r'[\w-]+', tenant):
        provider = 'lever'
        region = 'eu.' if host == 'jobs.eu.lever.co' else ''
        board = f'https://jobs.{region}lever.co/{tenant}'
        feed = f'https://api.{region}lever.co/v0/postings/{tenant}?mode=json&limit=100'
    elif re.fullmatch(r'[\w-]+\.jobs\.personio\.(de|com)', host):
        provider = 'personio'
        tenant = host.split('.')[0]
        board = f'https://{host}'
        feed = board + '/xml'
        scoped_posting = re.fullmatch(r'/job/(\d+)/?', p.path)
        if scoped_posting:
            board += '/job/' + scoped_posting[1]
    elif host == 'jobs.ashbyhq.com' and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', tenant):
        provider = 'ashby'
        board = f'https://{host}/{tenant}'
        feed = f'https://api.ashbyhq.com/posting-api/job-board/{tenant}'
    elif host.endswith('.myworkdayjobs.com'):
        from .workday import board_from_page
        workday = board_from_page(url)
        if workday is None:
            return None
        provider, tenant, board, feed = 'workday', workday.tenant, workday.board_url, workday.feed_url
    elif onlyfy_board_from_page(url) is not None:
        onlyfy = onlyfy_board_from_page(url)
        provider, tenant, board, feed = 'onlyfy', onlyfy.tenant, onlyfy.board_url, onlyfy.feed_url
    elif softgarden_site := _SOFTGARDEN_SITE.fullmatch(host):
        provider, tenant, board = 'softgarden', softgarden_site[1], f'https://{host}'
        feed = board + SOFTGARDEN_FEED_PATH
    elif p.path == SUCCESSFACTORS_FEED_PATH and p.scheme == 'https' and not p.query and p.netloc.casefold() == host:
        provider, tenant, board = 'successfactors', host, f'https://{host}'
        feed = board + p.path
    elif host.endswith('.recruitee.com'):
        try:
            port = p.port
        except ValueError:
            return None
        if (not _recruitee_host(host) or p.scheme not in {'http', 'https'} or p.username or p.password
                or port not in (None, 443) or re.search(r'[\s\x00-\x1f\x7f\\]', url)
                or not (re.fullmatch(r'/(?:l/[a-z]{2}/)?(?:o/[a-z0-9][a-z0-9-]*/?)?', p.path or '/')
                        or (p.path == '/api/feeds/offers.xml' and not p.query and not p.fragment))):
            return None
        provider, tenant, board = 'recruitee', host.split('.')[0], f'https://{host}'
        feed = board + '/api/feeds/offers.xml'
    else:
        suffixes = {'softgarden.io':'softgarden',
                    'softgarden.de':'softgarden',
                    'helixjobs.com':'helix',
                    'successfactors.eu':'successfactors', 'successfactors.com':'successfactors'}
        for suffix, name in suffixes.items():
            if host.endswith('.' + suffix):
                if host.split('.')[0] in {'api','app','static','cdn','www','assets'}: continue
                if name == 'softgarden' and host in {'jhfiles.s3.softgarden.de', 'jobdb.softgarden.de'}: continue
                if name == 'softgarden' and (host.split('.')[0] == 'certificate' or re.search(r'/(?:imprint|impressum|data-security|privacy|datenschutz|agb|terms?|sign-in|sign-up|login|register)(?:/|$)',p.path,re.I)): continue
                if name == 'successfactors':
                    tenant = parse_qs(p.query).get('company', [''])[0]
                    if not tenant or not re.search(r'career',p.path,re.I): continue
                else:
                    tenant = host.split('.')[0]
                provider, board = name, url
                break
        if host in {'jobs.smartrecruiters.com', 'careers.smartrecruiters.com'} and tenant:
            try:
                port = p.port
            except ValueError:
                return None
            utilities = {'cdn-cgi', 'external-referrals', 'oneclick-ui'}
            if (p.scheme != 'https' or p.username or p.password or port not in (None, 443)
                    or re.search(r'[\s\x00-\x1f\x7f\\]', url)):
                return None
            if tenant.casefold() in utilities:
                if (tenant.casefold() not in {'external-referrals', 'oneclick-ui'} or len(parts) != 5
                        or parts[1] != 'company' or parts[3] != 'publication'
                        or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', parts[2])
                        or parts[2].casefold() in utilities
                        or not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', parts[4])):
                    return None
                tenant = parts[2]
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', tenant):
                provider, board = 'smartrecruiters', f'https://careers.smartrecruiters.com/{tenant}'
                feed = (f'https://api.smartrecruiters.com/v1/companies/{tenant}/postings'
                        '?limit=100&offset=0&destination=PUBLIC')
    if not provider:
        return None
    return {'provider':provider, 'tenant':tenant, 'board_url':board, 'feed_url':feed}


def _parse_smartrecruiters(body, board_url):
    board = urlsplit(board_url)
    tenant_match = re.fullmatch(r'/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?', board.path)
    if (board.scheme != 'https' or board.hostname != 'careers.smartrecruiters.com'
            or board.port not in (None, 443) or board.username or board.password
            or board.query or board.fragment or not tenant_match):
        raise ValueError('Expected a canonical SmartRecruiters employer board')
    tenant = tenant_match[1]
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError('Expected a SmartRecruiters postings result')
    offset, limit, total = data.get('offset'), data.get('limit'), data.get('totalFound')
    rows = data.get('content')
    if (not isinstance(offset, int) or isinstance(offset, bool) or offset < 0
            or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100
            or not isinstance(total, int) or isinstance(total, bool) or total < 0
            or not isinstance(rows, list) or len(rows) > limit or offset + len(rows) > total):
        raise ValueError('Invalid SmartRecruiters offset, limit, totalFound, or content')
    if total > offset and not rows:
        return {'jobs': [], 'complete': False}

    jobs, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Expected a SmartRecruiters posting object')
        raw_id, title, visibility = row.get('id'), row.get('name'), row.get('visibility')
        if (not isinstance(raw_id, (str, int)) or isinstance(raw_id, bool)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', str(raw_id))
                or not isinstance(title, str) or not title.strip() or visibility != 'PUBLIC'):
            raise ValueError('Missing stable public SmartRecruiters posting identity or title')
        job_id = str(raw_id)
        if job_id in seen:
            raise ValueError('Duplicate SmartRecruiters posting ID')
        seen.add(job_id)

        company = row.get('company')
        if (not isinstance(company, dict) or not isinstance(company.get('identifier'), str)
                or company['identifier'].casefold() != tenant.casefold()):
            raise ValueError('SmartRecruiters posting company does not match the configured tenant')
        company_name = company.get('name')
        if company_name is not None and not isinstance(company_name, str):
            raise ValueError('Invalid SmartRecruiters company name')
        ref = row.get('ref')
        expected_ref = f'/v1/companies/{tenant}/postings/{job_id}'
        if not isinstance(ref, str):
            raise ValueError('Missing SmartRecruiters posting reference')
        ref_parts = urlsplit(ref)
        if (ref_parts.scheme != 'https' or ref_parts.hostname != 'api.smartrecruiters.com'
                or ref_parts.port not in (None, 443) or ref_parts.username or ref_parts.password
                or ref_parts.path.casefold() != expected_ref.casefold() or ref_parts.query or ref_parts.fragment):
            raise ValueError('Unexpected SmartRecruiters posting reference')

        location = row.get('location')
        if location is None:
            location = {}
        if not isinstance(location, dict):
            raise ValueError('Invalid SmartRecruiters location')
        location_fields = ('city', 'region', 'country', 'fullLocation')
        if any(location.get(key) is not None and not isinstance(location.get(key), str) for key in location_fields):
            raise ValueError('Invalid SmartRecruiters location text')
        for key in ('remote', 'hybrid'):
            if location.get(key) is not None and not isinstance(location.get(key), bool):
                raise ValueError('Invalid SmartRecruiters work arrangement')
        city, region, country = ((location.get(key) or '').strip() for key in ('city', 'region', 'country'))
        from .html_jobs import _country_code
        country_code = _country_code(country)
        country_label = 'Germany' if country_code == 'DE' and len(country) <= 3 else country
        if country and len(country) <= 3 and country_code and country_code != 'DE':
            country_label = country_code
        label = ((location.get('fullLocation') or '').strip()
                 or ', '.join(value for value in (city, region, country_label) if value))
        normalized_locations = [{'label': label, **({'country_code': country_code} if country_code else {})}] if label else []
        arrangement = ('hybrid' if location.get('hybrid') is True else
                       'remote' if location.get('remote') is True else None)

        def category_label(key):
            value = row.get(key)
            if value is None:
                return None
            if not isinstance(value, dict):
                raise ValueError('Invalid SmartRecruiters ' + key)
            label = value.get('label')
            if label is not None and not isinstance(label, str):
                raise ValueError('Invalid SmartRecruiters ' + key + ' label')
            return label

        employer = {'name': company_name.strip()} if isinstance(company_name, str) and company_name.strip() else None
        job = {
            'id': job_id, 'title': title.strip(),
            'url': f'https://jobs.smartrecruiters.com/{tenant}/{job_id}',
            'location': label,
        }
        _add_metadata(job, {
            'department': category_label('department'),
            'employment_type': category_label('typeOfEmployment'),
            'seniority': category_label('experienceLevel'),
            'date_posted': _iso_date(row.get('releasedDate')),
            'work_arrangement': arrangement,
            'is_remote': True if arrangement == 'remote' else None,
            'locations': normalized_locations or None,
            'country_code': country_code,
            'hiring_organization': employer,
            'smartrecruiters_ref': ref,
            'requisition_id': row.get('refNumber') if isinstance(row.get('refNumber'), str) else None,
        })
        jobs.append(job)
    return {'jobs': jobs, 'complete': offset == 0 and len(rows) == total}


def parse_feed(provider, body, board_url):
    jobs = []
    complete = True
    try:
        if provider == 'rss':
            return _parse_rss(body, board_url)
        if provider == 'germantechjobs':
            from .germantechjobs import parse_feed as parse_germantechjobs
            return parse_germantechjobs(body)
        if provider == 'smartrecruiters':
            return _parse_smartrecruiters(body, board_url)
        if provider == 'telekom':
            board = urlsplit(board_url)
            if (board.scheme != 'https' or board.netloc != 'careers.telekom.com' or
                    not re.fullmatch(r'/(de|en)/jobs', board.path) or board.query or board.fragment):
                raise ValueError('Expected canonical Telekom career board')
            data = json.loads(body)
            if not isinstance(data, dict) or data.get('status_code') != 200 or not isinstance(data.get('data'), dict):
                raise ValueError('Expected Telekom keyword search result mapping')
            for job_id, row in data['data'].items():
                if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', job_id) or not isinstance(row, dict) or
                        any(not isinstance(row.get(key), str) or not row[key].strip()
                            for key in ('company', 'job_title', 'city', 'location'))):
                    raise ValueError('Missing stable Telekom identity, employer, title or location')
                title = row['job_title'].strip()
                from .html_jobs import _INITIATIVE_APPLICATION, _TALENT_POOL
                if _INITIATIVE_APPLICATION.search(title) or _TALENT_POOL.search(title):
                    continue
                slug = re.sub(r'[^a-zA-Z0-9-]', '', re.sub(r'[\s/%]', '-', title))
                slug = re.sub(r'-+', '-', slug).strip('-').lower()
                if not slug:
                    raise ValueError('Missing Telekom detail slug')
                job = {'id':job_id, 'title':title, 'url':board_url+'/'+slug+'-'+job_id,
                       'location':row['location'].strip(),
                       'locations':[{'label':city.strip()} for city in row['city'].split(',') if city.strip()],
                       'raw_metadata':{'hiring_organization':{'name':row['company'].strip()},
                                       'extraction_method':'telekom_keyword_search'}}
                for key, field in [('job_type','employment_type'), ('category','department'), ('experience_level','seniority')]:
                    if isinstance(row.get(key), str) and row[key].strip():
                        job[field] = row[key].strip()
                jobs.append(job)
            return {'jobs':jobs, 'complete':False, 'expected_partial':True}
        if provider == 'successfactors':
            from .successfactors import parse_feed as parse_successfactors
            return parse_successfactors(body, board_url)
        if provider == 'recruitee':
            return _parse_recruitee(body, board_url)
        if provider in {'html_jobs', 'external_html', 'browser_html'}:
            from .html_jobs import extract_html_jobs
            return _html_feed_result(extract_html_jobs(body, board_url), body, board_url)
        if provider == 'personio':
            root = ET.fromstring(body)
            if root.tag != 'workzag-jobs':
                raise ValueError('Expected Personio workzag-jobs XML')
            source = urlsplit(board_url)
            posting_scope = re.fullmatch(r'/job/(\d+)/?', source.path)
            public_root = urlunsplit((source.scheme, source.netloc, '', '', ''))
            for row in root.findall('position'):
                job_id, title = row.findtext('id'), row.findtext('name')
                if not job_id or not title:
                    raise ValueError('Missing Personio job ID or name')
                if posting_scope and job_id != posting_scope[1]:
                    continue
                location = row.findtext('office') or ''
                job = {'id':job_id, 'title':title,
                       'url':public_root+'/job/'+job_id,
                       'location':location}
                arrangement = _arrangement(location)
                from .html_jobs import _country_code
                country = _country_code(row.findtext('country')) or _country_code(re.sub(r'\s*\([^)]*\)\s*$', '', location))
                _add_metadata(job, {
                    'personio_posting_scope': job_id if posting_scope else None,
                    'department': row.findtext('department'),
                    'employment_type': row.findtext('employmentType') or row.findtext('recruitingCategory'),
                    'schedule': row.findtext('schedule'),
                    'seniority': row.findtext('seniority'),
                    'date_posted': _iso_date(row.findtext('createdAt')),
                    'description': _personio_description(row),
                    'work_arrangement': arrangement or ('onsite' if location else None),
                    'is_remote': arrangement == 'remote' if arrangement else None,
                    'keywords': row.findtext('keywords'),
                    'office': location or None,
                    'country': row.findtext('country'),
                    'locations': [{'label': location, 'country_code': country}] if location and country else None,
                    'occupation': row.findtext('occupation'),
                    'recruiting_category': row.findtext('recruitingCategory'),
                })
                jobs.append(job)
            if posting_scope:
                return {'jobs':jobs,'complete':False,'expected_partial':True}
        else:
            data = json.loads(body)
            if provider in {'schema_org', 'softgarden'}:
                if data.get('@type') != 'DataFeed' or not isinstance(data.get('dataFeedElement'), (list, dict)):
                    raise ValueError('Expected schema.org DataFeed with dataFeedElement')
                rows = data['dataFeedElement']
                if isinstance(rows, dict): rows = [rows]
                total = data.get('numberOfItems', len(rows))
                complete = total == len(rows)
                for entry in rows:
                    posting = entry.get('item') if isinstance(entry, dict) and entry.get('@type') == 'DataFeedItem' else entry
                    if not isinstance(posting, dict) or posting.get('@type') != 'JobPosting':
                        raise ValueError('Expected JobPosting in DataFeed')
                    identifier = posting.get('identifier')
                    job_id = identifier.get('value') if isinstance(identifier, dict) else identifier
                    from .html_jobs import _schema_locations
                    source_locations = _schema_locations(posting.get('jobLocation'))
                    locations = [item['label'] for item in source_locations]
                    job = {'id':str(job_id or posting.get('url','')), 'title':posting.get('title'),
                           'url':posting.get('url'), 'location':'; '.join(locations)}
                    if source_locations:
                        job['locations'] = source_locations
                    _add_metadata(job, {
                        'date_posted': _iso_date(posting.get('datePosted')),
                        'employment_type': ', '.join(item for item in posting['employmentType'] if isinstance(item, str)) if isinstance(posting.get('employmentType'), list) else _plain_text(posting.get('employmentType')),
                        'description': description_text(posting.get('description')),
                        'work_arrangement': 'remote' if posting.get('jobLocationType') == 'TELECOMMUTE' else None,
                        'is_remote': True if posting.get('jobLocationType') == 'TELECOMMUTE' else None,
                        'salary': json.dumps(posting.get('baseSalary'), ensure_ascii=False) if posting.get('baseSalary') else None,
                        'job_location_type': posting.get('jobLocationType'),
                        'validThrough': posting.get('validThrough'),
                        'valid_through': posting.get('validThrough'),
                        'applicantLocationRequirements': posting.get('applicantLocationRequirements'),
                        **{key: posting[key] for key in ('skills', 'qualifications', 'experienceRequirements', 'educationRequirements') if key in posting},
                    })
                    if source_locations:
                        job['locations'] = source_locations
                    if not job['title'] or not job['id'] or not job['url'] or urlsplit(job['url']).scheme not in {'http', 'https'}:
                        raise ValueError('Invalid schema.org JobPosting')
                    jobs.append(job)
                return {'jobs':jobs,'complete':complete}
            rows = data if provider == 'lever' else data['jobs']
            if not isinstance(rows, list):
                raise ValueError('Expected a jobs array')
            for row in rows:
                if provider == 'greenhouse':
                    job = {'id':str(row['id']), 'title':row['title'], 'url':row['absolute_url'],
                           'location':(row.get('location') or {}).get('name', '')}
                    departments = row.get('departments') or []
                    offices = row.get('offices') or []
                    locations = []
                    seen_locations = set()
                    for office in offices:
                        name = office.get('name') if isinstance(office, dict) else None
                        if name and name.strip().casefold() not in seen_locations:
                            seen_locations.add(name.strip().casefold())
                            from .html_jobs import _country_code
                            country = _country_code(office.get('country_code') or office.get('country')) or _country_code(re.sub(r'\s*\([^)]*\)\s*$', '', name))
                            locations.append({'label':name.strip(), **({'country_code': country} if country else {})})
                    address = (row.get('location') or {}).get('name') or ''
                    address_localities = re.findall(r'\b\d{5}\s+([^,;]+)', address)
                    for locality in address_localities:
                        locality = locality.strip()
                        if locality and locality.casefold() not in seen_locations:
                            seen_locations.add(locality.casefold())
                            locations.append({'label':locality})
                    normalized_address = address.strip().casefold()
                    office_labels = [
                        item['label'].casefold() for item in locations
                        if isinstance(item, dict) and item.get('label')
                    ]
                    address_is_an_office_label = any(
                        normalized_address == label
                        or normalized_address.startswith(label + ',')
                        or normalized_address.startswith(label + ' -')
                        or label.startswith(normalized_address + ' -')
                        for label in office_labels
                    )
                    if address.strip() and not address_localities and not address_is_an_office_label:
                        if normalized_address not in seen_locations:
                            seen_locations.add(normalized_address)
                            locations.append({'label':address.strip()})
                    from .html_jobs import _country_code
                    remote_scope = []
                    for source_location in address.split(';'):
                        if _arrangement(source_location) != 'remote':
                            continue
                        code = _country_code(re.sub(r'\s*\([^)]*\)\s*$', '', source_location).strip())
                        if code and code not in remote_scope:
                            remote_scope.append(code)
                    arrangement = (_arrangement(address) if address.strip() else
                                   _arrangement(' '.join(item.get('name','') for item in offices if isinstance(item, dict))))
                    posting_meta = row.get('metadata') or []
                    meta_map = {str(item.get('name','')).casefold(): item.get('value')
                                for item in posting_meta if isinstance(item, dict)}
                    _add_metadata(job, {
                        'department': ', '.join(item.get('name','') for item in departments if isinstance(item, dict) and item.get('name')),
                        'work_arrangement': arrangement,
                        'is_remote': True if arrangement == 'remote' else None,
                        'description': description_text(row.get('content')),
                        'salary': next((str(value) for key,value in meta_map.items() if 'salary' in key or 'compensation' in key), None),
                        'updated_at': row.get('updated_at'),
                        'requisition_id': str(row['requisition_id']) if row.get('requisition_id') is not None else None,
                        'locations': locations or None,
                        'offices': offices,
                        'remote_country_codes': remote_scope or None,
                        'remote_scope_source': 'greenhouse_location' if remote_scope else None,
                    })
                elif provider == 'lever':
                    categories = row.get('categories') or {}
                    job = {'id':str(row['id']), 'title':row['text'], 'url':row['hostedUrl'],
                           'location':categories.get('location', '')}
                    arrangement = _arrangement(row.get('workplaceType'))
                    salary_range = row.get('salaryRange')
                    _add_metadata(job, {
                        'department': categories.get('department') or categories.get('team'),
                        'employment_type': categories.get('commitment'),
                        'work_arrangement': arrangement,
                        'is_remote': True if arrangement == 'remote' else None,
                        'description': _lever_description(row),
                        'date_posted': _iso_date(row.get('createdAt')),
                        'salary': json.dumps(salary_range, ensure_ascii=False) if salary_range else None,
                        'workplace_type': row.get('workplaceType'),
                        'categories': categories,
                    })
                elif provider == 'ashby':
                    if row.get('isListed') is False:
                        continue
                    job = {'id':str(row.get('id') or row['jobUrl']), 'title':row['title'],
                           'url':row['jobUrl'], 'location':row.get('location', '')}
                    arrangement = _arrangement(row.get('workplaceType'))
                    if row.get('isRemote') is True:
                        arrangement = 'remote'
                    secondary_locations = row.get('secondaryLocations') or []
                    normalized_locations = []
                    for item in secondary_locations:
                        if isinstance(item, dict) and item.get('location'):
                            normalized_locations.append({'label': item['location']})
                    _add_metadata(job, {
                        'department': row.get('departmentName') or row.get('teamName'),
                        'employment_type': row.get('employmentType'),
                        'work_arrangement': arrangement,
                        'is_remote': True if arrangement == 'remote' else None,
                        'description': description_text(row.get('descriptionHtml') or row.get('descriptionPlain') or row.get('description')),
                        'date_posted': _iso_date(row.get('publishedAt')),
                        'salary': row.get('compensationTierSummary'),
                        'locations': normalized_locations if normalized_locations else None,
                        'workplace_type': row.get('workplaceType'),
                    })
                else:
                    raise ValueError('Unsupported feed provider')
                if not job['title'] or not job['id'] or urlsplit(job['url']).scheme not in {'http', 'https'}:
                    raise ValueError('Invalid job record')
                jobs.append(job)
            if provider == 'lever':
                complete = len(rows) < 100
            if provider == 'greenhouse':
                complete = data.get('meta', {}).get('total', len(rows)) == len(rows)
        return {'jobs':jobs, 'complete':complete}
    except (KeyError, TypeError, AttributeError, ET.ParseError) as error:
        raise ValueError(f'Unexpected {provider} schema: {error}') from error
