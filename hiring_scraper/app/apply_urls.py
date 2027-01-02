from __future__ import annotations

from datetime import timezone
import ipaddress
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app import apply_session
from hiring_scraper.app.board_scope import expiry
from hiring_scraper.app.company_identity import is_application_system
from hiring_scraper.app.models import (
    ApplicationApplyUrl, Company, Job, JobVacancyGroup, utcnow,
)
from hiring_scraper.employer_hosts import domain_on, is_shared_host

MAX_APPLY_URL_LENGTH = 2000
MAX_VACANCY_SIBLINGS = 25

_ARBEITSAGENTUR_HOSTS = frozenset({'arbeitsagentur.de'})
_LINKEDIN_HOSTS = frozenset({'linkedin.com', 'lnkd.in'})
_BOARD_PROVIDERS = frozenset({'arbeitsagentur', 'arbeitnow', 'germantechjobs'})
_ATS_PROVIDERS = frozenset({
    'greenhouse', 'lever', 'personio', 'ashby', 'recruitee', 'smartrecruiters',
    'workday', 'softgarden', 'successfactors', 'onlyfy',
})
_EXTERNAL_URL_KEYS = ('externeURL', 'externeUrl', 'bewerbungsurl', 'bewerbungsUrl', 'onlineBewerbungUrl', 'url')
_EMAIL_RE = re.compile(r'^[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+$', re.I)
_TRACKING_QUERY_KEYS = frozenset({
    'gclid', 'fbclid', 'msclkid', 'trk', 'gh_src', 'mc_cid', 'mc_eid',
})
_SENSITIVE_NORMALIZED_KEYS = frozenset({
    'token', 'auth', 'key', 'secret', 'password', 'pass', 'pwd', 'code',
    'session', 'sid', 'sig', 'signature', 'jwt', 'csrf', 'xsrf',
    'nonce', 'state', 'authorization', 'credential', 'credentials',
    'email', 'mail', 'phone', 'tel',
})
_SENSITIVE_KEY_PREFIXES = ('xamz', 'xgoog', 'oauth')
_SENSITIVE_KEY_SUBSTRINGS = (
    'token', 'secret', 'password', 'passwd', 'signature', 'apikey', 'authkey', 'sessionid', 'email',
)
_GENERIC_URL_SEGMENTS = frozenset({
    '', 'apply', 'apply-now', 'bewerben', 'bewerbung', 'jetzt-bewerben', 'online-bewerbung',
    'application', 'form', 'jobs', 'job', 'careers', 'career', 'karriere', 'karriereportal',
    'career-portal', 'stellenangebote', 'stellen', 'vacancies', 'openings', 'positions',
    'portal', 'index.html', 'index.php',
})
_TRAILING_APPLY_SEGMENTS = frozenset({
    'apply', 'apply-now', 'bewerben', 'bewerbung', 'jetzt-bewerben', 'online-bewerbung',
    'application', 'form', 'index.html', 'index.php',
})
_LOCALE_PATH_SEGMENT_RE = re.compile(r'^[a-z]{2}(?:-[a-z]{2})?$', re.I)
_LOCALE_QUERY_KEYS = frozenset({'lang', 'locale', 'language', 'hl'})
VACANCY_IDENTITY_QUERY_KEYS = frozenset({
    'id', 'ref', 'refid', 'reference', 'referenz', 'referenznummer', 'referenzcode',
    'job', 'jobid', 'jobcode', 'jobref', 'jobnum', 'jobnumber', 'jobreq', 'jobreqid',
    'ghjid', 'ghjob', 'jid', 'vid', 'pid', 'oid', 'rid',
    'req', 'reqid', 'requisition', 'requisitionid', 'requisitionnumber',
    'vacancy', 'vacancyid', 'vacancycode', 'position', 'positionid', 'positioncode',
    'posting', 'postingid', 'opening', 'openingid', 'offer', 'offerid',
    'stelle', 'stellenid', 'stellennummer', 'anzeige', 'anzeigenid', 'adid',
})


def _is_tracking_query_key(key: str) -> bool:
    lowered = key.casefold()
    return lowered.startswith('utm_') or lowered in _TRACKING_QUERY_KEYS


