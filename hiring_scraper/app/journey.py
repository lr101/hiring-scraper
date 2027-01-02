from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, case, func, or_, select, text, true
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased, joinedload, lazyload, selectinload

from hiring_scraper.app import matching_budget, search_snapshots
from hiring_scraper.app.application_deduplication import index_vacancy_identities
from hiring_scraper.app.applications import (
    APPLIED_STATUSES, APPLICATION_STATUSES, ApplicationStatus, application_json,
    canonical_application_states, canonical_application_states_for_jobs,
)
from hiring_scraper.app.database import dialect_insert, get_session
from hiring_scraper.app.job_search import (
    profile_match_index_stale,
)
from hiring_scraper.app.models import (
    ApplicationMomentumEvent, Company, Job, JobAnalysisQueue, JobApplication, JobFeed, JobVacancyGroup,
    UserProfile, hold_profiles, utcnow,
)
from hiring_scraper.app.profiles import require_profile

router = APIRouter()
LOG = logging.getLogger(__name__)


class ApplicationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: ApplicationStatus
    action: Literal['stage', 'undo'] = 'stage'
APPLICATION_WEEKLY_GOAL = max(1, int(os.getenv("APPLICATION_WEEKLY_GOAL", "10")))
JOURNEY_SEARCH_MAX_LENGTH = 200
JOURNEY_SEARCH_MAX_TERMS = 8
JOURNEY_SEARCH_BATCH = 1000
PENDING_STATUSES = ('new', 'open', 'in_gots_hand')


