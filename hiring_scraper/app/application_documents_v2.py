from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timezone
from hashlib import sha256
import logging
import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from hiring_scraper.app import application_preparation_queue as queue, source_changes
from hiring_scraper.app.database import SessionLocal, dialect_insert, get_session, retry_transient
from hiring_scraper.app.document_filenames import DOCUMENT_KEEP_VERSIONS_MAX, content_disposition, job_document_filename
from hiring_scraper.app.models import (
    ApplicationDirection, ApplicationDocument, ApplicationDocumentRender, ApplicationMotivation, Job, ProfileCV,
    ProfileIndexChanged, ProfilePhoto, UserProfile, hold_profiles, utcnow,
)
from hiring_scraper.app.profiles import require_profile
from hiring_scraper.job_directions import resolve_direction
from hiring_scraper.documents.schema import CvDocument, LetterDocument, unit_by_id, walk_units

LOG = logging.getLogger(__name__)
NO_STORE = {'Cache-Control': 'no-store'}


class NoStoreRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                return JSONResponse({'detail': 'The request has invalid or missing fields.'},
                                    status_code=422, headers=NO_STORE)
            except HTTPException as error:
                error.headers = {**(error.headers or {}), **NO_STORE}
                raise
            response.headers['Cache-Control'] = 'no-store'
            return response

        return no_store


router = APIRouter(prefix='/api/v1/profiles', tags=['application-documents-v2'], route_class=NoStoreRoute)
KINDS = ('cv', 'letter')
KEEP_VERSIONS = DOCUMENT_KEEP_VERSIONS_MAX
MODELS = {'cv': CvDocument, 'letter': LetterDocument}
Kind = Literal['cv', 'letter']
Language = Literal['en', 'de']


class VersionConflict(Exception):
    pass


def next_version(expected_version: int) -> int:
    if not isinstance(expected_version, int) or isinstance(expected_version, bool) or expected_version < 0:
        raise ValueError('expected_version must be a non-negative integer')
    return expected_version + 1


def prune_floor(version: int, keep: int = KEEP_VERSIONS) -> int:
    return version - keep


def validate_body(kind: str, body) -> dict:
    if kind not in MODELS:
        raise ValueError(f'Unknown document kind: {kind!r}')
    return MODELS[kind].model_validate(body).model_dump(mode='json')


def _unit_texts(kind, body) -> dict[str, tuple[str, str]]:
    try:
        document = MODELS[kind].model_validate(body)
    except ValidationError:
        return {}
    return {unit.id: (unit.lead_in, unit.text) for unit in walk_units(document)}


def carry_findings(kind, previous_body, previous_findings, body) -> list[dict]:
    before, after = _unit_texts(kind, previous_body), _unit_texts(kind, body)
    kept = []
    for finding in previous_findings or []:
        unit_id = finding.get('unit_id') if isinstance(finding, dict) else None
        if unit_id is None or (unit_id in after and before.get(unit_id) == after[unit_id]):
            kept.append(finding)
    return kept


def should_publish(latest_version, base_version, published_version) -> bool:
    return latest_version is None or latest_version in {base_version or 0, published_version}


def public_task(record: dict | None) -> dict | None:
    if not record:
        return None
    task = {key: record.get(key) for key in (
        'id', 'kind', 'state', 'stage', 'attempts', 'error_code', 'error', 'next_attempt_at', 'stages', 'failed_stage')}
    task['kind'] = task['kind'] or 'legacy'
    task['stages'] = task['stages'] or {}
    task['attempts'] = task['attempts'] or 0
    if record.get('kind') in queue.V2_KINDS:
        task['held'] = {kind: {key: value for key, value in held.items() if key != 'input_digest'}
                        for kind, held in (record.get('held') or {}).items()}
        task['published'] = record.get('published') or {}
        task['result'] = record.get('result')
        request = record.get('request') or {}
        if record['kind'] == 'prepare':
            task['preparation'] = {'language': request.get('language', 'en'), 'mode': request.get('mode', 'full')}
        else:
            unit_ids = list(request.get('unit_ids') or ([request['unit_id']] if request.get('unit_id') else []))
            task['revision'] = {
                'document': request.get('document'),
                'unit_id': request.get('unit_id') or (unit_ids[0] if unit_ids else None),
                'unit_ids': unit_ids,
                'instruction': request.get('instruction'),
                'base_version': request.get('base_version'),
            }
    return task


def _version_identity(row):
    return {'version': row.version, 'revision': row.revision, 'created_at': row.created_at.astimezone(timezone.utc).isoformat(timespec='microseconds')}


def document_json(row: ApplicationDocument | None, *, fresh_digest=None) -> dict | None:
    if row is None:
        return None
    return {**_version_identity(row), 'language': row.language, 'body': row.body, 'findings': row.findings or [],
            'origin': row.origin, 'stale_inputs': _is_stale(row.stale_inputs, row.input_digest, fresh_digest)}


def latest(session, profile_id, job_id, kind) -> ApplicationDocument | None:
    return session.scalars(select(ApplicationDocument).where(
        ApplicationDocument.profile_id == profile_id, ApplicationDocument.job_id == job_id,
        ApplicationDocument.kind == kind,
    ).order_by(ApplicationDocument.version.desc()).limit(1)).first()


def _is_stale(stale, digest, fresh_digest):
    return stale or (digest is not None and digest != fresh_digest)


def latest_pair(session, profile_id, job_id) -> dict:
    digests = {}
    documents = {}
    for kind in KINDS:
        row = latest(session, profile_id, job_id, kind)
        if row and row.input_digest and not row.stale_inputs and row.language not in digests:
            digests[row.language] = _fresh_digest(session, profile_id, job_id, row.language)
        documents[kind] = document_json(row, fresh_digest=digests.get(row.language) if row else None)
    return documents


def get_version(session, profile_id, job_id, kind, version) -> ApplicationDocument | None:
    return session.get(ApplicationDocument, (profile_id, job_id, kind, version))


def list_versions(session, profile_id, job_id, kind) -> list[dict]:
    rows = session.execute(select(
        ApplicationDocument.version, ApplicationDocument.origin, ApplicationDocument.language,
        ApplicationDocument.stale_inputs, ApplicationDocument.created_at, ApplicationDocument.input_digest,
        ApplicationDocument.revision,
    ).where(ApplicationDocument.profile_id == profile_id, ApplicationDocument.job_id == job_id,
            ApplicationDocument.kind == kind).order_by(ApplicationDocument.version.desc())).all()
    digests = {language: _fresh_digest(session, profile_id, job_id, language)
               for language in {row.language for row in rows if row.input_digest and not row.stale_inputs}}
    return [{'version': version, 'revision': revision, 'origin': origin, 'language': language,
             'stale_inputs': _is_stale(stale, digest, digests.get(language)), 'created_at': created.astimezone(timezone.utc).isoformat(timespec='microseconds')}
            for version, origin, language, stale, created, digest, revision in rows]


def save_version(session, profile_id, job_id, kind, body, *, expected_version, origin,
                 findings=(), stale_inputs=False, input_digest=None) -> int:
    document = validate_body(kind, body)
    version = next_version(expected_version)
    current = session.scalar(select(func.max(ApplicationDocument.version)).where(
        ApplicationDocument.profile_id == profile_id, ApplicationDocument.job_id == job_id,
        ApplicationDocument.kind == kind)) or 0
    if current != expected_version:
        raise VersionConflict(current)
    insert = dialect_insert(session)
    created = session.scalar(insert(ApplicationDocument).values(
        profile_id=profile_id, job_id=job_id, kind=kind, version=version, language=document['language'],
        body=document, findings=list(findings or []), origin=origin, stale_inputs=bool(stale_inputs),
        input_digest=input_digest, created_at=utcnow(),
    ).on_conflict_do_nothing().returning(ApplicationDocument.version))
    if created is None:
        raise VersionConflict(version)
    session.execute(delete(ApplicationDocument).where(
        ApplicationDocument.profile_id == profile_id, ApplicationDocument.job_id == job_id,
        ApplicationDocument.kind == kind, ApplicationDocument.version <= prune_floor(version)))
    return version


