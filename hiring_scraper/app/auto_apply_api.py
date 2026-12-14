from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app import auto_apply, auto_apply_inbox
from hiring_scraper.app.database import SessionLocal, get_session
from hiring_scraper.app.models import AutoApplication, AutoApplySettings, Job, JobFeed, UserProfile, utcnow
from hiring_scraper.auto_apply_sheet import sheet_csv_url

router = APIRouter(prefix='/api/v1/auto-apply', tags=['Auto-apply'])

LedgerState = Literal['queued', 'preparing', 'awaiting_approval', 'ready', 'sending', 'sent',
                      'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain']


class AutoApplySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool | None = None
    mode: Literal['dry_run', 'live'] | None = None
    min_score: int | None = Field(default=None, ge=0, le=100)
    manual_score: int | None = Field(default=None, ge=0, le=100)
    daily_limit: int | None = Field(default=None, ge=1, le=25)
    form_automation: bool | None = None
    require_approval: bool | None = None
    digest_interval_hours: int | None = Field(default=None, ge=1, le=168)
    channels: list[Literal['email', 'form']] | None = None
    sheet_url: str | None = Field(default=None, max_length=2000)
    sheet_interval_minutes: int | None = Field(default=None, ge=5, le=1440)
    inbox_enabled: bool | None = None


class ManualRecheckRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    mode: Literal['dry_run', 'live']


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    resolution: Literal['sent', 'skipped']
    confirm_not_sent: bool = False


class InboxAction(BaseModel):
    model_config = ConfigDict(extra='forbid')

    action: Literal['confirm', 'dismiss', 'undo']


def _status_payload(session: Session) -> dict[str, Any]:
    settings = session.get(AutoApplySettings, 1)
    profile_id = session.scalar(select(UserProfile.id).order_by(UserProfile.id).limit(1))
    return {
        'settings': auto_apply.settings_json(settings),
        'live_allowed': auto_apply.live_mode_allowed(),
        'send_window': auto_apply.send_window_status_json(),
        'circuit_breaker': auto_apply.circuit_breaker_status_json(settings),
        'smtp': auto_apply.smtp_status(),
        'sent_copy': auto_apply.sent_copy_status(),
        'notify': auto_apply.notify_status(session),
        'inbox': auto_apply_inbox.inbox_status_json(session),
        'sheet': auto_apply.sheet_status_json(settings),
        'counts': auto_apply.ledger_counts(session, profile_id, settings),
    }