def _is_sensitive_query_key(key: str) -> bool:
    normalized = re.sub(r'[^a-z0-9]', '', key.casefold())
    if not normalized:
        return False
    if normalized in _SENSITIVE_NORMALIZED_KEYS:
        return True
    if normalized.startswith(_SENSITIVE_KEY_PREFIXES):
        return True
    return any(part in normalized for part in _SENSITIVE_KEY_SUBSTRINGS)


def is_safe_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text or len(text) > MAX_APPLY_URL_LENGTH:
        return False
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def _is_non_public_host_literal(host: str) -> bool:
    lowered = host.strip().strip('[]').casefold().rstrip('.')
    if not lowered or lowered == 'localhost' or lowered.endswith('.localhost') or lowered.endswith('.local'):
        return True
    try:
        addr = ipaddress.ip_address(lowered.split('%', 1)[0])
    except ValueError:
        return '.' not in lowered
    return not addr.is_global


def is_arbeitsagentur_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        host = (urlsplit(url.strip()).hostname or '').casefold().rstrip('.')
    except ValueError:
        return False
    return bool(host) and domain_on(host, _ARBEITSAGENTUR_HOSTS)


def is_linkedin_host_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        host = (urlsplit(url.strip()).hostname or '').casefold().rstrip('.')
    except ValueError:
        return False
    return bool(host) and domain_on(host, _LINKEDIN_HOSTS)


def is_public_employer_url(url: Any, *, allow_dns_lookup: bool = True) -> bool:
    if not is_safe_http_url(url):
        return False
    cleaned = url.strip()
    if is_arbeitsagentur_url(cleaned) or is_linkedin_host_url(cleaned):
        return False
    host = (urlsplit(cleaned).hostname or '').casefold().rstrip('.')
    if _is_non_public_host_literal(host):
        return False
    if allow_dns_lookup and not apply_session._public_host(host):
        return False
    return True


def _strip_sensitive_query(query: str) -> tuple[str, bool]:
    kept: list[tuple[str, str]] = []
    stripped_sensitive = False
    for key, value in parse_qsl(query, keep_blank_values=True):
        if _is_tracking_query_key(key):
            continue
        if _is_sensitive_query_key(key):
            stripped_sensitive = True
            continue
        kept.append((key, value))
    return urlencode(kept), stripped_sensitive


def sanitize_url_with_info(url: str) -> tuple[str, bool]:
    """Strip tracking, sensitive query parameters, and non-routed fragments; report if sensitive params were dropped."""
    parts = urlsplit(url.strip())
    clean_query, stripped_q = _strip_sensitive_query(parts.query)
    stripped_frag = False
    fragment = ''
    if parts.fragment.startswith(('/', '!')):
        if '?' in parts.fragment:
            frag_path, frag_query = parts.fragment.split('?', 1)
            clean_frag_query, stripped_frag = _strip_sensitive_query(frag_query)
            fragment = f'{frag_path}?{clean_frag_query}' if clean_frag_query else frag_path
        else:
            fragment = parts.fragment
    sanitized = urlunsplit((parts.scheme, parts.netloc, parts.path or '/', clean_query, fragment))[:MAX_APPLY_URL_LENGTH]
    return sanitized, (stripped_q or stripped_frag)


def sanitize_url_for_storage(url: str) -> str:
    """Strip non-routed fragments and sensitive or tracking query parameters."""
    sanitized, _ = sanitize_url_with_info(url)
    return sanitized


def _clean_external_url(value: Any) -> str | None:
    if not is_safe_http_url(value):
        return None
    cleaned = value.strip()
    host = (urlsplit(cleaned).hostname or '').casefold().rstrip('.')
    if _is_non_public_host_literal(host) or is_arbeitsagentur_url(cleaned):
        return None
    return cleaned


def extract_all_external_apply_urls(raw_metadata: dict[str, Any] | None) -> tuple[str, ...]:
    """Return all distinct validated non-Arbeitsagentur application URLs present in stored job metadata."""
    if not isinstance(raw_metadata, dict):
        return ()
    urls: list[str] = []
    seen: set[str] = set()

    def _add(candidate: Any) -> None:
        if url := _clean_external_url(candidate):
            if url not in seen:
                seen.add(url)
                urls.append(url)

    for key in ('apply_url', 'external_source_url'):
        _add(raw_metadata.get(key))
    record = raw_metadata.get('source_record')
    if isinstance(record, dict):
        for key in ('externeURL', 'externeUrl', 'bewerbungsurl', 'bewerbungsUrl'):
            _add(record.get(key))
        bewerbung = record.get('bewerbung')
        if isinstance(bewerbung, dict):
            for key in _EXTERNAL_URL_KEYS:
                _add(bewerbung.get(key))
    return tuple(urls)


