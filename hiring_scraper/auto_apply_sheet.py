"""Database-free Google Sheets import, URL/title/company normalization for auto-apply.

Every column outside the six known application columns (notably ``Notes / Salary``,
which can hold passwords) is discarded at parse time and never stored or logged.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
import hashlib
import io
import ipaddress
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from publicsuffixlist import PublicSuffixList

from hiring_scraper import http

SHEET_MAX_BYTES = 2_000_000
SHEET_TIMEOUT_SECONDS = 15

_LEGAL_SUFFIXES = frozenset({
    'gmbh', 'ag', 'se', 'kg', 'co', 'mbh', 'inc', 'ltd', 'llc', 'plc', 'ug',
    'ev', 'kgaa', 'ohg', 'gbr', 'group', 'holding',
})

_TRACKING_PARAMS = frozenset({
    'gh_src', 'gclid', 'fbclid', 'msclkid', 'trk', 'mc_cid', 'mc_eid',
    'fb_action_ids', 'igshid',
})

_GENERIC_FRAGMENTS = frozenset({'top', 'jobs', 'careers', 'main', 'content'})

_HEADER_ALIASES = {
    'title': frozenset({'puesto', 'position', 'title', 'job', 'stelle', 'rolle', 'role'}),
    'company': frozenset({'empresa', 'company', 'firma', 'unternehmen', 'employer'}),
    'location': frozenset({'location', 'ubicacion', 'ort', 'standort'}),
    'status': frozenset({'estatus', 'status', 'estado'}),
    'date': frozenset({'ultimo movimiento', 'last update', 'date', 'datum', 'fecha'}),
    'link': frozenset({'link', 'url', 'enlace'}),
}

_MONTHS = {
    'jan': 1, 'ene': 1, 'enero': 1, 'january': 1, 'januar': 1,
    'feb': 2, 'febrero': 2, 'february': 2, 'februar': 2,
    'mar': 3, 'marzo': 3, 'march': 3, 'marz': 3, 'maerz': 3,
    'apr': 4, 'abr': 4, 'abril': 4, 'april': 4,
    'may': 5, 'mayo': 5, 'mai': 5,
    'jun': 6, 'junio': 6, 'june': 6, 'juni': 6,
    'jul': 7, 'julio': 7, 'july': 7, 'juli': 7,
    'aug': 8, 'ago': 8, 'agosto': 8, 'august': 8,
    'sep': 9, 'sept': 9, 'septiembre': 9, 'september': 9,
    'oct': 10, 'okt': 10, 'octubre': 10, 'october': 10, 'oktober': 10,
    'nov': 11, 'noviembre': 11, 'november': 11,
    'dec': 12, 'dic': 12, 'dez': 12, 'diciembre': 12, 'december': 12, 'dezember': 12,
}

_GENDER_MARKER_RE = re.compile(
    r'(?:\(\s*(?:m\s*[/|]\s*w\s*[/|]\s*d|f\s*[/|]\s*m\s*[/|]\s*d|w\s*[/|]\s*m\s*[/|]\s*d|'
    r'd\s*[/|]\s*m\s*[/|]\s*w|m\s*[/|]\s*f\s*[/|]\s*d|m\s*[/|]\s*w\s*[/|]\s*x|'
    r'f\s*[/|]\s*m\s*[/|]\s*x|all\s+genders|gn|d\s*[/|]\s*w\s*[/|]\s*m)\s*\))'
    r'|\b(?:m/w/d|f/m/d|w/m/d|d/m/w|m/f/d)\b',
    re.I,
)
_GENDER_SUFFIX_RE = re.compile(r'([a-z0-9]+)[:*_/](?:in|innen|r)\b', re.I)


@dataclass(frozen=True)
class SheetRow:
    row_key: str
    title: str
    title_key: str
    company: str
    company_keys: tuple[str, ...]
    location: str | None
    status: str
    raw_status: str | None
    event_date: date | None
    link: str | None
    normalized_url: str | None
    url_key: str | None = None

    def __post_init__(self) -> None:
        if self.url_key is None and self.normalized_url is not None:
            object.__setattr__(self, 'url_key', self.normalized_url)


def _ascii_fold(value: str) -> str:
    folded = unicodedata.normalize('NFKD', value.casefold().replace('ß', 'ss'))
    return ''.join(ch for ch in folded if not unicodedata.combining(ch))


def _normalize_header(value: str) -> str:
    return ' '.join(_ascii_fold(value).split())


def _normalize_company_segment(segment: str) -> str:
    folded = _ascii_fold(segment)
    # Collapse intra-token dots so "r.e." -> "re" and "e.v." -> "ev".
    folded = re.sub(r'(?<=[a-z0-9])\.(?=[a-z0-9])', '', folded)
    folded = re.sub(r'\be\s+v\b', ' ', folded)
    tokens = re.findall(r'[a-z0-9]+', folded)
    kept = [token for token in tokens if token not in _LEGAL_SUFFIXES]
    return ' '.join(kept)


def company_keys(name: str | None) -> list[str]:
    """Return canonical company key(s) for deduplication; multi-entity names yield several keys."""
    if not isinstance(name, str) or not name.strip():
        return []
    raw_parts: list[str] = []
    # Extract parenthesized groups and the text outside parentheses.
    for inner in re.findall(r'\(([^()]+)\)', name):
        raw_parts.append(inner)
    outer = re.sub(r'\([^()]*\)', ' ', name)
    raw_parts.append(outer)

    segments: list[str] = []
    for part in raw_parts:
        for piece in re.split(r'\s*(?:/|\|)\s*|\s+&\s+', part):
            if piece.strip():
                segments.append(piece)

    keys: set[str] = set()
    for segment in segments:
        key = _normalize_company_segment(segment)
        if len(key) >= 2:
            keys.add(key)
    return sorted(keys)


def resolve_company_name(employer_name: str | None, feed_name: str | None,
                         feed_category: str | None, metadata_name: object) -> str | None:
    """Employer first, then an employer feed, then board metadata, then the feed."""
    if employer_name:
        return employer_name
    if feed_name and feed_category != 'job_board_source':
        return feed_name
    if isinstance(metadata_name, str) and metadata_name.strip():
        return metadata_name.strip()
    return feed_name or None


def normalize_title(title: str | None) -> str:
    """Normalize a job title for sheet-to-job matching."""
    if not isinstance(title, str) or not title.strip():
        return ''
    text = _ascii_fold(title)
    text = _GENDER_MARKER_RE.sub(' ', text)
    text = _GENDER_SUFFIX_RE.sub(r'\1', text)
    return ' '.join(re.findall(r'[a-z0-9]+', text))


def canonicalize_host(host: str | None) -> str:
    """Canonicalise a hostname: lowercase, strip trailing dot(s), IDNA-encode (IP literals preserved)."""
    if not isinstance(host, str):
        return ''
    cleaned = host.strip()
    if not cleaned:
        return ''
    unbracketed = cleaned[1:-1] if cleaned.startswith('[') and cleaned.endswith(']') else cleaned
    try:
        return str(ipaddress.ip_address(unbracketed)).lower()
    except ValueError:
        pass
    stripped = cleaned.rstrip('.').lower()
    if not stripped or any(ch.isspace() for ch in stripped):
        return ''
    try:
        encoded = stripped.encode('idna').decode('ascii').lower().rstrip('.')
    except UnicodeError:
        return ''
    return encoded


@lru_cache(maxsize=1)
def _public_suffix_list() -> PublicSuffixList:
    """The pinned package's bundled Public Suffix List (ICANN and private sections).

    It is read from the installed package only; Radius never downloads a newer list at runtime.
    """
    return PublicSuffixList(only_icann=False)


def public_suffix_list() -> PublicSuffixList:
    """Shared, cached Public Suffix List instance (bundled list, no network)."""
    return _public_suffix_list()


def registrable_domain(host: str | None) -> str:
    """Registrable domain ("eTLD+1") of ``host`` per the Public Suffix List, including private suffixes.

    ``acme.github.io`` and ``other.github.io`` are different sites, ``jobs.example.co.uk`` belongs
    to ``example.co.uk``. A bare public suffix (``github.io``, ``co.uk``) or an IP literal returns
    ``''``: it is not a site of its own, so it never matches anything.
    """
    canon = canonicalize_host(host)
    if not canon or '.' not in canon:
        return ''
    try:
        ipaddress.ip_address(canon)
        return ''
    except ValueError:
        pass
    return _public_suffix_list().privatesuffix(canon) or ''


def normalize_url(url: str | None) -> str | None:
    """Normalize a public http(s) URL for matching; return None for non-URLs or junk text."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parts.scheme.casefold()
    if scheme not in {'http', 'https'}:
        return None
    if not parts.hostname or parts.username or parts.password:
        return None
    host = canonicalize_host(parts.hostname)
    if not host or ('.' not in host and host != 'localhost'):
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and not ((scheme == 'http' and port == 80) or (scheme == 'https' and port == 443)):
        netloc = f'{host}:{port}'
    else:
        netloc = host
    path = parts.path.rstrip('/') or '/'
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.casefold().startswith('utm_') and k.casefold() not in _TRACKING_PARAMS
    ]
    query_pairs.sort()
    fragment = parts.fragment.strip()
    if fragment.casefold() in _GENERIC_FRAGMENTS:
        fragment = ''
    return urlunsplit((scheme, netloc, path, urlencode(query_pairs), fragment))


