import heapq
import html
import itertools
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit, urlunsplit
from .ats import SITE_FEED_PROVIDERS, SOFTGARDEN_FEED_PATH, fetch_feed, identify, parse_feed
from .feed_pages import (PAGINATED_KEY, canonical_page_url, classify_feed_page, is_continuation, is_filtered_view,
                         job_url_keys, same_site)
from .html_jobs import extract_html_jobs, html_job_key, main_reading
from .pages import (CAREER, JOB_DETAIL_PATH, JOB_LISTING_PATH, NON_JOB_SECTION_PATH,
                    clean_url, inspect_page)

MAX_BROWSER_RENDER_PAGES = 4
BROWSER_RENDER_REQUEST_LIMIT = 16
MAX_PERSONIO_POSTING_SCOPES = 24
PAGED_BOARD_DISCOVERY_PAGES = 5
PAGED_BOARD_PROVIDERS = frozenset({'workday', 'onlyfy'})
SERVER_RENDERED_BOARD_PROVIDERS = frozenset({'softgarden', 'successfactors', 'onlyfy'})
_GENERIC_COMPANY_WORDS = {
    'ag', 'ev', 'gmbh', 'kg', 'mbh', 'company', 'group', 'holding', 'jobs', 'career',
    'karriere', 'catering', 'service', 'services', 'solutions', 'consulting', 'systems',
    'software', 'technology', 'technologies', 'engineering', 'media', 'digital', 'deutschland',
    'germany', 'baden', 'wuerttemberg', 'badenwuerttemberg', 'karlsruhe',
}
_MULTI_LABEL_PUBLIC_SUFFIXES = {'co.uk', 'org.uk', 'ac.uk', 'com.au', 'net.au', 'org.au',
                                'co.nz', 'com.br', 'com.cn', 'co.jp', 'com.sg', 'co.in'}


def _german_transliterate(value):
    return ((value or '').replace('Ä', 'Ae').replace('Ö', 'Oe').replace('Ü', 'Ue')
            .replace('ä', 'ae').replace('ö', 'oe').replace('ü', 'ue').replace('ß', 'ss'))


def _normalized_host(url):
    return (urlsplit(url or '').hostname or '').casefold().removeprefix('www.').strip('.')


def _same_site(host, official_host):
    return bool(host and official_host and (
        host == official_host or host.endswith('.' + official_host) or official_host.endswith('.' + host)))


def _brand_tokens(name):
    tokens = []
    text = _german_transliterate(name)
    for raw in re.findall(r'[^\W_]+', unicodedata.normalize('NFKD', text), re.UNICODE):
        token = ''.join(char for char in raw.casefold() if char.isalnum())
        if not token or token in _GENERIC_COMPANY_WORDS:
            continue
        if len(token) >= 4 or (len(token) >= 3 and raw.isupper()):
            tokens.append(token)
    return tokens


def _brand_text(value):
    normalized = unicodedata.normalize('NFKD', _german_transliterate(value).casefold())
    return ''.join(' ' if unicodedata.combining(char) or not char.isalnum() else char for char in normalized)


def _shared_registered_domain(host_a, host_b):
    a, b = (host_a or '').split('.'), (host_b or '').split('.')
    if len(a) < 2 or len(b) < 2:
        return False
    suffix = '.'.join(a[-2:])
    suffix_width = 3 if suffix in _MULTI_LABEL_PUBLIC_SUFFIXES else 2
    return (len(a) >= suffix_width + 1 and len(b) >= suffix_width + 1 and
            a[-suffix_width:] == b[-suffix_width:])


def _hostname_has_brand(host, tokens):
    text = _brand_text(host)
    return any(re.search(r'(?<![a-z0-9])' + re.escape(token) + r'(?![a-z0-9])', text)
               for token in tokens)


def _first_party_hosts(seed, pages):
    hosts = {_normalized_host(seed.get('website'))} - {''}
    brand_tokens = _brand_tokens(seed.get('name', ''))
    root = next((page for page in pages if page.get('depth') == 0), None)
    if root:
        root_urls = [root.get('requested_url'), root.get('url')]
        root_urls.extend(root.get('redirect_chain') or [])
        for url in root_urls:
            host = _normalized_host(url)
            if not host:
                continue
            if (any(_same_site(host, known) or _shared_registered_domain(host, known) for known in hosts)
                    or _hostname_has_brand(host, brand_tokens)):
                hosts.add(host)
    return hosts


def _same_first_party_site(url, hosts):
    host = _normalized_host(url)
    return any(_same_site(host, known) for known in hosts)


