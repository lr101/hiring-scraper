"""Per-row context for Journey: document status, matched emails and employer history.

All helpers are read-only and take a bounded page of rows (the Journey page size or one job).
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session, joinedload

from hiring_scraper.app.application_preparation_queue import ACTIVE as ACTIVE_TASK_STATES
from hiring_scraper.app.models import (
    ApplicationDocument, ApplicationEmail, AutoApplication, ApplicationMomentumEvent, ApplicationPreparationTask, Job, JobFeed,
    JobVacancyGroup,
)
from hiring_scraper.app.search_snapshots import job_employer_name

MAX_PAGE_ROWS = 200
MAX_JOB_EMAILS = 50
MAX_APPLIED_HISTORY = 5000


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value is not None else None


def employer_key(job: Job) -> str:
    return ' '.join(job_employer_name(job).casefold().split())


def _bounded(rows: Iterable, limit: int = MAX_PAGE_ROWS) -> list:
    # Ids and pairs dedupe by value; ORM rows and other objects by identity (they need not be hashable).
    rows = list({row if isinstance(row, (int, str, tuple)) else id(row): row for row in rows}.values())
    if len(rows) > limit:
        raise ValueError(f'Journey context accepts at most {limit} rows per call')
    return rows


def _group_members(session: Session, job_ids: list[int]) -> dict[int, set[int]]:
    """Map each job to every job id in its vacancy group (itself included)."""
    members = {job_id: {job_id} for job_id in job_ids}
    if not job_ids:
        return members
    groups = dict(session.execute(select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id)
                                  .where(JobVacancyGroup.job_id.in_(job_ids))).all())
    group_ids = set(groups.values())
    if not group_ids:
        return members
    by_group: dict[int, set[int]] = {}
    for job_id, group_id in session.execute(select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id)
                                            .where(JobVacancyGroup.vacancy_group_id.in_(group_ids))):
        by_group.setdefault(group_id, set()).add(job_id)
    for job_id, group_id in groups.items():
        members[job_id] |= by_group.get(group_id, set())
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
        .where(tuple_(ApplicationDocument.profile_id, ApplicationDocument.job_id).in_(pairs))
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
        .where(tuple_(ApplicationPreparationTask.profile_id, ApplicationPreparationTask.job_id).in_(pairs))).all()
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
            'state': row.state, 'job_id': row.job_id}


def job_emails(session: Session, job_ids: Iterable[int], *, per_job: int = MAX_JOB_EMAILS,
               ) -> dict[int, list[dict[str, Any]]]:
    """Return emails matched to each job or another posting of the same vacancy, newest first."""
    job_ids = _bounded(job_ids)
    members = _group_members(session, job_ids)
    owners: dict[int, set[int]] = {}
    for job_id, group in members.items():
        for member in group:
            owners.setdefault(member, set()).add(job_id)
    result: dict[int, list[dict[str, Any]]] = {job_id: [] for job_id in job_ids}
    if not owners:
        return result
    rows = session.scalars(select(ApplicationEmail).where(ApplicationEmail.job_id.in_(sorted(owners)))
                           .order_by(ApplicationEmail.received_at.desc(), ApplicationEmail.id.desc())
                           .limit(per_job * len(job_ids))).all()
    for row in rows:
        for job_id in owners.get(row.job_id, ()):
            if len(result[job_id]) < per_job:
                result[job_id].append(email_json(row))
    return result


def email_summary(session: Session, job_ids: Iterable[int]) -> dict[int, dict[str, Any] | None]:
    emails = job_emails(session, job_ids, per_job=MAX_JOB_EMAILS)
    return {job_id: ({'count': len(rows), 'latest': rows[0]} if rows else None) for job_id, rows in emails.items()}


def employer_history(session: Session, profile_ids: Iterable[int], jobs: Iterable[Job],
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
    if not any(wanted.values()):
        return result
    applied = session.execute(
        select(ApplicationMomentumEvent.job_id, ApplicationMomentumEvent.occurred_at, Job)
        .join(Job, Job.id == ApplicationMomentumEvent.job_id)
        .where(ApplicationMomentumEvent.profile_id.in_(profile_ids),
               ApplicationMomentumEvent.event_type == 'applied')
        .options(joinedload(Job.feed).joinedload(JobFeed.company), joinedload(Job.employer_company))
        .order_by(ApplicationMomentumEvent.occurred_at.desc())
        .limit(MAX_APPLIED_HISTORY)).unique().all()
    if not applied:
        return result
    members = _group_members(session, [job.id for job in jobs])
    by_employer: dict[str, list[tuple[datetime, Job]]] = {}
    for _job_id, occurred_at, applied_job in applied:
        key = employer_key(applied_job)
        if key:
            by_employer.setdefault(key, []).append((_aware(occurred_at), applied_job))
    for job in jobs:
        key = wanted[job.id]
        others = [(at, other) for at, other in by_employer.get(key, []) if other.id not in members[job.id]]
        if not others:
            continue
        distinct = {other.id for _at, other in others}
        last_at, last_job = others[0]
        result[job.id] = {'last_applied_at': _iso(last_at), 'job_id': last_job.id, 'title': last_job.title,
                          'applied_count': len(distinct), 'employer': job_employer_name(job)}
    return result


AUTO_APPLY_STATE_RANK = {state: rank for rank, state in enumerate((
    'sent', 'uncertain', 'sending', 'needs_manual', 'awaiting_approval', 'ready', 'preparing', 'queued',
    'failed', 'dry_run_done'))}
AUTO_APPLY_NEEDS_YOU = frozenset({'uncertain', 'needs_manual', 'awaiting_approval', 'failed'})


def auto_apply_summary(session: Session, pairs: Iterable[tuple[int, int]],
                       ) -> dict[tuple[int, int], dict[str, Any] | None]:
    """Most relevant auto-apply record per (profile_id, job_id), live mode first, like the job page."""
    pairs = _bounded(pairs)
    result: dict[tuple[int, int], dict[str, Any] | None] = {pair: None for pair in pairs}
    if not pairs:
        return result
    members = _group_members(session, sorted({job_id for _profile_id, job_id in pairs}))
    owners: dict[int, set[int]] = {}
    for job_id, group in members.items():
        for member in group:
            owners.setdefault(member, set()).add(job_id)
    rows = session.scalars(select(AutoApplication).where(
        AutoApplication.profile_id.in_(sorted({profile_id for profile_id, _job_id in pairs})),
        AutoApplication.job_id.in_(sorted(owners)),
        AutoApplication.state != 'skipped')).all()
    best: dict[tuple[int, int], AutoApplication] = {}

    def rank(row: AutoApplication):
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


# Why a row sits in its stage. Only stored evidence is used: the email whose effect set the stage,
# the crawler's close stamp (application updated at the posting's close time), rows Radius created
# itself (`auto_created`) and auto-apply's sent record. Anything else is the person's own choice.
EMAIL_EFFECT_STAGE = {'interview': 'interview', 'rejection': 'rejected'}
SAME_WRITE = 2.0  # seconds; effects stamp the application and their evidence in one transaction


def _same_write(left: datetime | None, right: datetime | None) -> bool:
    left, right = _aware(left), _aware(right)
    return left is not None and right is not None and abs((left - right).total_seconds()) <= SAME_WRITE


def stage_reasons(session: Session, applications: Iterable[Any], *, jobs: dict[int, Job] | None = None,
                  auto_applications: dict[tuple[int, int], dict[str, Any] | None] | None = None,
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
        auto_applications = auto_apply_summary(session, pairs)
    effect_emails: dict[int, ApplicationEmail] = {}
    stage_job_ids = sorted({app.job_id for app in applications if app.status in EMAIL_EFFECT_STAGE.values()})
    if stage_job_ids:
        for row in session.scalars(select(ApplicationEmail).where(
                ApplicationEmail.job_id.in_(stage_job_ids), ApplicationEmail.state == 'applied',
                ApplicationEmail.kind.in_(tuple(EMAIL_EFFECT_STAGE))).order_by(ApplicationEmail.updated_at.desc())):
            effect_emails.setdefault(row.job_id, row)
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
        elif app.auto_created and app.status == 'new':
            reason['by'] = 'match'
        elif app.status == 'automated_application' or (app.auto_created and app.status == 'waiting_for_reply'):
            # Nobody picks "Auto-applied" by hand; only auto-apply or a sheet import sets it.
            reason['by'] = 'auto_apply' if auto and auto['state'] == 'sent' and auto['mode'] == 'live' else 'import'
        elif app.auto_created:
            reason['by'] = 'import'
        result[(app.profile_id, app.job_id)] = reason
    return result
