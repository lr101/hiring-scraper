"""Per-row context for Journey: document status, matched emails and employer history.

All helpers are read-only and take a bounded page of rows (the Journey page size or one job).
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, case, func, select, tuple_
from sqlalchemy.orm import Session, aliased

from hiring_scraper.app.application_preparation_queue import ACTIVE as ACTIVE_TASK_STATES
from hiring_scraper.app.applications import AUTO_APPLY_NEEDS_YOU
from hiring_scraper.app.models import (
    ApplicationDocument, ApplicationEmail, ApplicationMomentumEvent, ApplicationPreparationTask, AutoApplication,
    Company, Job, JobFeed, JobVacancyGroup,
)
from hiring_scraper.app.search_snapshots import job_employer_name

MAX_PAGE_ROWS = 200
MAX_JOB_EMAILS = 50
MAX_APPLIED_HISTORY = 5000

_ACTIVE_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar('journey_page_context', default=None)


@contextmanager
def page_context(session: Session, job_ids: Iterable[int], *,
                 group_members: dict[int, set[int]] | None = None):
    """Share vacancy-group memberships and loaded email rows across context helpers in one request."""
    scoped = _bounded(job_ids)
    token = _ACTIVE_CONTEXT.set({
        'session_id': id(session),
        'job_ids': set(scoped),
        'group_members': group_members,
        'email_rows': None,
    })
    try:
        yield
    finally:
        _ACTIVE_CONTEXT.reset(token)


def _ctx_for(session: Session) -> dict[str, Any] | None:
    ctx = _ACTIVE_CONTEXT.get()
    return ctx if ctx is not None and ctx['session_id'] == id(session) else None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value is not None else None


def employer_key(job: Job) -> str:
    return ' '.join(job_employer_name(job).casefold().split())


def _employer_key_from_name(name: str | None) -> str:
    return ' '.join((name or '').casefold().split())


def _bounded(rows: Iterable, limit: int = MAX_PAGE_ROWS) -> list:
    rows = list({row if isinstance(row, (int, str, tuple)) else id(row): row for row in rows}.values())
    if len(rows) > limit:
        raise ValueError(f'Journey context accepts at most {limit} rows per call')
    return rows


def _pair_filter(model, pairs: list[tuple[int, int]]):
    profile_ids = {profile_id for profile_id, _ in pairs}
    if len(profile_ids) == 1:
        pid = next(iter(profile_ids))
        job_ids = [job_id for _, job_id in pairs]
        if len(job_ids) == 1:
            return and_(model.profile_id == pid, model.job_id == job_ids[0])
        return and_(model.profile_id == pid, model.job_id.in_(job_ids))
    return tuple_(model.profile_id, model.job_id).in_(pairs)


def _group_members(session: Session, job_ids: list[int]) -> dict[int, set[int]]:
    """Map each job to every job id in its vacancy group (itself included)."""
    members = {job_id: {job_id} for job_id in job_ids}
    if not job_ids:
        return members
    ctx = _ctx_for(session)
    if ctx is not None and set(job_ids).issubset(ctx['job_ids']):
        if ctx['group_members'] is None:
            ctx['group_members'] = _fetch_group_members(session, sorted(ctx['job_ids']))
        cached = ctx['group_members']
        return {job_id: set(cached.get(job_id, {job_id})) for job_id in job_ids}
    return _fetch_group_members(session, job_ids)


def _fetch_group_members(session: Session, job_ids: list[int]) -> dict[int, set[int]]:
    members = {job_id: {job_id} for job_id in job_ids}
    if not job_ids:
        return members
    own_group, twin_group = aliased(JobVacancyGroup), aliased(JobVacancyGroup)
    pred = own_group.job_id == job_ids[0] if len(job_ids) == 1 else own_group.job_id.in_(job_ids)
    for job_id, twin_id in session.execute(
        select(own_group.job_id, twin_group.job_id)
        .join(twin_group, twin_group.vacancy_group_id == own_group.vacancy_group_id)
        .where(pred)
    ):
        members[job_id].add(twin_id)
    return members


def document_status(session: Session, pairs: Iterable[tuple[int, int]], *,
                    jobs: dict[int, Job] | None = None) -> dict[tuple[int, int], dict[str, Any]]:
    """Summarise CV/letter preparation per (profile_id, job_id).

    ``state`` is one of ``none``, ``generating``, ``failed``, ``partial`` (only one document),
    ``outdated`` (the profile or posting changed since generation) or ``ready``. ``versions`` holds the
    latest version of each document (for its PDF) and ``language`` the language to prepare in: the
    existing documents' language, else the posting's detected language when ``jobs`` is given.
    """
    pairs = _bounded(pairs)
    result: dict[tuple[int, int], dict[str, Any]] = {
        pair: {'state': 'none', 'cv': False, 'letter': False, 'hand_edited': False, 'updated_at': None,
               'versions': {}, 'language': None}
        for pair in pairs}
    if not pairs:
        return result
    latest = session.execute(
        select(ApplicationDocument.profile_id, ApplicationDocument.job_id, ApplicationDocument.kind,
               ApplicationDocument.origin, ApplicationDocument.stale_inputs, ApplicationDocument.created_at,
               ApplicationDocument.version, ApplicationDocument.language)
        .distinct(ApplicationDocument.profile_id, ApplicationDocument.job_id, ApplicationDocument.kind)
        .where(_pair_filter(ApplicationDocument, pairs))
        .order_by(ApplicationDocument.profile_id, ApplicationDocument.job_id, ApplicationDocument.kind,
                  ApplicationDocument.version.desc())).all()
    stale: set[tuple[int, int]] = set()
    for profile_id, job_id, kind, origin, stale_inputs, created_at, version, language in latest:
        row = result[(profile_id, job_id)]
        if kind in ('cv', 'letter'):
            row[kind] = True
            row['versions'][kind] = version
            row['language'] = row['language'] or language
        row['hand_edited'] = row['hand_edited'] or origin != 'ai'
        created = _aware(created_at)
        if row['updated_at'] is None or created > row['updated_at']:
            row['updated_at'] = created
        if stale_inputs:
            stale.add((profile_id, job_id))
    tasks = session.execute(
        select(ApplicationPreparationTask.profile_id, ApplicationPreparationTask.job_id,
               ApplicationPreparationTask.state, ApplicationPreparationTask.updated_at,
               ApplicationPreparationTask.record)
        .where(_pair_filter(ApplicationPreparationTask, pairs))).all()
    task_by_pair = {(profile_id, job_id): (state, _aware(updated_at), record or {})
                    for profile_id, job_id, state, updated_at, record in tasks}
    for pair, row in result.items():
        task = task_by_pair.get(pair)
        has_documents = row['cv'] or row['letter']
        if task is not None and task[0] in ACTIVE_TASK_STATES:
            row['state'] = 'generating'
            row['stage'] = task[2].get('stage')
        elif (task is not None and task[0] in ('failed', 'partial')
              and (row['updated_at'] is None or task[1] >= row['updated_at'])):
            row['state'] = 'failed'
            row['error'] = task[2].get('error')
        elif not has_documents:
            row['state'] = 'none'
        elif pair in stale:
            row['state'] = 'outdated'
        elif not (row['cv'] and row['letter']):
            row['state'] = 'partial'
        else:
            row['state'] = 'ready'
        row['updated_at'] = _iso(row['updated_at'])
        if row['language'] is None and jobs and pair[1] in jobs:
            from hiring_scraper.app.auto_preparation import posting_language
            row['language'] = posting_language(jobs[pair[1]]) or 'en'
    return result


def email_json(row: ApplicationEmail) -> dict[str, Any]:
    return {'id': row.id, 'from_address': row.from_address, 'subject': row.subject,
            'received_at': _iso(row.received_at), 'snippet': row.snippet, 'kind': row.kind,
            'state': row.state, 'applied_by': row.applied_by, 'job_id': row.job_id}


def _email_row_json(row) -> dict[str, Any]:
    return {'id': row.id, 'from_address': row.from_address, 'subject': row.subject,
            'received_at': _iso(row.received_at), 'snippet': row.snippet, 'kind': row.kind,
            'state': row.state, 'applied_by': row.applied_by, 'job_id': row.job_id}


def _load_job_email_rows(session: Session, job_ids: list[int], *, per_job: int = MAX_JOB_EMAILS,
                         group_members: dict[int, set[int]] | None = None):
    members = group_members if group_members is not None else _group_members(session, job_ids)
    owners: dict[int, set[int]] = {}
    for job_id in job_ids:
        for member in members.get(job_id, (job_id,)):
            owners.setdefault(member, set()).add(job_id)
    result: dict[int, list[dict[str, Any]]] = {job_id: [] for job_id in job_ids}
    raw_rows: list[Any] = []
    capped = False
    if not owners:
        return result, raw_rows, capped
    owner_ids = sorted(owners)
    pred = ApplicationEmail.job_id == owner_ids[0] if len(owner_ids) == 1 else ApplicationEmail.job_id.in_(owner_ids)
    row_limit = per_job * len(job_ids)
    raw_rows = session.execute(
        select(
            ApplicationEmail.id, ApplicationEmail.from_address, ApplicationEmail.subject,
            ApplicationEmail.received_at, ApplicationEmail.snippet, ApplicationEmail.kind,
            ApplicationEmail.state, ApplicationEmail.job_id, ApplicationEmail.updated_at,
            ApplicationEmail.applied_by,
        )
        .where(pred)
        .order_by(ApplicationEmail.received_at.desc(), ApplicationEmail.id.desc())
        .limit(row_limit)
    ).all()
    capped = len(raw_rows) >= row_limit
    ctx = _ctx_for(session)
    if ctx is not None and set(job_ids).issubset(ctx['job_ids']):
        ctx['email_rows'] = (set(job_ids), raw_rows, capped)
    for row in raw_rows:
        encoded = None
        for job_id in owners.get(row.job_id, ()):
            if len(result[job_id]) < per_job:
                if encoded is None:
                    encoded = _email_row_json(row)
                result[job_id].append(encoded)
    return result, raw_rows, capped


def job_emails(session: Session, job_ids: Iterable[int], *, per_job: int = MAX_JOB_EMAILS,
               group_members: dict[int, set[int]] | None = None,
               ) -> dict[int, list[dict[str, Any]]]:
    """Return emails matched to each job or another posting of the same vacancy, newest first."""
    job_ids = _bounded(job_ids)
    result, _raw, _capped = _load_job_email_rows(session, job_ids, per_job=per_job, group_members=group_members)
    return result


def email_summary(session: Session, job_ids: Iterable[int], *,
                  group_members: dict[int, set[int]] | None = None) -> dict[int, dict[str, Any] | None]:
    emails = job_emails(session, job_ids, per_job=MAX_JOB_EMAILS, group_members=group_members)
    return {
        job_id: (
            {
                'count': len(rows),
                'latest': rows[0],
                'has_suggestion': any(row['state'] == 'suggested' for row in rows),
            }
            if rows else None
        )
        for job_id, rows in emails.items()
    }


def employer_history(session: Session, profile_ids: Iterable[int], jobs: Iterable[Job], *,
                     group_members: dict[int, set[int]] | None = None,
                     ) -> dict[int, dict[str, Any] | None]:
    """Most recent application to the same employer, excluding the job itself and its duplicates.

    Employers are compared by their resolved name, as shown on the posting.
    """
    jobs = _bounded(jobs)
    profile_ids = sorted(set(profile_ids))
    result: dict[int, dict[str, Any] | None] = {job.id: None for job in jobs}
    if not jobs or not profile_ids:
        return result
    wanted = {job.id: employer_key(job) for job in jobs}
    wanted_keys = {key for key in wanted.values() if key}
    if not wanted_keys:
        return result
    employer_co, feed_co = aliased(Company), aliased(Company)
    org_name = case(
        (func.json_typeof(Job.raw_metadata['hiring_organization']['name']) == 'string',
         func.nullif(func.btrim(Job.raw_metadata['hiring_organization']['name'].as_string()), '')),
    )
    resolved_employer = func.coalesce(employer_co.name, org_name, feed_co.name, '')
    profile_pred = (
        ApplicationMomentumEvent.profile_id == profile_ids[0]
        if len(profile_ids) == 1
        else ApplicationMomentumEvent.profile_id.in_(profile_ids)
    )
    applied = session.execute(
        select(
            ApplicationMomentumEvent.job_id,
            ApplicationMomentumEvent.occurred_at,
            Job.title,
            resolved_employer.label('employer_name'),
        )
        .join(Job, Job.id == ApplicationMomentumEvent.job_id)
        .outerjoin(employer_co, employer_co.id == Job.employer_company_id)
        .outerjoin(JobFeed, JobFeed.id == Job.feed_id)
        .outerjoin(feed_co, feed_co.id == JobFeed.company_id)
        .where(profile_pred, ApplicationMomentumEvent.event_type == 'applied')
        .order_by(ApplicationMomentumEvent.occurred_at.desc())
        .limit(MAX_APPLIED_HISTORY)
    ).all()
    if not applied:
        return result
    by_employer: dict[str, list[tuple[datetime, int, str]]] = {}
    for applied_job_id, occurred_at, applied_title, employer_name in applied:
        key = _employer_key_from_name(employer_name)
        if key in wanted_keys:
            by_employer.setdefault(key, []).append((_aware(occurred_at), applied_job_id, applied_title))
    if not by_employer:
        return result
    members = group_members if group_members is not None else _group_members(session, [job.id for job in jobs])
    for job in jobs:
        key = wanted[job.id]
        candidates = by_employer.get(key)
        if not candidates:
            continue
        excluded = members.get(job.id, {job.id})
        others = [(at, other_id, other_title) for at, other_id, other_title in candidates if other_id not in excluded]
        if not others:
            continue
        distinct = {other_id for _at, other_id, _title in others}
        last_at, last_job_id, last_title = others[0]
        result[job.id] = {'last_applied_at': _iso(last_at), 'job_id': last_job_id, 'title': last_title,
                          'applied_count': len(distinct), 'employer': job_employer_name(job)}
    return result


AUTO_APPLY_STATE_RANK = {state: rank for rank, state in enumerate((
    'sent', 'uncertain', 'sending', 'needs_manual', 'awaiting_approval', 'ready', 'preparing', 'queued',
    'failed', 'dry_run_done'))}


def auto_apply_summary(session: Session, pairs: Iterable[tuple[int, int]], *,
                       group_members: dict[int, set[int]] | None = None,
                       ) -> dict[tuple[int, int], dict[str, Any] | None]:
    """Most relevant auto-apply record per (profile_id, job_id), live mode first, like the job page."""
    pairs = _bounded(pairs)
    result: dict[tuple[int, int], dict[str, Any] | None] = {pair: None for pair in pairs}
    if not pairs:
        return result
    job_ids = sorted({job_id for _profile_id, job_id in pairs})
    members = group_members if group_members is not None else _group_members(session, job_ids)
    owners: dict[int, set[int]] = {}
    for job_id in job_ids:
        for member in members.get(job_id, (job_id,)):
            owners.setdefault(member, set()).add(job_id)
    profile_ids = sorted({profile_id for profile_id, _job_id in pairs})
    owner_ids = sorted(owners)
    profile_pred = (
        AutoApplication.profile_id == profile_ids[0]
        if len(profile_ids) == 1
        else AutoApplication.profile_id.in_(profile_ids)
    )
    job_pred = (
        AutoApplication.job_id == owner_ids[0]
        if len(owner_ids) == 1
        else AutoApplication.job_id.in_(owner_ids)
    )
    rows = session.execute(
        select(
            AutoApplication.id, AutoApplication.profile_id, AutoApplication.job_id,
            AutoApplication.state, AutoApplication.mode, AutoApplication.channel,
            AutoApplication.sent_at, AutoApplication.updated_at, AutoApplication.created_at,
        ).where(profile_pred, job_pred, AutoApplication.state != 'skipped')
    ).all()
    best: dict[tuple[int, int], Any] = {}

    def rank(row):
        return (row.mode != 'live', AUTO_APPLY_STATE_RANK.get(row.state, 99),
                -_aware(row.created_at).timestamp(), -row.id)

    for row in rows:
        for job_id in owners.get(row.job_id, ()):
            pair = (row.profile_id, job_id)
            if pair in result and (pair not in best or rank(row) < rank(best[pair])):
                best[pair] = row
    for pair, row in best.items():
        result[pair] = {'id': row.id, 'state': row.state, 'mode': row.mode, 'channel': row.channel,
                        'sent_at': _iso(row.sent_at), 'updated_at': _iso(row.updated_at),
                        'needs_you': row.state in AUTO_APPLY_NEEDS_YOU}
    return result


def pairs_needing_you(session: Session, pairs: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
    """Pairs whose auto-apply record, as shown on the row, waits for the applicant."""
    wanted = set(pairs)
    if not wanted:
        return set()
    own, member = aliased(JobVacancyGroup), aliased(JobVacancyGroup)
    waiting = (AutoApplication.profile_id.in_({profile_id for profile_id, _job_id in wanted}),
               AutoApplication.state.in_(sorted(AUTO_APPLY_NEEDS_YOU)), AutoApplication.job_id.is_not(None))
    candidates = sorted(wanted.intersection(
        (row.profile_id, row.job_id) for row in session.execute(
            select(AutoApplication.profile_id, AutoApplication.job_id).where(*waiting).union(
                select(AutoApplication.profile_id, member.job_id)
                .join(own, own.job_id == AutoApplication.job_id)
                .join(member, member.vacancy_group_id == own.vacancy_group_id)
                .where(*waiting)))))
    found: set[tuple[int, int]] = set()
    for start in range(0, len(candidates), MAX_PAGE_ROWS):
        summaries = auto_apply_summary(session, candidates[start:start + MAX_PAGE_ROWS])
        found.update(pair for pair, summary in summaries.items() if summary and summary['needs_you'])
    return found


EMAIL_EFFECT_STAGE = {'interview': 'interview', 'rejection': 'rejected'}
SAME_WRITE = 2.0


def _same_write(left: datetime | None, right: datetime | None) -> bool:
    left, right = _aware(left), _aware(right)
    return left is not None and right is not None and abs((left - right).total_seconds()) <= SAME_WRITE


def stage_reasons(session: Session, applications: Iterable[Any], *, jobs: dict[int, Job] | None = None,
                  auto_applications: dict[tuple[int, int], dict[str, Any] | None] | None = None,
                  group_members: dict[int, set[int]] | None = None,
                  prefetched_emails: tuple[list[Any], bool] | None = None,
                  ) -> dict[tuple[int, int], dict[str, Any]]:
    """Per (profile_id, job_id): who put the application in its stage, as `{'by', 'at', 'from', ...}`.

    `by` is `you`, `match` (Radius added a matching job), `posting_closed`, `email`, `auto_apply` or
    `import` (applications sheet). `email` carries the subject and whether the person confirmed it.
    """
    applications = _bounded(applications)
    jobs = dict(jobs or {})
    missing = sorted({app.job_id for app in applications} - set(jobs))
    if missing:
        jobs.update({job.id: job for job in session.scalars(select(Job).where(Job.id.in_(missing)))})
    pairs = [(app.profile_id, app.job_id) for app in applications]
    if auto_applications is None:
        auto_applications = auto_apply_summary(session, pairs, group_members=group_members)
    effect_emails: dict[int, Any] = {}
    stage_job_ids = sorted({app.job_id for app in applications if app.status in EMAIL_EFFECT_STAGE.values()})
    if stage_job_ids:
        members = group_members if group_members is not None else _group_members(session, stage_job_ids)
        owners: dict[int, set[int]] = {}
        for job_id in stage_job_ids:
            for member in members.get(job_id, (job_id,)):
                owners.setdefault(member, set()).add(job_id)
        if prefetched_emails is None:
            ctx = _ctx_for(session)
            cached_emails = ctx['email_rows'] if ctx is not None else None
            if cached_emails is not None and not cached_emails[2] and set(stage_job_ids).issubset(cached_emails[0]):
                prefetched_emails = (cached_emails[1], cached_emails[2])
        if prefetched_emails is not None and not prefetched_emails[1]:
            for row in sorted(
                (r for r in prefetched_emails[0]
                 if r.job_id in owners and r.state == 'applied' and r.kind in EMAIL_EFFECT_STAGE),
                key=lambda r: _aware(r.updated_at),
                reverse=True,
            ):
                for owner_job_id in owners[row.job_id]:
                    effect_emails.setdefault(owner_job_id, row)
        else:
            owner_ids = sorted(owners)
            pred = (
                ApplicationEmail.job_id == owner_ids[0]
                if len(owner_ids) == 1
                else ApplicationEmail.job_id.in_(owner_ids)
            )
            for row in session.execute(
                select(ApplicationEmail.job_id, ApplicationEmail.kind, ApplicationEmail.subject,
                       ApplicationEmail.updated_at, ApplicationEmail.applied_by)
                .where(pred, ApplicationEmail.state == 'applied',
                       ApplicationEmail.kind.in_(tuple(EMAIL_EFFECT_STAGE)))
                .order_by(ApplicationEmail.updated_at.desc())
            ):
                for owner_job_id in owners.get(row.job_id, ()):
                    effect_emails.setdefault(owner_job_id, row)
    result: dict[tuple[int, int], dict[str, Any]] = {}
    for app in applications:
        job = jobs.get(app.job_id)
        reason: dict[str, Any] = {'by': 'you', 'at': _iso(app.updated_at), 'from': app.previous_status}
        email = effect_emails.get(app.job_id)
        auto = (auto_applications or {}).get((app.profile_id, app.job_id))
        if (email is not None and EMAIL_EFFECT_STAGE.get(email.kind) == app.status
                and _same_write(email.updated_at, app.updated_at)):
            reason.update(by='email', subject=email.subject, confirmed=email.applied_by == 'user')
        elif (app.status in ('closed', 'rejected') and job is not None and not job.is_active
              and _same_write(job.closed_at, app.updated_at)):
            reason['by'] = 'posting_closed'
        elif app.status == 'new' and auto and auto.get('needs_you'):
            reason['by'] = 'auto_apply'
            reason['auto_state'] = auto['state']
        elif app.auto_created and app.status == 'new':
            reason['by'] = 'match'
        elif app.status == 'automated_application' or (app.auto_created and app.status == 'waiting_for_reply'):
            reason['by'] = 'auto_apply' if auto and auto['state'] == 'sent' and auto['mode'] == 'live' else 'import'
        elif app.auto_created:
            reason['by'] = 'import'
        result[(app.profile_id, app.job_id)] = reason
    return result