def _needs_browser_render(url, info, body, extraction):
    path = urlsplit(url).path
    has_listing_route = bool(JOB_LISTING_PATH.search(path))
    has_career_route_without_links = bool(CAREER.search(path) and not any(
        candidate.get('score', 0) >= 84 for candidate in info.get('candidates', [])))
    if main_reading(extraction.get('jobs') or []) or not (has_listing_route or has_career_route_without_links):
        return False
    if (not has_listing_route and
            info.get('classification') not in {'career_content', 'jobposting'} and
            not CAREER.search(url)):
        return False
    source = body.decode('utf-8', errors='replace') if isinstance(body, bytes) else str(body)
    return bool(re.search(r'<(?:script|iframe|form)\b|__next|__nuxt|data-hydration|job.?search',
                          source, re.I))


def _source_relationship(seed, source_page, pages):
    hosts = _first_party_hosts(seed, pages)
    if _same_first_party_site(source_page.get('url'), hosts):
        return 'first_party'
    brand_tokens = _brand_tokens(seed.get('name', ''))
    brand_evidence = _brand_text(' '.join((source_page.get('title') or '', source_page.get('headings') or '',
                                           source_page.get('url') or '')))
    branded = any(re.search(r'(?<![a-z0-9])' + re.escape(token) + r'(?![a-z0-9])', brand_evidence)
                  for token in brand_tokens)
    page_by_url = {page.get('url'): page for page in pages}
    parent_url = source_page.get('parent')
    visited = set()
    external_chain = [source_page]
    for distance in range(4):
        if not parent_url or parent_url in visited:
            break
        visited.add(parent_url)
        parent = page_by_url.get(parent_url)
        if not parent:
            break
        if _same_first_party_site(parent_url, hosts):
            if distance == 0 and branded:
                return 'branded_external'
            gateway = external_chain[-1]
            gateway_host = _normalized_host(gateway.get('url'))
            if _hostname_has_brand(gateway_host, brand_tokens) and all(
                    _normalized_host(item.get('url')) == gateway_host for item in external_chain):
                return 'branded_external'
            return 'linked_external'
        external_chain.append(parent)
        parent_url = parent.get('parent')
    return 'unverified_external_source'


def _job_hiring_organization(job):
    metadata = job.get('raw_metadata') or {}
    organization = metadata.get('hiring_organization') if isinstance(metadata, dict) else None
    if isinstance(organization, dict):
        return organization.get('name') or ''
    return organization if isinstance(organization, str) else ''


def _employer_matches(seed, job):
    metadata = job.get('raw_metadata') or {}
    organization = metadata.get('hiring_organization') if isinstance(metadata, dict) else None
    employer_name = (organization.get('name') or '') if isinstance(organization, dict) else (
        organization if isinstance(organization, str) else '')
    employer_url = organization.get('url') if isinstance(organization, dict) else None
    company_host = _normalized_host(seed.get('website'))
    employer_host = _normalized_host(employer_url)
    if _same_site(company_host, employer_host):
        return True
    employer_tokens = set(_brand_tokens(employer_name))
    domain_tokens = {token for token in re.split(r'[^a-z0-9]+', company_host) if token}
    domain_tokens -= {'www', 'com', 'de', 'org', 'net', 'eu', 'info', 'co'}
    if employer_tokens & domain_tokens:
        return True
    if not employer_name:
        return False
    company_tokens = set(_brand_tokens(seed.get('name', '')))
    employer_tokens = set(_brand_tokens(employer_name))
    if company_tokens & employer_tokens:
        return True
    company_text = _brand_text(seed.get('name', '')).strip()
    employer_text = _brand_text(employer_name).strip()
    return bool(company_text and (company_text == employer_text or
                                  company_text in employer_text or employer_text in company_text))


def trusted_html_jobs(seed, source_page, pages, jobs):
    relationship = _source_relationship(seed, source_page, pages)
    if relationship == 'unverified_external_source':
        identified = [job for job in jobs if _job_hiring_organization(job) and
                      _employer_matches(seed, job)]
        return (identified, 'linked_external_verified') if identified else ([], relationship)
    accepted = []
    for job in jobs:
        employer = _job_hiring_organization(job)
        matches = _employer_matches(seed, job)
        if employer and not matches:
            continue
        if relationship in {'first_party', 'branded_external'} or matches:
            accepted.append(job)
    if not accepted:
        return [], 'unverified_external_source'
    if relationship == 'linked_external':
        return accepted, 'linked_external_verified'
    return accepted, relationship


def trusted_html_source(seed, source_page, pages):
    return _source_relationship(seed, source_page, pages) in {'first_party', 'branded_external'}