def _deduplicate_pending_roles(session: Session, profile_ids, states):
    """Use Apply's role evidence for pending cards only, without merging vacancy groups."""
    from hiring_scraper.app import auto_apply
    from hiring_scraper.app.models import AutoApplication, AutoApplySendReceipt, ExternalApplication
    from hiring_scraper.auto_apply_sheet import company_keys, normalize_title, normalize_url, resolve_company_name

    pending = PENDING_STATUSES
    candidates = {(row.profile_id, row.job_id): row for row in states if row.status in pending}
    if not candidates:
        return states

    shared = set()
    sheet_urls = set()
    for row in session.execute(
        select(ExternalApplication.company_keys, ExternalApplication.title_key, ExternalApplication.url_key,
               ExternalApplication.matched_job_id, JobVacancyGroup.vacancy_group_id)
        .outerjoin(JobVacancyGroup, JobVacancyGroup.job_id == ExternalApplication.matched_job_id)
        .where(ExternalApplication.status.in_(auto_apply.APPLIED_SHEET_STATUSES))
        .execution_options(yield_per=500)
    ):
        shared.update(auto_apply.application_role_keys(row.company_keys, row.title_key, ()))
        if row.matched_job_id:
            shared.add(f'job:{row.matched_job_id}')
        if row.vacancy_group_id:
            shared.add(f'vg:{row.vacancy_group_id}')
        if row.url_key:
            sheet_urls.add(row.url_key)

    receipts = select(AutoApplySendReceipt.job_id, None, None).outerjoin(
        AutoApplication, AutoApplication.id == AutoApplySendReceipt.auto_application_id
    ).where(or_(AutoApplySendReceipt.auto_application_id.is_(None), AutoApplication.state == 'sent'))
    tracked = select(JobApplication.job_id, JobApplication.profile_id, JobApplication.status).where(
        JobApplication.profile_id.in_(profile_ids),
        JobApplication.status.in_((*pending, 'not_interested', *auto_apply.APPLIED_ROLE_STATUSES)),
    ).union_all(receipts).subquery()
    employer, source = aliased(Company), aliased(Company)
    unresolved = select(AutoApplication.profile_id, AutoApplication.job_id).where(
        AutoApplication.profile_id.in_(profile_ids), AutoApplication.mode == 'live',
        AutoApplication.state.in_(('sending', 'uncertain', 'needs_manual', 'awaiting_approval')),
    ).distinct().subquery()
    roles = select(
        tracked, unresolved.c.job_id.label('needs_attention'), Job.title, Job.url,
        Job.raw_metadata['apply_url'].as_string().label('apply_url'),
        Job.raw_metadata['company_name'].as_string().label('metadata_name'),
        employer.name.label('employer'), source.name.label('source'), source.category,
        JobVacancyGroup.vacancy_group_id,
    ).join_from(tracked, Job, Job.id == tracked.c.job_id).join(JobFeed, JobFeed.id == Job.feed_id).join(
        source, source.id == JobFeed.company_id
    ).outerjoin(employer, employer.id == Job.employer_company_id).outerjoin(
        JobVacancyGroup, JobVacancyGroup.job_id == Job.id
    )
    roles = roles.outerjoin(unresolved, and_(unresolved.c.job_id == tracked.c.job_id,
                                            unresolved.c.profile_id == tracked.c.profile_id))
    applied = {pid: set() for pid in profile_ids}
    dismissed = {pid: set() for pid in profile_ids}
    dismissed_copies = set()
    owners = {pid: {} for pid in profile_ids}
    parents = {}
    blocked = set()
    attention = set()

    def representative(pair):
        while parents[pair] != pair:
            parents[pair] = parents[parents[pair]]
            pair = parents[pair]
        return pair

    def priority(pair):
        row = candidates[pair]
        return (pair in attention, pair in blocked, row.status != 'new',
                pair in dismissed_copies, not row.auto_created,
                row.match_rank, row.discovered_rank, -row.id)

    roles = roles.order_by(tracked.c.status.in_(pending).nulls_first())
    for row in session.execute(roles.execution_options(yield_per=500)):
        name = resolve_company_name(row.employer, row.source, row.category, row.metadata_name)
        urls = (row.url, row.apply_url)
        dedicated = {key for url in urls if (key := auto_apply._dedicated_vacancy_url(url))}
        keys = auto_apply.application_role_keys(company_keys(name), normalize_title(row.title), dedicated)
        keys.add(f'job:{row.job_id}')
        if row.vacancy_group_id:
            keys.add(f'vg:{row.vacancy_group_id}')
        if row.profile_id is None:
            shared.update(keys)
        elif row.status == 'not_interested':
            dismissed[row.profile_id].update(keys)
        elif row.status not in pending:
            applied[row.profile_id].update(keys)
        else:
            pair = (row.profile_id, row.job_id)
            if pair not in candidates:
                continue
            if row.needs_attention:
                attention.add(pair)
            if (not keys.isdisjoint(shared) or not keys.isdisjoint(applied[row.profile_id])
                    or (sheet_urls and any(normalize_url(url) in sheet_urls for url in urls))):
                blocked.add(pair)
            if row.status == 'new' and not keys.isdisjoint(dismissed[row.profile_id]):
                dismissed_copies.add(pair)
            parents[pair] = pair
            if not dedicated:
                continue
            seen = owners[row.profile_id]
            roots = {representative(seen.setdefault(key, pair)) for key in keys}
            roots.add(pair)
            winner = max(roots, key=priority)
            for root in roots:
                parents[root] = winner

    winners = {pair for pair, parent in parents.items() if pair == parent}
    visible = attention | (winners - blocked - dismissed_copies)
    return [row for row in states if (row.profile_id, row.job_id) not in parents
            or (row.profile_id, row.job_id) in visible]


def journey_search_job_ids(session: Session, job_ids: set[int], search: str) -> set[int]:
    """Jobs whose title, employer, location or department contain every search word."""
    terms = list(dict.fromkeys(search.lower().split()))[:JOURNEY_SEARCH_MAX_TERMS]
    if not terms:
        return set(job_ids)
    employer, source = aliased(Company), aliased(Company)
    metadata = Job.raw_metadata
    haystack = func.concat_ws(
        ' ', Job.title, Job.location_text, Job.department, employer.name, source.name,
        metadata['company_name'].as_string(), metadata['hiring_organization']['name'].as_string(),
    )
    haystack = func.lower(haystack)
    matches = [haystack.contains(term, autoescape=True) for term in terms]
    ordered = sorted(job_ids)
    found: set[int] = set()
    for start in range(0, len(ordered), JOURNEY_SEARCH_BATCH):
        found.update(session.scalars(
            select(Job.id)
            .outerjoin(employer, employer.id == Job.employer_company_id)
            .outerjoin(JobFeed, JobFeed.id == Job.feed_id)
            .outerjoin(source, source.id == JobFeed.company_id)
            .where(Job.id.in_(ordered[start:start + JOURNEY_SEARCH_BATCH]), *matches)
        ))
    return found


