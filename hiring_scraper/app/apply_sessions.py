"""API for server-side apply sessions (see ``apply_session``).

The request handlers only read the database to assemble the applicant facts and
prepared PDFs; the browser and Codex run on the session's own threads.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from hiring_scraper.app import apply_session
from hiring_scraper.app.database import get_session
from hiring_scraper.app.models import Job
from hiring_scraper.app.profile_facts import profile_data
from hiring_scraper.app.profiles import require_profile

router = APIRouter(prefix='/api/v1', tags=['Apply sessions'])

_CONTACT_FIELDS = ('salutation', 'first_name', 'last_name', 'birth_name', 'birth_date', 'birth_place',
                   'nationality', 'email', 'phone', 'street', 'postal_code', 'city', 'country', 'linkedin',
                   'website', 'portfolio', 'github', 'driving_licence', 'additional_information')


class StartRequest(BaseModel):
    job_id: int
    url: str | None = Field(default=None, max_length=2000)


class ResumeRequest(BaseModel):
    instruction: str = Field(default='', max_length=1000)


def _raise(error: apply_session.SessionError):
    raise HTTPException(error.status, error.message) from None


def _letter_text(body: dict) -> str:
    """Clean cover letter body paragraphs (without address block, subject, salutation or signature)."""
    from hiring_scraper.documents.schema import LetterDocument, walk_units
    try:
        document = LetterDocument.model_validate(body)
    except Exception:  # noqa: BLE001 - an unreadable letter is simply not offered
        return ''
    paragraphs = [unit.text.strip() for unit in document.paragraphs if unit.text and unit.text.strip()]
    if paragraphs:
        return '\n\n'.join(paragraphs)
    return '\n\n'.join(unit.text for unit in walk_units(document) if unit.text.strip())


def _cv_text(body: dict) -> str:
    """Plain-text projection of a tailored CV document for grounding form answers."""
    from hiring_scraper.documents.schema import CvDocument
    from hiring_scraper.documents.text import cv_text
    try:
        return cv_text(CvDocument.model_validate(body)).strip()
    except Exception:  # noqa: BLE001
        return ''


def _documents(session: Session, profile_id: int, job_id: int, name: str):
    """Latest tailored documents plus default profile attachments (Arbeitszeugnisse, certificates, etc.)."""
    from sqlalchemy import select
    from hiring_scraper.app.application_documents_v2 import get_render, latest, render_key
    from hiring_scraper.app.application_pdf import export_verified
    from hiring_scraper.app.auto_apply import attachment_filename
    from hiring_scraper.app.models import ProfileAttachment
    from hiring_scraper.app.profiles import ATTACHMENT_CATEGORY_NAMES
    files, labels, letter, language = {}, {}, '', None
    keys = {'cv': 'cv', 'letter': 'cover_letter'}
    for kind in ('cv', 'letter'):
        row = latest(session, profile_id, job_id, kind)
        if row is None:
            continue
        language = language or row.language
        if kind == 'letter':
            letter = _letter_text(row.body)
        render = get_render(session, profile_id, job_id, kind, row.version,
                            render_key(session, profile_id, kind, row.body))
        if render is not None and export_verified(render.checks):
            doc_lang = row.language or language or 'en'
            files[keys[kind]] = (attachment_filename(kind, doc_lang, name), bytes(render.pdf))
    attachments = session.scalars(
        select(ProfileAttachment)
        .where(ProfileAttachment.profile_id == profile_id, ProfileAttachment.include_by_default.is_(True))
        .order_by(ProfileAttachment.id)
    ).all()
    for att in attachments:
        key = f'attachment_{att.id}'
        cat_en, cat_de = ATTACHMENT_CATEGORY_NAMES.get(att.category, ('Additional document', 'Weitere Unterlagen'))
        files[key] = (att.filename, bytes(att.data))
        labels[key] = f'{cat_de} / {cat_en}: {att.label} ({att.filename})'
    return files, letter, language, labels


def _tailored_cv_text(session: Session, profile_id: int, job_id: int) -> str:
    from hiring_scraper.app.application_documents_v2 import latest
    row = latest(session, profile_id, job_id, 'cv')
    return _cv_text(row.body) if row is not None else ''


def _context(profile, job: Job, letter: str, *, cv_text: str = '', language: str | None = None) -> dict:
    preferences = profile.preferences or {}
    details = preferences.get('application_details') or {}
    facts = profile_data(profile, language=language)
    applicant = {'contact': {key: details[key] for key in _CONTACT_FIELDS if details.get(key)}}
    for key in ('work_history', 'education', 'languages', 'language_levels', 'cv_language_levels',
                'certifications', 'application_preferences', 'experience_years', 'skills', 'cv_career_facts'):
        if facts.get(key):
            applicant[key] = facts[key]
    company = job.employer_company.name if job.employer_company else (job.raw_metadata or {}).get('company_name')
    job_info: dict = {'title': job.title, 'company': company, 'location': job.location_text,
                      'posting_url': job.url}
    description = (job.description or '').strip()
    if description:
        job_info['description'] = description[:4000]
    context: dict = {'job': job_info, 'applicant': applicant}
    if cv_text:
        context['tailored_cv_text'] = cv_text[:6000]
    if letter:
        context['cover_letter_text'] = letter
    return context


@router.post('/profiles/{profile_id}/apply-session', status_code=201)
def start_session(profile_id: int, request: StartRequest, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply, codex_runtime
    profile = require_profile(profile_id, session)
    existing = apply_session.find(profile_id, request.job_id)
    if existing is not None:
        return existing.snapshot()
    if not codex_runtime.status()['enabled']:
        raise HTTPException(503, 'Connect ChatGPT in Radius settings before filling applications.')
    job = auto_apply._load_job(session, request.job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    limit = auto_apply.company_application_limit(session, profile_id, job)
    if limit is not None:
        raise HTTPException(409, limit['message'])
    url = request.url or (job.raw_metadata or {}).get('apply_url') or job.url
    if not isinstance(url, str) or not apply_session.public_url(url):
        raise HTTPException(422, 'This job has no public application link.')
    details = (profile.preferences or {}).get('application_details') or {}
    name = ' '.join(part for part in (details.get('first_name'), details.get('last_name')) if part)
    files, letter, language, document_labels = _documents(session, profile_id, job.id, name)
    cv_summary = _tailored_cv_text(session, profile_id, job.id)
    context = _context(profile, job, letter, cv_text=cv_summary, language=language)
    session.rollback()
    try:
        created = apply_session.create(profile_id=profile_id, job_id=job.id, url=url, title=job.title,
                                       context={**context, 'locale': 'de-DE' if language == 'de' else 'en-GB'},
                                       files=files, document_labels=document_labels)
    except apply_session.SessionError as error:
        _raise(error)
    return created.snapshot()


@router.get('/profiles/{profile_id}/apply-session')
def current_session(profile_id: int, job_id: int, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply
    existing = apply_session.find(profile_id, job_id)
    limit = None
    if existing is None:
        job = auto_apply._load_job(session, job_id)
        if job is not None:
            limit = auto_apply.company_application_limit(session, profile_id, job)
    return {'session': existing.snapshot() if existing else None, 'company_limit': limit}


@router.get('/apply-sessions/{session_id}')
def session_status(session_id: str, after: int = 0):
    try:
        return apply_session.get(session_id).snapshot(after)
    except apply_session.SessionError as error:
        _raise(error)


@router.post('/apply-sessions/{session_id}/files/{token}/{document}')
async def choose_file(session_id: str, token: str, document: str, request: Request):
    try:
        target = apply_session.get(session_id)
        data = bytearray()
        if document == 'device':
            async for chunk in request.stream():
                if len(data) + len(chunk) > 10 * 1024 * 1024:
                    raise HTTPException(413, 'Choose a PDF up to 10 MB.')
                data.extend(chunk)
            if not data.startswith(b'%PDF-'):
                raise HTTPException(422, 'Choose a PDF file.')
        if target.loop is None or target.loop.is_closed():
            raise HTTPException(409, 'Browser session unavailable.')
        future = asyncio.run_coroutine_threadsafe(target.choose_file(token, document, bytes(data)), target.loop)
        await asyncio.wrap_future(future)
        return target.snapshot()
    except apply_session.SessionError as error:
        _raise(error)


@router.post('/apply-sessions/{session_id}/takeover')
def take_over(session_id: str):
    try:
        target = apply_session.get(session_id)
    except apply_session.SessionError as error:
        _raise(error)
    target.take_over()
    return target.snapshot()


@router.post('/apply-sessions/{session_id}/resume')
def resume(session_id: str, request: ResumeRequest):
    try:
        target = apply_session.get(session_id)
        target.start_agent(request.instruction)
    except apply_session.SessionError as error:
        _raise(error)
    return target.snapshot()


@router.delete('/apply-sessions/{session_id}')
def close_session(session_id: str):
    try:
        apply_session.get(session_id).close()
    except apply_session.SessionError as error:
        _raise(error)
    return {'closed': True}


@router.websocket('/apply-sessions/{session_id}/live')
async def live(websocket: WebSocket, session_id: str):
    """Push JPEG frames; receive the viewer's clicks, scrolls and keys."""
    try:
        target = apply_session.get(session_id)
    except apply_session.SessionError:
        await websocket.close(code=4404)
        return
    await websocket.accept()
    target.viewers += 1

    async def receive():
        while True:
            event = json.loads(await websocket.receive_text())
            if isinstance(event, dict) and target.loop is not None:
                future = asyncio.run_coroutine_threadsafe(target.user_input(event), target.loop)
                try:
                    await asyncio.wrap_future(future)
                except Exception:  # noqa: BLE001 - a missed click must not drop the live view
                    pass

    receiver = asyncio.create_task(receive())
    try:
        sent = 0
        while not receiver.done() and target.state != 'closed':
            if target.frame_seq != sent and target.frame is not None:
                sent = target.frame_seq
                await websocket.send_bytes(target.frame)
            await asyncio.sleep(0.05)
        if receiver.done() and receiver.exception() and not isinstance(receiver.exception(), WebSocketDisconnect):
            raise receiver.exception()
    except WebSocketDisconnect:
        pass
    finally:
        receiver.cancel()
        target.viewers -= 1
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):  # the viewer already left (reload, closed tab)
            pass