def is_linkedin_url(url: str | None) -> bool:
    """LinkedIn is out of scope for v1 and always treated as manual."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        host = canonicalize_host(urlsplit(url.strip()).hostname)
    except ValueError:
        return False
    return (
        host == 'linkedin.com'
        or host.endswith('.linkedin.com')
        or host == 'lnkd.in'
        or host.endswith('.lnkd.in')
    )


def _extract_gid(query: str, fragment: str) -> str | None:
    for source in (query, fragment):
        for key, value in parse_qsl(source, keep_blank_values=False):
            if key == 'gid' and re.fullmatch(r'\d+', value):
                return value
        match = re.search(r'(?:^|[&#?])gid=(\d+)\b', source)
        if match:
            return match.group(1)
    return None


def sheet_csv_url(url: str) -> str:
    """Convert a Google Sheets link on docs.google.com into its CSV export URL."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError('Sheet URL is required.')
    cleaned = url.strip()
    try:
        parts = urlsplit(cleaned)
    except ValueError as error:
        raise ValueError('Invalid sheet URL.') from error
    scheme = parts.scheme.casefold()
    if scheme not in {'http', 'https'} or parts.username or parts.password:
        raise ValueError('Sheet URL must be an https://docs.google.com link.')
    host = (parts.hostname or '').casefold()
    if host != 'docs.google.com':
        raise ValueError('Only docs.google.com Google Sheets links are supported.')
    try:
        port = parts.port
    except ValueError as error:
        raise ValueError('Invalid port in sheet URL.') from error
    if port not in (None, 443, 80):
        raise ValueError('Sheet URL must use the standard HTTPS port.')

    path = parts.path or ''
    gid = _extract_gid(parts.query, parts.fragment)

    # Published CSV form: /spreadsheets/d/e/<pub_id>/pub?output=csv or /spreadsheets/d/<id>/pub?output=csv
    pub_match = re.fullmatch(r'/spreadsheets/d/(?:e/[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)/pub', path)
    if pub_match:
        query_dict = dict(parse_qsl(parts.query, keep_blank_values=False))
        params: list[tuple[str, str]] = []
        if gid is not None:
            params.append(('gid', gid))
        if query_dict.get('single') == 'true':
            params.append(('single', 'true'))
        params.append(('output', 'csv'))
        return urlunsplit(('https', 'docs.google.com', path, urlencode(params), ''))

    # Direct export or standard view/edit URL: /spreadsheets/d/<id>(/...)
    doc_match = re.match(r'^/spreadsheets/d/([A-Za-z0-9_-]+)(?:/(.*))?$', path)
    if not doc_match or doc_match.group(1) == 'e':
        raise ValueError('Unsupported Google Sheets URL format.')
    sheet_id = doc_match.group(1)
    suffix = (doc_match.group(2) or '').strip('/')
    if suffix == 'export':
        query_dict = dict(parse_qsl(parts.query, keep_blank_values=False))
        fmt = (query_dict.get('format') or '').casefold()
        if fmt and fmt != 'csv':
            raise ValueError('Google Sheets export URL must use format=csv.')
    params = [('format', 'csv')]
    if gid is not None:
        params.append(('gid', gid))
    return urlunsplit(('https', 'docs.google.com', f'/spreadsheets/d/{sheet_id}/export', urlencode(params), ''))