def extract_external_apply_url(raw_metadata: dict[str, Any] | None) -> str | None:
    """Return the first validated non-Arbeitsagentur application URL from stored job metadata."""
    urls = extract_all_external_apply_urls(raw_metadata)
    return urls[0] if urls else None


def _sibling_rank(sibling: Job, url: str) -> tuple[int, int, float, int]:
    provider = (sibling.feed.provider if sibling.feed is not None else '') or ''
    if provider in _ATS_PROVIDERS or is_application_system(url):
        tier = 0
    elif provider not in _BOARD_PROVIDERS:
        tier = 1
    else:
        tier = 2
    has_description = 0 if len((sibling.description or '').strip()) >= 300 else 1
    seen = sibling.last_seen_at
    if seen is None:
        seen_ts = 0.0
    else:
        seen_ts = (seen.replace(tzinfo=timezone.utc) if seen.tzinfo is None else seen).timestamp()
    return (tier, has_description, -seen_ts, sibling.id)


def _eligible_sibling_url(sibling: Job) -> str | None:
    if not getattr(sibling, 'is_active', True) or getattr(sibling, 'closed_at', None) is not None:
        return None
    if expiry(sibling).get('expired'):
        return None
    candidate = extract_external_apply_url(sibling.raw_metadata) or _clean_external_url(sibling.url)
    if not candidate or is_linkedin_host_url(candidate):
        return None
    return candidate


def _resolve_vacancy_sibling_url(
    job: Job,
    session: Session,
    *,
    group_job_ids: set[int] | None = None,
) -> str | None:
    if group_job_ids is not None:
        candidate_ids = sorted(int(jid) for jid in group_job_ids if int(jid) != int(job.id))
        if not candidate_ids:
            return None
        siblings: list[Job] = []
        batch_size = 500
        for offset in range(0, len(candidate_ids), batch_size):
            remaining = MAX_VACANCY_SIBLINGS - len(siblings)
            if remaining <= 0:
                break
            chunk = candidate_ids[offset:offset + batch_size]
            rows = session.scalars(
                select(Job)
                .options(joinedload(Job.feed))
                .where(Job.id.in_(chunk), Job.is_active.is_(True), Job.closed_at.is_(None))
                .order_by(Job.id)
                .limit(remaining),
            ).all()
            siblings.extend(rows)
    else:
        group_id = getattr(job, 'vacancy_group_id', None)
        if group_id is None:
            group_id = session.scalar(
                select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job.id),
            )
        if group_id is None:
            return None
        siblings = session.scalars(
            select(Job)
            .join(JobVacancyGroup, JobVacancyGroup.job_id == Job.id)
            .options(joinedload(Job.feed))
            .where(
                JobVacancyGroup.vacancy_group_id == group_id,
                Job.id != job.id,
                Job.is_active.is_(True),
                Job.closed_at.is_(None),
            )
            .order_by(Job.id)
            .limit(MAX_VACANCY_SIBLINGS),
        ).all()
    candidates: list[tuple[tuple[int, int, float, int], str]] = []
    for sibling in siblings:
        candidate = _eligible_sibling_url(sibling)
        if candidate:
            candidates.append((_sibling_rank(sibling, candidate), candidate))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _load_user_apply_url(session: Session | None, profile_id: int | None, job_id: int) -> str | None:
    if session is None or profile_id is None or not isinstance(session, Session):
        return None
    row = session.get(ApplicationApplyUrl, (profile_id, job_id))
    return _clean_external_url(row.url) if row is not None else None


