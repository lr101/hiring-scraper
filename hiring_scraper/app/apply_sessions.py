from __future__ import annotations

import asyncio
import json
import re
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from hiring_scraper.app import apply_session, apply_urls, database, form_inspection, form_questions
from hiring_scraper.app.database import get_session
from hiring_scraper.app.models import Job
from hiring_scraper.app.profile_facts import profile_data
from hiring_scraper.app.profiles import require_profile

router = APIRouter(prefix='/api/v1', tags=['Apply sessions'])

_CONTACT_FIELDS = ('salutation', 'first_name', 'last_name', 'birth_name', 'birth_date', 'birth_place',
                   'nationality', 'email', 'phone', 'street', 'house_number', 'postal_code', 'city',
                   'country', 'linkedin', 'website', 'portfolio', 'github', 'driving_licence', 'additional_information')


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


class ContactDiscoveryRequest(BaseModel):
    job_id: int


class ApplyUrlSaveRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


class FormQuestionItem(BaseModel):
    id: str | None = Field(default=None, max_length=200)
    label: str = Field(default='', max_length=600)
    field_type: str = Field(default='textarea', max_length=30)
    placeholder: str = Field(default='', max_length=400)
    help_text: str = Field(default='', max_length=800)
    options: list[Annotated[str, Field(max_length=240)]] = Field(default_factory=list, max_length=form_questions.MAX_OPTIONS)
    max_length: int | None = Field(default=None, ge=1)
    required: bool = False
    hint: str = Field(default='', max_length=600)


class FormAnswersRequest(BaseModel):
    questions: list[FormQuestionItem] = Field(min_length=1, max_length=form_questions.MAX_QUESTIONS)
    page_url: str | None = Field(default=None, max_length=2000)
    page_tone: str = Field(default='auto', max_length=16)
    has_cover_letter_upload: bool = True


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


def _infer_doc_language(job: Job, language: str | None = None) -> str:
    if language in ('de', 'en'):
        return language
    return 'de' if any(
        token in f'{job.title}\n{job.description or ""}'.casefold()
        for token in ('bewerbung', 'lebenslauf', 'm/w/d', 'stellenanzeige', 'wir suchen')
    ) else 'en'


def _document_inventory(session: Session, profile, job: Job) -> dict:
    from sqlalchemy import select
    from hiring_scraper.app.application_documents_v2 import get_render, latest, render_key
    from hiring_scraper.app.application_pdf import export_verified
    from hiring_scraper.app.document_filenames import job_document_filename
    from hiring_scraper.app.models import ProfileAttachment
    from hiring_scraper.app.profiles import ATTACHMENT_CATEGORY_NAMES
    profile_id, job_id = profile.id, job.id
    files: dict[str, tuple[str, bytes]] = {}
    filenames: dict[str, str] = {}
    labels: dict[str, str] = {}
    default_keys: list[str] = []
    optional_keys: list[str] = []
    pending_keys: list[str] = []
    letter, language, letter_body = '', None, None
    keys = {'cv': 'cv', 'letter': 'cover_letter'}
    for kind in ('cv', 'letter'):
        row = latest(session, profile_id, job_id, kind)
        if row is None:
            continue
        key = keys[kind]
        language = language or row.language
        doc_lang = row.language or language or 'en'
        expected_name = job_document_filename(kind, doc_lang, profile, job)
        filenames[key] = expected_name
        default_keys.append(key)
        if kind == 'letter':
            letter = _letter_text(row.body)
            letter_body = row.body if isinstance(row.body, dict) else None
        render = get_render(session, profile_id, job_id, kind, row.version,
                            render_key(session, profile_id, kind, row.body))
        if render is not None and export_verified(render.checks):
            files[key] = (expected_name, bytes(render.pdf))
        else:
            pending_keys.append(key)
    attachments = session.scalars(
        select(ProfileAttachment)
        .where(ProfileAttachment.profile_id == profile_id)
        .order_by(ProfileAttachment.id)
    ).all()
    for att in attachments:
        key = f'attachment_{att.id}'
        cat_en, cat_de = ATTACHMENT_CATEGORY_NAMES.get(att.category, ('Additional document', 'Weitere Unterlagen'))
        files[key] = (att.filename, bytes(att.data))
        filenames[key] = att.filename
        labels[key] = f'{cat_de} / {cat_en}: {att.label} ({att.filename})'
        if att.include_by_default:
            default_keys.append(key)
        else:
            optional_keys.append(key)
    return {
        'files': files,
        'filenames': filenames,
        'labels': labels,
        'default_keys': default_keys,
        'optional_keys': optional_keys,
        'all_keys': default_keys + optional_keys,
        'pending_keys': pending_keys,
        'letter': letter,
        'language': language,
        'letter_body': letter_body,
    }


