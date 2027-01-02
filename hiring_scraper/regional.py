from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from hiring_scraper.ats import identify as identify_ats
from hiring_scraper.challenges import is_bot_challenge
from hiring_scraper.employer_hosts import APPLICATION_SYSTEM_HOSTS, domain_on, is_shared_host
from hiring_scraper.http import Client, OriginPacer, RequestBudget

BASE_URL = 'https://rest.arbeitsagentur.de/jobboerse/jobsuche-service'
SEARCH_PATH = '/jobboerse/jobsuche-service/pc/v6/jobs'
DETAIL_PATH = '/jobboerse/jobsuche-service/pc/v4/jobdetails/'
DEFAULT_TERMS = (
    'Junior Produktmanager', 'Junior Product Manager', 'Produktmanager Hardware',
    'Business Analyst', 'Requirements Engineer', 'Business Process Analyst',
    'Projektmanager Produktentwicklung', 'Produktmanager', 'Produktentwicklung', 'Innovationsmanager',
    'Projektleiter Produktentwicklung', 'Anforderungsmanager', 'Prozessanalyse',
    'Product Development Manager', 'Innovation Manager', 'Prozessanalyst', 'User Researcher',
    'Innovationsberater', 'Projektkoordinator', 'Product Owner', 'Prozessoptimierung',
    'Projektmanager', 'Anforderungsmanagement', 'Innovationsmanagement', 'Associate Product Manager',
)
MAX_THROTTLE_WAIT_SECONDS = 30.0
MAX_PROFILE_TERMS = 20


def profile_search_terms(role_lists, *, limit=MAX_PROFILE_TERMS, default=DEFAULT_TERMS):
    terms, seen = [], set()
    for roles in role_lists or ():
        if isinstance(roles, str):
            roles = [roles]
        if not isinstance(roles, (list, tuple)):
            continue
        for role in roles:
            term = re.sub(r'\s+', ' ', _text(role))[:80]
            key = term.casefold()
            if not term or key in seen:
                continue
            seen.add(key)
            terms.append(term)
            if len(terms) >= limit:
                return tuple(terms)
    return tuple(terms) if terms else tuple(default)