def resolve_job_apply_url(
    job: Job,
    session: Session | None = None,
    *,
    profile_id: int | None = None,
    group_job_ids: set[int] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the best direct public application URL for a job and its provenance."""
    if user_url := _load_user_apply_url(session, profile_id, job.id):
        return user_url, 'user_browser'
    raw = job.raw_metadata if isinstance(job.raw_metadata, dict) else None
    if raw is not None:
        if direct := _clean_external_url(raw.get('apply_url')):
            return direct, 'apply_url'
        if external := extract_external_apply_url(raw):
            return external, 'external_source_url'
    job_url = job.url.strip() if isinstance(job.url, str) and job.url.strip() else None
    if session is not None and (not job_url or is_arbeitsagentur_url(job_url)):
        sibling_url = _resolve_vacancy_sibling_url(job, session, group_job_ids=group_job_ids)
        if sibling_url:
            return sibling_url, 'vacancy_sibling'
    if is_safe_http_url(job_url):
        return job_url, 'job_url'
    return None, None


def resolve_apply_url(
    job: Job,
    session: Session | None = None,
    *,
    profile_id: int | None = None,
    group_job_ids: set[int] | None = None,
) -> str | None:
    """Return the preferred public application URL for a job."""
    url, _ = resolve_job_apply_url(job, session, profile_id=profile_id, group_job_ids=group_job_ids)
    return url


def resolve_apply_urls_batch(
    session: Session,
    jobs: list[Job],
    *,
    profile_id: int | None = None,
) -> dict[int, tuple[str | None, str | None]]:
    """Batch-resolve application URLs for multiple jobs without N+1 sibling queries."""
    if not jobs:
        return {}
    job_ids = [int(job.id) for job in jobs]
    user_urls: dict[int, str] = {}
    if profile_id is not None:
        rows = session.execute(
            select(ApplicationApplyUrl.job_id, ApplicationApplyUrl.url).where(
                ApplicationApplyUrl.profile_id == profile_id,
                ApplicationApplyUrl.job_id.in_(job_ids),
            ),
        ).all()
        for jid, raw_url in rows:
            if cleaned := _clean_external_url(raw_url):
                user_urls[int(jid)] = cleaned

    resolved: dict[int, tuple[str | None, str | None]] = {}
    needs_sibling: list[Job] = []
    for job in jobs:
        jid = int(job.id)
        if jid in user_urls:
            resolved[jid] = (user_urls[jid], 'user_browser')
            continue
        raw = job.raw_metadata if isinstance(job.raw_metadata, dict) else None
        if raw is not None:
            if direct := _clean_external_url(raw.get('apply_url')):
                resolved[jid] = (direct, 'apply_url')
                continue
            if external := extract_external_apply_url(raw):
                resolved[jid] = (external, 'external_source_url')
                continue
        job_url = job.url.strip() if isinstance(job.url, str) and job.url.strip() else None
        if not job_url or is_arbeitsagentur_url(job_url):
            needs_sibling.append(job)
        elif is_safe_http_url(job_url):
            resolved[jid] = (job_url, 'job_url')
        else:
            resolved[jid] = (None, None)

    if needs_sibling:
        need_ids = [int(job.id) for job in needs_sibling]
        group_map = {
            int(jid): int(gid)
            for jid, gid in session.execute(
                select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id)
                .where(JobVacancyGroup.job_id.in_(need_ids)),
            ).all()
        }
        group_ids = sorted(set(group_map.values()))
        siblings_by_group: dict[int, list[Job]] = {}
        if group_ids:
            ranked = (
                select(
                    JobVacancyGroup.vacancy_group_id.label('gid'),
                    Job.id.label('job_id'),
                    func.row_number().over(
                        partition_by=JobVacancyGroup.vacancy_group_id,
                        order_by=Job.id,
                    ).label('rn'),
                )
                .join(Job, Job.id == JobVacancyGroup.job_id)
                .where(
                    JobVacancyGroup.vacancy_group_id.in_(group_ids),
                    Job.is_active.is_(True),
                    Job.closed_at.is_(None),
                )
                .subquery()
            )
            sibling_rows = session.execute(
                select(ranked.c.gid, Job)
                .join(Job, Job.id == ranked.c.job_id)
                .options(joinedload(Job.feed))
                .where(ranked.c.rn <= MAX_VACANCY_SIBLINGS + 1)
                .order_by(ranked.c.gid, Job.id),
            ).all()
            for gid, sibling in sibling_rows:
                bucket = siblings_by_group.setdefault(int(gid), [])
                bucket.append(sibling)
        for job in needs_sibling:
            jid = int(job.id)
            gid = group_map.get(jid)
            candidates: list[tuple[tuple[int, int, float, int], str]] = []
            for sibling in siblings_by_group.get(gid, ()) if gid is not None else ():
                if int(sibling.id) == jid:
                    continue
                candidate = _eligible_sibling_url(sibling)
                if candidate:
                    candidates.append((_sibling_rank(sibling, candidate), candidate))
            if candidates:
                candidates.sort(key=lambda item: item[0])
                resolved[jid] = (candidates[0][1], 'vacancy_sibling')
            elif is_safe_http_url(job.url):
                resolved[jid] = (job.url.strip(), 'job_url')
            else:
                resolved[jid] = (None, None)
    return resolved


def _path_has_vacancy_identity(path: str) -> bool:
    segments = [seg.casefold() for seg in (path or '').split('/') if seg]
    while segments and segments[-1] in _TRAILING_APPLY_SEGMENTS:
        segments.pop()
    while segments and _LOCALE_PATH_SEGMENT_RE.fullmatch(segments[0]):
        segments.pop(0)
    return any(seg not in _GENERIC_URL_SEGMENTS for seg in segments)


def _query_has_vacancy_identity(query: str) -> bool:
    for key, value in parse_qsl(query or '', keep_blank_values=True):
        if not value.strip():
            continue
        norm_key = re.sub(r'[^a-z0-9]', '', key.casefold())
        if norm_key in VACANCY_IDENTITY_QUERY_KEYS:
            return True
    return False


def is_generic_without_identity(url: str) -> bool:
    """Return True when a sanitized URL points to a generic landing/apply path with no vacancy identity."""
    parts = urlsplit(url.strip())
    if _path_has_vacancy_identity(parts.path):
        return False
    if _query_has_vacancy_identity(parts.query):
        return False
    if parts.fragment.startswith(('/', '!')):
        frag_body = parts.fragment.lstrip('!')
        frag_path, _, frag_query = frag_body.partition('?')
        if _path_has_vacancy_identity(frag_path) or _query_has_vacancy_identity(frag_query):
            return False
    return True


def save_user_apply_url(
    session: Session,
    profile_id: int,
    job: Job,
    url: str,
    *,
    validated_public: bool = False,
) -> str:
    """Validate and store a profile-scoped browser employer URL without mutating crawler metadata."""
    if not is_public_employer_url(url, allow_dns_lookup=not validated_public):
        raise ValueError('Provide a valid public http(s) employer URL outside arbeitsagentur.de and linkedin.com.')
    cleaned, _ = sanitize_url_with_info(url)
    if is_generic_without_identity(cleaned):
        raise ValueError('This page URL cannot be linked reliably because it lacks a stable vacancy identifier.')
    now = utcnow()
    bind = session.get_bind() if hasattr(session, 'get_bind') else None
    dialect = bind.dialect.name if bind is not None else ''
    if dialect == 'postgresql':
        statement = pg_insert(ApplicationApplyUrl).values(
            profile_id=profile_id,
            job_id=job.id,
            url=cleaned,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[ApplicationApplyUrl.profile_id, ApplicationApplyUrl.job_id],
            set_={'url': statement.excluded.url, 'updated_at': statement.excluded.updated_at},
        )
        session.execute(statement)
    else:
        existing = session.get(ApplicationApplyUrl, (profile_id, job.id))
        if existing is None:
            session.add(ApplicationApplyUrl(profile_id=profile_id, job_id=job.id, url=cleaned, updated_at=now))
        else:
            existing.url = cleaned
            existing.updated_at = now
    company_id = job.employer_company_id or (job.feed.company_id if job.feed is not None else None)
    if company_id is not None and not is_shared_host(cleaned):
        company = session.get(Company, company_id)
        if company is not None and not company.website_url:
            company.posting_evidence_at = now
            company.homepage_resolution_next_at = now
    session.flush()
    return cleaned


def is_valid_non_ba_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_RE.fullmatch(cleaned):
        return None
    domain = cleaned.rpartition('@')[2].casefold()
    if domain_on(domain, _ARBEITSAGENTUR_HOSTS):
        return None
    return cleaned
