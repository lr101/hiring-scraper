import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, get_args

from sqlalchemy import and_, case, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import aliased

from hiring_scraper.app.board_scope import expiry, vacancy_keys
from hiring_scraper.app.models import (
    AutoApplication, Company, Job, JobApplication, JobFeed, JobLocation, JobVacancyGroup, JobVacancyIdentity, ProfileJobMatch,
)

ApplicationStatus = Literal['new', 'open', 'in_gots_hand', 'not_interested', 'waiting_for_reply',
                            'automated_application', 'interview', 'rejected', 'accepted', 'closed']
APPLICATION_STATUSES = get_args(ApplicationStatus)
APPLIED_STATUSES = ('waiting_for_reply', 'automated_application')


@dataclass(frozen=True)
class CanonicalApplicationState:
    id: int
    profile_id: int
    job_id: int
    vacancy_group_id: int | None
    status: str
    previous_status: str | None
    created_at: datetime
    updated_at: datetime
    updated_rank: float
    match_rank: int
    discovered_rank: float
    posted_rank: str
    auto_created: bool = False


class _LocationStub:
    __slots__ = ('label',)

    def __init__(self, label: str):
        self.label = label


class _CompanyStub:
    __slots__ = ('id', 'category', 'source')

    def __init__(self, company_id: int, category: str | None, source: str):
        self.id = company_id
        self.category = category
        self.source = source


class _FeedStub:
    __slots__ = ('provider', 'company_id', 'tenant', 'company')

    def __init__(self, provider: str, company_id: int, tenant: str | None, company: _CompanyStub | None):
        self.provider = provider
        self.company_id = company_id
        self.tenant = tenant
        self.company = company


class _VacancyJobStub:
    __slots__ = (
        'id', 'feed_id', 'external_id', 'vacancy_group_id', 'url', 'employer_company_id',
        'title', 'location_text', 'date_posted', 'is_active', 'raw_metadata', 'feed', 'locations',
    )

    def __init__(self, *, job_id, feed_id, external_id, vacancy_group_id, url, employer_company_id,
                 title, location_text, date_posted, is_active, raw_metadata, feed, locations):
        self.id = job_id
        self.feed_id = feed_id
        self.external_id = external_id
        self.vacancy_group_id = vacancy_group_id
        self.url = url
        self.employer_company_id = employer_company_id
        self.title = title
        self.location_text = location_text
        self.date_posted = date_posted
        self.is_active = is_active
        self.raw_metadata = raw_metadata
        self.feed = feed
        self.locations = locations


def _build_state_from_fast_row(row) -> CanonicalApplicationState:
    (
        app_id, profile_id, job_id, status, previous_status, auto_created, created_at, updated_at,
        match_score, vacancy_group_id, date_posted, first_seen_at,
    ) = row
    updated = updated_at.replace(tzinfo=timezone.utc) if updated_at.tzinfo is None else updated_at
    discovered = first_seen_at.replace(tzinfo=timezone.utc) if first_seen_at.tzinfo is None else first_seen_at
    return CanonicalApplicationState(
        id=app_id, profile_id=profile_id, job_id=job_id,
        vacancy_group_id=vacancy_group_id,
        status=status, previous_status=previous_status,
        created_at=created_at, updated_at=updated_at,
        updated_rank=updated.timestamp(), match_rank=match_score if match_score is not None else -1,
        discovered_rank=discovered.timestamp(), posted_rank=date_posted or '',
        auto_created=bool(auto_created),
    )