def _application_momentum_json(session: Session) -> dict[str, int]:
    now = utcnow()
    week_start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    weekly_jobs: dict[datetime, set[Any]] = {}
    lifetime_jobs: set[Any] = set()
    logical_job_id = func.coalesce(JobVacancyGroup.vacancy_group_id, ApplicationMomentumEvent.job_id)
    events = session.execute(select(
        ApplicationMomentumEvent.event_type,
        logical_job_id,
        ApplicationMomentumEvent.sheet_row_key,
        ApplicationMomentumEvent.occurred_at,
        ApplicationMomentumEvent.is_legacy,
    ).select_from(ApplicationMomentumEvent)
        .outerjoin(JobVacancyGroup, JobVacancyGroup.job_id == ApplicationMomentumEvent.job_id)
        .where(ApplicationMomentumEvent.event_type.in_(('applied', 'interview', 'accepted')))
        .order_by(ApplicationMomentumEvent.occurred_at, ApplicationMomentumEvent.id)).all()
    counted_weekly_keys: set[Any] = set()
    seen_sheet_keys: dict[str, set[str]] = {'applied': set(), 'interview': set(), 'accepted': set()}
    distinct_keys: dict[str, set[Any]] = {'interview': set(), 'accepted': set()}
    for event_type, job_id, sheet_row_key, occurred_at, is_legacy in events:
        if sheet_row_key:
            seen_for_type = seen_sheet_keys[event_type]
            if sheet_row_key in seen_for_type:
                continue
            seen_for_type.add(sheet_row_key)
        entity_key: Any = ('job', int(job_id)) if job_id is not None else ('sheet', sheet_row_key)
        if entity_key == ('sheet', None):
            continue
        if event_type == 'applied':
            lifetime_jobs.add(entity_key)
            if is_legacy or entity_key in counted_weekly_keys:
                continue
            counted_weekly_keys.add(entity_key)
            occurred_at = occurred_at.replace(tzinfo=timezone.utc) if occurred_at.tzinfo is None else occurred_at.astimezone(timezone.utc)
            event_week = occurred_at.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=occurred_at.weekday())
            weekly_jobs.setdefault(event_week, set()).add(entity_key)
        else:
            distinct_keys[event_type].add(entity_key)

    weekly_goal = APPLICATION_WEEKLY_GOAL
    applied_this_week = len(weekly_jobs.get(week_start, set()))
    successful_weeks = 0
    streak_week = week_start
    if len(weekly_jobs.get(streak_week, set())) < weekly_goal:
        streak_week -= timedelta(days=7)
    while len(weekly_jobs.get(streak_week, set())) >= weekly_goal:
        successful_weeks += 1
        streak_week -= timedelta(days=7)

    return {
        'weekly_goal': weekly_goal,
        'applied_this_week': applied_this_week,
        'lifetime_applied': len(lifetime_jobs),
        'successful_weeks': successful_weeks,
        'interview_count': len(distinct_keys['interview']),
        'jobs_won': len(distinct_keys['accepted']),
    }


@router.get('/api/v1/application-momentum')
def get_application_momentum(session: Session = Depends(get_session)) -> dict[str, int]:
    return _application_momentum_json(session)


