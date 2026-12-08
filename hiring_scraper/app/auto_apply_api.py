"""HTTP API for auto-apply settings, manual-application sheet imports, and send ledger."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app import auto_apply, auto_apply_inbox
from hiring_scraper.app.database import SessionLocal, get_session
from hiring_scraper.app.models import (
    ApplicationEmail,
    AutoApplication,
    AutoApplySettings,
    ExternalApplication,
    Job,
    JobFeed,
    UserProfile,
    utcnow,
)
from hiring_scraper.auto_apply_sheet import sheet_csv_url

router = APIRouter(prefix='/api/v1/auto-apply', tags=['Auto-apply'])

Channel = Literal['email', 'form']
AutoApplyMode = Literal['dry_run', 'live']
LedgerState = Literal[
    'queued', 'preparing', 'ready', 'sending', 'sent',
    'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain',
]
ExternalStatus = Literal['planned', 'applied', 'interview', 'rejected', 'accepted', 'closed']
EmailKind = Literal[
    'acknowledgement', 'rejection', 'interview', 'offer', 'request',
    'bounce', 'delivery_delay', 'unparseable', 'too_large', 'size_unknown', 'other',
]
UserEmailKind = Literal[
    'acknowledgement', 'rejection', 'interview', 'offer', 'request',
    'bounce', 'delivery_delay', 'other',
]
InboxFilter = Literal['all', 'needs_review', 'unmatched', 'action_needed']


class AutoApplySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool | None = None
    mode: AutoApplyMode | None = None
    min_score: int | None = Field(default=None, ge=0, le=100)
    manual_score: int | None = Field(default=None, ge=0, le=100)
    daily_limit: int | None = Field(default=None, ge=1, le=100)
    channels: list[Channel] | None = None
    sheet_url: str | None = Field(default=None, max_length=2000)
    sheet_interval_minutes: int | None = Field(default=None, ge=5, le=1440)
    inbox_enabled: bool | None = None


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    resolution: Literal['sent', 'skipped']
    reason: str | None = Field(default=None, max_length=500)
    confirm_not_sent: bool = False


class InboxApplicationRef(BaseModel):
    model_config = ConfigDict(extra='forbid')

    auto_application_id: int | None = None
    job_id: int | None = None
    external_application_id: int | None = None

    @model_validator(mode='after')
    def _exactly_one_target(self) -> InboxApplicationRef:
        count = sum(
            v is not None
            for v in (self.auto_application_id, self.job_id, self.external_application_id)
        )
        if count != 1:
            raise ValueError('Specify exactly one of auto_application_id, job_id, or external_application_id.')
        return self


class InboxEmailUpdateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: UserEmailKind | None = None
    application: InboxApplicationRef | None = None
    ignore: bool | None = None
    undo: bool | None = None
    confirm: bool = False


def _status_payload(session: Session) -> dict[str, Any]:
    settings = session.get(AutoApplySettings, 1)
    profile_id = session.scalar(select(UserProfile.id).order_by(UserProfile.id).limit(1))
    return {
        'settings': auto_apply.settings_json(settings),
        'live_allowed': auto_apply.live_mode_allowed(),
        'live_forms_allowed': auto_apply.live_forms_allowed(),
        'smtp': auto_apply.smtp_status(),
        'inbox': auto_apply_inbox.inbox_status_json(session),
        'sheet': auto_apply.sheet_status_json(settings),
        'counts': auto_apply.ledger_counts(session, profile_id, settings),
    }


@router.get('')
def get_auto_apply(response: Response, session: Session = Depends(get_session)) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return _status_payload(session)


@router.put('')
def update_auto_apply(
    payload: AutoApplySettingsUpdate,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    auto_apply.acquire_authorise_lock(session)
    row = auto_apply.get_or_create_settings(session, for_update=True)
    fields = payload.model_fields_set

    next_min = payload.min_score if 'min_score' in fields and payload.min_score is not None else row.min_score
    next_manual = payload.manual_score if 'manual_score' in fields and payload.manual_score is not None else row.manual_score
    if next_min > next_manual:
        raise HTTPException(422, 'min_score must be less than or equal to manual_score.')

    if 'sheet_url' in fields:
        cleaned = (payload.sheet_url or '').strip() or None
        if cleaned is not None:
            try:
                sheet_csv_url(cleaned)
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
        if cleaned != row.sheet_url:
            row.sheet_url = cleaned
            row.sheet_last_error = None

    if 'enabled' in fields and payload.enabled is not None:
        row.enabled = payload.enabled
    if 'mode' in fields and payload.mode is not None:
        if payload.mode == 'live' and not auto_apply.live_mode_allowed():
            raise HTTPException(409, 'Live mode requires RADIUS_AUTO_APPLY_LIVE=1 on the server.')
        row.mode = payload.mode
    planning_before = (int(row.min_score), int(row.manual_score), list(row.channels or []))
    if 'min_score' in fields and payload.min_score is not None:
        row.min_score = payload.min_score
    if 'manual_score' in fields and payload.manual_score is not None:
        row.manual_score = payload.manual_score
    if 'daily_limit' in fields and payload.daily_limit is not None:
        row.daily_limit = payload.daily_limit
    if 'channels' in fields and payload.channels is not None:
        row.channels = list(dict.fromkeys(payload.channels))
    if 'sheet_interval_minutes' in fields and payload.sheet_interval_minutes is not None:
        row.sheet_interval_minutes = payload.sheet_interval_minutes
    if 'inbox_enabled' in fields and payload.inbox_enabled is not None:
        row.inbox_enabled = payload.inbox_enabled
    # Round 5 (4.1): skipped and dry_run_done rows planned under other planning settings are reconsidered.
    if (int(row.min_score), int(row.manual_score), list(row.channels or [])) != planning_before:
        row.settings_version = int(row.settings_version or 1) + 1

    row.updated_at = utcnow()
    session.commit()
    return _status_payload(session)


@router.post('/sheet/import')
def trigger_sheet_import(session: Session = Depends(get_session)) -> dict[str, Any]:
    settings = session.get(AutoApplySettings, 1)
    sheet_url = settings.sheet_url if settings is not None else None
    if not sheet_url:
        raise HTTPException(422, 'Save a Google Sheets link first before importing.')
    # Release the request session before outbound HTTP fetch.
    session.rollback()
    try:
        return auto_apply.import_sheet_now(session_factory=SessionLocal, sheet_url=sheet_url)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except RuntimeError as error:
        raise HTTPException(502, str(error)) from None


@router.get('/applications')
def list_auto_applications(
    response: Response,
    state: LedgerState | None = None,
    mode: AutoApplyMode | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    filters = []
    if state is not None:
        filters.append(AutoApplication.state == state)
    if mode is not None:
        filters.append(AutoApplication.mode == mode)

    total = int(session.scalar(select(func.count()).select_from(AutoApplication).where(*filters)) or 0)
    rows = session.execute(
        select(AutoApplication, AutoApplication.screenshot.is_not(None))
        .where(*filters)
        .options(
            joinedload(AutoApplication.job).joinedload(Job.employer_company),
            joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
        .order_by(AutoApplication.created_at.desc(), AutoApplication.id.desc())
        .offset(offset)
        .limit(limit)
    ).unique().all()
    by_auto, by_job = auto_apply_inbox.timeline_emails_for_applications(
        session,
        auto_application_ids=[row.id for row, _ in rows],
        job_ids=[row.job_id for row, _ in rows if row.job_id is not None],
    )
    items = []
    for row, has_shot in rows:
        item = auto_apply.auto_application_json(row, has_screenshot=bool(has_shot))
        seen_ids: set[int] = set()
        timeline = []
        for entry in [*(by_auto.get(row.id) or ()), *(by_job.get(row.job_id) or () if row.job_id is not None else ())]:
            if entry['id'] not in seen_ids:
                seen_ids.add(entry['id'])
                timeline.append(entry)
        timeline.sort(key=lambda e: (e['received_at'], e['id']))
        item['emails'] = timeline
        items.append(item)
    return {'items': items, 'total': total, 'offset': offset, 'limit': limit}


@router.get('/applications/{ledger_id}/screenshot')
def get_auto_application_screenshot(ledger_id: int, session: Session = Depends(get_session)) -> Response:
    data = session.scalar(select(AutoApplication.screenshot).where(AutoApplication.id == ledger_id))
    if not data:
        raise HTTPException(404, 'No screenshot is available for this application.')
    return Response(content=bytes(data), media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


@router.post('/applications/{ledger_id}/resolve')
def resolve_auto_application(
    ledger_id: int,
    payload: ResolveRequest,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    row = auto_apply.resolve_auto_application(
        session,
        ledger_id,
        resolution=payload.resolution,
        reason=payload.reason,
        confirm_not_sent=payload.confirm_not_sent,
    )
    session.commit()
    loaded = session.execute(
        select(AutoApplication, AutoApplication.screenshot.is_not(None))
        .where(AutoApplication.id == row.id)
        .options(
            joinedload(AutoApplication.job).joinedload(Job.employer_company),
            joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().one()
    return auto_apply.auto_application_json(loaded[0], has_screenshot=bool(loaded[1]))


@router.get('/external')
def list_external_applications(
    response: Response,
    status: ExternalStatus | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    filters = []
    if status is not None:
        filters.append(ExternalApplication.status == status)
    total = int(session.scalar(select(func.count()).select_from(ExternalApplication).where(*filters)) or 0)
    rows = session.scalars(
        select(ExternalApplication)
        .where(*filters)
        .order_by(ExternalApplication.event_date.desc().nullslast(), ExternalApplication.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    suggestions = auto_apply_inbox.sheet_suggestions_for_external(session, [row.id for row in rows])
    items = []
    for row in rows:
        item = auto_apply.external_application_json(row)
        item['inbox_suggestion'] = suggestions.get(row.id)
        items.append(item)
    return {
        'items': items,
        'total': total,
        'offset': offset,
        'limit': limit,
    }


@router.get('/inbox')
def list_inbox(
    response: Response,
    filter: InboxFilter = 'all',
    kind: EmailKind | None = None,
    include_ignored: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return auto_apply_inbox.list_inbox_emails(
        session,
        filter_name=filter,
        kind=kind,
        include_ignored=include_ignored,
        offset=offset,
        limit=limit,
    )


@router.get('/inbox/targets')
def list_inbox_targets(
    response: Response,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return {'items': auto_apply_inbox.list_assignable_targets(session, limit=limit)}


@router.post('/inbox/{email_id}')
def update_inbox_email(
    email_id: int,
    payload: InboxEmailUpdateRequest,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    fields = payload.model_fields_set
    app_ref = payload.application.model_dump() if 'application' in fields and payload.application is not None else None
    row = auto_apply_inbox.update_inbox_email(
        session,
        email_id,
        kind=payload.kind if 'kind' in fields else None,
        application=app_ref,
        ignore=payload.ignore if 'ignore' in fields else None,
        undo=payload.undo if 'undo' in fields else None,
        confirm=bool(payload.confirm),
    )
    session.commit()
    loaded = session.scalars(
        select(ApplicationEmail)
        .where(ApplicationEmail.id == row.id)
        .options(
            joinedload(ApplicationEmail.job).joinedload(Job.employer_company),
            joinedload(ApplicationEmail.job).joinedload(Job.feed).joinedload(JobFeed.company),
            joinedload(ApplicationEmail.external_application),
            joinedload(ApplicationEmail.auto_application),
        )
    ).unique().one()
    profile_id = session.scalar(select(UserProfile.id).order_by(UserProfile.id).limit(1))
    stage_map = auto_apply_inbox._application_stage_map(
        session, profile_id, {loaded.job_id} if loaded.job_id is not None else set(),
    )
    return auto_apply_inbox.application_email_json(
        loaded, stage_by_job=stage_map, preview=auto_apply_inbox.effect_preview(session, loaded),
    )


class InboxEffectPreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: UserEmailKind | None = None
    application: InboxApplicationRef | None = None


@router.post('/inbox/{email_id}/preview')
def preview_inbox_email(
    email_id: int,
    payload: InboxEffectPreviewRequest,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """E3: What a classification or assignment would do, for the confirmation prompt. Never mutates."""
    response.headers['Cache-Control'] = 'no-store'
    row = session.get(ApplicationEmail, email_id)
    if row is None:
        raise HTTPException(404, 'Inbox email not found.')
    app_ref = payload.application.model_dump() if payload.application is not None else None
    return {'effect_preview': auto_apply_inbox.effect_preview(session, row, kind=payload.kind, application=app_ref)}