def revert(session, profile_id, job_id, kind, version, *, expected_version=None) -> int:
    source = get_version(session, profile_id, job_id, kind, version)
    if source is None:
        raise HTTPException(404, 'This document version is no longer stored.')
    current = latest(session, profile_id, job_id, kind)
    if expected_version is not None and current.version != expected_version:
        raise VersionConflict(current.version)
    return save_version(session, profile_id, job_id, kind, source.body, expected_version=current.version,
                        origin='user', findings=source.findings, stale_inputs=source.stale_inputs,
                        input_digest=source.input_digest)


def mark_stale(session, profile_id, job_id=None) -> None:
    statement = update(ApplicationDocument).where(
        ApplicationDocument.profile_id == profile_id, ApplicationDocument.stale_inputs.is_(False))
    if job_id is not None:
        statement = statement.where(ApplicationDocument.job_id == job_id)
    session.execute(statement.values(stale_inputs=True))


def get_render(session, profile_id, job_id, kind, version, template) -> ApplicationDocumentRender | None:
    return session.get(ApplicationDocumentRender, (profile_id, job_id, kind, version, template))


_LOCALIZED_KEYS = ('summary', 'custom_instructions', 'application_personalization', 'skills', 'skill_evidence',
                   'education', 'certifications')


def _has_localized_value(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return bool(value)
    return value is not None


def localized_preferences(preferences: dict | None, language: str) -> dict:
    preferences = dict(preferences or {})
    translated = (preferences.get('localized_content') or {}).get(language) or {}
    base_personalization = dict(preferences.get('application_personalization') or {})
    shared_voice = {key: value for key, value in base_personalization.items()
                    if key in {'voice_notes', 'style_exemplars'} and _has_localized_value(value)}
    for key in _LOCALIZED_KEYS:
        if key not in translated:
            continue
        value = translated[key]
        if key == 'application_personalization':
            if isinstance(value, dict):
                merged = dict(base_personalization)
                for subkey, subval in value.items():
                    if _has_localized_value(subval):
                        merged[subkey] = subval
                preferences[key] = merged
        elif _has_localized_value(value):
            preferences[key] = value
    if shared_voice:
        current_personalization = dict(preferences.get('application_personalization') or {})
        for key, value in shared_voice.items():
            if not _has_localized_value(current_personalization.get(key)):
                current_personalization[key] = value
        preferences['application_personalization'] = current_personalization
    details = dict(preferences.get('application_details') or {})
    translated_prefs = {
        key: value
        for key, value in (translated.get('application_preferences') or {}).items()
        if _has_localized_value(value)
    }
    details['preferences'] = {**(details.get('preferences') or {}), **translated_prefs}
    preferences['application_details'] = details
    return preferences


def base_cv_document(cv: ProfileCV | None, language: str) -> tuple[dict | None, str, list[str]]:
    if cv is None:
        return None, 'imported', ['Attach a CV to this profile first.']
    variant = (cv.variants or {}).get(language)
    if variant and isinstance(variant.get('document'), dict):
        return variant['document'], 'stored', []
    try:
        if variant and variant.get('text'):
            from hiring_scraper.documents.import_tex import import_marked_tex
            return import_marked_tex(variant['text'], language=language).model_dump(mode='json'), 'imported', []
        if not variant and (cv.filename or '').lower().endswith('.docx'):
            from hiring_scraper.documents import import_docx
            return import_docx(cv.data, language=language).model_dump(mode='json'), 'imported', []
    except (ImportError, ValueError) as error:
        return None, 'imported', [str(error)[:500]]
    return None, 'imported', [f'Attach the {"English" if language == "en" else "German"} base CV first.']


def posting_targets(session, job_id) -> dict | None:
    from hiring_scraper.app.match_documents import USABLE_ANALYSIS_STATUSES
    from hiring_scraper.app.models import JobAnalysis

    analysis = session.get(JobAnalysis, job_id)
    if analysis is None or analysis.status not in USABLE_ANALYSIS_STATUSES or not isinstance(analysis.payload, dict):
        return None
    return {key: analysis.payload.get(key) or [] for key in ('duties', 'requirements')}


_CONTACT_METADATA_KEYS = (
    'contact_name',
    'contact_person',
    'contact_email',
    'recruiter_name',
    'recruiter',
    'hiring_manager',
    'contact',
)
_CONTACT_METADATA_SUBKEYS = ('name', 'full_name', 'email', 'title', 'salutation')


def _whitelisted_contact_metadata(raw_metadata: Any) -> dict[str, Any]:
    if not isinstance(raw_metadata, dict):
        return {}
    filtered: dict[str, Any] = {}
    for key in _CONTACT_METADATA_KEYS:
        value = raw_metadata.get(key)
        if isinstance(value, str):
            cleaned = ' '.join(value.split())[:200]
            if cleaned:
                filtered[key] = cleaned
        elif isinstance(value, dict):
            nested: dict[str, str] = {}
            for subkey in _CONTACT_METADATA_SUBKEYS:
                subval = value.get(subkey)
                if isinstance(subval, str):
                    cleaned = ' '.join(subval.split())[:200]
                    if cleaned:
                        nested[subkey] = cleaned
            if nested:
                filtered[key] = nested
    return filtered


def _restore_fetched_posting(inputs: Any, saved: Any) -> dict[str, Any] | None:
    if not isinstance(saved, dict):
        return None
    saved_desc = saved.get('description')
    if not isinstance(saved_desc, str) or not saved_desc.strip():
        return None
    current_desc = str(inputs.job.get('description') or '')
    if len(saved_desc.strip()) > len(current_desc.strip()):
        inputs.job['description'] = saved_desc
        saved_company = str(saved.get('company_name') or '').strip()
        if saved_company and saved_company.casefold() != str(inputs.job.get('company_name') or '').strip().casefold():
            inputs.job['company_name'] = saved_company
            inputs.job.pop('company_profile', None)
            inputs.job.pop('company_website', None)
        if saved.get('clear_targets'):
            inputs.targets = None
        info = saved.get('info')
        return dict(info) if isinstance(info, dict) else {'attempted': True, 'fetched': True}
    return None


def _restore_revise_job_snapshot(fields: dict[str, Any], body: dict[str, Any]) -> None:
    review_sources = body.get('review_sources') if isinstance(body, dict) else None
    saved_job = review_sources.get('job') if isinstance(review_sources, dict) else None
    if not isinstance(saved_job, str) or not saved_job.strip():
        return
    job = fields.get('job')
    if not isinstance(job, dict):
        return
    current_snapshot = '\n'.join(
        str(job[key]).strip()
        for key in ('title', 'company_name', 'location', 'company_profile', 'company_research', 'description')
        if job.get(key)
    )
    if len(saved_job.strip()) > len(current_snapshot.strip()) + 100:
        job['description'] = saved_job.strip()


def _direction_choice(session, profile_id, job_id) -> str | None:
    row = session.get(ApplicationDirection, (profile_id, job_id))
    return row.direction_id if row is not None else None


def _application_direction(session, profile, job):
    directions = (profile.preferences or {}).get('job_directions')
    if not directions:
        return None
    return resolve_direction(job.title, directions, _direction_choice(session, profile.id, job.id))


def snapshot_inputs(session, profile_id, job_id, language, mode='full') -> tuple[dict, int]:
    profile = session.get(UserProfile, profile_id)
    job = session.get(Job, job_id)
    if profile is None or job is None:
        raise queue.TaskError('not_found', 'The profile or job no longer exists.')
    if not job.is_active or job.closed_at is not None:
        raise queue.TaskError('job_closed', 'This posting is closed. Check the original job first.')
    document, _, errors = base_cv_document(session.get(ProfileCV, profile_id), language)
    if document is None:
        raise queue.TaskError('base_cv_unavailable', errors[0] if errors else 'Attach a base CV first.')
    from hiring_scraper.app.company_research import employer_metadata
    from hiring_scraper.app.search_snapshots import job_employer_name

    company = job_employer_name(job)
    company_profile, company_website = employer_metadata(job)
    source_company = job.feed.company if job.feed is not None else None
    if (
        job.employer_company is None
        and source_company is not None
        and company
        and company.casefold() != (source_company.name or '').strip().casefold()
    ):
        raw_meta = job.raw_metadata if isinstance(job.raw_metadata, dict) else {}
        org = raw_meta.get('hiring_organization') if isinstance(raw_meta.get('hiring_organization'), dict) else {}
        org_name = str(org.get('name') or '').strip()
        if not org_name or org_name.casefold() != company.casefold():
            company_profile, company_website = '', ''
    job_payload = {
        'title': job.title,
        'company_name': company,
        'location': job.location_text or '',
        'url': job.url,
        'description': job.description or '',
    }
    contact_metadata = _whitelisted_contact_metadata(getattr(job, 'raw_metadata', None))
    if contact_metadata:
        job_payload['raw_metadata'] = contact_metadata
    if company_profile:
        job_payload['company_profile'] = company_profile
    if company_website:
        job_payload['company_website'] = company_website
    profile_payload = localized_preferences(profile.preferences, language)
    motivation = session.get(ApplicationMotivation, (profile_id, job_id))
    if motivation is not None and motivation.text.strip():
        profile_payload['job_motivation'] = motivation.text.strip()
    direction = _application_direction(session, profile, job)
    if direction is not None:
        profile_payload['job_direction'] = {key: str(direction.get(key) or '')
                                            for key in ('name', 'motivation', 'letter_instructions')}
    return {
        'base_cv': document,
        'profile': profile_payload,
        'job': job_payload,
        'language': language, 'mode': mode, 'today': date.today(),
        'targets': posting_targets(session, job_id),
    }, profile.source_version


def _preparation_input(fields):
    from hiring_scraper.app.application_pipeline import PreparationInput
    return PreparationInput(**fields)


def _fresh_digest(session, profile_id, job_id, language):
    from hiring_scraper.app.application_pipeline import input_digest
    try:
        fields, _ = snapshot_inputs(session, profile_id, job_id, language)
    except queue.TaskError:
        return None
    return input_digest(_preparation_input(fields))


def _hold_publication(session, profile_id, job_id):
    session.execute(select(Job.id).where(Job.id == job_id).with_for_update(read=True))
    hold_profiles(session, [profile_id], wait=False)


def _publish_stage(profile_id, job_id, progress, digest, request, key, checkpoint, outputs):
    language = request['language']

    def attempt():
        with SessionLocal.begin() as session:
            _hold_publication(session, profile_id, job_id)
            fresh = _fresh_digest(session, profile_id, job_id, language)
            row = progress.fenced(session)
            if row is None:
                raise HTTPException(409, 'Preparation cancelled.')
            record = row.record
            checkpoints = dict(record.get('checkpoints') or {})
            if checkpoint is not None and checkpoints.get(key) == checkpoint:
                return checkpoints
            if request.get('layout_repair') and (
                fresh != digest or _base_revisions(session, profile_id, job_id) != record['base_revisions']
            ):
                raise queue.TaskError('documents_changed', 'The documents changed during layout repair.')
            published = dict(record.get('published') or {})
            published_revisions = dict(record.get('published_revisions') or {})
            held = dict(record.get('held') or {})
            for kind, body, findings in outputs:
                current = latest(session, profile_id, job_id, kind)
                base = (record.get('base_revisions') or {}).get(kind)
                if should_publish(current.revision if current else None, base, published_revisions.get(kind)):
                    published[kind] = save_version(
                        session, profile_id, job_id, kind, body, expected_version=current.version if current else 0,
                        origin='ai', findings=findings, stale_inputs=fresh != digest, input_digest=digest)
                    published_revisions[kind] = get_version(session, profile_id, job_id, kind, published[kind]).revision
                    held.pop(kind, None)
                else:
                    held[kind] = {'body': validate_body(kind, body), 'findings': list(findings or []),
                                  'latest_version': current.version, 'stale_inputs': fresh != digest,
                                  'input_digest': digest}
            if checkpoint is not None:
                checkpoints[key] = checkpoint
            progress.store(session, row, published=published, published_revisions=published_revisions,
                           held=held, checkpoints=checkpoints)
            return checkpoints

    progress.checkpoints = retry_transient(
        attempt, action='publishing an application document stage', retry_on=(ProfileIndexChanged, VersionConflict))


def _run_layout_repair(profile_id, request, progress, inputs, digest, photo):
    from hiring_scraper.app import application_pdf, application_pipeline as pipeline

    if progress.load('layout_done'):
        return progress.load('layout_done')
    job_id = request['job_id']
    if digest != request['input_digest'] or not application_pdf.available():
        return {'repaired': False}
    with SessionLocal() as session:
        pair = {kind: latest(session, profile_id, job_id, kind) for kind in KINDS}
        if any(not doc or doc.origin != 'ai' or doc.stale_inputs or doc.input_digest != digest
               or doc.revision != progress.record['base_revisions'].get(kind)
               for kind, doc in pair.items()):
            return {'repaired': False}
        bodies = {kind: doc.body for kind, doc in pair.items()}
        findings = {kind: doc.findings for kind, doc in pair.items()}

    def render(kind, body):
        return application_pdf.render_document(kind, body, photo_png=photo if kind == 'cv' else None)

    progress('review')
    generate = pipeline.codex_generate(
        model=request.get('model') or None,
        cancelled=progress.cancelled,
        provider=request.get('provider') or None,
    )
    used = (progress.load('layout_attempts') or {}).get('used', 0)
    for attempt in range(used + 1, pipeline.LAYOUT_REPAIR_ATTEMPTS + 1):
        progress.checkpoint('layout_attempts', {'used': attempt})
        repaired = pipeline.repair_layout(inputs, bodies, request['layout_repair'], attempt, generate, render)
        if repaired:
            outputs = []
            result = {'repaired': True, 'input_digest': digest, 'attempts': attempt}
            for kind, body in repaired.items():
                carried = carry_findings(kind, bodies[kind], findings[kind], body)
                kept = [f for f in carried if f.get('code') not in application_pdf.LAYOUT_FINDINGS]
                if kind == 'cv':
                    report, losses = pipeline.audit_repaired_cv(inputs, bodies[kind], body)
                    result['telemetry'] = {'cv_keywords': report}
                    kept.extend(losses)
                outputs.append((kind, body, kept))
            _publish_stage(profile_id, job_id, progress, digest, request, 'layout_done', result, outputs)
            return result
    return {'repaired': False, 'attempts': pipeline.LAYOUT_REPAIR_ATTEMPTS}


def _resolve_prepare_apply_url(session: Any, profile_id: int, job_id: int, inputs: Any) -> str | None:
    from hiring_scraper.app import apply_urls
    if isinstance(session, Session):
        job_row = session.get(Job, job_id)
        if job_row is not None:
            return apply_urls.resolve_apply_url(job_row, session, profile_id=profile_id)
    return apply_urls.extract_external_apply_url(inputs.job.get('raw_metadata')) or str(inputs.job.get('url') or '').strip() or None


def run_prepare(profile_id, request, progress):
    from hiring_scraper.app import application_pipeline as pipeline
    job_id, language, mode = request['job_id'], request['language'], request.get('mode', 'full')
    with SessionLocal() as session:
        fields, _ = snapshot_inputs(session, profile_id, job_id, language, mode)
        photo = _photo(session, profile_id)
        inputs = _preparation_input(fields)
        resolved_apply_url = _resolve_prepare_apply_url(session, profile_id, job_id, inputs)
        can_inspect_form = isinstance(session, Session)
    digest = pipeline.input_digest(inputs)
    fetch_checkpoint_key = f'posting_fetch:{digest}'
    posting_fetch_info: dict[str, Any] = {'attempted': False, 'fetched': False}
    restored_info = _restore_fetched_posting(inputs, progress.load(fetch_checkpoint_key))
    if restored_info is not None:
        posting_fetch_info = restored_info
    if request.get('layout_repair'):
        return _run_layout_repair(profile_id, request, progress, inputs, digest, photo)
    posting_url = str(resolved_apply_url or inputs.job.get('url') or '').strip()
    if restored_info is None and posting_url and not progress.cancelled():
        from hiring_scraper.app import contact_discovery
        from hiring_scraper.app.posting_fetch import (
            _norm_title_tokens,
            fetch_full_posting_description,
            fetch_posting_contact_text,
            needs_full_posting_fetch,
        )

        previous_description = str(inputs.job.get('description') or '')
        had_targets = inputs.targets is not None
        if needs_full_posting_fetch(previous_description, posting_url):
            posting_fetch_info = {
                'attempted': True,
                'fetched': False,
                'chars_before': len(previous_description),
            }
            fetched_description = fetch_full_posting_description(
                posting_url,
                job_title=str(inputs.job.get('title') or ''),
                existing_description=previous_description,
            )
            if fetched_description and len(fetched_description.strip()) > len(previous_description.strip()):
                inputs.job['description'] = fetched_description
                posting_fetch_info['fetched'] = True
                posting_fetch_info['chars_after'] = len(fetched_description)
                existing_targets = inputs.targets or {}
                req_count = len(existing_targets.get('requirements') or [])
                duty_count = len(existing_targets.get('duties') or [])
                if (req_count == 0 or req_count + duty_count < 3) and len(fetched_description) >= len(previous_description) + 400:
                    inputs.targets = None
        current_description = str(inputs.job.get('description') or '')
        contact_meta = pipeline._contact_metadata_for_discovery(inputs.job.get('raw_metadata'))
        if contact_discovery.extract_contact_person(
            current_description, raw_metadata=contact_meta, language=inputs.language,
        ) is None:
            contact_text = fetch_posting_contact_text(
                posting_url,
                job_title=str(inputs.job.get('title') or ''),
            )
            if contact_text:
                title_tokens = _norm_title_tokens(str(inputs.job.get('title') or ''))
                contact_matches_title = (
                    not title_tokens
                    or any(tok in contact_text.casefold() for tok in title_tokens)
                )
                if (
                    not posting_fetch_info.get('fetched')
                    and contact_matches_title
                    and len(contact_text.strip()) >= max(350, len(current_description.strip()) + 150)
                ):
                    inputs.job['description'] = contact_text
                    current_description = contact_text
                    posting_fetch_info['attempted'] = True
                    posting_fetch_info.setdefault('chars_before', len(previous_description))
                    posting_fetch_info['fetched'] = True
                    posting_fetch_info['chars_after'] = len(contact_text)
                    existing_targets = inputs.targets or {}
                    req_count = len(existing_targets.get('requirements') or [])
                    duty_count = len(existing_targets.get('duties') or [])
                    if (req_count == 0 or req_count + duty_count < 3) and len(contact_text) >= len(previous_description) + 400:
                        inputs.targets = None
                discovered = contact_discovery.extract_contact_person(contact_text, language=inputs.language)
                if discovered is not None:
                    if contact_discovery.extract_contact_person(current_description, language=inputs.language) is None:
                        contact_prefix = 'Frau ' if discovered.gender == 'female' else ('Herr ' if discovered.gender == 'male' else '')
                        contact_line = f'Kontakt: {contact_prefix}{" ".join(filter(None, (discovered.title, discovered.name)))}'
                        inputs.job['description'] = f'{current_description}\n\n{contact_line}'.strip()
                    posting_fetch_info['contact_discovered'] = True
        if inputs.job['description'] != previous_description:
            from hiring_scraper.app.search_snapshots import extract_explicit_employer_name
            from hiring_scraper.documents import editorial

            stated_employer = extract_explicit_employer_name(str(inputs.job.get('description') or ''))
            current_company = str(inputs.job.get('company_name') or '').strip()
            if stated_employer and editorial.employer_key(stated_employer, '') != editorial.employer_key(current_company, ''):
                inputs.job['company_name'] = stated_employer
                inputs.job.pop('company_profile', None)
                inputs.job.pop('company_website', None)
            progress.checkpoint(fetch_checkpoint_key, {
                'description': inputs.job['description'],
                'company_name': inputs.job.get('company_name') or '',
                'clear_targets': had_targets and inputs.targets is None,
                'info': posting_fetch_info,
            })
    company_website = str(inputs.job.get('company_website') or '').strip()
    if company_website and not progress.cancelled():
        from hiring_scraper.app.company_research import research_company_brief

        research = research_company_brief(
            company_website,
            company_name=str(inputs.job.get('company_name') or ''),
        )
        if research:
            inputs.job['company_research'] = research
    render = None
    from hiring_scraper.app import application_pdf
    if application_pdf.available():
        def render(kind, document):
            return application_pdf.render_document(kind, document, photo_png=photo if kind == 'cv' else None)
    hooks = pipeline.StageHooks(
        load=progress.load, stage=progress, cancelled=progress.cancelled,
        commit=lambda key, checkpoint, outputs: _publish_stage(
            profile_id, job_id, progress, digest, request, key, checkpoint, outputs),
    )
    generate = pipeline.codex_generate(
        model=request.get('model') or None,
        cancelled=progress.cancelled,
        provider=request.get('provider') or None,
    )
    result = pipeline.prepare_documents(inputs, generate, hooks, render)
    stage_states = {name: stats.get('state') for name, stats in (result.stages or {}).items()
                    if isinstance(stats, dict)}
    telemetry = dict(result.telemetry or {})
    if posting_fetch_info.get('attempted') or posting_fetch_info.get('fetched') or posting_fetch_info.get('contact_discovered'):
        telemetry['posting_fetch'] = posting_fetch_info
    if can_inspect_form and resolved_apply_url and not progress.cancelled():
        from hiring_scraper.app import codex_runtime, form_inspection, form_questions

        def _form_generate(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                'timeout': form_questions.GENERATION_TIMEOUT_SECONDS,
                'cancelled': progress.cancelled,
                'model': request.get('model') or None,
            }
            if request.get('provider'):
                kwargs['provider'] = request['provider']
            return codex_runtime.generate(prompt, schema, **kwargs)

        try:
            form_info = form_inspection.pregenerate_for_prepared_job(
                profile_id,
                job_id,
                source_url=resolved_apply_url,
                language=language,
                input_digest=digest,
                generate=_form_generate,
            )
            if form_info.get('attempted'):
                telemetry['form_inspection'] = {
                    'attempted': True,
                    'outcome': form_info.get('outcome', 'ok'),
                    'questions_found': form_info.get('questions_found', 0),
                    'answers_ready': form_info.get('answers_ready', 0),
                }
        except Exception as error:
            telemetry['form_inspection'] = {'attempted': True, 'error': type(error).__name__}
    return {'published': progress.record.get('published') or {}, 'held': sorted(progress.record.get('held') or {}),
            'input_digest': digest, 'telemetry': telemetry, 'stage_states': stage_states}


def run_revise(profile_id, request, progress):
    from hiring_scraper.app import application_pipeline as pipeline
    job_id, kind = request['job_id'], request['document']
    raw_ids = request.get('unit_ids') or ([request['unit_id']] if request.get('unit_id') else [])
    unit_ids: list[str] = []
    for uid in raw_ids:
        if uid not in unit_ids:
            unit_ids.append(uid)
    with SessionLocal() as session:
        source = get_version(session, profile_id, job_id, kind, request['base_version'])
        if source is None or source.revision != request.get('base_revision'):
            raise queue.TaskError('document_missing', 'This document version is no longer stored.')
        body = source.body
        fields, _ = snapshot_inputs(session, profile_id, job_id, source.language)
    _restore_revise_job_snapshot(fields, body)
    progress('revising')
    generate = pipeline.codex_generate(
        model=request.get('model') or None,
        cancelled=progress.cancelled,
        provider=request.get('provider') or None,
    )
    validated_doc = MODELS[kind].model_validate(body)
    if len(unit_ids) == 1:
        unit_id = unit_ids[0]
        revision = pipeline.revise_unit(body, kind, unit_id, request['instruction'], _preparation_input(fields), generate)
        original = unit_by_id(validated_doc, unit_id)
        item = {
            'unit_id': unit_id,
            'original_text': original.text,
            'text': revision['text'],
            'sources': list(revision.get('sources') or []),
            'findings': list(revision.get('findings') or []),
        }
        return {
            'applied': False, 'document': kind, 'base_version': request['base_version'],
            'base_revision': source.revision, 'unit_id': unit_id, 'unit_ids': [unit_id],
            'original_text': original.text, 'text': revision['text'],
            'sources': item['sources'], 'findings': item['findings'],
            'revisions': [item],
        }
    outcome = pipeline.revise_units(body, kind, unit_ids, request['instruction'], _preparation_input(fields), generate)
    revisions = []
    for entry in outcome['revisions']:
        original = unit_by_id(validated_doc, entry['unit_id'])
        revisions.append({
            'unit_id': entry['unit_id'],
            'original_text': original.text,
            'text': entry['text'],
            'sources': list(entry.get('sources') or []),
            'findings': list(entry.get('findings') or []),
        })
    first = revisions[0]
    return {
        'applied': False, 'document': kind, 'base_version': request['base_version'],
        'base_revision': source.revision, 'unit_id': first['unit_id'], 'unit_ids': unit_ids,
        'original_text': first['original_text'], 'text': first['text'],
        'sources': first['sources'], 'findings': list(outcome.get('findings') or []),
        'revisions': revisions,
    }


def _photo(session, profile_id):
    photo = session.get(ProfilePhoto, profile_id)
    return photo.data if photo is not None else None


def render_key(session, profile_id, kind, body):
    template = body.get('template', 'classic-serif-v1')
    if kind != 'cv':
        return template
    photo = _photo(session, profile_id) or b''
    return sha256(template.encode() + b'\x00' + photo).hexdigest()[:40]


def render_for_worker(profile_id, kind, body):
    from hiring_scraper.app import application_pdf
    photo = None
    if kind == 'cv':
        with SessionLocal() as session:
            photo = _photo(session, profile_id)
    return application_pdf.render_document(kind, body, photo_png=photo)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class PrepareRequest(StrictModel):
    job_id: int = Field(gt=0)
    language: Language = 'en'
    mode: Literal['full', 'fast'] = 'full'


MAX_MOTIVATION = 600


class MotivationRequest(StrictModel):
    text: str = Field(max_length=MAX_MOTIVATION)


class DirectionRequest(StrictModel):
    choice: str | None = Field(default=None, pattern=r'^[a-z0-9-]{0,40}$')


class SuggestMotivationRequest(StrictModel):
    job_id: int = Field(gt=0)
    language: Language = 'en'


class RegenerateStaleRequest(StrictModel):
    mode: Literal['full', 'fast'] = 'full'
    limit: int = Field(default=queue.MAX_BATCH_ACTIVE, ge=1, le=queue.MAX_BATCH_ACTIVE)


class SaveRequest(StrictModel):
    expected_version: int = Field(ge=0)
    expected_revision: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    body: dict
    dismissed_findings: list[str] = Field(default_factory=list, max_length=1000)
    held_task_id: str | None = Field(default=None, min_length=1, max_length=64)


class RevertRequest(StrictModel):
    version: int = Field(gt=0)
    expected_version: int = Field(gt=0)
    expected_revision: str = Field(pattern=r'^[0-9a-f]{32}$')


MAX_REVISE_UNITS = 25
_UNIT_ID_RE = re.compile(r'^[a-z0-9-]{1,64}$')


class ReviseRequest(StrictModel):
    unit_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r'^[a-z0-9-]{1,64}$')
    unit_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_REVISE_UNITS)
    instruction: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(gt=0)
    expected_revision: str = Field(pattern=r'^[0-9a-f]{32}$')

    @model_validator(mode='after')
    def _validate_units(self) -> ReviseRequest:
        ordered: list[str] = []
        if self.unit_ids is not None:
            for item in self.unit_ids:
                if not isinstance(item, str) or not _UNIT_ID_RE.match(item):
                    raise ValueError(f'Invalid unit_id: {item!r}')
                if item not in ordered:
                    ordered.append(item)
        if self.unit_id is not None and self.unit_id not in ordered:
            ordered.insert(0, self.unit_id)
        if not ordered:
            raise ValueError('Provide unit_id or unit_ids.')
        if len(ordered) > MAX_REVISE_UNITS:
            raise ValueError(f'At most {MAX_REVISE_UNITS} sections may be revised at once.')
        self.unit_ids = ordered
        self.unit_id = ordered[0]
        return self


