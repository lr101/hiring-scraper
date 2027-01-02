from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import desc, select
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app import apply_sessions, apply_urls, auto_apply, codex_runtime, form_inspection
from hiring_scraper.app.database import get_session
from hiring_scraper.app.models import Job, JobApplication, JobFeed, UserProfile
from hiring_scraper.app.profiles import require_profile

router = APIRouter(tags=['Browser companion'])

MAX_RECENT_JOBS = 40
_TRACKING_PARAMS = frozenset({'gclid', 'fbclid', 'msclkid', 'trk', 'gh_src', 'ref', 'source'})
_ACTIVE_STAGES = ('open', 'in_gots_hand', 'new', 'waiting_for_reply', 'interview')

_EXTENSION_SOURCE = Path(__file__).resolve().parents[2] / 'extensions' / 'application-companion'
_EXTENSION_FILES = (
    'manifest.json',
    'autofill.js',
    'radius-client.js',
    'popup.html',
    'popup.css',
    'popup.js',
    'icons/radius.svg',
    'icons/16.png',
    'icons/32.png',
    'icons/48.png',
    'icons/128.png',
)


def normalize_match_url(url: str | None) -> tuple[str, str]:
    """Return (full_normalized_url, host_and_path) stripped of tracking query parameters."""
    if not isinstance(url, str) or not url.strip():
        return '', ''
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return '', ''
    if parts.scheme not in {'http', 'https'} or not parts.hostname:
        return '', ''
    host = parts.hostname.casefold().removeprefix('www.')
    path = parts.path.rstrip('/') or '/'
    kept_query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.casefold().startswith('utm_') and k.casefold() not in _TRACKING_PARAMS
    )
    query_str = urlencode(kept_query)
    full = urlunsplit(('https', host, path, query_str, ''))
    host_path = f'{host}{path}'
    return full, host_path


def _match_job_for_url(tab_url: str | None, candidates: list[tuple[Job, str | None]]) -> Job | None:
    target_full, target_hp = normalize_match_url(tab_url)
    if not target_full:
        return None
    for job, resolved in candidates:
        for candidate_url in (resolved, job.url):
            cand_full, _ = normalize_match_url(candidate_url)
            if cand_full and cand_full == target_full:
                return job
    if target_hp and not target_hp.endswith('/'):
        for job, resolved in candidates:
            for candidate_url in (resolved, job.url):
                _, cand_hp = normalize_match_url(candidate_url)
                if cand_hp and cand_hp == target_hp:
                    return job
    return None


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
    stage: str | None,
    ai_connected: bool,
) -> dict[str, Any]:
    resolved_url = apply_urls.resolve_apply_url(job, session)
    inv = apply_sessions._document_inventory(session, profile, job)
    documents = []
    for key in inv['default_keys']:
        if key not in inv['files']:
            continue
        documents.append({
            'key': key,
            'label': inv['labels'].get(key) or ('CV' if key == 'cv' else 'Cover letter' if key == 'cover_letter' else key),
            'filename': inv['filenames'].get(key) or f'{key}.pdf',
            'download_path': f'/api/v1/profiles/{profile.id}/apply-documents/{key}?job_id={job.id}',
        })
    pregenerated = form_inspection.load_saved_form_answers(session, profile.id, job.id)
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


@router.get('/api/v1/profiles/{profile_id}/companion/context')
def companion_context(
    profile_id: int,
    url: str | None = Query(default=None, max_length=2000),
    job_id: int | None = Query(default=None, ge=1),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Return active tracked jobs, profile autofill facts, and matched job bundle for the browser companion."""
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

    recent_entries: list[dict[str, Any]] = []
    candidates: list[tuple[Job, str | None]] = []
    stage_by_job_id: dict[int, str] = {}
    job_by_id: dict[int, Job] = {}

    for app_row, job in rows:
        resolved = apply_urls.resolve_apply_url(job, session)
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

    matched_job = _match_job_for_url(url, candidates)
    selected_job: Job | None = None
    if job_id is not None:
        selected_job = job_by_id.get(job_id) or auto_apply._load_job(session, job_id)
        if selected_job is not None and selected_job.id not in stage_by_job_id:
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

    selected_bundle = None
    selected_language = None
    if selected_job is not None:
        selected_bundle = _job_bundle(
            session,
            profile,
            selected_job,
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
    prebuilt = frontend_dir / 'downloads' / 'radius-application-companion.zip'
    if prebuilt.is_file():
        return prebuilt.read_bytes()
    if not (_EXTENSION_SOURCE / 'manifest.json').is_file():
        raise HTTPException(404, 'Browser companion package is not available.')
    import io
    from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

    entries = {f'extension/{name}': _EXTENSION_SOURCE / name for name in _EXTENSION_FILES}
    readme = _EXTENSION_SOURCE / 'README.md'
    if readme.is_file():
        entries['INSTALL.md'] = readme
    buf = io.BytesIO()
    with ZipFile(buf, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, path in sorted(entries.items()):
            info = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compresslevel=9)
    return buf.getvalue()


@router.get('/downloads/radius-application-companion.zip', include_in_schema=False)
def download_extension_zip() -> Response:
    data = _extension_archive_bytes()
    return Response(
        content=data,
        media_type='application/zip',
        headers={
            'Content-Disposition': 'attachment; filename="radius-application-companion.zip"',
            'Cache-Control': 'no-store',
        },
    )


@router.get('/downloads/radius-application-companion.zip.sha256', include_in_schema=False)
def download_extension_sha256() -> Response:
    digest = hashlib.sha256(_extension_archive_bytes()).hexdigest()
    return Response(
        content=f'{digest}  radius-application-companion.zip\n',
        media_type='text/plain; charset=utf-8',
        headers={'Cache-Control': 'no-store'},
    )
