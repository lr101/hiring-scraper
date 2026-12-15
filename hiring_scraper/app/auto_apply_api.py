from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app import auto_apply, auto_apply_inbox
from hiring_scraper.app.database import SessionLocal, get_session
from hiring_scraper.app.models import AutoApplication, AutoApplySettings, Job, JobFeed, UserProfile, utcnow
from hiring_scraper.auto_apply_sheet import sheet_csv_url

router = APIRouter(prefix='/api/v1/auto-apply', tags=['Auto-apply'])

LedgerState = Literal['queued', 'preparing', 'awaiting_approval', 'ready', 'sending', 'sent',
                      'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain']
WorkspaceLane = Literal['needs_you', 'in_progress', 'sent', 'skipped', 'dry_run']
BlockerCategory = Literal['documents', 'form', 'channel', 'language', 'base_cv', 'edits', 'combined_pdf',
                          'website', 'captcha', 'draft', 'findings', 'bounced', 'other']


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
    blockers: list[BlockerCategory] | None = None


class RegenerateStaleRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    mode: Literal['dry_run', 'live'] | None = None
    limit: int = Field(default=auto_apply.REGENERATE_BATCH_LIMIT, ge=1, le=auto_apply.REGENERATE_BATCH_LIMIT)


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
    scan = auto_apply.request_manual_recheck(session, payload.mode, blockers=payload.blockers)
    session.commit()
    return scan


