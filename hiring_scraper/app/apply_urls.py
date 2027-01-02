from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app.company_identity import is_application_system
from hiring_scraper.app.models import Company, Job, JobFeed, JobVacancyGroup, utcnow
from hiring_scraper.employer_hosts import domain_on, is_shared_host

MAX_APPLY_URL_LENGTH = 2000
MAX_VACANCY_SIBLINGS = 25

_ARBEITSAGENTUR_HOSTS = frozenset({'arbeitsagentur.de'})
_BOARD_PROVIDERS = frozenset({'arbeitsagentur', 'arbeitnow', 'germantechjobs'})
_ATS_PROVIDERS = frozenset({
    'greenhouse', 'lever', 'personio', 'ashby', 'recruitee', 'smartrecruiters',
    'workday', 'softgarden', 'successfactors', 'onlyfy',
})
_EXTERNAL_URL_KEYS = ('externeURL', 'externeUrl', 'bewerbungsurl', 'bewerbungsUrl', 'onlineBewerbungUrl', 'url')
_EMAIL_RE = re.compile(r'^[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+$', re.I)


def is_safe_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text or len(text) > MAX_APPLY_URL_LENGTH:
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme in {'http', 'https'} and bool(parts.hostname) and not parts.username and not parts.password


def is_arbeitsagentur_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        host = (urlsplit(url.strip()).hostname or '').casefold().rstrip('.')
    except ValueError:
        return False
    return bool(host) and domain_on(host, _ARBEITSAGENTUR_HOSTS)


def _clean_external_url(value: Any) -> str | None:
    if not is_safe_http_url(value):
        return None
    cleaned = value.strip()
    if is_arbeitsagentur_url(cleaned):
        return None
    return cleaned


def extract_external_apply_url(raw_metadata: dict[str, Any] | None) -> str | None:
    """Return a validated non-Arbeitsagentur application URL from stored job metadata."""
    if not isinstance(raw_metadata, dict):
        return None
    for key in ('apply_url', 'external_source_url'):
        if url := _clean_external_url(raw_metadata.get(key)):
            return url
    record = raw_metadata.get('source_record')
    if not isinstance(record, dict):
        return None
    for key in ('externeURL', 'externeUrl', 'bewerbungsurl', 'bewerbungsUrl'):
        if url := _clean_external_url(record.get(key)):
            return url
    bewerbung = record.get('bewerbung')
    if isinstance(bewerbung, dict):
        for key in _EXTERNAL_URL_KEYS:
            if url := _clean_external_url(bewerbung.get(key)):
                return url
    return None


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


def _resolve_vacancy_sibling_url(
    job: Job,
    session: Session,
    *,
    group_job_ids: set[int] | None = None,
) -> str | None:
    sibling_ids: list[int]
    if group_job_ids is not None:
        sibling_ids = sorted(int(jid) for jid in group_job_ids if int(jid) != int(job.id))[:MAX_VACANCY_SIBLINGS]
    else:
        group_id = getattr(job, 'vacancy_group_id', None)
        if group_id is None:
            group_id = session.scalar(
                select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job.id),
            )
        if group_id is None:
            return None
        sibling_ids = list(session.scalars(
            select(JobVacancyGroup.job_id)
            .where(JobVacancyGroup.vacancy_group_id == group_id, JobVacancyGroup.job_id != job.id)
            .order_by(JobVacancyGroup.job_id)
            .limit(MAX_VACANCY_SIBLINGS),
        ).all())
    if not sibling_ids:
        return None
    siblings = session.scalars(
        select(Job)
        .options(joinedload(Job.feed))
        .where(Job.id.in_(sibling_ids), Job.is_active.is_(True), Job.closed_at.is_(None)),
    ).all()
    candidates: list[tuple[tuple[int, int, float, int], str]] = []
    for sibling in siblings:
        candidate = extract_external_apply_url(sibling.raw_metadata) or _clean_external_url(sibling.url)
        if not candidate:
            continue
        candidates.append((_sibling_rank(sibling, candidate), candidate))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def resolve_job_apply_url(
    job: Job,
    session: Session | None = None,
    *,
    group_job_ids: set[int] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the best direct public application URL for a job and its provenance."""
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
    group_job_ids: set[int] | None = None,
) -> str | None:
    """Return the preferred public application URL for a job."""
    url, _ = resolve_job_apply_url(job, session, group_job_ids=group_job_ids)
    return url


def save_user_apply_url(session: Session, job: Job, url: str) -> str:
    """Validate and store a user-confirmed direct employer application URL on a job."""
    cleaned = _clean_external_url(url)
    if cleaned is None:
        raise ValueError('Provide a valid public http(s) employer URL outside arbeitsagentur.de.')
    now = utcnow()
    metadata = dict(job.raw_metadata or {})
    metadata['apply_url'] = cleaned
    metadata['apply_url_source'] = 'user_browser'
    metadata['apply_url_saved_at'] = now.isoformat()
    job.raw_metadata = metadata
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
