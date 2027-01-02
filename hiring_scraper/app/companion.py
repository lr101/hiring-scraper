from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app import apply_sessions, apply_urls, auto_apply, codex_runtime, form_inspection
from hiring_scraper.app.board_scope import canonical_vacancy_url, expiry
from hiring_scraper.app.companion_archive import (
    EXTENSION_ARCHIVE_NAME,
    EXTENSION_RUNTIME_FILES,
    EXTENSION_SOURCE,
    build_extension_archive_bytes,
)
from hiring_scraper.app.database import get_session
from hiring_scraper.app.models import Job, JobApplication, JobFeed, UserProfile
from hiring_scraper.app.profiles import require_profile

router = APIRouter(tags=['Browser companion'])

MAX_RECENT_JOBS = 40
_ACTIVE_STAGES = ('open', 'in_gots_hand', 'new', 'waiting_for_reply', 'interview')
_GENERIC_APPLY_SEGMENTS = frozenset({'apply', 'bewerben', 'bewerbung', 'application', 'form'})
_IDENTITY_QUERY_KEYS = frozenset({
    'id', 'ref', 'jobid', 'job_id', 'job-id', 'gh_jid', 'gh_job', 'jid',
    'requisitionid', 'requisition_id', 'reqid', 'req_id', 'vacancyid',
    'vacancy_id', 'positionid', 'position_id', 'reference', 'referenznummer',
    'stelle', 'stellenid', 'posting', 'postingid', 'opening', 'openingid',
})


class CompanionContextRequest(BaseModel):
    url: str | None = Field(default=None, max_length=2000)
    job_id: int | None = Field(default=None, ge=1)
    auto_match: bool = True


def normalize_match_url(url: str | None) -> str:
    """Canonicalize a vacancy URL using an identity-param allowlist, declining matches when identity may be lost."""
    if not isinstance(url, str) or not url.strip():
        return ''
    if not apply_urls.is_safe_http_url(url):
        return ''
    sanitized, stripped_sensitive = apply_urls.sanitize_url_with_info(url)
    if stripped_sensitive:
        return ''
    canon = canonical_vacancy_url(sanitized)
    if not canon:
        return ''
    parsed = urlsplit(canon)
    allowlisted_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.casefold() in _IDENTITY_QUERY_KEYS and v.strip()
    ]
    all_query = parse_qsl(parsed.query, keep_blank_values=True)
    if len(allowlisted_query) < len(all_query):
        unknown_non_locale = [
            (k, v) for k, v in all_query
            if k.casefold() not in _IDENTITY_QUERY_KEYS and k.casefold() not in {'lang', 'locale', 'language'}
        ]
        if unknown_non_locale:
            return ''
    last_segment = parsed.path.rstrip('/').rsplit('/', 1)[-1].casefold()
    if last_segment in _GENERIC_APPLY_SEGMENTS and not allowlisted_query and not parsed.fragment:
        return ''
    clean = urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urlencode(sorted(allowlisted_query)),
        parsed.fragment,
    ))
    return clean.replace('://www.', '://', 1)


def _match_job_for_url(tab_url: str | None, candidates: list[tuple[Job, str | None]]) -> Job | None:
    target = normalize_match_url(tab_url)
    if not target:
        return None
    matched: list[Job] = []
    seen_ids: set[int] = set()
    for job, resolved in candidates:
        for candidate_url in (resolved, job.url):
            cand = normalize_match_url(candidate_url)
            if cand and cand == target and job.id not in seen_ids:
                seen_ids.add(job.id)
                matched.append(job)
                break
    return matched[0] if len(matched) == 1 else None


def _profile_facts_payload(profile: UserProfile, language: str | None) -> dict[str, Any]:
    preferences = profile.preferences or {}
    details = preferences.get('application_details') or {}
    contact_keys = (
        'salutation', 'first_name', 'last_name', 'birth_date', 'birth_place',
        'nationality', 'email', 'phone', 'street', 'house_number', 'postal_code',
        'city', 'country', 'linkedin', 'website', 'portfolio', 'github', 'driving_licence',
    )
    contact = {key: str(details[key]).strip() for key in contact_keys if details.get(key) not in ('', None)}
    saved_prefs = auto_apply.saved_application_preferences(profile, language or 'de')
    prefs = {key: value for key, value in saved_prefs.items() if value not in ('', None)}
    return {
        'contact': contact,
        'preferences': prefs,
    }


def _job_bundle(
    session: Session,
    profile: UserProfile,
    job: Job,
    *,
    resolved_url: str | None,
    stage: str | None,
    ai_connected: bool,
) -> dict[str, Any]:
    inv = apply_sessions._document_inventory(session, profile, job)
    documents = []
    for key in inv['all_keys']:
        if key not in inv['files']:
            continue
        documents.append({
            'key': key,
            'label': inv['labels'].get(key) or ('CV' if key == 'cv' else 'Cover letter' if key == 'cover_letter' else key),
            'filename': inv['filenames'].get(key) or f'{key}.pdf',
            'default_attach': key in ('cv', 'cover_letter'),
            'download_path': f'/api/v1/profiles/{profile.id}/apply-documents/{key}?job_id={job.id}',
        })
    pregenerated = form_inspection.load_saved_form_answers(
        session,
        profile.id,
        job.id,
        profile=profile,
        job=job,
        expected_source_url=resolved_url,
    )
    return {
        'job_id': job.id,
        'title': job.title,
        'company_name': auto_apply.job_company_name(job) or '',
        'url': job.url,
        'apply_url': resolved_url,
        'is_arbeitsagentur': apply_urls.is_arbeitsagentur_url(job.url),
        'stage': stage,
        'language': inv['language'] or apply_sessions._infer_doc_language(job, None),
        'documents': documents,
        'pending_documents': list(inv['pending_keys']),
        'cover_letter_text': inv['letter'],
        'pregenerated_answers': (pregenerated or {}).get('answers') or [],
        'ai_connected': ai_connected,
    }