@router.put('/api/v1/profiles/{profile_id}/applications/{job_id}')
def set_job_application(profile_id: int, job_id: int, request: ApplicationRequest,
                        session: Session = Depends(get_session)) -> dict[str, Any]:
    if session.scalar(select(UserProfile.id).where(UserProfile.id == profile_id)) is None:
        raise HTTPException(status_code=404, detail='Profile not found')
    index_vacancy_identities(session, [job_id])
    session.commit()
    session.execute(text('SELECT pg_advisory_xact_lock(85793011, 12)'))
    job = session.scalar(
        select(Job)
        .where(Job.id == job_id)
        .options(joinedload(Job.vacancy_group))
        .with_for_update(of=Job, key_share=True)
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise HTTPException(status_code=404, detail='Job not found')
    if not hold_profiles(session, [profile_id]):
        raise HTTPException(status_code=404, detail='Profile not found')
    scope_job_ids: set[int] | None = None
    if job.vacancy_group_id is not None:
        scope_job_ids = set(session.scalars(
            select(JobVacancyGroup.job_id).where(JobVacancyGroup.vacancy_group_id == job.vacancy_group_id)
        ).all())
        scope_job_ids.add(job.id)
        states = canonical_application_states(session, [profile_id], job_ids=scope_job_ids)
        canonical_application = (
            next((state for state in states if state.job_id == job.id), None)
            or next((state for state in states if state.vacancy_group_id == job.vacancy_group_id), None)
        )
    else:
        canonical_application = canonical_application_states_for_jobs(session, profile_id, [job]).get(job.id)
    previous_status = canonical_application.status if canonical_application else None
    requested_status = request.status
    if (canonical_application is not None and canonical_application.job_id != job.id
            and request.status == 'new' and request.action != 'undo'
            and previous_status != 'new'):
        session.commit()
        return application_json(canonical_application)
    target_job_id = canonical_application.job_id if canonical_application else job.id
    if not job.is_active:
        if request.status == 'new' and previous_status in ('accepted', 'rejected', 'closed'):
            target_status = previous_status
        elif request.status in ('accepted', 'rejected'):
            target_status = request.status
        else:
            target_status = 'rejected' if request.status in APPLIED_STATUSES else 'closed'
        request = request.model_copy(update={'status': target_status})
    insert = dialect_insert(session)
    now = utcnow()
    statement = insert(JobApplication).values(profile_id=profile_id, job_id=target_job_id,
        status=request.status, previous_status=None, auto_created=False,
        created_at=now, updated_at=now).on_conflict_do_update(
            index_elements=['profile_id', 'job_id'], set_={
                'status': request.status,
                'auto_created': False,
                'previous_status': case((JobApplication.status != request.status, JobApplication.status),
                                        else_=JobApplication.previous_status),
                'updated_at': now,
            }).returning(
                JobApplication.profile_id, JobApplication.job_id, JobApplication.status,
                JobApplication.previous_status, JobApplication.created_at, JobApplication.updated_at,
            )
    saved_row = session.execute(statement).one()
    momentum_event_type = {
        'waiting_for_reply': 'applied',
        'automated_application': 'applied',
        'interview': 'interview',
        'accepted': 'accepted',
    }.get(requested_status)
    if request.action == 'stage' and momentum_event_type and previous_status != requested_status:
        already_counted = session.scalar(select(ApplicationMomentumEvent.id).where(
            ApplicationMomentumEvent.profile_id == profile_id,
            or_(ApplicationMomentumEvent.job_id == job.id,
                and_(job.vacancy_group_id is not None, ApplicationMomentumEvent.job_id.in_(
                    select(JobVacancyGroup.job_id).where(
                        JobVacancyGroup.vacancy_group_id == job.vacancy_group_id)))),
            ApplicationMomentumEvent.event_type == momentum_event_type,
        ).limit(1)) is not None
        if not already_counted:
            session.add(ApplicationMomentumEvent(
                profile_id=profile_id,
                job_id=target_job_id,
                event_type=momentum_event_type,
                occurred_at=now,
            ))
    from hiring_scraper.app.analysis_gate import DISMISSED_APPLICATION_STATUSES, enqueue_priority_if_needed
    if request.status not in DISMISSED_APPLICATION_STATUSES:
        target_active = (job.is_active if target_job_id == job.id
                         else bool(session.scalar(select(Job.is_active).where(Job.id == target_job_id))))
        enqueue_priority_if_needed(session, target_job_id, is_active=target_active)
    session.commit()
    if request.status != 'new':
        _retire_auto_apply_rows(session, target_job_id, scope_job_ids=scope_job_ids)
    return application_json(saved_row)


def _retire_auto_apply_rows(session: Session, job_id: int, *, scope_job_ids: set[int] | None = None) -> None:
    """Drop the job from the auto-apply queue now; the worker sweep retries if this fails."""
    from hiring_scraper.app import auto_apply
    try:
        if scope_job_ids is not None:
            auto_apply.retire_superseded_rows(session, job_ids=scope_job_ids)
        else:
            auto_apply.retire_superseded_for_job(session, job_id)
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        LOG.warning('Could not retire auto-apply rows for job %s; the worker sweep will retry', job_id,
                    exc_info=True)


@router.post('/api/v1/profiles/{profile_id}/applications/{job_id}/start')
def start_job_application(profile_id: int, job_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    """Start application from Journey: move an untracked job to In progress so auto-apply leaves it alone."""
    require_profile(profile_id, session)
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail='Job not found')
    canonical = canonical_application_states_for_jobs(session, profile_id, [job]).get(job.id)
    if canonical is not None and canonical.status != 'new':
        session.rollback()
        _retire_auto_apply_rows(session, canonical.job_id)
        return application_json(canonical)
    session.rollback()
    if not job.is_active:
        return (application_json(canonical) if canonical is not None
                else {'profile_id': profile_id, 'job_id': job_id, 'status': None})
    return set_job_application(profile_id, job_id, ApplicationRequest(status='open'), session)


@router.get('/api/v1/profiles/{profile_id}/applications')
def list_job_applications(profile_id: int,
                          status: ApplicationStatus | None = None,
                          offset: Annotated[int, Query(ge=0)] = 0,
                          limit: Annotated[int, Query(ge=1, le=100)] = 40,
                          session: Session = Depends(get_session)) -> dict[str, Any]:
    require_profile(profile_id, session)
    canonical_states = canonical_application_states(session, [profile_id])
    counts = dict.fromkeys(APPLICATION_STATUSES, 0)
    for application in canonical_states:
        counts[application.status] += 1
    applications = sorted((application for application in canonical_states
                           if status is None or application.status == status),
                          key=lambda row: (row.updated_rank, row.id), reverse=True)[offset:offset + limit]
    jobs = session.scalars(select(Job).where(Job.id.in_({row.job_id for row in applications})).options(
        joinedload(Job.feed).joinedload(JobFeed.company), joinedload(Job.employer_company),
        selectinload(Job.locations), lazyload(Job.vacancy_group))).unique().all() if applications else []
    jobs_by_id = {job.id: job for job in jobs}
    items = []
    for application in applications:
        item = search_snapshots.job_json(jobs_by_id[application.job_id])
        item['application'] = application_json(application)
        items.append(item)
    return {'profile_id': profile_id, 'items': items, 'counts': counts,
            'total': counts[status] if status is not None else sum(counts.values()),
            'offset': offset, 'limit': limit}


def _analysis_backlog(session, profile_ids) -> int:
    from sqlalchemy import union
    from hiring_scraper.app.analysis_gate import eligible_analysis_queue_statement
    from hiring_scraper.app.models import MatchEvidenceQueue
    now = utcnow()
    eligible = eligible_analysis_queue_statement(due_before=now).subquery()
    analysis = select(eligible.c.job_id)
    evidence = (select(MatchEvidenceQueue.job_id).join(Job, Job.id == MatchEvidenceQueue.job_id)
                .where(Job.is_active.is_(True), MatchEvidenceQueue.profile_id.in_(list(profile_ids)),
                       or_(MatchEvidenceQueue.retry_at.is_(None), MatchEvidenceQueue.retry_at <= now)))
    waiting = union(analysis, evidence).subquery()
    return int(session.scalar(select(func.count()).select_from(waiting)) or 0)


def analysis_progress(session, profile_ids) -> dict[str, Any]:
    from sqlalchemy import exists
    from hiring_scraper.app.analysis_gate import (
        eligible_analysis_queue_statement, fresh_job_clause, max_age_days, min_similarity, user_intent_job_exists,
    )
    from hiring_scraper.app.match_documents import USABLE_ANALYSIS_STATUSES
    from hiring_scraper.app.models import JobAnalysis, MatchEvidence, MatchEvidenceQueue
    now = utcnow()
    hour_ago = now - timedelta(hours=1)
    active = Job.is_active.is_(True)
    max_days = max_age_days()
    min_sim = min_similarity()
    eligible = (eligible_analysis_queue_statement(max_days=max_days, min_sim=min_sim)
                .cte('eligible_analysis_queue').prefix_with('MATERIALIZED'))

    total_active = int(session.scalar(select(func.count()).select_from(Job).where(active)) or 0)
    analysed_subq = (
        select(
            func.count().filter(JobAnalysis.status.in_(USABLE_ANALYSIS_STATUSES), eligible.c.job_id.is_(None)).label('done_count'),
            func.count().filter(JobAnalysis.status == 'failed', eligible.c.job_id.is_(None)).label('failed_count'),
            func.count().filter(JobAnalysis.analysed_at >= hour_ago,
                                JobAnalysis.status.in_(USABLE_ANALYSIS_STATUSES)).label('last_hour_count'),
            func.count().filter(JobAnalysis.analysed_at >= now - timedelta(days=1),
                                JobAnalysis.status.in_(USABLE_ANALYSIS_STATUSES)).label('last_day_count'),
        )
        .select_from(JobAnalysis)
        .join(Job, Job.id == JobAnalysis.job_id)
        .outerjoin(eligible, eligible.c.job_id == JobAnalysis.job_id)
        .where(active)
        .subquery('analysed_counts')
    )
    waiting_subq = (
        select(
            func.count().filter(or_(eligible.c.retry_at.is_(None), eligible.c.retry_at <= now)).label('queued_count'),
            func.count().filter(eligible.c.retry_at > now).label('retrying_count'),
        )
        .select_from(eligible)
        .subquery('waiting_counts')
    )
    done_count, failed_count, last_hour_count, last_day_count, queued_count, retrying_count = (
        int(value or 0) for value in session.execute(
            select(
                analysed_subq.c.done_count, analysed_subq.c.failed_count,
                analysed_subq.c.last_hour_count, analysed_subq.c.last_day_count,
                waiting_subq.c.queued_count, waiting_subq.c.retrying_count,
            ).select_from(analysed_subq.join(waiting_subq, true()))
        ).one()
    )
    has_analysis = exists().where(JobAnalysis.job_id == JobAnalysisQueue.job_id)
    awaiting_prerank = and_(
        JobAnalysisQueue.priority.is_(False),
        ~user_intent_job_exists(JobAnalysisQueue.job_id),
        ~has_analysis,
        fresh_job_clause(max_days=max_days),
        JobAnalysisQueue.similarity.is_(None),
    )
    awaiting_count = int(session.scalar(
        select(func.count()).select_from(JobAnalysisQueue).join(Job, Job.id == JobAnalysisQueue.job_id)
        .where(active, awaiting_prerank)) or 0)
    skipped_count = max(0, total_active - done_count - failed_count - queued_count - retrying_count - awaiting_count)
    postings = {
        'done': done_count,
        'queued': queued_count,
        'retrying': retrying_count,
        'failed': failed_count,
        'skipped': skipped_count,
        'awaiting_prerank': awaiting_count,
        'last_hour': last_hour_count,
        'last_day': last_day_count,
        'out_of_reach': max(0, queued_count - last_day_count * max_days) if last_day_count else 0,
    }

    ids = list(profile_ids)
    pair_queued = exists().where(MatchEvidenceQueue.profile_id == MatchEvidence.profile_id,
                                 MatchEvidenceQueue.job_id == MatchEvidence.job_id)
    scored = session.execute(
        select(func.count().filter(~pair_queued), func.count().filter(MatchEvidence.computed_at >= hour_ago))
        .select_from(MatchEvidence).join(Job, Job.id == MatchEvidence.job_id)
        .where(active, MatchEvidence.profile_id.in_(ids))).one()
    pending = session.execute(
        select(func.count().filter(or_(MatchEvidenceQueue.retry_at.is_(None), MatchEvidenceQueue.retry_at <= now)),
               func.count().filter(MatchEvidenceQueue.retry_at > now),
               func.min(MatchEvidenceQueue.queued_at))
        .select_from(MatchEvidenceQueue).join(Job, Job.id == MatchEvidenceQueue.job_id)
        .where(active, MatchEvidenceQueue.profile_id.in_(ids))).one()
    matches = {'done': int(scored[0]), 'queued': int(pending[0]), 'retrying': int(pending[1]),
               'last_hour': int(scored[1])}
    return {'profile_ids': ids, 'postings': postings, 'matches': matches, 'checked_at': now.isoformat(),
            'worker': matching_budget.health(now),
            'oldest_match_at': pending[2].isoformat() if pending[2] else None}


@router.get('/api/v1/analysis-progress')
def get_analysis_progress(profile_ids: str = Query(..., max_length=1200),
                          session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        selected_ids = list(dict.fromkeys(int(value) for value in profile_ids.split(',') if value))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='profile_ids must be a comma-separated list of IDs') from error
    if not selected_ids or len(selected_ids) > 100 or any(value < 1 for value in selected_ids):
        raise HTTPException(status_code=422, detail='Select between 1 and 100 valid profiles')
    for value in selected_ids:
        require_profile(value, session)
    return analysis_progress(session, selected_ids)


@router.get('/api/v1/applications')
def list_applications(profile_ids: str = Query(..., max_length=1200),
                      statuses: str | None = Query(None, max_length=160),
                      q: Annotated[str | None, Query(max_length=JOURNEY_SEARCH_MAX_LENGTH)] = None,
                      needs_you: bool = False,
                      sort: Literal['match', 'posted', 'discovered'] = 'match',
                      offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=100)] = 40,
                      session: Session = Depends(get_session)) -> dict[str, Any]:
    try:
        selected_ids = list(dict.fromkeys(int(value) for value in profile_ids.split(',') if value))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='profile_ids must be a comma-separated list of IDs') from error
    if not selected_ids or len(selected_ids) > 100 or any(value < 1 for value in selected_ids):
        raise HTTPException(status_code=422, detail='Select between 1 and 100 valid profiles')
    profiles = [require_profile(value, session) for value in selected_ids]
    selected_statuses: list[str] = []
    if statuses and statuses != 'all':
        selected_statuses = list(dict.fromkeys(value for value in statuses.split(',') if value))
        if not selected_statuses or any(value not in APPLICATION_STATUSES for value in selected_statuses):
            raise HTTPException(status_code=422, detail='statuses contains an unknown application state')

    from hiring_scraper.app.models import MatchDirtyJob
    matching_pending = (any(profile_match_index_stale(profile) for profile in profiles)
                        or session.scalar(select(MatchDirtyJob.job_id).limit(1)) is not None)

    canonical_states = canonical_application_states(session, selected_ids)
    canonical_states = _deduplicate_pending_roles(session, selected_ids, canonical_states)
    search = ' '.join((q or '').split())
    if search:
        found = journey_search_job_ids(session, {row.job_id for row in canonical_states}, search)
        canonical_states = [row for row in canonical_states if row.job_id in found]
    counts = dict.fromkeys(APPLICATION_STATUSES, 0)
    for application in canonical_states:
        counts[application.status] += 1
    applications = [application for application in canonical_states
                    if not selected_statuses or application.status in selected_statuses]
    from hiring_scraper.app import journey_context
    needing_you = journey_context.pairs_needing_you(session, (
        (row.profile_id, row.job_id) for row in canonical_states if row.status in PENDING_STATUSES))
    if needs_you:
        applications = [row for row in applications if (row.profile_id, row.job_id) in needing_you]
    total = len(applications)
    order = {
        'posted': lambda row: (row.posted_rank, row.match_rank, row.discovered_rank, row.id),
        'discovered': lambda row: (row.discovered_rank, row.match_rank, row.posted_rank, row.id),
        'match': lambda row: (row.match_rank, row.discovered_rank, row.posted_rank, row.id),
    }[sort]
    applications = sorted(applications, key=order, reverse=True)[offset:offset + limit]
    jobs = session.scalars(select(Job).where(Job.id.in_({row.job_id for row in applications})).options(
        joinedload(Job.feed).joinedload(JobFeed.company), joinedload(Job.employer_company),
        selectinload(Job.locations), lazyload(Job.vacancy_group))).unique().all() if applications else []
    jobs_by_id = {job.id: job for job in jobs}
    profiles_by_id = {profile.id: profile for profile in profiles}
    from hiring_scraper.app.job_search import _profile_index_version
    from hiring_scraper.app.match_compute import (
        load_stored_match_snapshots,
        select_journey_card,
        snapshot_explanation_is_current,
    )
    displayed_pairs = [(row.profile_id, row.job_id) for row in applications]
    snapshots = load_stored_match_snapshots(session, displayed_pairs) if displayed_pairs else {}
    expected_versions = {profile.id: _profile_index_version(profile) for profile in profiles}
    cards: dict[tuple[int, int], dict[str, Any]] = {}
    fallback_pairs: list[tuple[int, int]] = []
    for application in applications:
        pair = (application.profile_id, application.job_id)
        job = jobs_by_id[application.job_id]
        profile = profiles_by_id[application.profile_id]
        snapshot = snapshots.get(pair)
        is_current = snapshot_explanation_is_current(
            snapshot,
            job,
            profile,
            expected_profile_index_version=expected_versions[application.profile_id],
        )
        mode, card = select_journey_card(
            snapshot.match if snapshot is not None else None,
            ranked_score=application.match_rank,
            is_current=is_current,
        )
        if mode == 'refreshing':
            matching_pending = True
            cards[pair] = card
        elif mode == 'stored':
            cards[pair] = card
        else:
            fallback_pairs.append(pair)
    ranks = {(row.profile_id, row.job_id): row.match_rank for row in applications}
    fallback_pairs_ranked = [pair for pair in fallback_pairs if ranks[pair] >= 0]
    for pair in fallback_pairs:
        if ranks[pair] < 0:
            cards[pair] = None
    fallback_pairs = fallback_pairs_ranked
    for pair in fallback_pairs:
        matching_pending = True
        card = {'score': ranks[pair], 'refreshing': True}
        stored = getattr(snapshots.get(pair), 'match', None)
        explanation = getattr(stored, 'explanation', None)
        if isinstance(explanation, dict) and explanation.get('matched_skills'):
            card['matched_skills'] = explanation['matched_skills']
        cards[pair] = card
    page_jobs = [jobs_by_id[row.job_id] for row in applications]
    with journey_context.page_context(session, [job.id for job in page_jobs]):
        documents = journey_context.document_status(session, displayed_pairs, jobs=jobs_by_id)
        auto_applications = journey_context.auto_apply_summary(session, displayed_pairs)
        emails = journey_context.email_summary(session, [job.id for job in page_jobs])
        history = journey_context.employer_history(session, selected_ids, page_jobs)
        reasons = journey_context.stage_reasons(session, applications, jobs=jobs_by_id, auto_applications=auto_applications)
    items = []
    for application in applications:
        job = jobs_by_id[application.job_id]
        pair = (application.profile_id, application.job_id)
        item = search_snapshots.job_json(job)
        item.pop('raw_metadata', None)
        item['application'] = application_json(application)
        item['profile_id'] = application.profile_id
        item['profile_name'] = profiles_by_id[application.profile_id].name
        item['profile_match'] = cards[pair]
        item['documents'] = documents[pair]
        item['auto_application'] = auto_applications[pair]
        item['emails'] = emails[job.id]
        item['employer_history'] = history[job.id]
        item['stage_reason'] = reasons[pair]
        items.append(item)
    analysis_backlog = _analysis_backlog(session, selected_ids)
    from hiring_scraper.app.application_documents_v2 import _UNSET as DOC_CV_UNSET, stale_journey_summary
    stale_documents = {'stale_count': 0, 'in_progress_count': 0, 'hand_edited_count': 0}
    for profile_id in selected_ids:
        profile_obj = profiles_by_id[profile_id]
        cv_arg = getattr(profile_obj, 'cv', DOC_CV_UNSET) if hasattr(profile_obj, 'cv') else DOC_CV_UNSET
        part = stale_journey_summary(session, profile_id, canonical_states=canonical_states, cv=cv_arg)
        stale_documents['stale_count'] += part['stale_count']
        stale_documents['in_progress_count'] += part['in_progress_count']
        stale_documents['hand_edited_count'] += part['hand_edited_count']
    return {'profile_ids': selected_ids, 'items': items, 'counts': counts,
            'needs_you_count': len(needing_you), 'total': total,
            'offset': offset, 'limit': limit, 'sort': sort, 'q': search, 'matching_pending': matching_pending,
            'analysis_backlog': analysis_backlog, 'stale_documents': stale_documents}