_HTML_TAG_STRIP = re.compile(r'<[^>]+>')
_EMPLOYEE_COUNT_RE = re.compile(
    r'(?<![\d.,])([1-9]\d{0,2}(?:[., ]\d{3})+|[1-9]\d*)\s*\+?\s*(?:Mitarbeit(?:er(?:innen)?|ende(?:n)?)|Beschäftigte(?:n)?|employees)\b',
    re.I,
)
_THIRD_PARTY_SIZE_RE = re.compile(r'\b(?:Kunden?|customers?|clients?|Partner(?:n)?|participants?|Teilnehmer)\b', re.I)
_PARKED_DOMAIN_RE = re.compile(
    r'\b(?:domain (?:is )?for sale|buy this domain|domain steht zum verkauf|domain[- ]?parking)\b', re.I
)
_DOCUMENT_TYPE = re.compile(r'^(?:image|audio|video|font)/|^application/(?:pdf|zip|gzip|x-(?:7z|rar|tar|gzip)'
                            r'-?\w*|msword|vnd\.(?:ms-|openxmlformats|oasis))', re.I)
_DOCUMENT_MAGIC = (b'%PDF-', b'PK\x03\x04', b'\x1f\x8b', b'\x89PNG', b'\xff\xd8\xff', b'GIF8', b'Rar!', b'7z\xbc\xaf')


def _is_markup(content_type, body):
    if _DOCUMENT_TYPE.search((content_type or '').split(';', 1)[0].strip()):
        return False
    head = (body or b'')[:1024]
    if head.startswith((b'\xff\xfe', b'\xfe\xff')):
        return True
    head = head.lstrip()
    return not head.startswith(_DOCUMENT_MAGIC) and b'\x00' not in head


def _merge_html_job(existing, job):
    for field, value in job.items():
        if value in (None, '', [], {}) or field == 'id':
            continue
        if field == 'raw_metadata':
            existing[field] = {**existing.get(field, {}), **value}
        elif field == 'description':
            if len(value) > len(existing.get(field) or ''):
                existing[field] = value
        elif not existing.get(field):
            existing[field] = value


def _html_page_kinds(items, pages_by_url):
    """Classify each trusted HTML page as a single posting or a listing from its own content."""
    evidence = {}
    for item in items:
        page = pages_by_url.get(item['url'], {})
        evidence[item['url']] = {
            'job_urls': job_url_keys(item['jobs']), 'job_count': len(item['jobs']),
            'classification': page.get('classification'),
            'jobposting_count': page.get('jobposting_count') or 0,
        }
    own = {url: classify_feed_page(url, **values) for url, values in evidence.items()}
    listed = frozenset().union(*(evidence[url]['job_urls'] for url, kind in own.items() if kind == 'listing'))
    return {url: classify_feed_page(url, listed_job_urls=listed, **values) for url, values in evidence.items()}


def _fold_result_pages(items, page_kinds, pages_by_url):
    """Fold numbered pages and filtered searches into the listing page they belong to.

    A numbered page folds only if the listing links onward, so its scan reads that page too.
    A filtered search is dropped only if the listing itself shows every job it found.
    """
    listings = [item for item in items if page_kinds[item['url']] == 'listing' and main_reading(item['jobs'])]
    for item in listings:
        if item.get('next_url') and item.get('provider') != 'browser_html':
            for job in item['jobs']:
                job['raw_metadata'] = {**(job.get('raw_metadata') or {}), PAGINATED_KEY: True}
    folded = {}
    for item in listings:
        url = item['url']
        for listing in listings:
            if listing is item or listing['url'] in folded:
                continue
            covered = is_filtered_view(url, listing['url']) and (
                job_url_keys(item['jobs']) <= job_url_keys(listing['jobs']))
            continued = (listing.get('next_url') and listing.get('provider') != 'browser_html'
                         and is_continuation(url, listing['url']) and not is_continuation(listing['url'], url))
            if not covered and not continued:
                continue
            if continued:
                listing['jobs'].extend({**job, 'raw_metadata': {
                    **(job.get('raw_metadata') or {}), PAGINATED_KEY: True, 'source_page_url': listing['url'],
                }} for job in main_reading(item['jobs']))
            folded[url] = listing['url']
            pages_by_url.get(url, {})['html_folded_into'] = listing['url']
            break
    return [item for item in items if item['url'] not in folded]


def _merge_moved_boards(boards):
    """Name a career site by the host that finally served its feed, and keep each site once.

    softgarden feeds are stored as ``schema_org``, as they are when a page links to them.
    """
    kept, seen = [], set()
    for board in boards:
        moved_to = board.pop('moved_to', None)
        if board['provider'] in SITE_FEED_PROVIDERS and board['feed_state'] == 'parsed' and moved_to:
            parts = urlsplit(moved_to)
            board.update(feed_url=moved_to, board_url=f'{parts.scheme}://{parts.netloc}')
            if board['provider'] == 'softgarden':
                board['provider'] = 'schema_org'
        key = (board['provider'], board['feed_url'])
        if board['provider'] in SITE_FEED_PROVIDERS | {'schema_org'} and board['feed_state'] == 'parsed':
            if key in seen:
                continue
            seen.add(key)
        kept.append(board)
    return kept


