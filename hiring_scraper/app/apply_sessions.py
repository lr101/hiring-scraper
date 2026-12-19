from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from hiring_scraper.app import apply_session, database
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
    allow_email_send: bool = False


class ResumeRequest(BaseModel):
    instruction: str = Field(default='', max_length=1000)
    allow_email_send: bool | None = None


class SessionEmailRequest(BaseModel):
    to: str = Field(min_length=3, max_length=254)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)
    attachments: list[str] | None = None


class DirectEmailRequest(SessionEmailRequest):
    job_id: int


def _session_factory(session: Session):
    bind = session.get_bind()
    if bind is database.engine:
        return database.SessionLocal
    return sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)


def _raise(error: apply_session.SessionError):
    raise HTTPException(error.status, error.message) from None


def _pdf_attachment_response(filename: str, data: bytes) -> Response:
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/;]+', '_', str(filename or 'document.pdf')).strip(' ._') or 'document.pdf'
    if not cleaned.lower().endswith('.pdf'):
        cleaned += '.pdf'
    ascii_name = cleaned.encode('ascii', 'ignore').decode('ascii').strip(' ._') or 'document.pdf'
    if not ascii_name.lower().endswith('.pdf'):
        ascii_name += '.pdf'
    disposition = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(cleaned)}'
    return Response(
        content=data,
        media_type='application/pdf',
        headers={
            'Content-Disposition': disposition,
            'Cache-Control': 'no-store',
        },
    )


def _letter_text(body: dict) -> str:
    from hiring_scraper.documents.schema import LetterDocument, walk_units
    try:
        document = LetterDocument.model_validate(body)
    except ValidationError:
        return ''
    paragraphs = [unit.text.strip() for unit in document.paragraphs if unit.text and unit.text.strip()]
    if paragraphs:
        return '\n\n'.join(paragraphs)
    return '\n\n'.join(unit.text for unit in walk_units(document) if unit.text.strip())


def _cv_text(body: dict) -> str:
    from hiring_scraper.documents.schema import CvDocument
    from hiring_scraper.documents.text import cv_text
    try:
        document = CvDocument.model_validate(body)
    except ValidationError:
        return ''
    return cv_text(document).strip()


def _documents(session: Session, profile, job: Job):
    from sqlalchemy import select
    from hiring_scraper.app.application_documents_v2 import get_render, latest, render_key
    from hiring_scraper.app.application_pdf import export_verified
    from hiring_scraper.app.document_filenames import job_document_filename
    from hiring_scraper.app.models import ProfileAttachment
    from hiring_scraper.app.profiles import ATTACHMENT_CATEGORY_NAMES
    profile_id, job_id = profile.id, job.id
    files, labels, letter, language, letter_body = {}, {}, '', None, None
    keys = {'cv': 'cv', 'letter': 'cover_letter'}
    for kind in ('cv', 'letter'):
        row = latest(session, profile_id, job_id, kind)
        if row is None:
            continue
        language = language or row.language
        if kind == 'letter':
            letter = _letter_text(row.body)
            letter_body = row.body if isinstance(row.body, dict) else None
        render = get_render(session, profile_id, job_id, kind, row.version,
                            render_key(session, profile_id, kind, row.body))
        if render is not None and export_verified(render.checks):
            doc_lang = row.language or language or 'en'
            files[keys[kind]] = (job_document_filename(kind, doc_lang, profile, job), bytes(render.pdf))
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
    return files, letter, language, labels, letter_body


def _ordered_document_keys(files: dict[str, tuple[str, bytes]]) -> list[str]:
    return [key for key in ('cv', 'cover_letter') if key in files] + sorted(
        key for key in files if key not in ('cv', 'cover_letter')
    )


def _email_defaults(job: Job, language: str | None, letter_body: dict | None, name: str) -> dict[str, str]:
    from hiring_scraper.app import auto_apply
    doc_lang = language or ('de' if any(
        token in f'{job.title}\n{job.description or ""}'.casefold()
        for token in ('bewerbung', 'lebenslauf', 'm/w/d', 'stellenanzeige', 'wir suchen')
    ) else 'en')
    subject, body = auto_apply.compose_application_email_content(
        job_title=job.title,
        language=doc_lang,
        letter_body=letter_body,
        applicant_name=name,
        job_description=job.description or '',
    )
    return {'subject': subject, 'body': body}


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