def _retry_after_seconds(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip()
        try:
            seconds = float(text)
        except ValueError:
            try:
                moment = parsedate_to_datetime(text)
            except (TypeError, ValueError, OverflowError):
                return None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            seconds = (moment - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _now():
    return datetime.now(timezone.utc).isoformat()


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _coordinate(value, limit):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and -limit <= result <= limit else None


_ARBEITSAGENTUR_HOSTS = frozenset({'arbeitsagentur.de'})
_SIMPLE_EMAIL_RE = re.compile(r'^[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+$', re.I)


def _is_non_public_host(host: str) -> bool:
    lowered = host.strip().strip('[]').casefold().rstrip('.')
    if not lowered or lowered == 'localhost' or lowered.endswith('.localhost') or lowered.endswith('.local'):
        return True
    try:
        addr = ipaddress.ip_address(lowered.split('%', 1)[0])
    except ValueError:
        return '.' not in lowered
    return not addr.is_global


def _clean_external_url(value) -> str | None:
    text = _text(value)
    if not text or len(text) > 2000:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or '').casefold().rstrip('.')
    if parts.scheme not in {'http', 'https'} or not host or parts.username or parts.password:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    if _is_non_public_host(host) or domain_on(host, _ARBEITSAGENTUR_HOSTS):
        return None
    return text


def _external_apply_url(row: dict) -> tuple[str | None, bool]:
    for key in ('bewerbungsurl', 'bewerbungsUrl'):
        if url := _clean_external_url(row.get(key)):
            return url, True
    bewerbung = row.get('bewerbung')
    if isinstance(bewerbung, dict):
        for key in ('bewerbungsurl', 'bewerbungsUrl', 'onlineBewerbungUrl', 'url'):
            if url := _clean_external_url(bewerbung.get(key)):
                return url, True
    for key in ('externeURL', 'externeUrl'):
        if url := _clean_external_url(row.get(key)):
            host = (urlsplit(url).hostname or '').casefold().rstrip('.')
            try:
                is_ats = domain_on(host, APPLICATION_SYSTEM_HOSTS) or identify_ats(url) is not None
            except ValueError:
                is_ats = False
            return url, is_ats
    return None, False


def _employer_website_url(row: dict) -> str | None:
    url = _clean_external_url(row.get('arbeitgeberdarstellungUrl'))
    return url if url and not is_shared_host(url) else None


def _bewerbung_contact(row: dict) -> tuple[str | None, str | None]:
    bewerbung = row.get('bewerbung')
    if not isinstance(bewerbung, dict):
        return None, None
    kontakt = bewerbung.get('kontakt') if isinstance(bewerbung.get('kontakt'), dict) else {}
    email = None
    for candidate in (bewerbung.get('eMail'), bewerbung.get('email'), kontakt.get('eMail'), kontakt.get('email')):
        text = _text(candidate)
        if text and len(text) <= 254 and _SIMPLE_EMAIL_RE.fullmatch(text):
            domain = text.rpartition('@')[2].casefold()
            if not domain_on(domain, _ARBEITSAGENTUR_HOSTS):
                email = text
                break
    anrede = _text(kontakt.get('anrede'))
    vorname = _text(kontakt.get('vorname'))
    nachname = _text(kontakt.get('nachname'))
    contact_person = None
    if vorname and nachname:
        honorific = anrede if anrede.casefold() in {'frau', 'herr', 'herrn'} else ''
        contact_person = ' '.join(part for part in (honorific, vorname, nachname) if part)
    return email, contact_person


def _country(value):
    label = _text(value).upper()
    countries = {'DEUTSCHLAND': 'DE', 'GERMANY': 'DE', 'ÖSTERREICH': 'AT', 'OESTERREICH': 'AT', 'AUSTRIA': 'AT',
                 'SCHWEIZ': 'CH', 'SWITZERLAND': 'CH', 'FRANKREICH': 'FR', 'FRANCE': 'FR'}
    return countries.get(label, label if re.fullmatch('[A-Z]{2}', label) else None)


def normalize_job(row: dict, observed_at: str | None = None) -> dict:
    if not isinstance(row, dict):
        raise ValueError('A source job must be an object')
    reference = _text(row.get('referenznummer') or row.get('refnr'))
    title = _text(row.get('stellenangebotsTitel') or row.get('titel'))
    company = _text(row.get('firma') or row.get('arbeitgeber'))
    if not reference or not title or not company:
        raise ValueError('Source reference, title and employer are required')
    employer_hash = _text(row.get('arbeitgeberKundennummerHash'))
    normalized_name = re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', company).casefold())
    company_id = 'hash:' + employer_hash if employer_hash else 'name:' + hashlib.sha256(normalized_name.encode()).hexdigest()
    locations = []
    candidates = []
    for key in ('stellenlokationen', 'arbeitsorte', 'arbeitsort'):
        value = row.get(key)
        value = [value] if isinstance(value, dict) else value if isinstance(value, list) else []
        if value:
            candidates.append(value)
    def names_town(entries):
        return any(isinstance(item, dict) and _text((item.get('adresse') if isinstance(item.get('adresse'), dict) else item).get('ort'))
                   for item in entries)
    raw_locations = next((entries for entries in candidates if names_town(entries)), candidates[0] if candidates else [])
    for location in raw_locations:
        if not isinstance(location, dict):
            continue
        address = location.get('adresse') if isinstance(location.get('adresse'), dict) else location
        coordinates = location.get('koordinaten') if isinstance(location.get('koordinaten'), dict) else {}
        latitude = _coordinate(location.get('breite', coordinates.get('lat')), 90)
        longitude = _coordinate(location.get('laenge', coordinates.get('lon')), 180)
        if latitude is None or longitude is None:
            latitude = longitude = None
        label = ', '.join(x for x in [_text(address.get('ort')), _text(address.get('plz'))] if x)
        country = _country(address.get('land'))
        if not label:
            region = _text(address.get('region')) or _text(address.get('bundesland'))
            land = _text(address.get('land'))
            land = land.title() if land.isupper() else land
            label = ', '.join(x for x in (region, land) if x) or 'Location unspecified'
        locations.append({'label': label, 'latitude': latitude, 'longitude': longitude,
                          'precision': 'source_coordinates' if latitude is not None else None, 'country_code': country})
    possible = row.get('homeofficemoeglich') is True
    percentage = _coordinate(row.get('homeofficeprozent'), 100)
    remote = row.get('homeofficetyp') == 'ANGABE_IN_PROZENT' and percentage == 100
    scope_source = _text(row.get('remote_scope_source')) or None
    scope_codes = row.get('remote_country_codes', []) if scope_source else []
    scope_codes = sorted(set(filter(None, (_country(x) for x in scope_codes)))) if isinstance(scope_codes, list) else []
    agency = row.get('istPrivateArbeitsvermittlung') is True or row.get('istArbeitnehmerUeberlassung') is True
    salary_fields = {key: row[key] for key in ('festgehalt', 'gehaltsspanneVon', 'gehaltsspanneBis',
                                             'verguetungsangabe', 'artDerVerguetung', 'waehrung') if row.get(key) is not None}
    amounts = [str(salary_fields[key]) for key in ('festgehalt', 'gehaltsspanneVon', 'gehaltsspanneBis') if key in salary_fields]
    salary = ' – '.join(amounts) if amounts else None
    if salary:
        salary = ' '.join([salary] + [str(salary_fields[key]) for key in ('verguetungsangabe', 'waehrung') if key in salary_fields])
    publication = row.get('veroeffentlichungszeitraum')
    publication = publication if isinstance(publication, dict) else {}
    observed = row.get('_checked_at') or observed_at or _now()
    source_url = 'https://www.arbeitsagentur.de/jobsuche/jobdetail/' + quote(reference, safe='')
    external_url, is_explicit_form = _external_apply_url(row)
    employer_website = _employer_website_url(row)
    application_email, contact_person = _bewerbung_contact(row)
    metadata = {'source': 'arbeitsagentur', 'source_reference': reference, 'source_url': source_url,
                'source_observed_at': observed, 'source_api_url': row.get('_detail_url') or row.get('_search_url'),
                'external_source_url': external_url, 'employer_hash': employer_hash or None,
                'employer_type': 'agency' if agency else 'unverified_employer',
                'is_private_agency': row.get('istPrivateArbeitsvermittlung'),
                'is_staffing_agency': row.get('istArbeitnehmerUeberlassung'),
                'homeoffice_possible': possible, 'homeoffice_percentage': percentage,
                'homeoffice_type': row.get('homeofficetyp'), 'remote_country_codes': scope_codes,
                'remote_scope_source': scope_source, 'salary_evidence': salary_fields,
                'publication_expires_at': publication.get('bis'), 'contract_end': row.get('befristetBis'),
                'search_terms': row.get('_search_terms', []), 'detail_state': row.get('_detail_state', 'captured' if row.get('stellenangebotsBeschreibung') else 'summary'),
                'source_record': dict(row)}
    if external_url and is_explicit_form:
        metadata['apply_url'] = external_url
    if employer_website:
        metadata['employer_website_url'] = employer_website
    if application_email:
        metadata['application_email'] = application_email
    if contact_person:
        metadata['contact_person'] = contact_person
    if row.get('_detail_attempt_at'):
        metadata['detail_attempt_at'] = row['_detail_attempt_at']
    if metadata['detail_state'] == 'ok' and _text(row.get('stellenangebotsBeschreibung')):
        revision = _text(row.get('aenderungsdatum'))
        metadata['detail_revision'] = revision
        try:
            changed = datetime.fromisoformat(revision).date()
        except ValueError:
            pass
        else:
            metadata['verified_change_date'] = changed.isoformat()
    employment = []
    if row.get('arbeitszeitVollzeit'):
        employment.append('full_time')
    if any(value is True for key, value in row.items() if key.startswith('arbeitszeitTeilzeit')):
        employment.append('part_time')
    return {'external_id': reference, 'title': title, 'company_name': company, 'company_source_id': company_id,
            'url': source_url, 'description': row.get('stellenangebotsBeschreibung') if isinstance(row.get('stellenangebotsBeschreibung'), str) else None,
            'locations': locations, 'location_text': '; '.join(x['label'] for x in locations) or None,
            'is_remote': remote, 'work_arrangement': 'remote' if remote else 'hybrid' if possible else None,
            'employment_type': ', '.join(employment) or None,
            'date_posted': row.get('datumErsteVeroeffentlichung') or publication.get('von'),
            'salary': salary, 'raw_metadata': metadata}


def parse_search(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError('Search response must be an object')
    rows = payload.get('ergebnisliste', payload.get('stellenangebote'))
    if ('ergebnisliste' not in payload and 'stellenangebote' not in payload
            and type(payload.get('maxErgebnisse')) is int and payload['maxErgebnisse'] == 0):
        rows = []
    if not isinstance(rows, list):
        raise ValueError('Search response has no recognized result list')
    jobs, invalid = [], 0
    for row in rows:
        try:
            jobs.append(normalize_job(row))
        except ValueError:
            invalid += 1
    total = payload.get('maxErgebnisse', payload.get('maxErgebnis', payload.get('gesamtanzahl')))
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        total = None
    return {'jobs': jobs, 'rows': rows, 'invalid_count': invalid, 'total': total}


class RegionalClient:
    def __init__(self, transport, max_requests=300, retries=2, retry_delay=1, progress=None,
                 max_throttle_wait=MAX_THROTTLE_WAIT_SECONDS, sleep=None):
        if not 1 <= max_requests <= 10000 or not 0 <= retries <= 5 or not 0 <= retry_delay <= 10:
            raise ValueError('Invalid request or retry bounds')
        self.transport = transport
        self.max_requests, self.retries, self.retry_delay = max_requests, retries, retry_delay
        self.max_throttle_wait = max(0.0, float(max_throttle_wait))
        self._sleep = sleep or time.sleep
        self.used = 0
        self.attempts = []
        self.progress = progress
        self.capture_root = Path(transport.out) if isinstance(transport, Client) else None

    def request_json(self, url):
        parsed = urlsplit(url)
        allowed = parsed.path == SEARCH_PATH or re.fullmatch(re.escape(DETAIL_PATH) + r'(?:[A-Za-z0-9_-]|%[0-9A-Fa-f]{2})+', parsed.path)
        if (parsed.scheme != 'https' or parsed.hostname != 'rest.arbeitsagentur.de' or parsed.port not in (None, 443)
                or parsed.username or parsed.password or parsed.fragment or not allowed):
            raise ValueError('Unsupported regional endpoint')
        result = {'state': 'request_budget_exhausted', 'url': url}
        for attempt in range(self.retries + 1):
            if self.used >= self.max_requests:
                return {'state': 'request_budget_exhausted', 'url': url}, None
            self.used += 1
            if isinstance(self.transport, Client):
                self.transport.cache.pop(url, None)
                self.transport.out = self.capture_root / f'attempt-{self.used:05d}'
                self.transport.out.mkdir(exist_ok=True)
            record, body = self.transport._raw(url, {'X-API-Key': 'jobboerse-jobsuche', 'Accept': 'application/json'})
            result = {**record, 'url': url, 'attempt': attempt + 1}
            if record.get('state') == 'origin_backoff':
                self.used -= 1
            payload = None
            if is_bot_challenge(body, record.get('cf_mitigated')):
                result.update(state='bot_challenge', error='The source returned a bot or CAPTCHA challenge.')
            elif record.get('state') == 'ok':
                try:
                    payload = json.loads(body)
                except (ValueError, UnicodeError):
                    result['state'] = 'invalid_json'
                if payload is not None and not isinstance(payload, dict):
                    result['state'] = 'invalid_response'
                    payload = None
            self.attempts.append(result)
            if self.progress is not None:
                self.progress()
            if result['state'] == 'ok':
                return result, payload
            throttled = result['state'] == 'origin_backoff' or record.get('status') in {429, 503}
            if throttled:
                wait = self._throttle_wait(url, record, attempt)
                result['retry_after_seconds'] = wait
                if wait > self.max_throttle_wait or attempt == self.retries:
                    result['state'] = 'throttled'
                    return result, None
                self._sleep(wait)
                if self.progress is not None:
                    self.progress()
                continue
            retryable = result['state'] == 'network_error' or record.get('status') in {500, 502, 504}
            if not retryable or attempt == self.retries:
                return result, None
            if self.used < self.max_requests:
                self._sleep(min(10, self.retry_delay * (attempt + 1)))
        return result, None

    def _throttle_wait(self, url, record, attempt):
        candidates = [_retry_after_seconds(record.get('retry_after')),
                      _retry_after_seconds(record.get('retry_after_seconds'))]
        pacer = getattr(self.transport, 'origin_pacer', None)
        if pacer is not None:
            parsed = urlsplit(url)
            candidates.append(pacer.backoff_remaining((parsed.scheme, parsed.netloc.lower())))
        known = [value for value in candidates if value is not None]
        return max(known) if known else min(10, self.retry_delay * (attempt + 1))


def detail_order(refs, summaries, saved, now):
    """Use committed attempts as the cursor, retaining round-robin order for ties."""
    pending = []
    for ref in refs:
        attempt, revision, complete = saved.get(ref, (None, None, False))
        changed = complete and revision != _text(summaries[ref].get('aenderungsdatum'))
        try:
            checked = datetime.fromisoformat(attempt) if attempt and not changed else None
        except (ValueError, TypeError):
            checked = None
        if checked and checked.tzinfo and checked <= now:
            if now - checked < (timedelta(days=7) if complete else timedelta(hours=1)):
                continue
        else:
            checked = None
        pending.append((checked.timestamp() if checked else 0, ref))
    return [ref for _, ref in sorted(pending, key=lambda pair: pair[0])]


def _detail_url(ref: str) -> str:
    return BASE_URL + '/pc/v4/jobdetails/' + quote(base64.b64encode(ref.encode()).decode(), safe='')


def gone_references(refs, *, control: str, out, delay=1, client=None, progress=None) -> list[str]:
    """References the source answers 404 or 410 for, trusted only while a listed ``control`` reference still loads."""
    refs = list(dict.fromkeys(refs))
    if not refs:
        return []
    if client is None:
        out = Path(out)
        out.mkdir(parents=True)
        budget = len(refs) + 1
        transport = Client(out/'http', delay=delay, max_requests=budget,
                           origin_pacer=OriginPacer(), request_budget=RequestBudget(budget))
        client = RegionalClient(transport, max_requests=budget, retries=0, progress=progress)
    record, _ = client.request_json(_detail_url(control))
    if record['state'] != 'ok':
        return []
    gone = []
    for ref in refs:
        record, _ = client.request_json(_detail_url(ref))
        if record.get('status') in {404, 410}:
            gone.append(ref)
        elif record['state'] != 'ok':
            break
    return gone


def acquire(out, *, city=None, radius_km=None, terms=DEFAULT_TERMS, max_pages=3, page_size=100,
            max_details=100, max_requests=300, delay=1, retries=2, client=None,
            progress=None, load_attempts=None) -> dict:
    terms = list(dict.fromkeys(_text(term) for term in terms if _text(term)))
    city = _text(city) or None
    if radius_km is not None:
        if isinstance(radius_km, bool):
            raise ValueError('Radius must be between 0 and 200 km')
        try:
            radius_km = float(radius_km)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError('Radius must be between 0 and 200 km') from error
        if not math.isfinite(radius_km) or not 0 <= radius_km <= 200:
            raise ValueError('Radius must be between 0 and 200 km')
    if not 1 <= max_pages <= 100 or not 1 <= page_size <= 100:
        raise ValueError('Invalid pagination bounds')
    if not 1 <= len(terms) <= 50 or not 0 <= max_details <= 10000 or not 0.1 <= delay <= 60:
        raise ValueError('Invalid search terms, details or pacing bounds')
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    if client is None:
        transport = Client(out/'http', delay=delay, max_requests=max_requests,
                           origin_pacer=OriginPacer(), request_budget=RequestBudget(max_requests))
        client = RegionalClient(transport, max_requests=max_requests, retries=retries, progress=progress)
    elif progress is not None:
        client.progress = progress
    manifest = {'started_at': _now(), 'source': 'arbeitsagentur', 'interface': 'observed_public_endpoint',
                'selected_search': True, 'search_scope': 'radius' if radius_km is not None else 'location' if city else 'country',
                'city': city, 'radius_km': radius_km, 'terms': terms,
                'max_pages_per_term': max_pages, 'page_size': page_size, 'max_details': max_details,
                'max_requests': client.max_requests, 'searches': [], 'detail_errors': [], 'state': 'complete_selected_search'}
    summaries, term_refs = {}, []
    partial = False
    stop_reason = None
    def save():
        snapshot = {'source': 'arbeitsagentur', 'selected_search': True, 'observed_at': manifest['started_at'],
                    'jobs': [normalize_job(row, manifest['started_at']) for row in summaries.values()]}
        (out/'summaries.json').write_text(json.dumps(list(summaries.values()), ensure_ascii=False, indent=2)+'\n')
        (out/'snapshot.json').write_text(json.dumps(snapshot, ensure_ascii=False, indent=2)+'\n')
        (out/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+'\n')
    for term in terms:
        refs = []
        for page in range(1, max_pages + 1):
            params = {'angebotsart': 1, 'was': term, 'page': page, 'size': page_size}
            if city:
                params['wo'] = city
            if city and radius_km is not None:
                params['umkreis'] = math.ceil(radius_km)
            url = BASE_URL + '/pc/v6/jobs?' + urlencode(params)
            record, payload = client.request_json(url)
            search = {'term': term, 'page': page, 'url': url, 'state': record['state'], 'status': record.get('status')}
            manifest['searches'].append(search)
            if payload is None:
                partial = True
                if record.get('state') == 'bot_challenge':
                    stop_reason = 'bot_challenge'
                elif record.get('state') == 'throttled':
                    stop_reason = 'throttled'
                    manifest['retry_after_seconds'] = record.get('retry_after_seconds')
                break
            try:
                parsed = parse_search(payload)
            except ValueError as error:
                search.update(state='invalid_response', error=str(error))
                partial = True
                break
            search.update(rows=len(parsed['rows']), total=parsed['total'], invalid_count=parsed['invalid_count'])
            partial |= parsed['invalid_count'] > 0
            for row in parsed['rows']:
                try:
                    job = normalize_job(row, record.get('checked_at'))
                except ValueError:
                    continue
                ref = job['external_id']
                refs.append(ref)
                if ref not in summaries:
                    listing = {key: value for key, value in row.items() if not key.startswith('_')}
                    summaries[ref] = {**listing, '_checked_at': record.get('checked_at') or manifest['started_at'],
                                      '_search_url': url, '_search_terms': []}
                if term not in summaries[ref]['_search_terms']:
                    summaries[ref]['_search_terms'].append(term)
            total = parsed['total']
            ended = not parsed['rows'] or (total is not None and page * page_size >= total) or (total is None and len(parsed['rows']) < page_size)
            if ended:
                break
            if page == max_pages:
                search['truncated'] = True
                partial = True
        term_refs.append(refs)
        save()
        if stop_reason:
            break
        if client.used >= client.max_requests:
            partial = True
            break
    selected, seen = [], set()
    for index in range(max((len(refs) for refs in term_refs), default=0)):
        for refs in term_refs:
            if index < len(refs) and refs[index] not in seen:
                selected.append(refs[index])
                seen.add(refs[index])
    if stop_reason:
        selected = []
    if selected and load_attempts and max_details:
        saved = load_attempts(selected)
        pending = detail_order(selected, summaries, saved, datetime.now(timezone.utc))
        partial |= len(pending) < len(selected)
        selected = pending
    if len(selected) > max_details:
        partial = True
    full = []
    for ref in selected[:max_details]:
        if client.used >= client.max_requests:
            manifest['detail_errors'].append({'reference': ref, 'state': 'request_budget_exhausted'})
            partial = True
            break
        url = _detail_url(ref)
        record, detail = client.request_json(url)
        summaries[ref]['_detail_attempt_at'] = _now()
        detail_ref = (detail.get('referenznummer') or detail.get('refnr')) if detail else None
        if detail and detail_ref == ref:
            detail = {key: value for key, value in detail.items() if not key.startswith('_')}
            summaries[ref] = {**summaries[ref], **detail, '_detail_url': url,
                              '_checked_at': record.get('checked_at') or _now(), '_detail_state': 'ok'}
            full.append(summaries[ref])
        else:
            state = 'identity_mismatch' if detail is not None else record['state']
            summaries[ref]['_detail_state'] = state
            manifest['detail_errors'].append({'reference': ref, 'url': url, 'state': state, 'status': record.get('status')})
            partial = True
        save()
        if record.get('state') == 'bot_challenge':
            stop_reason = 'bot_challenge'
            break
        if record.get('state') == 'throttled':
            manifest['retry_after_seconds'] = record.get('retry_after_seconds')
            break
    manifest.update(finished_at=_now(), requests_used=client.used, attempts=client.attempts,
                    unique_summaries=len(summaries), detail_count=len(full),
                    state=stop_reason or ('partial' if partial else 'complete_selected_search'),
                    stop_reason=stop_reason)
    (out/'details.json').write_text(json.dumps(full, ensure_ascii=False, indent=2)+'\n')
    save()
    return manifest