def _dedupe_canonical_rows(session, profile_filter, target_job_ids: set[int] | None):
    req_type = func.json_typeof(Job.raw_metadata['requisition_id'])
    req_val = case((req_type.in_(('string', 'number')), Job.raw_metadata['requisition_id'].as_string()))
    valid_through_a = case(
        (func.json_typeof(Job.raw_metadata['validThrough']) == 'string',
         Job.raw_metadata['validThrough'].as_string()),
    )
    valid_through_b = case(
        (func.json_typeof(Job.raw_metadata['valid_through']) == 'string',
         Job.raw_metadata['valid_through'].as_string()),
    )
    app_job_ids = select(JobApplication.job_id).where(profile_filter)
    if target_job_ids is not None:
        if len(target_job_ids) == 1:
            app_job_ids = app_job_ids.where(JobApplication.job_id == next(iter(target_job_ids)))
        else:
            app_job_ids = app_job_ids.where(JobApplication.job_id.in_(sorted(target_job_ids)))
    loc_agg = (
        select(
            JobLocation.job_id.label('job_id'),
            func.count().label('loc_count'),
            func.array_agg(aggregate_order_by(JobLocation.label, JobLocation.id)).label('loc_labels'),
        )
        .where(JobLocation.job_id.in_(app_job_ids))
        .group_by(JobLocation.job_id)
        .subquery('jl')
    )
    statement = (
        select(
            JobApplication.id,
            JobApplication.profile_id,
            JobApplication.job_id,
            JobApplication.status,
            JobApplication.previous_status,
            JobApplication.auto_created,
            JobApplication.created_at,
            JobApplication.updated_at,
            ProfileJobMatch.match_score,
            JobVacancyGroup.vacancy_group_id,
            Job.feed_id,
            Job.external_id,
            Job.url,
            Job.employer_company_id,
            Job.title,
            Job.location_text,
            Job.date_posted,
            Job.is_active,
            Job.first_seen_at,
            func.coalesce(func.length(Job.description), 0).label('desc_len'),
            req_type.label('req_type'),
            req_val.label('req_val'),
            valid_through_a.label('valid_through_a'),
            valid_through_b.label('valid_through_b'),
            JobFeed.provider,
            JobFeed.company_id,
            JobFeed.tenant,
            Company.id.label('feed_company_id'),
            Company.category.label('feed_company_category'),
            Company.source.label('feed_company_source'),
            func.coalesce(loc_agg.c.loc_count, 0).label('loc_count'),
            loc_agg.c.loc_labels.label('loc_labels'),
        )
        .select_from(JobApplication)
        .join(Job, Job.id == JobApplication.job_id)
        .outerjoin(JobFeed, JobFeed.id == Job.feed_id)
        .outerjoin(Company, Company.id == JobFeed.company_id)
        .outerjoin(ProfileJobMatch, and_(
            ProfileJobMatch.profile_id == JobApplication.profile_id,
            ProfileJobMatch.job_id == JobApplication.job_id,
        ))
        .outerjoin(JobVacancyGroup, JobVacancyGroup.job_id == JobApplication.job_id)
        .outerjoin(loc_agg, loc_agg.c.job_id == Job.id)
        .where(profile_filter)
        .order_by(JobApplication.id)
    )
    if target_job_ids is not None:
        if len(target_job_ids) == 1:
            statement = statement.where(JobApplication.job_id == next(iter(target_job_ids)))
        else:
            statement = statement.where(JobApplication.job_id.in_(sorted(target_job_ids)))

    groups, seen = {}, {}
    for row in session.execute(statement):
        (
            app_id, profile_id, job_id, status, previous_status, auto_created, created_at, updated_at,
            match_score, vacancy_group_id,
            feed_id, external_id, url, employer_company_id, title, location_text, date_posted,
            is_active, first_seen_at, desc_len, req_type_v, req_val_v, vt_a, vt_b,
            feed_provider, feed_company_fk, feed_tenant,
            feed_co_id, feed_co_category, feed_co_source,
            loc_count, loc_labels,
        ) = row
        raw_meta: dict = {}
        if req_val_v is not None:
            if req_type_v == 'string':
                raw_meta['requisition_id'] = req_val_v
            elif req_type_v == 'number' and req_val_v.lstrip('-').isdigit():
                raw_meta['requisition_id'] = int(req_val_v)
        if vt_a is not None:
            raw_meta['validThrough'] = vt_a
        elif vt_b is not None:
            raw_meta['valid_through'] = vt_b
        company_stub = _CompanyStub(feed_co_id, feed_co_category, feed_co_source) if feed_co_id is not None else None
        feed_stub = (
            _FeedStub(feed_provider, feed_company_fk, feed_tenant, company_stub)
            if feed_provider is not None else None
        )
        locations_stub = [_LocationStub(label) for label in loc_labels] if loc_labels else []
        job_stub = _VacancyJobStub(
            job_id=job_id, feed_id=feed_id, external_id=external_id, vacancy_group_id=vacancy_group_id,
            url=url, employer_company_id=employer_company_id, title=title, location_text=location_text,
            date_posted=date_posted, is_active=is_active, raw_metadata=raw_meta, feed=feed_stub,
            locations=locations_stub,
        )
        keys = {(profile_id, *key) for key in vacancy_keys(job_stub)}
        existing = {seen[key] for key in keys if key in seen}
        group_id = min(existing) if existing else app_id
        updated = updated_at.replace(tzinfo=timezone.utc) if updated_at.tzinfo is None else updated_at
        decided = not auto_created and (status != 'new' or previous_status is not None)
        not_expired = True if not raw_meta or ('validThrough' not in raw_meta and 'valid_through' not in raw_meta) else not expiry(job_stub)['expired']
        quality = (not auto_created, decided,
                   updated.timestamp() if not auto_created else 0,
                   is_active and not_expired,
                   desc_len, loc_count, -job_id)
        discovered = first_seen_at.replace(tzinfo=timezone.utc) if first_seen_at.tzinfo is None else first_seen_at
        state = CanonicalApplicationState(
            id=app_id, profile_id=profile_id, job_id=job_id,
            vacancy_group_id=vacancy_group_id,
            status=status, previous_status=previous_status,
            created_at=created_at, updated_at=updated_at,
            updated_rank=updated.timestamp(), match_rank=match_score if match_score is not None else -1,
            discovered_rank=discovered.timestamp(), posted_rank=date_posted or '',
            auto_created=bool(auto_created),
        )
        winner = (state, quality)
        for old_group in existing:
            previous = groups.pop(old_group)
            keys.update(previous['keys'])
            if previous['winner'][1] > winner[1]:
                winner = previous['winner']
        groups[group_id] = {'keys': keys, 'winner': winner}
        for key in keys:
            seen[key] = group_id
    return [group['winner'][0] for group in groups.values()]