@router.get('/profiles/{profile_id}/apply-details')
def apply_details(profile_id: int, job_id: int, session: Session = Depends(get_session)) -> dict:
    """Text to paste into an employer's form or mail: subject, email body, letter text, contact address."""
    from hiring_scraper.app import auto_apply
    from hiring_scraper.app.application_documents_v2 import latest
    profile = require_profile(profile_id, session)
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    letter_row = latest(session, profile_id, job_id, 'letter')
    letter_body = letter_row.body if letter_row is not None and isinstance(letter_row.body, dict) else None
    language = letter_row.language if letter_row is not None else None
    details = (profile.preferences or {}).get('application_details') or {}
    name = ' '.join(part for part in (details.get('first_name'), details.get('last_name')) if part)
    defaults = _email_defaults(job, language, letter_body, name)
    contacts = auto_apply.application_emails(job)
    return {'subject': defaults['subject'], 'email_body': defaults['body'],
            'letter_text': _letter_text(letter_body) if letter_body else '',
            'contact_email': contacts[0] if contacts else None}


@router.post('/profiles/{profile_id}/apply-session', status_code=201)
def start_session(profile_id: int, request: StartRequest, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply, codex_runtime
    profile = require_profile(profile_id, session)
    existing = apply_session.find(profile_id, request.job_id)
    if existing is not None:
        return existing.snapshot()
    state = codex_runtime.status()
    if not state['enabled']:
        label = state.get('label') or 'your AI provider'
        raise HTTPException(503, f'Connect {label} in Radius settings before filling applications.')
    smtp_configured = auto_apply.smtp_config() is not None
    if request.allow_email_send and not smtp_configured:
        raise HTTPException(422, 'Configure SMTP in the server environment before allowing email sending.')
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
    files, letter, language, document_labels, letter_body = _documents(session, profile, job)
    cv_summary = _tailored_cv_text(session, profile_id, job.id)
    context = _context(profile, job, letter, cv_text=cv_summary, language=language)
    email_defaults = _email_defaults(job, language, letter_body, name)
    own = auto_apply.own_addresses(session)
    factory = _session_factory(session)
    session.rollback()

    def _send_email(to_address: str, subject: str, body: str, attachment_keys: list[str], *, strict: bool = False):
        selected_files = {key: files[key] for key in attachment_keys if key in files}
        return auto_apply.send_interactive_application_email(
            profile_id=profile_id,
            job_id=job.id,
            to_address=to_address,
            subject=subject,
            body=body,
            files=selected_files,
            session_factory=factory,
            strict_employer_address=strict,
        )

    try:
        created = apply_session.create(
            profile_id=profile_id,
            job_id=job.id,
            url=url,
            title=job.title,
            context={**context, 'locale': 'de-DE' if language == 'de' else 'en-GB'},
            files=files,
            document_labels=document_labels,
            allow_email_send=bool(request.allow_email_send and smtp_configured),
            smtp_configured=smtp_configured,
            email_defaults=email_defaults,
            email_sender=_send_email,
            own_emails=own,
        )
    except apply_session.SessionError as error:
        _raise(error)
    return created.snapshot()


@router.get('/profiles/{profile_id}/apply-session')
def current_session(profile_id: int, job_id: int, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply
    existing = apply_session.find(profile_id, job_id)
    smtp_configured = auto_apply.smtp_config() is not None
    limit = None
    email_defaults = {'subject': '', 'body': ''}
    email_suggestion = None
    documents: list[str] = []
    filenames: dict[str, str] = {}
    document_labels: dict[str, str] = {}
    profile_fields: list[dict[str, str]] = []
    if existing is None:
        job = auto_apply._load_job(session, job_id)
        if job is not None:
            limit = auto_apply.company_application_limit(session, profile_id, job)
            if isinstance(session, Session):
                profile = require_profile(profile_id, session)
                details = (profile.preferences or {}).get('application_details') or {}
                name = ' '.join(part for part in (details.get('first_name'), details.get('last_name')) if part)
                files, letter, language, document_labels, letter_body = _documents(session, profile, job)
                documents = _ordered_document_keys(files)
                filenames = {key: value[0] for key, value in files.items()}
                email_defaults = _email_defaults(job, language, letter_body, name)
                profile_fields = apply_session.profile_handoff_fields({
                    'applicant': {'contact': {key: details[key] for key in _CONTACT_FIELDS if details.get(key)}},
                    'cover_letter_text': letter,
                })
                suggested_to = auto_apply.fallback_application_email(job, own=auto_apply.own_addresses(session))
                if suggested_to:
                    email_suggestion = {
                        'to': suggested_to,
                        'subject': email_defaults['subject'],
                        'body': email_defaults['body'],
                        'attachments': documents,
                        'reason': 'Employer application email found in the posting.',
                        'source': 'detected',
                    }
    else:
        snap = existing.snapshot()
        email_defaults = snap['email_defaults']
        documents = snap['documents']
        filenames = snap['filenames']
        document_labels = snap['document_labels']
        profile_fields = snap.get('profile_fields') or []
    return {
        'session': existing.snapshot() if existing else None,
        'company_limit': limit,
        'smtp_configured': smtp_configured,
        'email_defaults': email_defaults,
        'email_suggestion': email_suggestion,
        'documents': documents,
        'filenames': filenames,
        'document_labels': document_labels,
        'profile_fields': profile_fields,
    }


@router.post('/profiles/{profile_id}/apply-email')
def send_direct_email(profile_id: int, request: DirectEmailRequest, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply
    existing = apply_session.find(profile_id, request.job_id)
    if existing is not None:
        try:
            outcome = existing.send_prepared_email(
                to=request.to,
                subject=request.subject,
                body=request.body,
                attachments=request.attachments,
                sent_by='user',
                strict=False,
            )
        except apply_session.SessionError as error:
            _raise(error)
        return {'email_send': outcome, 'session': existing.snapshot()}

    profile = require_profile(profile_id, session)
    job = auto_apply._load_job(session, request.job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    files, _letter, _language, _labels, _letter_body = _documents(session, profile, job)
    if request.attachments is None:
        selected_keys = _ordered_document_keys(files)
    else:
        selected_keys = []
        for item in request.attachments:
            key = str(item or '').strip()
            if key not in files:
                raise HTTPException(422, f'Document {key!r} is not available as a verified PDF yet.')
            if key not in selected_keys:
                selected_keys.append(key)
    selected_files = {key: files[key] for key in selected_keys}
    factory = _session_factory(session)
    session.rollback()
    try:
        result = auto_apply.send_interactive_application_email(
            profile_id=profile_id,
            job_id=job.id,
            to_address=request.to,
            subject=request.subject,
            body=request.body,
            files=selected_files,
            session_factory=factory,
            strict_employer_address=False,
        )
    except auto_apply.InteractiveEmailError as error:
        raise HTTPException(error.status, error.message) from None
    return {
        'email_send': {
            'status': result['status'],
            'to': result['to'],
            'subject': result['subject'],
            'sent_at': result['sent_at'],
            'sent_by': 'user',
            'attachments': selected_keys,
            'message': result['message'],
            'sent_copy_folder': result['sent_copy_folder'],
        },
        'session': None,
    }


@router.get('/profiles/{profile_id}/apply-documents/{document}')
def download_profile_apply_document(profile_id: int, document: str, job_id: int, session: Session = Depends(get_session)):
    existing = apply_session.find(profile_id, job_id)
    if existing is not None:
        try:
            filename, data = existing.get_document(document)
        except apply_session.SessionError:
            pass
        else:
            return _pdf_attachment_response(filename, data)
    profile = require_profile(profile_id, session)
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    files, _letter, _language, _labels, _letter_body = _documents(session, profile, job)
    item = files.get(document)
    if item is None:
        raise HTTPException(404, 'Document unavailable.')
    return _pdf_attachment_response(item[0], item[1])


@router.get('/apply-sessions/{session_id}')
def session_status(session_id: str, after: int = 0):
    try:
        return apply_session.get(session_id).snapshot(after)
    except apply_session.SessionError as error:
        _raise(error)


@router.get('/apply-sessions/{session_id}/documents/{document}')
def download_session_document(session_id: str, document: str):
    try:
        filename, data = apply_session.get(session_id).get_document(document)
    except apply_session.SessionError as error:
        _raise(error)
    return _pdf_attachment_response(filename, data)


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
        target.start_agent(request.instruction, allow_email_send=request.allow_email_send)
    except apply_session.SessionError as error:
        _raise(error)
    return target.snapshot()


@router.post('/apply-sessions/{session_id}/send-email')
def send_session_email(session_id: str, request: SessionEmailRequest):
    try:
        target = apply_session.get(session_id)
        target.send_prepared_email(
            to=request.to,
            subject=request.subject,
            body=request.body,
            attachments=request.attachments,
            sent_by='user',
            strict=False,
        )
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
                except Exception:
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
        except (RuntimeError, WebSocketDisconnect):
            pass