@router.get('')
def get_auto_apply(response: Response, session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return _status_payload(session)


@router.put('')
def update_auto_apply(payload: AutoApplySettingsUpdate, response: Response,
                      session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    auto_apply.acquire_authorise_lock(session)
    row = auto_apply.get_or_create_settings(session, for_update=True)
    values = {key: value for key, value in payload.model_dump(exclude_unset=True).items()
              if value is not None or key == 'sheet_url'}
    if (values.get('min_score', row.min_score)) > (values.get('manual_score', row.manual_score)):
        raise HTTPException(422, 'min_score must be less than or equal to manual_score.')
    if values.get('mode') == 'live' and not auto_apply.live_mode_allowed():
        raise HTTPException(409, 'Live mode requires RADIUS_AUTO_APPLY_LIVE=1 on the server.')
    if 'sheet_url' in values:
        cleaned = (values.pop('sheet_url') or '').strip() or None
        if cleaned is not None:
            try:
                sheet_csv_url(cleaned)
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
        if cleaned != row.sheet_url:
            row.sheet_url, row.sheet_last_error = cleaned, None
    if 'channels' in values:
        values['channels'] = list(dict.fromkeys(values['channels']))
    if values.get('mode', row.mode) != row.mode or values.get('enabled') is False:
        row.manual_recheck = None
    for key, value in values.items():
        setattr(row, key, value)
    row.updated_at = utcnow()
    session.commit()
    return _status_payload(session)


@router.post('/sheet/import')
def trigger_sheet_import(session: Session = Depends(get_session)) -> dict[str, Any]:
    settings = session.get(AutoApplySettings, 1)
    sheet_url = settings.sheet_url if settings is not None else None
    if not sheet_url:
        raise HTTPException(422, 'Save a Google Sheets link first before importing.')
    session.rollback()
    try:
        return auto_apply.import_sheet_now(session_factory=SessionLocal, sheet_url=sheet_url)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except RuntimeError as error:
        raise HTTPException(502, str(error)) from None


@router.post('/digest/send')
def trigger_update_digest(session: Session = Depends(get_session)) -> dict[str, int]:
    settings = session.get(AutoApplySettings, 1)
    if settings is None or not settings.enabled:
        raise HTTPException(409, 'Enable auto-apply before sending an update digest.')
    status = auto_apply.notify_status(session)
    if not status['configured']:
        raise HTTPException(422, 'Configure SMTP and an owned RADIUS_AUTO_APPLY_NOTIFY_TO address first.')
    session.rollback()
    return auto_apply.send_update_digest_once(session_factory=SessionLocal, respect_interval=False)


def _ledger_query():
    return select(AutoApplication).options(
        joinedload(AutoApplication.job).joinedload(Job.employer_company),
        joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
    )


@router.post('/recheck-manual')
def recheck_manual(payload: ManualRecheckRequest, response: Response, session: Session = Depends(get_session)) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    scan = auto_apply.request_manual_recheck(session, payload.mode)
    session.commit()
    return scan


@router.get('/applications')
def list_auto_applications(
    response: Response,
    state: LedgerState | None = None,
    mode: Literal['dry_run', 'live'] | None = None,
    blocker: Literal['documents', 'form', 'channel', 'language', 'base_cv', 'edits', 'combined_pdf',
                     'website', 'captcha', 'draft', 'findings', 'bounced', 'other'] | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    filters = [AutoApplication.state == state] if state is not None else []
    if mode:
        filters.append(AutoApplication.mode == mode)
    summary = {}
    if blocker and state != 'needs_manual':
        raise HTTPException(422, 'Select Needs manual to filter by reason.')
    if state == 'needs_manual':
        category = auto_apply.manual_blocker()
        counts = {'live': 0, 'dry_run': 0}
        blockers = {}
        for group_mode, key, count in session.execute(
            select(AutoApplication.mode, category, func.count()).where(AutoApplication.state == state)
            .group_by(AutoApplication.mode, category)
        ):
            counts[group_mode] += count
            if mode is None or group_mode == mode:
                blockers[key] = blockers.get(key, 0) + count
        settings = session.get(AutoApplySettings, 1)
        summary = {'manual_counts': counts, 'blockers': blockers,
                   'recheck': settings.manual_recheck if settings else None}
        if blocker:
            filters.append(category == blocker)
        total = blockers.get(blocker, 0) if blocker else sum(blockers.values())
    else:
        total = int(session.scalar(select(func.count()).select_from(AutoApplication).where(*filters)) or 0)
    rows = session.scalars(_ledger_query().where(*filters)
                           .order_by(AutoApplication.created_at.desc(), AutoApplication.id.desc())
                           .offset(offset).limit(limit)).unique().all()
    notify = auto_apply.notify_status(session)['configured']
    return {**summary, 'items': [auto_apply.auto_application_json(row, notify) for row in rows],
            'total': total, 'offset': offset, 'limit': limit}


@router.get('/applications/{ledger_id}')
def get_auto_application(
    ledger_id: int,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    row = session.scalars(_ledger_query().where(AutoApplication.id == ledger_id)).unique().first()
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    notify = auto_apply.notify_status(session)['configured']
    return auto_apply.auto_application_detail_json(session, row, notify)


def _content_disposition(filename: str, *, download: bool) -> str:
    disposition = 'attachment' if download else 'inline'
    clean = ' '.join((filename or 'document.pdf').replace('"', '').replace('\\', '').split())
    if not clean.lower().endswith('.pdf'):
        clean = f'{clean}.pdf'
    ascii_fallback = re.sub(r'[^A-Za-z0-9 ._()-]+', '_', clean).strip(' ._') or 'document.pdf'
    if not ascii_fallback.lower().endswith('.pdf'):
        ascii_fallback = f'{ascii_fallback}.pdf'
    if ascii_fallback == clean:
        return f'{disposition}; filename="{ascii_fallback}"'
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quote(clean, safe="")}'


@router.get('/applications/{ledger_id}/documents/{kind}/pdf')
def get_auto_application_pdf(
    ledger_id: int,
    kind: Literal['cv', 'letter'],
    download: bool = False,
    session: Session = Depends(get_session),
) -> Response:
    pdf_bytes, filename = auto_apply.get_auto_application_pdf(session, ledger_id, kind)
    return Response(
        pdf_bytes,
        media_type='application/pdf',
        headers={
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
            'Content-Disposition': _content_disposition(filename, download=download),
        },
    )


@router.post('/resume')
def resume_auto_apply(response: Response, session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    auto_apply.resume_auto_apply(session)
    session.commit()
    return _status_payload(session)


@router.post('/rerun-dry-run')
def rerun_dry_run_in_live(response: Response, session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    summary = auto_apply.rerun_dry_run_in_live(session)
    session.commit()
    return {**summary, 'status': _status_payload(session)}


@router.get('/scorecard')
def get_auto_apply_scorecard(
    response: Response,
    days: Annotated[int, Query(ge=7, le=365)] = 30,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return auto_apply.auto_apply_scorecard(session, days=days)


@router.post('/applications/{ledger_id}/approve')
def approve_auto_application(ledger_id: int, response: Response,
                             session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    row = auto_apply.approve_auto_application(session, ledger_id)
    session.commit()
    loaded = session.scalars(_ledger_query().where(AutoApplication.id == row.id)).unique().one()
    return auto_apply.auto_application_json(loaded, auto_apply.notify_status(session)['configured'])


@router.post('/applications/{ledger_id}/resolve')
def resolve_auto_application(ledger_id: int, payload: ResolveRequest,
                             session: Session = Depends(get_session)) -> dict[str, Any]:
    row = auto_apply.resolve_auto_application(session, ledger_id, resolution=payload.resolution,
                                              confirm_not_sent=payload.confirm_not_sent)
    session.commit()
    loaded = session.scalars(_ledger_query().where(AutoApplication.id == row.id)).unique().one()
    return auto_apply.auto_application_json(loaded, auto_apply.notify_status(session)['configured'])


@router.get('/inbox')
def list_inbox(
    response: Response,
    view: Literal['suggestions', 'all'] = 'suggestions',
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return {'items': auto_apply_inbox.list_inbox_emails(session, view=view, limit=limit)}


@router.post('/inbox/{email_id}')
def update_inbox_email(email_id: int, payload: InboxAction, response: Response,
                       session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    row = auto_apply_inbox.update_inbox_email(session, email_id, payload.action)
    session.commit()
    session.refresh(row)
    return auto_apply_inbox.application_email_json(row)