class StructureRequest(StrictModel):
    expected_revision: str = Field(pattern=r'^[0-9]{1,19}$')
    document: dict


def _json(content, status_code=200):
    return JSONResponse(content, status_code=status_code, headers=NO_STORE)


def _require_job(session, job_id):
    job = session.get(Job, job_id, with_for_update={'read': True, 'key_share': True})
    if job is None:
        raise HTTPException(404, 'Job not found.')
    return job


def _hold_cv(session, profile_id, *, exclusive=False):
    profile = session.get(UserProfile, profile_id, with_for_update={'read': not exclusive}, populate_existing=True)
    if profile is None:
        raise HTTPException(404, 'Profile not found.')
    cv = session.get(ProfileCV, profile_id, populate_existing=True)
    if cv is None:
        raise HTTPException(404, 'Attach a CV to this profile first.')
    return cv


def _validated(kind, body):
    try:
        return validate_body(kind, body)
    except ValidationError:
        raise HTTPException(422, f'The {kind} document is invalid. Review its text and structure.') from None


def _base_revisions(session, profile_id, job_id):
    return {kind: row.revision for kind in KINDS if (row := latest(session, profile_id, job_id, kind))}


JOURNEY_REGENERABLE_STATUSES = frozenset({'new', 'open', 'in_gots_hand'})
_JOURNEY_STATUS_PRIORITY = {'open': 0, 'in_gots_hand': 1, 'new': 2}
_UNSET = object()