@router.post('/regenerate-stale')
def regenerate_stale(
    response: Response,
    payload: RegenerateStaleRequest | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    opts = payload or RegenerateStaleRequest()
    result = auto_apply.regenerate_stale_applications(session, mode=opts.mode, limit=opts.limit)
    session.commit()
    return {**result, 'status': _status_payload(session)}


@router.get('/applications')
def list_auto_applications(
    response: Response,
    state: LedgerState | None = None,
    lane: WorkspaceLane | None = None,
    mode: Literal['dry_run', 'live'] | None = None,
    blocker: BlockerCategory | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    settings = session.get(AutoApplySettings, 1)
    active_mode = auto_apply.effective_mode(settings.mode if settings is not None else 'dry_run')
    category = auto_apply.manual_blocker()

    if blocker and state != 'needs_manual' and lane != 'needs_you':
        raise HTTPException(422, 'Select Needs manual or Needs you to filter by reason.')

    manual_counts = {'live': 0, 'dry_run': 0}
    blockers_by_mode: dict[str, dict[str, int]] = {'live': {}, 'dry_run': {}}
    lanes = {
        'needs_you': 0,
        'needs_you_groups': {'uncertain': 0, 'awaiting_approval': 0, 'needs_manual': 0},
        'in_progress': 0,
        'sent': 0,
        'skipped': 0,
        'dry_run': 0,
    }
    for row_state, row_mode, row_blocker, count in session.execute(
        select(AutoApplication.state, AutoApplication.mode, category, func.count())
        .group_by(AutoApplication.state, AutoApplication.mode, category)
    ).all():
        n = int(count)
        if row_state == 'needs_manual':
            manual_counts[row_mode] = manual_counts.get(row_mode, 0) + n
            blockers_by_mode.setdefault(row_mode, {})[row_blocker] = (
                blockers_by_mode.setdefault(row_mode, {}).get(row_blocker, 0) + n
            )
        if row_mode == 'dry_run':
            lanes['dry_run'] += n
        if row_state == 'uncertain':
            lanes['needs_you_groups']['uncertain'] += n
            lanes['needs_you'] += n
        elif row_state == 'awaiting_approval':
            lanes['needs_you_groups']['awaiting_approval'] += n
            lanes['needs_you'] += n
        elif row_state == 'needs_manual' and row_mode == active_mode:
            lanes['needs_you_groups']['needs_manual'] += n
            lanes['needs_you'] += n
        elif row_state in ('queued', 'preparing', 'ready', 'sending') and row_mode == active_mode:
            lanes['in_progress'] += n
        elif row_state == 'sent':
            lanes['sent'] += n
        elif row_state == 'skipped' and row_mode == active_mode:
            lanes['skipped'] += n

    filters = []
    order_by = [AutoApplication.created_at.desc(), AutoApplication.id.desc()]
    summary: dict[str, Any] = {'lanes': lanes, 'active_mode': active_mode}

    if lane is not None:
        if lane == 'needs_you':
            if blocker:
                filters.append(AutoApplication.state == 'needs_manual')
                filters.append(AutoApplication.mode == active_mode)
                filters.append(category == blocker)
            else:
                filters.append(or_(
                    AutoApplication.state.in_(('uncertain', 'awaiting_approval')),
                    and_(AutoApplication.state == 'needs_manual', AutoApplication.mode == active_mode),
                ))
            group_rank = case(
                (AutoApplication.state == 'uncertain', 0),
                (AutoApplication.state == 'awaiting_approval', 1),
                else_=2,
            )
            order_by = [
                group_rank,
                case((AutoApplication.state == 'needs_manual', auto_apply.manual_blocker_rank()), else_=0),
                AutoApplication.planned_score.desc().nullslast(),
                AutoApplication.created_at.desc(),
                AutoApplication.id.desc(),
            ]
            summary.update({
                'manual_counts': manual_counts,
                'blockers': dict(blockers_by_mode.get(active_mode, {})),
                'recheck': settings.manual_recheck if settings else None,
            })
        elif lane == 'in_progress':
            filters.append(AutoApplication.state.in_(('queued', 'preparing', 'ready', 'sending')))
            filters.append(AutoApplication.mode == active_mode)
        elif lane == 'sent':
            filters.append(AutoApplication.state == 'sent')
            order_by = [AutoApplication.sent_at.desc().nullslast(), AutoApplication.id.desc()]
        elif lane == 'skipped':
            filters.append(AutoApplication.state == 'skipped')
            filters.append(AutoApplication.mode == active_mode)
        elif lane == 'dry_run':
            filters.append(AutoApplication.mode == 'dry_run')
            summary.update({
                'manual_counts': manual_counts,
                'blockers': dict(blockers_by_mode.get('dry_run', {})),
                'recheck': settings.manual_recheck if settings else None,
            })
    else:
        if state is not None:
            filters.append(AutoApplication.state == state)
        if mode:
            filters.append(AutoApplication.mode == mode)
        if state == 'needs_manual':
            blockers = (
                dict(blockers_by_mode.get(mode, {}))
                if mode is not None
                else {
                    k: blockers_by_mode['live'].get(k, 0) + blockers_by_mode['dry_run'].get(k, 0)
                    for k in set(blockers_by_mode['live']) | set(blockers_by_mode['dry_run'])
                }
            )
            summary.update({
                'manual_counts': manual_counts,
                'blockers': blockers,
                'recheck': settings.manual_recheck if settings else None,
            })
            if blocker:
                filters.append(category == blocker)

    total = int(session.scalar(select(func.count()).select_from(AutoApplication).where(*filters)) or 0)
    rows = session.scalars(_ledger_query().where(*filters)
                           .order_by(*order_by)
                           .offset(offset).limit(limit)).unique().all()
    notify = auto_apply.notify_status(session)['configured']
    profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
    applicant_name = auto_apply._applicant_name(profile)
    doc_summaries = auto_apply.batch_document_summaries(session, rows, applicant_name)
    stale_info = auto_apply.batch_stale_doc_info(session, rows)
    stale_totals = auto_apply.stale_summary(session, profile.id if profile is not None else None)
    stale_mode = 'dry_run' if lane == 'dry_run' or mode == 'dry_run' else active_mode
    summary['stale'] = {'mode': stale_mode, **stale_totals.get(stale_mode, {'count': 0, 'hand_edited': 0})}
    items = [
        auto_apply.auto_application_json(
            row, notify, include_log=False, doc_summary=doc_summaries.get(row.id),
            stale_info=stale_info.get(row.id),
        )
        for row in rows
    ]
    return {**summary, 'items': items, 'total': total, 'offset': offset, 'limit': limit}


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


@router.post('/applications/{ledger_id}/recheck')
def recheck_auto_application(ledger_id: int, response: Response,
                             session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    row = auto_apply.recheck_single_application(session, ledger_id)
    session.commit()
    loaded = session.scalars(_ledger_query().where(AutoApplication.id == row.id)).unique().one()
    return auto_apply.auto_application_json(loaded, auto_apply.notify_status(session)['configured'])


@router.post('/applications/{ledger_id}/rerender')
def rerender_auto_application(ledger_id: int, response: Response,
                              session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    row = auto_apply.rerender_auto_application(session, ledger_id)
    session.commit()
    loaded = session.scalars(_ledger_query().where(AutoApplication.id == row.id)).unique().one()
    return auto_apply.auto_application_json(loaded, auto_apply.notify_status(session)['configured'])


@router.post('/applications/{ledger_id}/regenerate')
def regenerate_auto_application(ledger_id: int, response: Response,
                                session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    row = auto_apply.regenerate_single_application(session, ledger_id)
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