def _documents(session: Session, profile, job: Job):
    inv = _document_inventory(session, profile, job)
    default_files = {key: inv['files'][key] for key in inv['default_keys'] if key in inv['files']}
    default_labels = {key: inv['labels'][key] for key in inv['default_keys'] if key in inv['labels']}
    return default_files, inv['letter'], inv['language'], default_labels, inv['letter_body']


def _resolve_email_attachments(inv: dict, requested: list[str] | None) -> tuple[list[str], dict[str, tuple[str, bytes]]]:
    pending_names = {'cv': 'CV', 'cover_letter': 'Cover letter'}
    if requested is None:
        selected_keys = list(inv['default_keys'])
    else:
        selected_keys = []
        valid_keys = set(inv['all_keys'])
        for item in requested:
            key = str(item or '').strip()
            if key not in valid_keys:
                raise HTTPException(422, f'Document {key!r} is not available for this application.')
            if key not in selected_keys:
                selected_keys.append(key)
    for key in selected_keys:
        if key in inv['pending_keys']:
            label = pending_names.get(key, key)
            raise HTTPException(
                422,
                f'{label} PDF is not ready yet. Wait for PDF rendering to finish and try again.',
            )
        if key not in inv['files']:
            raise HTTPException(422, f'Document {key!r} is not available as a verified PDF yet.')
    return selected_keys, {key: inv['files'][key] for key in selected_keys}


def _ordered_document_keys(files: dict[str, tuple[str, bytes]]) -> list[str]:
    return [key for key in ('cv', 'cover_letter') if key in files] + sorted(
        key for key in files if key not in ('cv', 'cover_letter')
    )


def _email_defaults(job: Job, language: str | None, letter_body: dict | None, name: str,
                    *, profile=None, recipient_email: str = '') -> dict[str, str]:
    from hiring_scraper.app import auto_apply
    doc_lang = _infer_doc_language(job, language)
    company_name = auto_apply.job_company_name(job) or ''
    raw_metadata = job.raw_metadata if isinstance(job.raw_metadata, dict) else None
    subject, body = auto_apply.compose_application_email_content(
        job_title=job.title,
        language=doc_lang,
        letter_body=letter_body,
        applicant_name=name,
        job_description=job.description or '',
        company_name=company_name,
        raw_metadata=raw_metadata,
        recipient_email=recipient_email,
        application_preferences=auto_apply.saved_application_preferences(profile, doc_lang),
    )
    return {'subject': subject, 'body': body}


def _contact_person_payload(job: Job, *, language: str | None = None, extra_text: str = '') -> dict[str, str] | None:
    from hiring_scraper.app import auto_apply, contact_discovery
    doc_lang = _infer_doc_language(job, language)
    company_name = auto_apply.job_company_name(job) or ''
    raw_metadata = job.raw_metadata if isinstance(job.raw_metadata, dict) else None
    text = job.description or ''
    if extra_text:
        text = f'{text}\n\n{extra_text}'.strip() if text else extra_text
    contact = contact_discovery.extract_contact_person(text, raw_metadata=raw_metadata, language=doc_lang)
    if contact is None:
        return None
    return {
        'name': ' '.join(filter(None, (contact.title, contact.name))),
        'salutation': contact_discovery.format_salutation(contact, company=company_name, language=doc_lang),
        'source': contact.source,
    }


def _tailored_cv_text(session: Session, profile_id: int, job_id: int) -> str:
    from hiring_scraper.app.application_documents_v2 import latest
    row = latest(session, profile_id, job_id, 'cv')
    return _cv_text(row.body) if row is not None else ''


MAX_CONTEXT_DESCRIPTION = 4000
_CONTEXT_TAIL = 1500
_CONTEXT_GAP = '\n\n[… posting shortened …]\n\n'


def _shorten_posting(description: str) -> str:
    if len(description) <= MAX_CONTEXT_DESCRIPTION:
        return description
    head = description[:MAX_CONTEXT_DESCRIPTION - _CONTEXT_TAIL - len(_CONTEXT_GAP)].rstrip()
    return f'{head}{_CONTEXT_GAP}{description[-_CONTEXT_TAIL:].lstrip()}'