def _stale_journey_candidates(
    session: Session,
    profile_id: int,
    *,
    canonical_states: Iterable[Any] | None = None,
    cv: Any = _UNSET,
) -> dict[str, Any]:
    from sqlalchemy.orm import joinedload, lazyload, selectinload

    from hiring_scraper.app import auto_preparation
    from hiring_scraper.app.applications import canonical_application_states_for_jobs
    from hiring_scraper.app.board_scope import expiry
    from hiring_scraper.app.models import ApplicationPreparationTask, JobFeed, JobVacancyGroup

    stale_candidates = (
        select(ApplicationDocument.job_id)
        .where(
            ApplicationDocument.profile_id == profile_id,
            ApplicationDocument.stale_inputs.is_(True),
        )
        .distinct()
    )
    latest_rows = session.execute(
        select(
            ApplicationDocument.job_id,
            ApplicationDocument.kind,
            ApplicationDocument.revision,
            ApplicationDocument.language,
            ApplicationDocument.origin,
            ApplicationDocument.stale_inputs,
        )
        .distinct(ApplicationDocument.job_id, ApplicationDocument.kind)
        .join(Job, Job.id == ApplicationDocument.job_id)
        .where(
            ApplicationDocument.profile_id == profile_id,
            ApplicationDocument.job_id.in_(stale_candidates),
            Job.is_active.is_(True),
            Job.closed_at.is_(None),
        )
        .order_by(
            ApplicationDocument.job_id,
            ApplicationDocument.kind,
            ApplicationDocument.version.desc(),
        )
    ).all()
    if not latest_rows:
        return {'regenerable': [], 'in_progress': [], 'hand_edited': [], 'unavailable': []}

    by_job: dict[int, dict[str, Any]] = {}
    for job_id, kind, revision, language, origin, stale_inputs in latest_rows:
        by_job.setdefault(int(job_id), {})[kind] = {
            'revision': revision,
            'language': language,
            'origin': origin,
            'stale_inputs': bool(stale_inputs),
        }

    stale_job_ids = [
        job_id for job_id, docs in by_job.items()
        if any(doc['stale_inputs'] for doc in docs.values())
    ]
    if not stale_job_ids:
        return {'regenerable': [], 'in_progress': [], 'hand_edited': [], 'unavailable': []}

    job_stmt = select(Job).where(
        Job.id.in_(stale_job_ids),
        Job.is_active.is_(True),
        Job.closed_at.is_(None),
    )
    if canonical_states is None:
        job_stmt = job_stmt.options(
            joinedload(Job.feed).joinedload(JobFeed.company),
            selectinload(Job.locations),
            joinedload(Job.vacancy_group),
        )
    else:
        job_stmt = job_stmt.options(lazyload(Job.vacancy_group))
    active_jobs = [
        job for job in session.scalars(job_stmt).unique().all()
        if not expiry(job)['expired']
    ]
    if not active_jobs:
        return {'regenerable': [], 'in_progress': [], 'hand_edited': [], 'unavailable': []}

    if canonical_states is not None:
        by_job_state = {s.job_id: s for s in canonical_states if s.profile_id == profile_id}
        by_group_state = {
            s.vacancy_group_id: s
            for s in canonical_states
            if s.profile_id == profile_id and s.vacancy_group_id is not None
        }
        canonical_by_job = {job.id: by_job_state[job.id] for job in active_jobs if job.id in by_job_state}
        missing_jobs = [job for job in active_jobs if job.id not in canonical_by_job]
        if missing_jobs:
            missing_ids = [job.id for job in missing_jobs]
            groups = dict(session.execute(
                select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id)
                .where(JobVacancyGroup.job_id.in_(missing_ids))
            ).all())
            ungrouped = []
            for job in missing_jobs:
                gid = groups.get(job.id)
                if gid is not None:
                    if gid in by_group_state:
                        canonical_by_job[job.id] = by_group_state[gid]
                else:
                    ungrouped.append(job)
            if ungrouped:
                canonical_by_job.update(canonical_application_states_for_jobs(session, profile_id, ungrouped))
    else:
        canonical_by_job = canonical_application_states_for_jobs(session, profile_id, active_jobs)
    eligible_jobs = []
    for job in active_jobs:
        state = canonical_by_job.get(job.id)
        if state is not None and state.status not in JOURNEY_REGENERABLE_STATUSES:
            continue
        eligible_jobs.append((job, state))
    if not eligible_jobs:
        return {'regenerable': [], 'in_progress': [], 'hand_edited': [], 'unavailable': []}

    eligible_ids = [job.id for job, _ in eligible_jobs]
    active_task_job_ids = set(
        session.scalars(
            select(ApplicationPreparationTask.job_id).where(
                ApplicationPreparationTask.profile_id == profile_id,
                ApplicationPreparationTask.job_id.in_(eligible_ids),
                ApplicationPreparationTask.state.in_(queue.ACTIVE),
            )
        ).all()
    )

    if cv is _UNSET:
        cv = session.get(ProfileCV, profile_id)
    available_languages = {
        lang for lang in ('en', 'de')
        if base_cv_document(cv, lang)[0] is not None
    }

    regenerable: list[dict[str, Any]] = []
    in_progress: list[int] = []
    hand_edited: list[int] = []
    unavailable: list[int] = []

    for job, state in eligible_jobs:
        docs = by_job[job.id]
        if any(doc['origin'] != 'ai' for doc in docs.values()):
            hand_edited.append(job.id)
            continue
        if job.id in active_task_job_ids:
            in_progress.append(job.id)
            continue
        preferred_lang = (docs.get('cv') or docs.get('letter') or {}).get('language')
        language = preferred_lang if preferred_lang in available_languages else None
        if language is None:
            detected = auto_preparation.posting_language(job)
            if detected in available_languages:
                language = detected
            elif len(available_languages) == 1:
                language = next(iter(available_languages))
        if language is None:
            unavailable.append(job.id)
            continue
        status_rank = _JOURNEY_STATUS_PRIORITY.get(state.status, 3) if state is not None else 3
        match_rank = state.match_rank if state is not None else -1
        regenerable.append({
            'job_id': job.id,
            'language': language,
            'base_revisions': {kind: doc['revision'] for kind, doc in docs.items()},
            '_sort': (status_rank, -match_rank, job.id),
        })

    regenerable.sort(key=lambda item: item['_sort'])
    for item in regenerable:
        item.pop('_sort', None)
    return {
        'regenerable': regenerable,
        'in_progress': in_progress,
        'hand_edited': hand_edited,
        'unavailable': unavailable,
    }