def canonical_application_states(session, profile_ids, *, vacancy_group_ids=None, job_ids=None):
    profile_id_list = sorted(set(profile_ids))
    if not profile_id_list:
        return []
    target_job_ids: set[int] | None = None
    if vacancy_group_ids is not None or job_ids is not None:
        target_job_ids = set(job_ids or ())
        if vacancy_group_ids:
            vgroups = sorted(set(vacancy_group_ids))
            for start in range(0, len(vgroups), 500):
                target_job_ids.update(session.scalars(
                    select(JobVacancyGroup.job_id).where(
                        JobVacancyGroup.vacancy_group_id.in_(vgroups[start:start + 500]))))
        if not target_job_ids:
            return []

    profile_filter = (
        JobApplication.profile_id == profile_id_list[0]
        if len(profile_id_list) == 1
        else JobApplication.profile_id.in_(profile_id_list)
    )
    fast_stmt = (
        select(
            JobApplication.id,
            JobApplication.profile_id,
            JobApplication.job_id,
            JobApplication.status,
            JobApplication.previous_status,
            JobApplication.auto_created,
            JobApplication.created_at,
            JobApplication.updated_at,
            ProfileJobMatch.match_score,
            JobVacancyGroup.vacancy_group_id,
            Job.date_posted,
            Job.first_seen_at,
        )
        .select_from(JobApplication)
        .join(Job, Job.id == JobApplication.job_id)
        .outerjoin(ProfileJobMatch, and_(
            ProfileJobMatch.profile_id == JobApplication.profile_id,
            ProfileJobMatch.job_id == JobApplication.job_id,
        ))
        .outerjoin(JobVacancyGroup, JobVacancyGroup.job_id == JobApplication.job_id)
        .where(profile_filter)
        .order_by(JobApplication.id)
    )
    if target_job_ids is not None:
        if len(target_job_ids) == 1:
            fast_stmt = fast_stmt.where(JobApplication.job_id == next(iter(target_job_ids)))
        else:
            fast_stmt = fast_stmt.where(JobApplication.job_id.in_(sorted(target_job_ids)))

    fast_rows = session.execute(fast_stmt).all()
    if not fast_rows:
        return []
    if all(row[9] is not None for row in fast_rows):
        by_group: dict[tuple[int, int], list[Any]] = {}
        for row in fast_rows:
            by_group.setdefault((row[1], row[9]), []).append(row)
        colliding_job_ids = {row[2] for group in by_group.values() if len(group) > 1 for row in group}
        if not colliding_job_ids:
            return [_build_state_from_fast_row(row) for row in fast_rows]
        resolved_collisions = {
            (state.profile_id, state.vacancy_group_id): state
            for state in _dedupe_canonical_rows(session, profile_filter, colliding_job_ids)
        }
        states: list[CanonicalApplicationState] = []
        for key, group in by_group.items():
            if len(group) == 1:
                states.append(_build_state_from_fast_row(group[0]))
            elif key in resolved_collisions:
                states.append(resolved_collisions[key])
        return states
    return _dedupe_canonical_rows(session, profile_filter, target_job_ids)