def _without_native_board_pages(items, boards):
    """Drop pages of a career site whose jobs its own feed already supplied."""
    native = {}
    for board in boards:
        site_feed = (board['provider'] in SERVER_RENDERED_BOARD_PROVIDERS
                     or urlsplit(board['feed_url'] or '').path == SOFTGARDEN_FEED_PATH)
        if site_feed and board['feed_state'] == 'parsed':
            complete, urls = native.get(_normalized_host(board['board_url']), (False, frozenset()))
            native[_normalized_host(board['board_url'])] = (complete or board['complete'], urls | job_url_keys(board['jobs']))

    def covered(item):
        complete, urls = native.get(_normalized_host(item['url']), (False, frozenset()))
        return complete or bool(urls) and job_url_keys(item['jobs']) <= urls

    return [item for item in items if not covered(item)]


def _listing_board_ancestor(url, pages_by_url, html_boards):
    """Return the nearest same-site listing board this page was reached from."""
    visited = {url}
    parent = pages_by_url.get(url, {}).get('parent')
    while parent and parent not in visited:
        visited.add(parent)
        board = html_boards.get(parent)
        if board is not None and board.get('html_page_kind') == 'listing' and same_site(parent, url):
            return board
        parent = pages_by_url.get(parent, {}).get('parent')
    return None


def _fold_posting_jobs(board, page_url, jobs):
    """Fold a posting page into the listing card that links to it; return whether it did.

    Only the unambiguous case folds: the page has one job and exactly one listing card
    links to the page. The posting then only enriches that card, whose identity and
    provenance stay the listing's, so the listing scan keeps refreshing and closing it.
    Any other posting page keeps its own board, as before, so its jobs stay refreshed.
    """
    page_key = canonical_page_url(page_url)
    cards = [job for job in board['jobs'] if canonical_page_url(job.get('url')) == page_key
             and canonical_page_url((job.get('raw_metadata') or {}).get('source_page_url'))
             == canonical_page_url(board['feed_url'])]
    if len(jobs) != 1 or len(cards) != 1:
        return False
    card, job = cards[0], jobs[0]
    enrichment = {key: value for key, value in job.items() if key not in {'id', 'title', 'url'}}
    detail = {key: value for key, value in job['raw_metadata'].items()
              if key not in {'legacy_external_id', 'source_page_url'}}
    enrichment['raw_metadata'] = {**detail, **(card.get('raw_metadata') or {})}
    _merge_html_job(card, enrichment)
    return True