def stale_journey_summary(
    session: Session,
    profile_id: int,
    *,
    canonical_states: Iterable[Any] | None = None,
    cv: Any = _UNSET,
) -> dict[str, int]:
    candidates = _stale_journey_candidates(session, profile_id, canonical_states=canonical_states, cv=cv)
    return {
        'stale_count': len(candidates['regenerable']),
        'in_progress_count': len(candidates['in_progress']),
        'hand_edited_count': len(candidates['hand_edited']),
    }


@router.get('/{profile_id}/application-documents/stale-summary')
def get_stale_summary(profile_id: int, session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    return _json(stale_journey_summary(session, profile_id))


@router.post('/{profile_id}/application-documents/regenerate-stale', status_code=202)
def regenerate_stale_documents(
    profile_id: int,
    request: RegenerateStaleRequest | None = None,
    session: Session = Depends(get_session),
):
    from hiring_scraper.app import codex_runtime

    state = codex_runtime.status()
    if not state['enabled']:
        label = state.get('label') or 'your AI provider'
        raise HTTPException(503, f'Connect {label} in Radius settings before preparing documents.')
    require_profile(profile_id, session)
    opts = request or RegenerateStaleRequest()
    candidates = _stale_journey_candidates(session, profile_id)
    model = codex_runtime.selected_model() or ''
    provider = codex_runtime.selected_provider()
    items = [
        {
            'job_id': item['job_id'],
            'base_revisions': item['base_revisions'],
            'request': {
                'job_id': item['job_id'],
                'language': item['language'],
                'mode': opts.mode,
                'model': model,
                'provider': provider,
            },
        }
        for item in candidates['regenerable']
    ]
    session.rollback()
    enqueued = queue.enqueue_batch_prepare(profile_id, items, limit=opts.limit)
    summary = stale_journey_summary(session, profile_id)
    return _json({
        'queued': enqueued['queued'],
        'already_running': len(candidates['in_progress']) + enqueued['already_running'],
        'skipped_hand_edited': len(candidates['hand_edited']),
        'skipped_unavailable': len(candidates['unavailable']),
        'remaining': enqueued['remaining'],
        **summary,
    }, 202)


@router.post('/{profile_id}/application-documents/prepare', status_code=202)
def start_preparation(profile_id: int, request: PrepareRequest, session: Session = Depends(get_session)):
    from hiring_scraper.app import codex_runtime
    state = codex_runtime.status()
    if not state['enabled']:
        label = state.get('label') or 'your AI provider'
        raise HTTPException(503, f'Connect {label} in Radius settings before preparing documents.')
    require_profile(profile_id, session)
    try:
        snapshot_inputs(session, profile_id, request.job_id, request.language, request.mode)
    except queue.TaskError as error:
        status = 404 if error.code == 'not_found' else 409 if error.code == 'job_closed' else 422
        raise HTTPException(status, error.message) from None
    base_revisions = _base_revisions(session, profile_id, request.job_id)
    session.rollback()
    payload = {
        **request.model_dump(),
        'model': codex_runtime.selected_model() or '',
        'provider': codex_runtime.selected_provider(),
    }
    task = queue.enqueue_task(profile_id, request.job_id, 'prepare', payload, extra={'base_revisions': base_revisions})
    return _json({'task': public_task(task)}, 202)


@router.get('/{profile_id}/application-documents/task')
def preparation_task(profile_id: int, job_id: int,
                     session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    record = queue.status(session, profile_id, job_id)
    return _json({'task': public_task(record)})


@router.post('/{profile_id}/application-documents/task/cancel')
def cancel_task(profile_id: int, job_id: int, task_id: str = Query(min_length=1, max_length=64),
                session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    return _json({'task': public_task(queue.cancel(session, profile_id, job_id, task_id))})


@router.get('/{profile_id}/application-documents/motivation')
def get_motivation(profile_id: int, job_id: int, session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    row = session.get(ApplicationMotivation, (profile_id, job_id))
    return _json({'text': row.text if row else ''})


@router.put('/{profile_id}/application-documents/motivation')
def save_motivation(profile_id: int, job_id: int, request: MotivationRequest,
                    session: Session = Depends(get_session)):
    """Save the applicant's own reason for this job; letters prepared before the change become stale."""
    require_profile(profile_id, session)
    _require_job(session, job_id)
    text = ' '.join(request.text.split())
    if not text:
        session.execute(delete(ApplicationMotivation).where(
            ApplicationMotivation.profile_id == profile_id, ApplicationMotivation.job_id == job_id))
    else:
        insert = dialect_insert(session)
        statement = insert(ApplicationMotivation).values(
            profile_id=profile_id, job_id=job_id, text=text, updated_at=utcnow())
        session.execute(statement.on_conflict_do_update(
            index_elements=['profile_id', 'job_id'],
            set_={'text': statement.excluded.text, 'updated_at': statement.excluded.updated_at},
        ))
    session.commit()
    return _json({'text': text})


def _direction_json(session, profile, job) -> dict:
    directions = (profile.preferences or {}).get('job_directions') or []
    choice = _direction_choice(session, profile.id, job.id) if directions else None
    known = {row['id'] for row in directions}
    suggested = resolve_direction(job.title, directions, None)
    return {'options': [{'id': row['id'], 'name': row['name']} for row in directions],
            'choice': choice if choice == '' or choice in known else None,
            'suggested': suggested['id'] if suggested else None}


@router.get('/{profile_id}/application-documents/direction')
def get_direction(profile_id: int, job_id: int, session: Session = Depends(get_session)):
    profile = require_profile(profile_id, session)
    return _json(_direction_json(session, profile, _require_job(session, job_id)))


@router.put('/{profile_id}/application-documents/direction')
def save_direction(profile_id: int, job_id: int, request: DirectionRequest,
                   session: Session = Depends(get_session)):
    """Choose the letter direction for this job. Null follows the job title, an empty string is the standard letter."""
    profile = require_profile(profile_id, session)
    job = _require_job(session, job_id)
    if request.choice and request.choice not in {
            row['id'] for row in (profile.preferences or {}).get('job_directions') or []}:
        raise HTTPException(422, 'This direction is no longer in your profile. Reload the page.')
    if request.choice is None:
        session.execute(delete(ApplicationDirection).where(
            ApplicationDirection.profile_id == profile_id, ApplicationDirection.job_id == job_id))
    else:
        insert = dialect_insert(session)
        statement = insert(ApplicationDirection).values(
            profile_id=profile_id, job_id=job_id, direction_id=request.choice, updated_at=utcnow())
        session.execute(statement.on_conflict_do_update(
            index_elements=['profile_id', 'job_id'],
            set_={'direction_id': statement.excluded.direction_id, 'updated_at': statement.excluded.updated_at},
        ))
    session.commit()
    return _json(_direction_json(session, profile, job))


_SUGGESTION_ERRORS = {
    'not_connected': (503, 'Connect your AI provider in Radius settings first.'),
    'runtime_unavailable': (503, 'The AI service is not available right now.'),
    'busy': (409, 'The AI service is busy with another preparation. Try again in a moment.'),
    'usage_limit': (429, 'Your AI subscription has reached its usage limit.'),
}


@router.post('/{profile_id}/application-documents/motivation/suggestions')
def suggest_motivation(profile_id: int, request: SuggestMotivationRequest, session: Session = Depends(get_session)):
    """Draft reasons from the profile, CV and company research. Nothing is saved; the applicant picks one."""
    from hiring_scraper.app import application_pipeline as pipeline, codex_runtime
    state = codex_runtime.status()
    if not state['enabled']:
        label = state.get('label') or 'your AI provider'
        raise HTTPException(503, f'Connect {label} in Radius settings before asking for suggestions.')
    require_profile(profile_id, session)
    try:
        fields, _ = snapshot_inputs(session, profile_id, request.job_id, request.language)
    except queue.TaskError as error:
        status = 404 if error.code == 'not_found' else 409 if error.code == 'job_closed' else 422
        raise HTTPException(status, error.message) from None
    session.rollback()
    inputs = _preparation_input(fields)
    company_website = str(inputs.job.get('company_website') or '').strip()
    if company_website:
        from hiring_scraper.app.company_research import research_company_brief
        research = research_company_brief(company_website, company_name=str(inputs.job.get('company_name') or ''))
        if research:
            inputs.job['company_research'] = research
    generate = pipeline.codex_generate(model=codex_runtime.selected_model() or None, cancelled=None,
                                       provider=codex_runtime.selected_provider())
    try:
        ideas = pipeline.suggest_motivations(inputs, generate)
    except pipeline.GenerationError as error:
        status, detail = _SUGGESTION_ERRORS.get(error.code, (502, 'The AI service could not suggest reasons. Try again.'))
        raise HTTPException(status, detail) from None
    return _json({'suggestions': ideas})


@router.get('/{profile_id}/application-documents')
def get_documents(profile_id: int, job_id: int, session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    return _json(latest_pair(session, profile_id, job_id))


@router.get('/{profile_id}/application-documents/{kind}/versions')
def get_versions(profile_id: int, kind: Kind, job_id: int, session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    return _json({'versions': list_versions(session, profile_id, job_id, kind)})


@router.put('/{profile_id}/application-documents/{kind}')
def save_document(profile_id: int, kind: Kind, job_id: int, request: SaveRequest,
                  session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    _require_job(session, job_id)
    body = _validated(kind, request.body)
    _hold_cv(session, profile_id)
    previous = get_version(session, profile_id, job_id, kind, request.expected_version) if request.expected_version else None
    if (request.expected_version and (previous is None or previous.revision != request.expected_revision)
            or not request.expected_version and request.expected_revision is not None):
        raise HTTPException(409, 'This document changed. Reload before saving.')
    findings = carry_findings(kind, previous.body, previous.findings, body) if previous else []
    stale, digest = (previous.stale_inputs, previous.input_digest) if previous else (False, None)
    if request.held_task_id:
        record = queue.status(session, profile_id, job_id) or {}
        held = (record.get('held') or {}).get(kind) if record.get('id') == request.held_task_id else None
        if held is None or body != held['body']:
            raise HTTPException(409, 'This generated suggestion changed. Reload to see the latest result.')
        findings = held.get('findings') or []
        stale = stale or held.get('stale_inputs', False)
        digest = held.get('input_digest')
    dismissed = set(request.dismissed_findings)
    try:
        version = save_version(session, profile_id, job_id, kind, body, expected_version=request.expected_version,
                               origin='user', findings=[item for item in findings if item.get('id') not in dismissed],
                               stale_inputs=stale, input_digest=digest)
        identity = _version_identity(get_version(session, profile_id, job_id, kind, version))
        session.commit()
    except VersionConflict:
        session.rollback()
        raise HTTPException(409, 'This document changed in another tab or by the assistant. Reload to continue.') from None
    return _json(identity)


@router.post('/{profile_id}/application-documents/{kind}/revert')
def revert_document(profile_id: int, kind: Kind, job_id: int, request: RevertRequest,
                    session: Session = Depends(get_session)):
    _require_job(session, job_id)
    _hold_cv(session, profile_id)
    current = latest(session, profile_id, job_id, kind)
    if current is None or current.revision != request.expected_revision:
        raise HTTPException(409, 'This document changed meanwhile. Reload and try again.')
    try:
        version = revert(session, profile_id, job_id, kind, request.version,
                         expected_version=request.expected_version)
        session.commit()
    except VersionConflict:
        session.rollback()
        raise HTTPException(409, 'This document changed meanwhile. Reload and try again.') from None
    return _json({'version': version})


@router.post('/{profile_id}/application-documents/{kind}/revise', status_code=202)
def revise_document(profile_id: int, kind: Kind, job_id: int, request: ReviseRequest,
                    session: Session = Depends(get_session)):
    from hiring_scraper.app import codex_runtime
    state = codex_runtime.status()
    if not state['enabled']:
        label = state.get('label') or 'your AI provider'
        raise HTTPException(503, f'Connect {label} in Radius settings before revising documents.')
    require_profile(profile_id, session)
    current = latest(session, profile_id, job_id, kind)
    if current is None:
        raise HTTPException(404, 'Prepare this document first.')
    if (request.expected_version, request.expected_revision) != (current.version, current.revision):
        raise HTTPException(409, 'This document changed. Reload before requesting a revision.')
    validated_doc = MODELS[kind].model_validate(current.body)
    target_ids = list(request.unit_ids or [])
    if any(unit_by_id(validated_doc, uid) is None for uid in target_ids):
        raise HTTPException(422, 'This part of the document no longer exists. Reload to continue.')
    payload = {'job_id': job_id, 'document': kind, 'unit_id': target_ids[0], 'unit_ids': target_ids,
               'instruction': request.instruction,
               'base_version': current.version, 'base_revision': current.revision,
               'model': codex_runtime.selected_model() or '',
               'provider': codex_runtime.selected_provider()}
    session.rollback()
    task = queue.enqueue_task(profile_id, job_id, 'revise', payload)
    return _json({'task': public_task(task)}, 202)


@router.get('/{profile_id}/application-documents/{kind}/pdf')
def document_pdf(profile_id: int, kind: Kind, job_id: int, version: int = Query(gt=0), retry: bool = False,
                 revision: str | None = Query(default=None, pattern=r'^[0-9a-f]{32}$'),
                 session: Session = Depends(get_session)):
    profile = require_profile(profile_id, session)
    if kind == 'cv':
        hold_profiles(session, [profile_id])
    document = session.get(ApplicationDocument, (profile_id, job_id, kind, version),
                           with_for_update={'read': True, 'key_share': True})
    if document is None:
        raise HTTPException(404, 'This document version is no longer stored.')
    if revision is not None and revision != document.revision:
        raise HTTPException(409, 'This document changed. Open the latest version before downloading.')
    template = render_key(session, profile_id, kind, document.body)
    from hiring_scraper.app.application_pdf import export_verified

    cached = get_render(session, profile_id, job_id, kind, version, template)
    if cached is not None and export_verified(cached.checks):
        filename = job_document_filename(kind, document.language, profile, session.get(Job, job_id))
        return Response(cached.pdf, media_type='application/pdf', headers={
            **NO_STORE, 'X-Content-Type-Options': 'nosniff',
            'Content-Disposition': content_disposition(filename, download=True)})
    if cached is not None:
        session.delete(cached)
        session.flush()
    state = queue.enqueue_render(session, profile_id, job_id, kind, version, template, retry=retry)
    session.commit()
    if state['state'] == 'failed':
        detail = queue.render_failure_detail(state['error_code'])
        return _json({'state': 'failed', 'error_code': state['error_code'], 'detail': detail}, 422)
    return _json({'state': 'rendering'}, 202)


@router.get('/{profile_id}/cv/structure')
def get_cv_structure(profile_id: int, language: Language = 'en', session: Session = Depends(get_session)):
    require_profile(profile_id, session)
    versions = hold_profiles(session, [profile_id])
    document, source, errors = base_cv_document(session.get(ProfileCV, profile_id), language)
    return _json({'document': document, 'source': source, 'errors': errors,
                  'revision': str(versions[profile_id]) if profile_id in versions else None})


@router.put('/{profile_id}/cv/structure')
def put_cv_structure(profile_id: int, request: StructureRequest, language: Language = 'en',
                     session: Session = Depends(get_session)):
    from hiring_scraper.app.profiles import _cv_career_facts
    from hiring_scraper.app.tex_cv import history_facts, parse_tex_cv
    from hiring_scraper.documents.project_tex import project_tex
    require_profile(profile_id, session)
    body = _validated('cv', request.document)
    if body['language'] != language:
        raise HTTPException(422, 'The CV language does not match the selected base CV.')
    cv = _hold_cv(session, profile_id, exclusive=True)
    if str(hold_profiles(session, [profile_id])[profile_id]) != request.expected_revision:
        raise HTTPException(409, 'The base CV changed. Reload it before saving.')
    text = project_tex(CvDocument.model_validate(body))
    try:
        history = parse_tex_cv(text)
        for other_language, variant in (cv.variants or {}).items():
            if other_language != language and history_facts(history) != history_facts(parse_tex_cv(variant['text'])):
                raise HTTPException(422, 'English and German CVs must use the same history IDs, employers and dates.')
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    previous_facts = _cv_career_facts(cv)
    variant = (cv.variants or {}).get(language) or {}
    cv.variants = {**(cv.variants or {}), language: {
        **variant, 'filename': variant.get('filename') or f'cv-{language}.tex', 'text': text, 'document': body}}
    cv.updated_at = utcnow()
    source_changes.profile_changed(session, profile_id, career_facts_changed=_cv_career_facts(cv) != previous_facts)
    mark_stale(session, profile_id)
    revision = str(hold_profiles(session, [profile_id])[profile_id])
    session.commit()
    return _json({'document': body, 'source': 'stored', 'errors': [], 'revision': revision})