def canonical_application_states_for_jobs(session, profile_id, jobs):
    jobs = list(jobs)
    if not jobs:
        return {}
    if len(jobs) > 200:
        mapped = {}
        for start in range(0, len(jobs), 200):
            mapped.update(canonical_application_states_for_jobs(session, profile_id, jobs[start:start + 200]))
        return mapped
    job_ids = {job.id for job in jobs}
    group_rows = session.execute(select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id).where(
        JobVacancyGroup.job_id.in_(job_ids))).all()
    groups_by_job = {job_id: {group_id} for job_id, group_id in group_rows}
    groups_by_job.update({job_id: set() for job_id in job_ids if job_id not in groups_by_job})
    group_ids = {group_id for _, group_id in group_rows}
    identity_hashes = {}
    for job in jobs:
        hashes = {hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
                  for key in vacancy_keys(job) if key[0] != 'retained-vacancy'}
        identity_hashes[job.id] = hashes
    all_hashes = set().union(*identity_hashes.values()) if identity_hashes else set()
    if all_hashes:
        jobs_by_hash = {}
        for job_id, hashes in identity_hashes.items():
            for key_hash in hashes:
                jobs_by_hash.setdefault(key_hash, []).append(job_id)
        ordered_hashes = sorted(all_hashes)
        for start in range(0, len(ordered_hashes), 500):
            for key_hash, group_id in session.execute(select(
                JobVacancyIdentity.key_hash, JobVacancyIdentity.vacancy_group_id,
            ).where(JobVacancyIdentity.key_hash.in_(ordered_hashes[start:start + 500]))):
                for job_id in jobs_by_hash[key_hash]:
                    groups_by_job[job_id].add(group_id)
                    group_ids.add(group_id)
    states = canonical_application_states(session, [profile_id],
                                          vacancy_group_ids=group_ids, job_ids=job_ids)
    by_job = {state.job_id: state for state in states}
    by_group = {state.vacancy_group_id: state for state in states
                if state.vacancy_group_id is not None}
    return {job.id: (by_job.get(job.id) or next((by_group[group_id] for group_id in groups_by_job[job.id]
                                                if group_id in by_group), None))
            for job in jobs}