def discover(seed, client, max_pages=24, max_depth=5):
    home = clean_url(seed['website'], seed['website'])
    if not home:
        raise ValueError('Seed website must be HTTP(S)')
    seed_resolution = None
    parsed_home = urlsplit(home)
    if parsed_home.scheme == 'http':
        host = parsed_home.hostname or ''
        authority = f'[{host}]' if ':' in host and not host.startswith('[') else host
        try:
            port = parsed_home.port
        except ValueError:
            port = None
        if port not in (None, 80):
            authority += f':{port}'
        secure_home = urlunsplit(('https', authority, parsed_home.path or '/', parsed_home.query, ''))
        secure_meta, _ = client.get(secure_home)
        secure_candidates = [{'url': secure_home, 'state': secure_meta.get('state'),
                              'status': secure_meta.get('status')}]
        used_www_fallback = False
        if (host and '.' in host and ':' not in host and not host.casefold().startswith('www.')
                and secure_meta.get('state') == 'network_error'):
            www_authority = f'www.{authority}'
            www_home = urlunsplit(('https', www_authority, parsed_home.path or '/', parsed_home.query, ''))
            www_meta, _ = client.get(www_home)
            secure_candidates.append({'url': www_home, 'state': www_meta.get('state'),
                                      'status': www_meta.get('status')})
            if www_meta.get('state') == 'ok':
                secure_home, secure_meta = www_home, www_meta
                used_www_fallback = True
        fallback_to_http = secure_meta.get('state') == 'network_error' or (
            secure_meta.get('state') == 'http_error' and secure_meta.get('status') in {404, 410})
        if not fallback_to_http:
            home = secure_meta.get('final_url', secure_home)
        seed_resolution = {
            'input_url': seed['website'], 'https_candidates': secure_candidates,
            'https_state': secure_meta.get('state'), 'https_status': secure_meta.get('status'),
            'selected_url': home,
            'method': ('https_www_fallback' if used_www_fallback else
                       'https_preferred' if not fallback_to_http else 'http_fallback'),
        }
    result = {**seed, 'pages':[], 'boards':[], 'status':'unresolved'}
    if seed_resolution:
        result['seed_resolution'] = seed_resolution
    queue, visited, board_keys, board_sources = [], set(), set(), set()
    feed_responses, personio_source_boards = {}, {}
    personio_scope_count = 0
    personio_scope_budget_reached = False
    html_job_pages, unconfirmed_role_candidates = [], []
    duplicate_redirects_skipped = 0
    browser_render_count = 0
    counter = itertools.count()
    def enqueue(url, score, depth, parent, method):
        depth_limit = max_depth + (1 if method == 'ats_evidence' else 0)
        if url and url not in visited and depth <= depth_limit:
            heapq.heappush(queue,(-score,next(counter),url,depth,parent,method))
    enqueue(home,200,0,None,'seed')
    fallbacks_added = False
    while queue and len(result['pages']) < max_pages:
        _,_,url,depth,parent,method = heapq.heappop(queue)
        requested_key = clean_url(url,url) or url
        if requested_key in visited: continue
        visited.add(requested_key)
        meta,body = client.get(url)
        final = meta.get('final_url',url)
        final_key = clean_url(final,final) or final
        if final_key != requested_key and final_key in visited:
            duplicate_redirects_skipped += 1
            continue
        visited.add(final_key)
        page = {'requested_url':url, 'url':final, 'parent':parent, 'method':method,
                'depth':depth, 'fetch_state':meta['state'], 'http_status':meta.get('status'),
                'content_type':meta.get('content_type',''),
                'capture':meta.get('capture'), 'redirect_chain':meta.get('redirect_chain',[])}
        result['pages'].append(page)
        if meta['state'] != 'ok':
            if depth == 0: break
            continue
        first_party = _same_first_party_site(final, _first_party_hosts(seed, result['pages']))
        decoded_text: str | None = None
        stripped_text: str | None = None
        if first_party and _is_markup(meta.get('content_type', ''), body):
            from .app.crawl_ranking import parse_employee_count
            decoded_text = body.decode('utf-8', errors='replace')
            stripped = _HTML_TAG_STRIP.sub(' ', html.unescape(decoded_text))
            size_match = _EMPLOYEE_COUNT_RE.search(stripped)
            size_context = stripped[max(0, size_match.start()-160):size_match.start()] if size_match else ''
            third_party_size = bool(_THIRD_PARTY_SIZE_RE.search(size_context))
            if size_match and not third_party_size and (employees := parse_employee_count(size_match[1])):
                result['company_size'] = {'employee_count':employees, 'source':'employer_website',
                                          'source_url':final, 'text':size_match[0]}
            if depth == 0:
                stripped_text = stripped
            del stripped
        if 'json' in meta.get('content_type','').lower() or urlsplit(final).path.lower().endswith('.json'):
            try:
                parsed = parse_feed('schema_org',body,final)
            except (ValueError, TypeError, json.JSONDecodeError):
                page['classification']='ordinary_page'
                continue
            page.update(classification='job_feed',jobposting_count=len(parsed['jobs']))
            supplier = next((source for source in result['pages'] if source.get('url') == parent), page)
            if _source_relationship(seed, supplier, result['pages']) not in {'first_party', 'branded_external'}:
                result.setdefault('unverified_external_ats', []).append({
                    'provider':'schema_org', 'feed_url':final, 'discovered_on':parent,
                    'rejected_job_count':len(parsed['jobs']), 'reason':'unverified_external_source'})
                continue
            origin = f'{urlsplit(final).scheme}://{urlsplit(final).netloc}'
            result['boards'].append({'provider':'schema_org','tenant':urlsplit(final).hostname,
                                     'board_url':origin,'feed_url':final,'evidence_url':url,
                                     'evidence_kind':'linked_json_feed','discovered_on':parent,
                                     'job_count':len(parsed['jobs']),'feed_state':'parsed','complete':parsed['complete'],
                                     'jobs':parsed['jobs'],'feed_http_status':meta.get('status'),'capture':meta.get('capture')})
            result['status']='jobs_feed_found'
            continue
        if (method != 'sitemap' and not urlsplit(final).path.lower().endswith('.xml') and
                not _is_markup(meta.get('content_type', ''), body)):
            page['classification'] = 'document'
            continue
        text = decoded_text if decoded_text is not None else body.decode('utf-8', errors='replace')
        decoded_text = None
        info = inspect_page(final, text, preferred_locations=seed.get('preferred_locations'))
        if depth == 0 and first_party:
            visible = stripped_text if stripped_text is not None else _HTML_TAG_STRIP.sub(' ', html.unescape(text))
            stripped_text = None
            parked = _PARKED_DOMAIN_RE.search(visible)
            del visible
            if (parked and not info.get('candidates') and not info.get('ats') and
                    not info.get('jobposting_count') and info.get('classification') not in {'career_content','jobposting'}):
                page.update(info)
                page['irrelevant_evidence'] = parked[0]
                result.update(irrelevant=True, complete=True, irrelevant_reason='Explicitly parked domain')
                queue.clear()
                break
        stripped_text = None
        page.update(info)
        if not fallbacks_added:
            if not any(provider.get('feed_url') for provider in info.get('ats', [])):
                for path in ['/sitemap.xml','/karriere','/careers','/jobs']:
                    enqueue(urljoin(final,path), 3 if path.endswith('.xml') else 1, 1,final,'fallback')
            fallbacks_added = True
        if method == 'sitemap' or urlsplit(final).path.endswith('.xml'):
            try:
                root = ET.fromstring(body)
                locs = [e.text.strip() for e in root.iter() if e.tag.rsplit('}',1)[-1]=='loc' and e.text]
                index = root.tag.rsplit('}',1)[-1]=='sitemapindex'
                choices = [u for u in locs if CAREER.search(u)]
                if index: choices = choices or locs[:2]
                for target in choices[:4]:
                    if urlsplit(target).hostname == urlsplit(final).hostname:
                        enqueue(target,60,depth+1,final,'sitemap' if index else 'sitemap_link')
                page.update(classification='sitemap', candidate_count=len(choices))
            except ET.ParseError:
                page['classification']='invalid_sitemap'
            continue
        page['candidates'] = info['candidates'][:12]
        is_career_page = (info.get('classification') in {'career_content','jobposting'} or
                          info.get('classification') != 'placeholder' and
                          (CAREER.search(urlsplit(final).path) or
                           JOB_LISTING_PATH.search(urlsplit(final).path)))
        extraction = None
        if is_career_page:
            extraction = extract_html_jobs(text, final)
            remaining_requests = (getattr(client, 'max_requests', 0) -
                                  len(getattr(client, 'records', [])))
            if (_needs_browser_render(final, info, body, extraction) and
                    browser_render_count < MAX_BROWSER_RENDER_PAGES and
                    remaining_requests >= BROWSER_RENDER_REQUEST_LIMIT and
                    trusted_html_source(seed, page, result['pages'])):
                from .browser import render_public_page
                browser_render_count += 1
                rendered_meta, rendered_body = render_public_page(
                    client, final, request_limit=BROWSER_RENDER_REQUEST_LIMIT)
                page['browser_render_state'] = rendered_meta.get('state')
                if rendered_meta.get('error'):
                    page['browser_render_error'] = rendered_meta['error'][:500]
                if rendered_meta.get('browser_requests') is not None:
                    page['browser_requests'] = rendered_meta['browser_requests']
                if rendered_meta.get('state') == 'ok' and rendered_meta.get('rendered'):
                    rendered_info = inspect_page(
                        final, rendered_body.decode('utf-8', errors='replace'),
                        preferred_locations=seed.get('preferred_locations'))
                    page.update(rendered_info)
                    page['candidates'] = rendered_info['candidates'][:12]
                    page['browser_rendered'] = True
                    info = rendered_info
                    body = rendered_body
                    extraction = extract_html_jobs(body, final)
            page['html_extracted_job_count'] = len(extraction['jobs'])
            page['unconfirmed_role_count'] = len(extraction['role_candidates'])
            if extraction['jobs']:
                html_job_pages.append({**extraction,'url':final,'depth':depth,
                                       'complete':bool(extraction['complete'] and main_reading(extraction['jobs'])),
                                       'classification':info.get('classification'),
                                       'capture':page.get('capture'),
                                       'provider':'browser_html' if page.get('browser_rendered') else 'html_jobs',
                                       'rendered':bool(page.get('browser_rendered'))})
            for candidate in extraction['role_candidates']:
                unconfirmed_role_candidates.append({**candidate,'company_name':seed['name'],
                                                     'source_page_url':final})
        direct = identify(final)
        ats = list(info['ats'])
        if direct:
            ats.insert(0,{**direct,'evidence_url':final,'evidence_kind':'redirect_or_board_page'})
        for provider in ats:
            is_personio = provider['provider'] == 'personio'
            personio_scope = (re.fullmatch(r'/job/(\d+)/?', urlsplit(provider['board_url']).path)
                              if is_personio else None)
            if is_personio and provider.get('tenant'):
                tenant_key = provider['tenant'].casefold()
                key = ('personio', tenant_key, personio_scope[1] if personio_scope else None)
                source_key = ('personio', tenant_key)
            else:
                key = (provider['provider'], provider['tenant'] if provider['provider'] == 'telekom' else provider['board_url'])
                source_key = (provider['provider'], provider.get('feed_url') or provider['board_url'])
            existing_personio_board = personio_source_boards.get(source_key) if is_personio else None
            if key in board_keys or (existing_personio_board is None and (
                    len(result['boards']) >= 3 or
                    (source_key not in board_sources and len(board_sources) >= 3))):
                continue
            if personio_scope and personio_scope_count >= MAX_PERSONIO_POSTING_SCOPES:
                personio_scope_budget_reached = True
                continue
            if provider['feed_url']:
                relationship = _source_relationship(seed, page, result['pages'])
                if relationship not in {'first_party', 'branded_external'}:
                    result.setdefault('unverified_external_ats', []).append({
                        'provider': provider['provider'], 'board_url': provider['board_url'],
                        'feed_url': provider['feed_url'], 'discovered_on': final,
                        'reason': 'unverified_external_source'})
                    continue
            board_keys.add(key)
            board_sources.add(source_key)
            if personio_scope:
                personio_scope_count += 1
            board = existing_personio_board
            if board is None:
                board = {**provider,'discovered_on':final,'job_count':None,'feed_state':'not_supported',
                         'complete':False,'jobs':[]}
                if is_personio:
                    board['personio_posting_scopes'] = []
                    board['personio_full_board_authorized'] = not bool(personio_scope)
                    personio_source_boards[source_key] = board
                result['boards'].append(board)
            if is_personio and not personio_scope:
                board.update(board_url=provider['board_url'],
                             evidence_url=provider.get('evidence_url') or board.get('evidence_url'),
                             evidence_kind=provider.get('evidence_kind') or board.get('evidence_kind'),
                             discovered_on=final,
                             personio_full_board_authorized=True)
            if personio_scope:
                scope_id = personio_scope[1]
                if scope_id not in board['personio_posting_scopes']:
                    board['personio_posting_scopes'].append(scope_id)
            if provider['feed_url']:
                cached_response = feed_responses.get(source_key)
                if cached_response is None:
                    cached_response = fetch_feed(
                        client,provider['provider'],provider['feed_url'],provider['board_url'],
                        page_limit=PAGED_BOARD_DISCOVERY_PAGES if provider['provider'] in PAGED_BOARD_PROVIDERS else None)
                    feed_responses[source_key] = cached_response
                fm,fb = cached_response
                board['moved_to'] = fm.get('final_url')
                board.update(feed_state=fm['state'],feed_http_status=fm.get('status'),capture=fm.get('capture'))
                if fm.get('pagination'):
                    board['pagination'] = fm['pagination']
                if fm['state']=='ok':
                    try:
                        if fm.get('schema_error'):
                            raise ValueError(fm['schema_error'])
                        parsed = fm.get('parsed_feed')
                        if parsed is None:
                            parsed = parse_feed(provider['provider'],fb,provider['board_url'])
                        if provider['provider'] == 'telekom':
                            all_jobs = parsed['jobs']
                            parsed = {**parsed, 'jobs':[job for job in all_jobs if _employer_matches(seed, job)]}
                            board['employer_rows_rejected'] = len(all_jobs) - len(parsed['jobs'])
                        if is_personio:
                            jobs_by_id = {job['id']: job for job in board['jobs']}
                            for job in parsed['jobs']:
                                jobs_by_id.setdefault(job['id'], job)
                            board.update(jobs=list(jobs_by_id.values()),
                                         job_count=len(jobs_by_id),
                                         complete=bool(board['complete'] or parsed['complete']),
                                         feed_state='parsed')
                        else:
                            board.update(jobs=parsed['jobs'],job_count=len(parsed['jobs']),
                                         complete=parsed['complete'],feed_state='parsed')
                    except ValueError as error:
                        board.update(feed_state='schema_error',error=str(error))
                if provider['provider'] in SERVER_RENDERED_BOARD_PROVIDERS and board['feed_state'] != 'parsed':
                    enqueue(provider.get('evidence_url') or provider['board_url'],95,depth+1,final,'ats_evidence')
            else:
                evidence_url = provider.get('evidence_url') or provider['board_url']
                enqueue(evidence_url,95,depth+1,final,'ats_evidence')
        if any(b['feed_state']=='parsed' for b in result['boards']):
            result['status']='jobs_feed_found'
        for candidate in info['candidates'][:24]:
            if candidate['score'] < 70: continue
            candidate_provider = identify(candidate['url'])
            if candidate_provider and candidate_provider['feed_url']:
                continue
            path = urlsplit(candidate['url']).path
            non_job_section = bool(NON_JOB_SECTION_PATH.search(path))
            score = candidate['score']
            if _hostname_has_brand(_normalized_host(candidate['url']), _brand_tokens(seed.get('name', ''))):
                score += 20
            if JOB_DETAIL_PATH.search(path) and not non_job_section:
                score += 20
            elif JOB_LISTING_PATH.search(path) and not non_job_section:
                score += 8
            enqueue(candidate['url'],score,depth+1,final,'link')
    if unconfirmed_role_candidates:
        result['unconfirmed_role_candidates'] = unconfirmed_role_candidates
    pages_by_url = {page.get('url'): page for page in result['pages']}
    trusted_html_pages, unverified_html_pages = [], []
    for item in html_job_pages:
        source_page = pages_by_url.get(item['url'], {})
        safe_jobs, trust = trusted_html_jobs(seed, source_page, result['pages'], item['jobs'])
        source_page['html_extraction_trust'] = trust
        if safe_jobs:
            trusted_html_pages.append({**item, 'jobs': safe_jobs})
        rejected_count = len(item['jobs']) - len(safe_jobs)
        if rejected_count:
            unverified_html_pages.append({**item, 'rejected_job_count': rejected_count})
    if unverified_html_pages:
        result['unverified_external_html_pages'] = [
            {'url': item['url'], 'job_count': item.get('rejected_job_count', len(item['jobs'])),
             'reason': 'unverified_external_source'}
            for item in unverified_html_pages]
    result['boards'] = _merge_moved_boards(result['boards'])
    trusted_html_pages = _without_native_board_pages(trusted_html_pages, result['boards'])
    page_kinds = _html_page_kinds(trusted_html_pages, pages_by_url)
    trusted_html_pages = _fold_result_pages(trusted_html_pages, page_kinds, pages_by_url)
    seen_html_jobs = {}
    for item in trusted_html_pages:
        unique_jobs = []
        for job in item['jobs']:
            key = html_job_key(job)
            existing = seen_html_jobs.get(key)
            if existing is None:
                seen_html_jobs[key] = job
                unique_jobs.append(job)
                continue
            _merge_html_job(existing, job)
        item['jobs'] = unique_jobs
    trusted_html_pages = [item for item in trusted_html_pages if item['jobs']]
    html_boards = {}
    for item in trusted_html_pages:
        source_page = pages_by_url.get(item['url'], {})
        jobs = []
        for data in item['jobs']:
            job = dict(data)
            job['raw_metadata'] = dict(job.get('raw_metadata') or {})
            job['raw_metadata'].setdefault('source_page_url', item['url'])
            jobs.append(job)
        kind = page_kinds[item['url']]
        source_page['html_page_kind'] = kind
        target = _listing_board_ancestor(item['url'], pages_by_url, html_boards) if kind == 'posting' else None
        if target is not None and _fold_posting_jobs(target, item['url'], jobs):
            source_page['html_folded_into'] = target['feed_url']
            continue
        provider = item.get('provider') or 'html_jobs'
        board = {
            'provider':provider,'tenant':urlsplit(item['url']).hostname,
            'board_url':item['url'],'feed_url':item['url'],
            'evidence_url':item['url'],
            'evidence_kind':'browser_rendered_html_job_page' if item.get('rendered') else 'static_html_job_page',
            'discovered_on':item['url'],'job_count':len(jobs),
            'feed_state':'parsed','complete':bool(item.get('complete')),'jobs':jobs,
            'capture':source_page.get('capture'),'rendered':bool(item.get('rendered')),
            'html_page_kind':kind,
        }
        html_boards[item['url']] = board
        result['boards'].append(board)
        if result['status'] != 'jobs_feed_found':
            result['status'] = 'jobs_extracted'
    if result['status'] not in {'jobs_feed_found','jobs_extracted'}:
        if any(p.get('classification') in {'career_content','jobposting'} and
               trusted_html_source(seed, p, result['pages']) for p in result['pages']):
            result['status']='career_content_found'
        elif result['boards']:
            result['status']='ats_identified'
    result['limits']={'max_pages':max_pages,'max_depth':max_depth,'max_boards':3,
                      'browser_render_pages':browser_render_count,
                      'browser_render_page_limit':MAX_BROWSER_RENDER_PAGES,
                      'max_personio_posting_scopes':MAX_PERSONIO_POSTING_SCOPES,
                      'personio_scope_budget_reached':personio_scope_budget_reached,
                      'page_budget_reached':len(result['pages'])>=max_pages and not result.get('irrelevant'),'remaining_queue':len(queue),
                      'duplicate_redirects_skipped':duplicate_redirects_skipped}
    return result