@router.post('/api/v1/profiles/{profile_id}/companion/context')
def companion_context(
    profile_id: int,
    request: CompanionContextRequest,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Return active tracked jobs, profile autofill facts, and matched job bundle for the browser companion."""
    response.headers['Cache-Control'] = 'no-store'
    profile = require_profile(profile_id, session)
    ai_connected = bool(codex_runtime.status().get('enabled'))

    rows = session.execute(
        select(JobApplication, Job)
        .join(Job, Job.id == JobApplication.job_id)
        .options(joinedload(Job.feed).joinedload(JobFeed.company), joinedload(Job.employer_company))
        .where(
            JobApplication.profile_id == profile_id,
            JobApplication.status.in_(_ACTIVE_STAGES),
            Job.is_active.is_(True),
            Job.closed_at.is_(None),
        )
        .order_by(desc(JobApplication.updated_at), desc(Job.id))
        .limit(MAX_RECENT_JOBS),
    ).all()

    active_rows = [(app_row, job) for app_row, job in rows if not expiry(job).get('expired')]
    recent_jobs_list = [job for _, job in active_rows]
    batch_urls = apply_urls.resolve_apply_urls_batch(session, recent_jobs_list, profile_id=profile_id)

    recent_entries: list[dict[str, Any]] = []
    candidates: list[tuple[Job, str | None]] = []
    stage_by_job_id: dict[int, str] = {}
    job_by_id: dict[int, Job] = {}

    for app_row, job in active_rows:
        resolved = batch_urls.get(job.id, (job.url, 'job_url'))[0]
        stage_by_job_id[job.id] = app_row.status
        job_by_id[job.id] = job
        candidates.append((job, resolved))
        recent_entries.append({
            'job_id': job.id,
            'title': job.title,
            'company_name': auto_apply.job_company_name(job) or '',
            'stage': app_row.status,
            'url': job.url,
            'apply_url': resolved,
        })

    matched_job = _match_job_for_url(request.url, candidates) if request.auto_match else None
    selected_job: Job | None = None
    selected_resolved_url: str | None = None
    if request.job_id is not None:
        selected_job = job_by_id.get(request.job_id) or auto_apply._load_job(session, request.job_id)
        if selected_job is None:
            raise HTTPException(404, 'Job not found')
        if not getattr(selected_job, 'is_active', True) or getattr(selected_job, 'closed_at', None) is not None or expiry(selected_job).get('expired'):
            raise HTTPException(409, 'This job posting is closed or expired.')
        if selected_job.id in batch_urls:
            selected_resolved_url = batch_urls[selected_job.id][0]
        else:
            selected_resolved_url = apply_urls.resolve_apply_url(selected_job, session, profile_id=profile_id)
        if selected_job.id not in stage_by_job_id:
            existing_app = session.scalar(
                select(JobApplication.status).where(
                    JobApplication.profile_id == profile_id,
                    JobApplication.job_id == selected_job.id,
                ),
            )
            if existing_app:
                stage_by_job_id[selected_job.id] = existing_app
    elif matched_job is not None:
        selected_job = matched_job
        selected_resolved_url = batch_urls.get(matched_job.id, (matched_job.url, 'job_url'))[0]

    selected_bundle = None
    selected_language = None
    if selected_job is not None:
        selected_bundle = _job_bundle(
            session,
            profile,
            selected_job,
            resolved_url=selected_resolved_url,
            stage=stage_by_job_id.get(selected_job.id),
            ai_connected=ai_connected,
        )
        selected_language = selected_bundle['language']

    return {
        'profile_id': profile.id,
        'profile_name': profile.name,
        'ai_connected': ai_connected,
        'profile_facts': _profile_facts_payload(profile, selected_language),
        'matched_job_id': matched_job.id if matched_job is not None else None,
        'selected_job': selected_bundle,
        'recent_jobs': recent_entries,
    }


def _extension_archive_bytes() -> bytes:
    frontend_dir = Path(os.getenv(
        'HIRING_FRONTEND_DIR',
        Path(__file__).resolve().parents[2] / 'frontend' / 'dist',
    ))
    prebuilt = frontend_dir / 'downloads' / EXTENSION_ARCHIVE_NAME
    if prebuilt.is_file():
        return prebuilt.read_bytes()
    try:
        return build_extension_archive_bytes()
    except FileNotFoundError as error:
        raise HTTPException(404, 'Browser companion package is not available.') from error


def _zip_response() -> Response:
    return Response(
        content=_extension_archive_bytes(),
        media_type='application/zip',
        headers={
            'Content-Disposition': f'attachment; filename="{EXTENSION_ARCHIVE_NAME}"',
            'Cache-Control': 'no-store',
        },
    )


def _sha_response() -> Response:
    digest = hashlib.sha256(_extension_archive_bytes()).hexdigest()
    return Response(
        content=f'{digest}  {EXTENSION_ARCHIVE_NAME}\n',
        media_type='text/plain; charset=utf-8',
        headers={'Cache-Control': 'no-store'},
    )


@router.get('/api/v1/companion/download', include_in_schema=False)
@router.get('/downloads/radius-application-companion.zip', include_in_schema=False)
def download_extension_zip() -> Response:
    return _zip_response()


@router.get('/api/v1/companion/download.sha256', include_in_schema=False)
@router.get('/downloads/radius-application-companion.zip.sha256', include_in_schema=False)
def download_extension_sha256() -> Response:
    return _sha_response()