def parse_sheet_date(value: str | None) -> date | None:
    """Parse sheet dates such as 2/oct/26, 18/sep/26, 2026-10-02, and 02.10.2026."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    # ISO: YYYY-MM-DD (or YYYY/MM/DD)
    iso = re.fullmatch(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', text)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None

    # German/European dotted: dd.mm.yyyy or dd.mm.yy
    dotted = re.fullmatch(r'(\d{1,2})\.(\d{1,2})\.(\d{2,4})', text)
    if dotted:
        day, month, year = int(dotted.group(1)), int(dotted.group(2)), int(dotted.group(3))
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None

    # d/mon/yy, d-mon-yy, d mon yyyy (Spanish/English/German month names)
    named = re.fullmatch(r'(\d{1,2})\s*[/\-\s.]\s*([A-Za-z\u00C0-\u017F]+)\.?\s*[/\-\s.,]\s*(\d{2,4})', text)
    if named:
        day = int(named.group(1))
        month_key = _ascii_fold(named.group(2))
        month = _MONTHS.get(month_key) or _MONTHS.get(month_key[:3])
        year = int(named.group(3))
        if year < 100:
            year += 2000
        if month is not None:
            try:
                return date(year, month, day)
            except ValueError:
                return None

    return None


def map_sheet_status(raw_status: str | None, event_date: date | None) -> str:
    """Map spreadsheet status text and date to canonical external application states."""
    cleaned = ' '.join(_ascii_fold(raw_status or '').split())
    if not cleaned:
        return 'applied' if event_date is not None else 'planned'
    if cleaned in {'tbd', 'applied', 'waiting', 'pendiente', 'esperando', 'enviada', 'enviado', 'beworben'}:
        return 'applied'
    if cleaned in {'no', 'rechazado', 'rechazada', 'rejected', 'absage', 'declined'}:
        return 'rejected'
    if cleaned in {'ya no disponible', 'closed', 'not available', 'cerrada', 'cerrado', 'geschlossen', 'expired'}:
        return 'closed'
    if cleaned in {'entrevista', 'interview', 'gesprach', 'vorstellungsgesprach'} or cleaned.startswith(('entrevista ', 'interview ')):
        return 'interview'
    if cleaned in {'oferta', 'offer', 'accepted', 'aceptada', 'aceptado', 'zusage'}:
        return 'accepted'
    return 'applied'


def _clean_cell(value: str | None, *, max_length: int) -> str:
    if not value:
        return ''
    return ' '.join(value.split())[:max_length]


def _row_key(company: str, title: str, normalized_url: str | None) -> str:
    company_norm = ' '.join(company_keys(company)) or _ascii_fold(company).strip()
    title_norm = normalize_title(title)
    payload = f'{company_norm}\0{title_norm}\0{normalized_url or ""}'
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def parse_sheet_csv(content: bytes | str) -> list[SheetRow]:
    """Parse manual-application CSV, discarding every unrecognised column (e.g. Notes / Salary)."""
    if isinstance(content, bytes):
        text = content.decode('utf-8-sig', errors='replace')
    else:
        text = content.lstrip('\ufeff')

    reader = csv.reader(io.StringIO(text))
    header_indices: dict[str, int] | None = None
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        mapped: dict[str, int] = {}
        for idx, cell in enumerate(row):
            norm = _normalize_header(cell)
            for canonical, aliases in _HEADER_ALIASES.items():
                if canonical not in mapped and norm in aliases:
                    mapped[canonical] = idx
                    break
        if 'title' in mapped and 'company' in mapped:
            header_indices = mapped
            break
        raise ValueError('Sheet header must contain recognizable title and company columns.')

    if header_indices is None:
        raise ValueError('Sheet CSV has no header row.')

    def cell(row: list[str], field: str) -> str:
        idx = header_indices.get(field)
        if idx is None or idx >= len(row):
            return ''
        return row[idx]

    by_key: dict[str, SheetRow] = {}
    for row in reader:
        # Read ONLY the six recognised columns; Notes / Salary and extras are never touched.
        title = _clean_cell(cell(row, 'title'), max_length=500)
        company = _clean_cell(cell(row, 'company'), max_length=500)
        if not title and not company:
            continue
        if not title or not company:
            continue
        location = _clean_cell(cell(row, 'location'), max_length=500) or None
        raw_status = _clean_cell(cell(row, 'status'), max_length=120) or None
        event_date = parse_sheet_date(cell(row, 'date'))
        status = map_sheet_status(raw_status, event_date)
        raw_link = cell(row, 'link').strip()
        norm_url = normalize_url(raw_link)
        link = raw_link[:2000] if norm_url is not None else None
        keys = tuple(company_keys(company))
        key = _row_key(company, title, norm_url)
        by_key[key] = SheetRow(
            row_key=key,
            title=title,
            title_key=normalize_title(title),
            company=company,
            company_keys=keys,
            location=location,
            status=status,
            raw_status=raw_status,
            event_date=event_date,
            link=link,
            normalized_url=norm_url,
            url_key=norm_url,
        )
    return list(by_key.values())


def fetch_sheet_csv(sheet_url: str, *, client: http.Client | None = None) -> bytes:
    """Fetch a public Google Sheet as CSV through the SSRF-checked HTTP client."""
    export_url = sheet_csv_url(sheet_url)
    http_client = client or http.Client(
        out='.',
        timeout=SHEET_TIMEOUT_SECONDS,
        delay=0.0,
        max_requests=6,
        persist_captures=False,
    )
    record, body = http_client.get(export_url)
    state = record.get('state')
    status = record.get('status')
    if state != 'ok' or status != 200:
        raise RuntimeError(f'Sheet fetch failed (state={state}, status={status}).')
    if len(body) > SHEET_MAX_BYTES:
        raise RuntimeError('Sheet CSV exceeds maximum allowed size.')
    final_host = (urlsplit(record.get('final_url') or '').hostname or '').casefold()
    if final_host == 'accounts.google.com':
        raise RuntimeError('Google Sheet is not publicly readable ("anyone with the link can view").')
    content_type = (record.get('content_type') or '').casefold()
    if 'text/html' in content_type or body.lstrip()[:15].lower().startswith((b'<!doctype html', b'<html')):
        raise RuntimeError('Google Sheet returned HTML instead of CSV; verify link sharing is enabled.')
    return body