def vacancy_group_ids_for_jobs(session, job_ids):
    ids = sorted(set(job_ids))
    groups = {}
    for start in range(0, len(ids), 500):
        groups.update(session.execute(select(
            JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id,
        ).where(JobVacancyGroup.job_id.in_(ids[start:start + 500]))).all())
    return groups


MISSING_COMPLETE_SCANS_TO_CLOSE = 2
JOB_CLOSE_MIN_MISSING_HOURS = max(0.0, float(os.getenv('JOB_CLOSE_MIN_MISSING_HOURS') or 48))
AUTO_APPLY_NEEDS_YOU = frozenset({'uncertain', 'needs_manual', 'awaiting_approval', 'failed'})


def record_missing_scan(job, now) -> bool:
    """Count a confirmed absence and close the job once it is missing often enough and long enough."""
    if not job.missing_complete_scans or job.missing_since is None:
        job.missing_since = now
    job.missing_complete_scans += 1
    missing_since = job.missing_since
    if missing_since.tzinfo is None:
        missing_since = missing_since.replace(tzinfo=timezone.utc)
    if (job.missing_complete_scans < MISSING_COMPLETE_SCANS_TO_CLOSE
            or now - missing_since < timedelta(hours=JOB_CLOSE_MIN_MISSING_HOURS)):
        return False
    job.is_active = False
    job.closed_at = now
    return True


def removable_review_entry():
    """Automatic To review entries the matcher may remove; auto-apply still needs the applicant for the others."""
    own, member = aliased(JobVacancyGroup), aliased(JobVacancyGroup)
    waiting = (AutoApplication.state.in_(sorted(AUTO_APPLY_NEEDS_YOU | {'sending'})),
               AutoApplication.job_id.is_not(None))
    needed = select(AutoApplication.profile_id, AutoApplication.job_id).where(*waiting).union(
        select(AutoApplication.profile_id, member.job_id)
        .join(own, own.job_id == AutoApplication.job_id)
        .join(member, member.vacancy_group_id == own.vacancy_group_id)
        .where(*waiting)
    )
    return and_(
        JobApplication.status == 'new', JobApplication.auto_created.is_(True),
        tuple_(JobApplication.profile_id, JobApplication.job_id).not_in(needed),
    )


def close_job_applications(session, job_ids, now):
    ids = sorted(set(job_ids))
    for start in range(0, len(ids), 500):
        session.execute(update(JobApplication).where(
            JobApplication.job_id.in_(ids[start:start + 500]),
            JobApplication.status.not_in(('accepted', 'rejected', 'closed')),
        ).values(
            previous_status=JobApplication.status,
            status=case((JobApplication.status.in_(APPLIED_STATUSES), 'rejected'), else_='closed'),
            updated_at=now,
        ).execution_options(synchronize_session=False))


def reopen_job_applications(session, reopened_closed_at, now):
    pairs = [(job_id, closed_at) for job_id, closed_at in reopened_closed_at.items() if closed_at is not None]
    for job_id, closed_at in sorted(pairs):
        session.execute(update(JobApplication).where(
            JobApplication.job_id == job_id,
            JobApplication.status.in_(('closed', 'rejected')),
            JobApplication.previous_status.is_not(None),
            JobApplication.updated_at == closed_at,
        ).values(
            status=JobApplication.previous_status,
            previous_status=None,
            updated_at=now,
        ).execution_options(synchronize_session=False))


def application_json(application):
    return {'profile_id': application.profile_id, 'job_id': application.job_id,
            'status': application.status, 'previous_status': application.previous_status,
            'created_at': application.created_at.isoformat(),
            'updated_at': application.updated_at.isoformat()}


def __getattr__(name: str):
    if name == 'ApplicationRequest':
        from hiring_scraper.app.journey import ApplicationRequest
        return ApplicationRequest
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