def _application_answers(profile, language: str | None) -> dict:
    from hiring_scraper.app import auto_apply
    answers = {key: value for key, value in auto_apply.saved_application_preferences(profile, language).items()
               if value not in ('', None)}
    if answers.get('available_from'):
        start_date = auto_apply.PostingApplicationRequirements(asks_start_date=True)
        sentence = auto_apply.requested_fact_sentences(start_date, answers, language or 'en').get('start_date')
        if sentence:
            answers['start_date_sentence'] = sentence
    return answers


def _context(profile, job: Job, letter: str, *, cv_text: str = '', language: str | None = None) -> dict:
    from hiring_scraper.app import auto_apply
    preferences = profile.preferences or {}
    details = preferences.get('application_details') or {}
    facts = {**profile_data(profile, language=language),
             'application_preferences': _application_answers(profile, language)}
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
        job_info['description'] = _shorten_posting(description)
    requirements = auto_apply.extract_posting_requirements(description)
    contact_person = _contact_person_payload(job, language=language)
    job_info.update(
        reference_code=requirements.reference_code,
        asks_salary=requirements.asks_salary,
        asks_start_date=requirements.asks_start_date,
        contact_person=contact_person['name'] if contact_person else None,
    )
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
    contact_email = auto_apply.suggest_application_email(job, own=auto_apply.own_addresses(session))
    defaults = _email_defaults(job, language, letter_body, name, profile=profile, recipient_email=contact_email or '')
    contact_person = _contact_person_payload(job, language=language)
    return {'subject': defaults['subject'], 'email_body': defaults['body'],
            'letter_text': _letter_text(letter_body) if letter_body else '',
            'contact_email': contact_email,
            'contact_name': contact_person['name'] if contact_person else None}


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
    url = request.url or apply_urls.resolve_apply_url(job, session, profile_id=profile_id)
    if not isinstance(url, str) or not apply_session.public_url(url):
        raise HTTPException(422, 'This job has no public application link.')
    details = (profile.preferences or {}).get('application_details') or {}
    name = ' '.join(part for part in (details.get('first_name'), details.get('last_name')) if part)
    inv = _document_inventory(session, profile, job)
    files = dict(inv['files'])
    letter, language, document_labels, letter_body = inv['letter'], inv['language'], dict(inv['labels']), inv['letter_body']
    cv_summary = _tailored_cv_text(session, profile_id, job.id)
    context = _context(profile, job, letter, cv_text=cv_summary, language=language)
    own = auto_apply.own_addresses(session)
    email_defaults = _email_defaults(
        job, language, letter_body, name, profile=profile,
        recipient_email=auto_apply.suggest_application_email(job, own=own) or '',
    )
    factory = _session_factory(session)
    session.rollback()
    created_ref: list[apply_session.ApplySession] = []

    def _send_email(to_address: str, subject: str, body: str, attachment_keys: list[str], *, strict: bool = False):
        live_files = created_ref[0].files if created_ref else files
        selected_files = {key: live_files[key] for key in attachment_keys if key in live_files}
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
        created._default_keys = list(inv['default_keys'])
        created_ref.append(created)
    except apply_session.SessionError as error:
        _raise(error)
    return created.snapshot()


@router.get('/profiles/{profile_id}/apply-session')
def current_session(profile_id: int, job_id: int, response: Response, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply
    response.headers['Cache-Control'] = 'no-store'
    existing = apply_session.find(profile_id, job_id)
    smtp_configured = auto_apply.smtp_config() is not None
    limit = None
    email_defaults = {'subject': '', 'body': ''}
    email_suggestion = None
    contact_person = None
    documents: list[str] = []
    optional_documents: list[str] = []
    pending_documents: list[str] = []
    filenames: dict[str, str] = {}
    document_labels: dict[str, str] = {}
    profile_fields: list[dict[str, str]] = []
    resolved_apply_url: str | None = None
    pregenerated_form: dict | None = None
    job = auto_apply._load_job(session, job_id)
    if job is not None and isinstance(session, Session):
        profile = require_profile(profile_id, session)
        resolved_apply_url = apply_urls.resolve_apply_url(job, session, profile_id=profile_id)
        pregenerated_form = form_inspection.load_saved_form_answers(
            session,
            profile_id,
            job_id,
            profile=profile,
            job=job,
            expected_source_url=resolved_apply_url,
        )
        details = (profile.preferences or {}).get('application_details') or {}
        name = ' '.join(part for part in (details.get('first_name'), details.get('last_name')) if part)
        inv = _document_inventory(session, profile, job)
        documents = list(inv['default_keys'])
        optional_documents = list(inv['optional_keys'])
        pending_documents = list(inv['pending_keys'])
        filenames = dict(inv['filenames'])
        document_labels = dict(inv['labels'])
        suggested_to = auto_apply.suggest_application_email(job, own=auto_apply.own_addresses(session))
        email_defaults = _email_defaults(
            job, inv['language'], inv['letter_body'], name, profile=profile, recipient_email=suggested_to or '',
        )
        contact_person = _contact_person_payload(job, language=inv['language'])
        profile_fields = apply_session.profile_handoff_fields({
            'applicant': {'contact': {key: details[key] for key in _CONTACT_FIELDS if details.get(key)}},
            'cover_letter_text': inv['letter'],
        })
        if existing is None:
            limit = auto_apply.company_application_limit(session, profile_id, job)
            if suggested_to:
                reason = (
                    f'Found contact {contact_person["name"]} ({suggested_to}) in the posting.'
                    if contact_person
                    else 'Employer application email found in the posting.'
                )
                email_suggestion = {
                    'to': suggested_to,
                    'subject': email_defaults['subject'],
                    'body': email_defaults['body'],
                    'attachments': documents,
                    'reason': reason,
                    'source': 'detected',
                }
        else:
            existing.refresh_documents(inv['files'], inv['labels'], default_keys=inv['default_keys'])
            existing.email_defaults = dict(email_defaults)
    elif existing is None and job is not None:
        limit = auto_apply.company_application_limit(session, profile_id, job)
    if existing is not None:
        snap = existing.snapshot()
        if not documents:
            documents = snap['documents']
            filenames = snap['filenames']
            document_labels = snap['document_labels']
        email_defaults = snap['email_defaults']
        profile_fields = snap.get('profile_fields') or profile_fields
    return {
        'session': existing.snapshot() if existing else None,
        'company_limit': limit,
        'smtp_configured': smtp_configured,
        'email_defaults': email_defaults,
        'email_suggestion': email_suggestion,
        'contact_person': contact_person,
        'documents': documents,
        'optional_documents': optional_documents,
        'pending_documents': pending_documents,
        'filenames': filenames,
        'document_labels': document_labels,
        'profile_fields': profile_fields,
        'apply_url': resolved_apply_url,
        'pregenerated_answers': (pregenerated_form or {}).get('answers') or [],
        'pregenerated_form': pregenerated_form,
    }


@router.post('/profiles/{profile_id}/jobs/{job_id}/inspect-form')
def inspect_and_pregenerate_form(
    profile_id: int,
    job_id: int,
    response: Response,
    session: Session = Depends(get_session),
):
    from hiring_scraper.app import auto_apply, codex_runtime
    from hiring_scraper.app.board_scope import expiry

    response.headers['Cache-Control'] = 'no-store'
    profile = require_profile(profile_id, session)
    job = auto_apply._load_job(session, job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    if not getattr(job, 'is_active', True) or getattr(job, 'closed_at', None) is not None or expiry(job).get('expired'):
        raise HTTPException(409, 'This job posting is closed or expired.')
    state = codex_runtime.status()
    if not state['enabled']:
        label = state.get('label') or 'your AI provider'
        raise HTTPException(503, f'Connect {label} in Radius settings before inspecting application forms.')
    resolved_url = apply_urls.resolve_apply_url(job, session, profile_id=profile_id)
    if not apply_urls.is_public_employer_url(resolved_url, allow_dns_lookup=False):
        raise HTTPException(422, 'No direct public employer form URL is available to inspect for this job.')
    inv = _document_inventory(session, profile, job)
    language = _infer_doc_language(job, inv['language'])
    factory = _session_factory(session)
    session.rollback()
    if not form_inspection.is_inspectable_url(resolved_url):
        raise HTTPException(422, 'No direct public employer form URL is available to inspect for this job.')
    outcome = form_inspection.pregenerate_for_prepared_job(
        profile_id,
        job_id,
        source_url=resolved_url,
        language=language,
        session_factory=factory,
    )
    record = outcome.get('record')
    return {
        'job_id': job.id,
        'outcome': outcome.get('outcome', 'ok'),
        'source_url': (record or {}).get('source_url') or resolved_url,
        'questions_found': outcome.get('questions_found', 0),
        'answers_ready': outcome.get('answers_ready', 0),
        'answers': (record or {}).get('answers') or [],
        'form': record,
    }


@router.post('/profiles/{profile_id}/jobs/{job_id}/apply-url')
def save_job_apply_url(
    profile_id: int,
    job_id: int,
    request: ApplyUrlSaveRequest,
    response: Response,
    session: Session = Depends(get_session),
):
    response.headers['Cache-Control'] = 'no-store'
    if not apply_urls.is_public_employer_url(request.url, allow_dns_lookup=True):
        raise HTTPException(422, 'Provide a valid public http(s) employer URL outside arbeitsagentur.de and linkedin.com.')
    require_profile(profile_id, session)
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    try:
        saved = apply_urls.save_user_apply_url(session, profile_id, job, request.url, validated_public=True)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    session.commit()
    return {'job_id': job.id, 'apply_url': saved, 'source': 'user_browser'}


@router.post('/profiles/{profile_id}/jobs/{job_id}/form-answers')
def generate_form_answers(
    profile_id: int,
    job_id: int,
    request: FormAnswersRequest,
    response: Response,
    session: Session = Depends(get_session),
):
    from hiring_scraper.app import auto_apply, codex_runtime
    from hiring_scraper.app.board_scope import expiry

    response.headers['Cache-Control'] = 'no-store'
    profile = require_profile(profile_id, session)
    job = auto_apply._load_job(session, job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    if not getattr(job, 'is_active', True) or getattr(job, 'closed_at', None) is not None or expiry(job).get('expired'):
        raise HTTPException(409, 'This job posting is closed or expired.')
    raw_questions = [item.model_dump() for item in request.questions]
    try:
        sanitized = form_questions.sanitize_questions(raw_questions)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    inv = _document_inventory(session, profile, job)
    cv_summary = _tailored_cv_text(session, profile_id, job.id)
    context = form_questions.build_form_answer_context(
        session,
        profile,
        job,
        language=inv['language'],
        cv_text=cv_summary,
        letter_text=inv['letter'],
    )
    applicant = context.get('applicant') if isinstance(context.get('applicant'), dict) else {}
    tone_preview = form_questions.detect_form_tone(
        [part for q in sanitized for part in (q.label, q.placeholder, q.help_text, q.hint)],
        job_description=str((context.get('job') or {}).get('description') or ''),
        default_language=str(context.get('language') or 'de'),
        explicit_tone=None if request.page_tone in (None, '', 'auto') else request.page_tone,
    )
    needs_ai = any(
        not form_questions.is_restricted_question(q)
        and form_questions._deterministic_fact_answer(q, applicant, tone=tone_preview) is None
        for q in sanitized
    )
    if needs_ai:
        state = codex_runtime.status()
        if not state['enabled']:
            label = state.get('label') or 'your AI provider'
            raise HTTPException(503, f'Connect {label} in Radius settings before drafting form answers.')
    raw_url = request.page_url or apply_urls.resolve_apply_url(job, session, profile_id=profile_id)
    resolved_url = apply_urls.sanitize_url_for_storage(raw_url) if raw_url and apply_urls.is_safe_http_url(raw_url) else None
    has_verified_letter = bool(request.has_cover_letter_upload and 'cover_letter' in inv.get('files', {}))
    session.rollback()
    result = form_questions.answer_form_questions(
        context,
        raw_questions,
        page_url=resolved_url,
        page_tone=request.page_tone,
        has_cover_letter_upload=has_verified_letter,
    )
    return {'job_id': job.id, **result}


@router.post('/profiles/{profile_id}/apply-contact')
def discover_apply_contact(profile_id: int, request: ContactDiscoveryRequest, session: Session = Depends(get_session)):
    """Discover contact email and contact person from the posting text or live posting page."""
    from hiring_scraper.app import auto_apply, contact_discovery, posting_fetch
    from hiring_scraper.app.application_documents_v2 import latest

    require_profile(profile_id, session)
    job = auto_apply._load_job(session, request.job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    letter_row = latest(session, profile_id, job.id, 'letter')
    language = _infer_doc_language(job, letter_row.language if letter_row is not None else None)
    company_name = auto_apply.job_company_name(job) or ''
    raw_metadata = dict(job.raw_metadata) if isinstance(job.raw_metadata, dict) else {}
    description = job.description or ''
    title = job.title or ''
    own = auto_apply.own_addresses(session)
    email_from_job = auto_apply.suggest_application_email(job, own=own)
    contact_from_job = contact_discovery.extract_contact_person(
        description, raw_metadata=raw_metadata, language=language, recipient_email=email_from_job or '',
    )
    raw_candidate_urls: list[str] = []
    resolved_url = apply_urls.resolve_apply_url(job, session, profile_id=profile_id)
    for raw_url in (resolved_url, raw_metadata.get('apply_url'), job.url):
        if isinstance(raw_url, str) and raw_url.strip() and raw_url not in raw_candidate_urls:
            raw_candidate_urls.append(raw_url)
    session.rollback()
    candidate_urls = [url for url in raw_candidate_urls if apply_session.public_url(url)]

    found_email = email_from_job
    found_contact = contact_from_job
    source = 'posting' if (found_email or found_contact) else None

    if (found_email is None or found_contact is None) and candidate_urls:
        fetched_texts: list[str] = []
        for url in candidate_urls[:2]:
            snippet = posting_fetch.fetch_posting_contact_text(url, job_title=title)
            if not snippet:
                continue
            fetched_texts.append(snippet)
            if found_contact is None:
                found_contact = contact_discovery.extract_contact_person(snippet, language=language)
                if found_contact is not None:
                    source = 'fetched'
            if found_email is None and not auto_apply._EMAIL_FORBIDDEN_RE.search(description):
                found_email = auto_apply.suggest_email_candidate(fetched_texts, own)
                if found_email is not None:
                    source = 'fetched'
            if found_email is not None and found_contact is not None:
                break

    salutation = (
        contact_discovery.format_salutation(found_contact, company=company_name, language=language)
        if found_contact is not None
        else None
    )
    return {
        'contact_email': found_email,
        'contact_name': ' '.join(filter(None, (found_contact.title, found_contact.name))) if found_contact else None,
        'salutation': salutation,
        'source': source,
    }


@router.post('/profiles/{profile_id}/apply-email')
def send_direct_email(profile_id: int, request: DirectEmailRequest, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply
    profile = require_profile(profile_id, session)
    job = auto_apply._load_job(session, request.job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    inv = _document_inventory(session, profile, job)
    selected_keys, selected_files = _resolve_email_attachments(inv, request.attachments)

    existing = apply_session.find(profile_id, request.job_id)
    if existing is not None:
        existing.refresh_documents(inv['files'], inv['labels'], default_keys=inv['default_keys'])
        session.rollback()
        try:
            outcome = existing.send_prepared_email(
                to=request.to,
                subject=request.subject,
                body=request.body,
                attachments=selected_keys,
                sent_by='user',
                strict=False,
            )
        except apply_session.SessionError as error:
            _raise(error)
        return {'email_send': outcome, 'session': existing.snapshot()}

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
            'attachment_filenames': list(result['attachments']),
            'message': result['message'],
            'sent_copy_folder': result['sent_copy_folder'],
        },
        'session': None,
    }


@router.get('/profiles/{profile_id}/apply-documents/{document}')
def download_profile_apply_document(profile_id: int, document: str, job_id: int, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply

    profile = require_profile(profile_id, session)
    job = auto_apply._load_job(session, job_id)
    if job is None:
        raise HTTPException(404, 'Job not found')
    inv = _document_inventory(session, profile, job)
    existing = apply_session.find(profile_id, job_id)
    if existing is not None:
        existing.refresh_documents(inv['files'], inv['labels'], default_keys=inv['default_keys'])
    item = inv['files'].get(document)
    if item is None:
        raise HTTPException(404, 'Document unavailable.')
    response = _pdf_attachment_response(item[0], item[1])
    response.headers['Cache-Control'] = 'no-store'
    return response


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
def send_session_email(session_id: str, request: SessionEmailRequest, session: Session = Depends(get_session)):
    from hiring_scraper.app import auto_apply
    try:
        target = apply_session.get(session_id)
    except apply_session.SessionError as error:
        _raise(error)
    selected_keys = request.attachments
    if isinstance(session, Session):
        profile = require_profile(target.profile_id, session)
        job = auto_apply._load_job(session, target.job_id)
        if job is not None:
            inv = _document_inventory(session, profile, job)
            selected_keys, _ = _resolve_email_attachments(inv, request.attachments)
            target.refresh_documents(inv['files'], inv['labels'], default_keys=inv['default_keys'])
            session.rollback()
    try:
        target.send_prepared_email(
            to=request.to,
            subject=request.subject,
            body=request.body,
            attachments=selected_keys,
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
