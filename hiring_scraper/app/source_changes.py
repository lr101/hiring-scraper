"""Explicit bookkeeping after writing source rows.

Source rows (jobs and their locations, feeds, companies, profiles, CVs) are the
truth. Matches, vectors and search snapshots are derived from them. Every write
path declares what it changed before committing::

    reserve_job_source_rows(session, existing_ids)   # lock first, in id order
    ... write jobs ...
    source_changes.jobs_changed(session, written_ids)
    session.commit()

``refresh_application_matches_for_jobs`` declares its jobs, so paths that queue
rematching already comply. A transaction that declared changes publishes one new
search generation as its last step before commit (:func:`finish`); call it
explicitly only to publish earlier in a longer transaction.

Declarations are idempotent and cheap to repeat. Invalidation compares stored
hashes with values recomputed from the database, so it does not depend on ORM
attribute history and works after any number of flushes.

A detector (:func:`_detect`) watches flushes without acting on them. When a
transaction commits tracked changes it did not declare, it raises in strict mode
(``RADIUS_STRICT_SOURCE_CHANGES=1``, set by the test harness) and logs an error
otherwise, naming the undeclared rows. It never repairs them implicitly.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from uuid import uuid4

from sqlalchemy import and_, delete, event, exists, func, inspect, insert, literal, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, joinedload, selectinload

from hiring_scraper.app.models import (
    Company, Job, JobAnalysis, JobAnalysisQueue, JobFeed, JobLocation, JobSearchState, MatchDirtyJob, MatchEvidence,
    MatchEvidenceQueue,
    ProfileCV, UserProfile, utcnow,
)

LOG = logging.getLogger(__name__)
_DECLARED = 'source_changes_declared'
_DETECTED = 'source_changes_detected'
_DIRTY = 'source_changes_search_dirty'
_PRERANK_INPUT_CHANGED = 'source_changes_prerank_input_changed'
_FLUSHED_FEEDS = 'source_changes_flushed_feeds'
_MATCH_FEEDS = 'source_changes_match_feeds'
_FLUSHED_COMPANIES = 'source_changes_flushed_companies'
_MATCH_COMPANIES = 'source_changes_match_companies'

# Fields whose changes affect search or matching.
TRACKED_FIELDS = {
    Company: {"name", "domain", "state", "country_code", "category", "source"},
    JobFeed: {"company_id", "provider", "tenant", "source_revision"},
    Job: {"feed_id", "external_id", "employer_company_id", "title", "url", "description",
          "location_text", "is_remote", "work_arrangement", "employment_type", "schedule",
          "department", "seniority", "date_posted", "salary", "raw_metadata", "enrichment",
          "first_seen_at", "is_active", "closed_at"},
    JobLocation: {"job_id", "label", "latitude", "longitude", "precision", "country_code"},
    UserProfile: {"preferences"},
    ProfileCV: {"extracted_text", "variants"},
    JobAnalysis: {"source_hash", "version", "status", "payload"},
    MatchEvidence: {"version", "analysis_hash", "units_hash", "payload"},
}
# Subsets of Company/JobFeed tracked fields that matching or deduplication reads.
FEED_MATCH_FIELDS = frozenset({"company_id", "provider", "tenant"})
COMPANY_MATCH_FIELDS = frozenset({"state", "country_code", "category", "source"})


def tracked_values(item) -> tuple:
    """The search-relevant fields of a row; compare before and after an edit."""
    return tuple(getattr(item, name) for name in sorted(TRACKED_FIELDS[type(item)]))


def strict() -> bool:
    return os.environ.get('RADIUS_STRICT_SOURCE_CHANGES') == '1'


def _ids(values: Iterable) -> list[int]:
    return sorted({int(value) for value in values if value is not None})


def _declare(session: Session, kind: str, ids: Iterable[int]) -> None:
    session.info.setdefault(_DECLARED, set()).update((kind, value) for value in ids)


def _queue_rematch(session: Session, job_ids) -> None:
    """Queue jobs for the match worker; ``job_ids`` may be a list or a select of ids."""
    statement = pg_insert(MatchDirtyJob).from_select(
        ['job_id', 'revision', 'queued_at'],
        select(Job.id, literal(uuid4().hex), literal(utcnow())).where(Job.id.in_(job_ids)))
    session.execute(statement.on_conflict_do_update(
        index_elements=['job_id'],
        # Keep first-dirty order so frequently updated jobs cannot starve.
        set_={'revision': statement.excluded.revision}))


def queue_stale_rematch(session: Session, job_ids: Iterable[int]) -> None:
    """Queue stale/legacy jobs for rematching without contending on already-dirty rows."""
    ids = _ids(job_ids)
    if not ids:
        return
    statement = pg_insert(MatchDirtyJob).from_select(
        ['job_id', 'revision', 'queued_at'],
        select(Job.id, literal(uuid4().hex), literal(utcnow())).where(Job.id.in_(ids)),
    )
    session.execute(statement.on_conflict_do_nothing(index_elements=['job_id']))


def _mark_stale_analyses(session: Session, jobs: list[Job], filtered: set[int] | None = None) -> None:
    """Flag analyses whose posting text changed. They stay in use until re-analysed.

    Postings the profile filter hides (``filtered``, see ``scrape_filter``) are not
    queued for analysis or evidence, and leave the analysis queue, unless the user
    saved or progressed them or asked for their analysis.
    """
    from sqlalchemy import or_

    from hiring_scraper.app.analysis_gate import fresh_job_clause, user_intent_job_exists
    from hiring_scraper.job_analysis import job_lines, source_hash
    stored = {row.job_id: (row.source_hash, row.status) for row in session.execute(select(
        JobAnalysis.job_id, JobAnalysis.source_hash, JobAnalysis.status).where(
        JobAnalysis.job_id.in_([job.id for job in jobs])))}
    stale = [job.id for job in jobs if job.id in stored and stored[job.id][1] == 'ok' and stored[job.id][0] != source_hash(
        job_lines({'title': job.title, 'description': job.description, 'raw_metadata': job.raw_metadata}))]
    if stale:
        session.execute(update(JobAnalysis).where(JobAnalysis.job_id.in_(stale)).values(status='stale'))
    # New, edited or never successfully analysed postings enter the queue only when
    # fresh, user-intent, or already marked priority.
    filtered = set(filtered or ())
    if filtered:
        from hiring_scraper.app.analysis_gate import user_intent_job_exists as _intent
        session.execute(delete(JobAnalysisQueue).where(
            JobAnalysisQueue.job_id.in_(sorted(filtered)),
            JobAnalysisQueue.priority.is_(False),
            ~_intent(JobAnalysisQueue.job_id),
        ))
        # Pending reranker work for newly hidden postings would still use model time.
        session.execute(delete(MatchEvidenceQueue).where(
            MatchEvidenceQueue.job_id.in_(sorted(filtered)),
            ~_intent(MatchEvidenceQueue.job_id),
        ))
    needed = [job.id for job in jobs if job.is_active and (job.id not in stored or job.id in stale
                                                           or stored[job.id][1] != 'ok')]
    prerank_changed = set(stale) | session.info.get(_PRERANK_INPUT_CHANGED, set())
    reset_needed = [job.id for job in jobs if job.is_active and job.id in prerank_changed]
    keep_needed = [job_id for job_id in needed if job_id not in prerank_changed]
    if reset_needed or keep_needed:
        intent = user_intent_job_exists(Job.id)
        already_priority = exists(select(1).where(
            JobAnalysisQueue.job_id == Job.id,
            JobAnalysisQueue.priority.is_(True),
        ))
        if reset_needed:
            already_queued = exists(select(1).where(JobAnalysisQueue.job_id == Job.id))
            eligible = select(Job.id, literal(utcnow()), intent).where(
                Job.id.in_(reset_needed),
                or_(already_queued, and_(Job.id.in_(needed), or_(intent, fresh_job_clause()))),
                or_(intent, already_priority, Job.id.not_in(sorted(filtered) or [-1])),
            )
            statement = pg_insert(JobAnalysisQueue).from_select(['job_id', 'queued_at', 'priority'], eligible)
            # A newer queued_at tells an in-flight analysis of the old text not to dequeue.
            # Reset pre-rank similarity when its text, title or eligibility inputs changed.
            session.execute(statement.on_conflict_do_update(
                index_elements=['job_id'],
                set_={
                    'retry_at': None,
                    'queued_at': statement.excluded.queued_at,
                    'priority': or_(JobAnalysisQueue.priority, statement.excluded.priority),
                    'similarity': None,
                    'raw_similarity': None,
                    'profile_set_hash': None,
                },
            ))
        if keep_needed:
            eligible = select(Job.id, literal(utcnow()), intent).where(
                Job.id.in_(keep_needed),
                or_(intent, already_priority, fresh_job_clause()),
                or_(intent, already_priority, Job.id.not_in(sorted(filtered) or [-1])),
            )
            statement = pg_insert(JobAnalysisQueue).from_select(['job_id', 'queued_at', 'priority'], eligible)
            # Non-text edits (salary, dates, etc.) preserve cached pre-rank similarity.
            session.execute(statement.on_conflict_do_update(
                index_elements=['job_id'],
                set_={'priority': True},
                where=and_(JobAnalysisQueue.priority.is_(False), statement.excluded.priority.is_(True)),
            ))
    # Reopened postings keep their analysis, but their pair evidence may have been
    # dropped while closed: queue pairs without evidence for the current output.
    analysed = [job.id for job in jobs if job.is_active and job.id in stored and job.id not in stale
                and stored[job.id][1] in ('ok', 'stale')]
    if filtered and analysed:
        from hiring_scraper.app.analysis_gate import user_intent_job_exists as _intent
        wanted = set(session.scalars(select(Job.id).where(
            Job.id.in_(sorted(filtered & set(analysed))), _intent(Job.id))))
        analysed = [job_id for job_id in analysed if job_id not in filtered or job_id in wanted]
    if analysed:
        queue_missing_evidence(session, analysed)


def current_evidence_clause():
    """SQL: the profile/job pair has evidence for the posting's current analysis and,
    when the profile's CV lines are indexed, for its current CV lines."""
    from hiring_scraper.app.models import ProfileEvidenceUnits
    from hiring_scraper.matching_v3.evidence import VERSION as EVIDENCE_VERSION
    units = select(ProfileEvidenceUnits.source_hash).where(
        ProfileEvidenceUnits.profile_id == UserProfile.id).scalar_subquery()
    return exists(select(1).where(
        MatchEvidence.profile_id == UserProfile.id, MatchEvidence.job_id == JobAnalysis.job_id,
        MatchEvidence.version == EVIDENCE_VERSION, MatchEvidence.analysis_hash == JobAnalysis.result_hash,
        func.coalesce(units, MatchEvidence.units_hash) == MatchEvidence.units_hash))


def queue_missing_evidence(session: Session, job_ids=None, *, extra_where=()) -> None:
    """Queue pair evidence for analysed postings that lack it for their current inputs."""
    from hiring_scraper.app.match_documents import USABLE_ANALYSIS_STATUSES
    missing = (select(UserProfile.id, JobAnalysis.job_id, func.clock_timestamp())
               .select_from(JobAnalysis).join(UserProfile, true())
               .where(JobAnalysis.status.in_(USABLE_ANALYSIS_STATUSES), ~current_evidence_clause(), *extra_where))
    if job_ids is not None:
        missing = missing.where(JobAnalysis.job_id.in_(sorted(set(job_ids))))
    session.execute(pg_insert(MatchEvidenceQueue).from_select(
        ['profile_id', 'job_id', 'queued_at'], missing).on_conflict_do_nothing())


def _bump_profiles(session: Session, profile_ids) -> None:
    """Invalidate in-flight publications for these profiles (see models.hold_profiles)."""
    session.execute(update(UserProfile).where(UserProfile.id.in_(sorted(profile_ids)))
                    .values(source_version=UserProfile.source_version + 1))


def jobs_changed(session: Session, job_ids: Iterable[int]) -> None:
    """Declare created, edited, closed or deleted jobs (including their locations).

    Flags job analyses whose inputs changed, queues the jobs for rematching and marks
    search snapshots stale. Lock the rows first with ``reserve_job_source_rows``
    when writing more than one job.
    """
    ids = _ids(job_ids)
    if not ids:
        return
    session.flush()
    _declare(session, 'job', ids)
    jobs = session.scalars(
        select(Job).where(Job.id.in_(ids)).options(
            selectinload(Job.locations), joinedload(Job.feed).joinedload(JobFeed.company),
            joinedload(Job.employer_company))
        .execution_options(populate_existing=True)
    ).all()
    if jobs:
        from hiring_scraper.app import scrape_filter, sheet_matching
        sheet_matching.refresh_jobs(session, jobs)
        scrape_filter.stamp(session, jobs)
        _mark_stale_analyses(session, jobs, scrape_filter.filtered_ids(session, ids))
        _queue_rematch(session, [job.id for job in jobs])
    session.info[_DIRTY] = True


def filters_changed(session: Session, jobs: list[Job]) -> None:
    """Postings whose profile filter verdict changed (``scrape_filter.reconcile_once``).

    Queue or drop their analysis and evidence work and rematch them. Browse
    snapshots do not use the verdict, so the search generation stays.
    """
    if not jobs:
        return
    from hiring_scraper.app import scrape_filter
    ids = [job.id for job in jobs]
    _mark_stale_analyses(session, jobs, scrape_filter.filtered_ids(session, ids))
    _queue_rematch(session, ids)


def _recheck_filters(session: Session, job_ids_query) -> None:
    """Mark location verdicts of postings whose feed or company changed for a re-check.

    The area and country checks fall back to the company's country and state when
    a posting names no workplace. ``scrape_filter.reconcile_once`` re-evaluates
    marked verdicts in bounded pages; only ``job_filters`` rows are written here.
    """
    from hiring_scraper.app.models import JobFilter
    from hiring_scraper.app.scrape_filter import LOCATION_REASONS, RECHECK_MARK
    session.execute(update(JobFilter).where(
        JobFilter.job_id.in_(job_ids_query), JobFilter.reason.in_(LOCATION_REASONS),
        JobFilter.spec_hash != RECHECK_MARK).values(spec_hash=RECHECK_MARK))


def feeds_changed(session: Session, feed_ids: Iterable[int]) -> None:
    """Declare feed edits (owner, provider, tenant or source revision).

    Company, provider and tenant edits queue the feed's active jobs for matching
    and vacancy identity indexing. A source revision alone invalidates search snapshots.
    """
    ids = _ids(feed_ids)
    if not ids:
        return
    session.flush()
    _declare(session, 'feed', ids)
    flushed = session.info.get(_FLUSHED_FEEDS, set())
    match_feeds = session.info.get(_MATCH_FEEDS, set())
    rematch_ids = [feed_id for feed_id in ids if feed_id in match_feeds or feed_id not in flushed]
    if rematch_ids:
        affected = select(Job.id).where(Job.feed_id.in_(rematch_ids), Job.is_active.is_(True))
        _recheck_filters(session, affected)
        _queue_rematch(session, affected)
    session.info[_DIRTY] = True


def companies_changed(session: Session, company_ids: Iterable[int]) -> None:
    """Declare company edits that change search facts (name, domain, state, ...).

    Only active jobs of companies whose match-relevant fields (``state``,
    ``country_code``, ``category``, ``source``) changed are queued for rematching;
    name and domain edits only invalidate search snapshots.
    """
    ids = _ids(company_ids)
    if not ids:
        return
    session.flush()
    _declare(session, 'company', ids)
    flushed = session.info.get(_FLUSHED_COMPANIES, set())
    match_companies = session.info.get(_MATCH_COMPANIES, set())
    rematch_ids = [cid for cid in ids if cid in match_companies or cid not in flushed]
    if rematch_ids:
        feeds = select(JobFeed.id).where(JobFeed.company_id.in_(rematch_ids))
        affected = select(Job.id).where(
            Job.is_active.is_(True),
            Job.feed_id.in_(feeds) | Job.employer_company_id.in_(rematch_ids),
        )
        _recheck_filters(session, affected)
        _queue_rematch(session, affected)
    session.info[_DIRTY] = True


def profile_changed(
    session: Session,
    profile_id: int,
    *,
    career_facts_changed: bool = False,
    presentation_only: bool = False,
) -> None:
    """Declare edits to a profile's preferences or CV.

    Marks its Journey index stale when ``career_facts_changed``; the job analysis
    worker notices changed CV lines by hash and refreshes the pair evidence. When
    ``presentation_only`` is true (only ``min_match_score`` / ``include_unknown``
    or non-scoring fields changed), bumps ``source_version`` to serialize against
    in-flight workers without touching ``match_index_version``. Browse snapshots
    are profileless, so profile edits do not bump the global search generation;
    a missing default-area snapshot is queued for prewarm directly instead.
    """
    session.flush()
    _declare(session, 'profile', [profile_id])
    # The version bump locks the row until commit; publishers verify the version.
    _bump_profiles(session, [profile_id])
    if presentation_only:
        return
    profile = session.scalar(select(UserProfile).where(UserProfile.id == profile_id)
                             .execution_options(populate_existing=True))
    if profile is None:
        return
    if career_facts_changed:
        profile.match_index_version = None
    from hiring_scraper.app.search_snapshots import enqueue_profile_area_prewarm
    enqueue_profile_area_prewarm(session, profile)


def analysis_changed(session: Session, job_ids: Iterable[int]) -> None:
    """Declare published job analyses or pair evidence: rematch those jobs.

    Browse snapshots are profileless and do not read analyses or evidence, so
    publishing model outputs does not bump the global search generation.
    """
    jobs = _ids(job_ids)
    if not jobs:
        return
    session.flush()
    _declare(session, 'job', jobs)
    _queue_rematch(session, jobs)


def finish(session: Session) -> None:
    """Publish a new search generation if anything search-relevant changed.

    Call last, right before commit: it takes the shared generation lock, which
    must not be held while writing source rows.
    """
    session.flush()
    if not session.info.pop(_DIRTY, False):
        return
    connection = session.connection()
    # Serialize sequence allocation with commit, including an empty table.
    # Otherwise a lower sequence ID committing later can miss invalidation.
    connection.execute(text("SELECT pg_advisory_xact_lock(85793011, 2)"))
    connection.execute(insert(JobSearchState).values())
    generation = connection.execute(select(JobSearchState.id).order_by(JobSearchState.id.desc()).limit(1)).scalar_one()
    connection.execute(delete(JobSearchState).where(JobSearchState.id < generation))
    session.info['source_changes_finished'] = True


# --- Detection only: find write paths that forgot to declare -----------------

def _changed(session: Session, item) -> bool:
    fields = TRACKED_FIELDS[type(item)]
    if item in session.new or item in session.deleted:
        return True
    state = inspect(item)
    if type(item) is Job and state.attrs.locations.history.has_changes():
        return True
    return any(state.attrs[name].history.has_changes() for name in fields)


def _from_test_code() -> bool:
    """Whether the innermost non-library caller is test code (fixtures seed rows directly)."""
    import sys
    frame = sys._getframe(2)
    while frame is not None:
        path = frame.f_code.co_filename.replace('\\', '/')
        if '/hiring_scraper/' in path and not path.endswith(('/source_changes.py', '/models.py')):
            return False
        if '/tests/' in path:
            return True
        frame = frame.f_back
    return False


def _job_prerank_inputs_changed(session: Session, item: Job) -> bool:
    from hiring_scraper.app.analysis_gate import PRERANK_JOB_FIELDS, rule_out_posting_text_inputs

    if item in session.new:
        return True
    state = inspect(item)
    if any(state.attrs[name].history.has_changes() for name in PRERANK_JOB_FIELDS):
        return True
    if state.attrs.locations.history.has_changes():
        return True
    desc_history = state.attrs['description'].history
    meta_history = state.attrs['raw_metadata'].history
    if not desc_history.has_changes() and not meta_history.has_changes():
        return False
    from hiring_scraper.job_analysis import job_lines, source_hash
    if any(history.has_changes() and not history.deleted for history in (desc_history, meta_history)):
        return True
    old_description = desc_history.deleted[0] if desc_history.deleted else item.description
    old_metadata = meta_history.deleted[0] if meta_history.deleted else item.raw_metadata
    if rule_out_posting_text_inputs(old_description, old_metadata) != rule_out_posting_text_inputs(
        item.description, item.raw_metadata
    ):
        return True
    old_hash = source_hash(job_lines({'title': item.title, 'description': old_description, 'raw_metadata': old_metadata}))
    new_hash = source_hash(job_lines({'title': item.title, 'description': item.description, 'raw_metadata': item.raw_metadata}))
    return old_hash != new_hash


def _location_job_ids(location: JobLocation) -> set[int]:
    state = inspect(location)
    owner_ids = (*state.attrs.job_id.history.deleted, location.job_id)
    owners = (*state.attrs.job.history.deleted, *state.attrs.job.history.added)
    return {value for value in (*owner_ids, *(owner.id for owner in owners if owner is not None))
            if value is not None}


def _invalidate_ingestion_hashes(session: Session, _flush_context, _instances) -> None:
    """Invalidate source hashes on edits that do not supply a fresh ingestion hash."""
    from hiring_scraper.app.job_ingestion import JOB_CONTENT_FIELDS

    jobs = set()
    location_job_ids = set()
    job_fields = (*JOB_CONTENT_FIELDS, 'feed_id', 'feed', 'employer_company_id', 'employer_company', 'locations')
    for item in (*session.new, *session.dirty, *session.deleted):
        state = inspect(item)
        if isinstance(item, Job) and item not in session.deleted and any(
            state.attrs[name].history.has_changes() for name in job_fields
        ):
            jobs.add(item)
        elif isinstance(item, JobLocation) and _changed(session, item):
            location_job_ids.update(_location_job_ids(item))
    location_job_ids.difference_update(job.id for job in jobs)
    if location_job_ids:
        jobs.update(session.scalars(select(Job).where(
            Job.id.in_(location_job_ids), Job.source_content_hash.is_not(None),
        )))
    for job in jobs.difference(session.deleted):
        # Ingestion supplies a hash in the same flush as its covered values.
        if not inspect(job).attrs.source_content_hash.history.has_changes():
            job.source_content_hash = None


def _record_field_changes(session: Session) -> None:
    """Record narrow change flags from live ORM attribute history during flush."""
    from hiring_scraper.app.analysis_gate import PRERANK_LOCATION_FIELDS

    prerank_changed = session.info.setdefault(_PRERANK_INPUT_CHANGED, set())
    flushed_feeds = session.info.setdefault(_FLUSHED_FEEDS, set())
    match_feeds = session.info.setdefault(_MATCH_FEEDS, set())
    flushed_companies = session.info.setdefault(_FLUSHED_COMPANIES, set())
    match_companies = session.info.setdefault(_MATCH_COMPANIES, set())
    for item in (*session.new, *session.dirty, *session.deleted):
        if isinstance(item, Job):
            if item not in session.deleted and item.id is not None and _job_prerank_inputs_changed(session, item):
                prerank_changed.add(item.id)
        elif isinstance(item, JobLocation):
            if item in session.new or item in session.deleted or any(
                inspect(item).attrs[name].history.has_changes() for name in (*PRERANK_LOCATION_FIELDS, 'job')
            ):
                prerank_changed.update(_location_job_ids(item))
        elif isinstance(item, JobFeed) and item.id is not None:
            flushed_feeds.add(item.id)
            if item not in session.new:
                state = inspect(item)
                if item in session.deleted or any(state.attrs[name].history.has_changes() for name in FEED_MATCH_FIELDS):
                    match_feeds.add(item.id)
        elif isinstance(item, Company) and item.id is not None:
            flushed_companies.add(item.id)
            if item not in session.new:
                state = inspect(item)
                if item in session.deleted or any(state.attrs[name].history.has_changes() for name in COMPANY_MATCH_FIELDS):
                    match_companies.add(item.id)


def _detect(session: Session, _flush_context) -> None:
    _record_field_changes(session)
    # Strict mode checks application write paths; test fixtures that insert
    # rows directly simulate existing data and are not write paths.
    if strict() and _from_test_code():
        return
    detected = session.info.setdefault(_DETECTED, set())
    deleted_profiles = {item.id for item in session.deleted if isinstance(item, UserProfile)}
    for item in (*session.new, *session.dirty, *session.deleted):
        if type(item) not in TRACKED_FIELDS or not _changed(session, item):
            continue
        # Evidence deleted with its profile changes no job's inputs.
        if (item in session.deleted and isinstance(item, MatchEvidence)
                and item.profile_id in deleted_profiles):
            continue
        if isinstance(item, Job):
            detected.add(('job', item.id))
        elif isinstance(item, JobLocation):
            detected.add(('job', item.job_id or (item.job.id if item.job is not None else None)))
        elif isinstance(item, JobFeed):
            detected.add(('feed', item.id))
        elif isinstance(item, Company):
            detected.add(('company', item.id))
        elif isinstance(item, UserProfile):
            if item not in session.new:  # a new profile has nothing derived yet
                detected.add(('profile', item.id))
        elif isinstance(item, ProfileCV):
            detected.add(('profile', item.profile_id or (item.profile.id if item.profile is not None else None)))
        elif isinstance(item, (JobAnalysis, MatchEvidence)):
            detected.add(('job', item.job_id))


def _verify(session: Session) -> None:
    detected = {pair for pair in session.info.get(_DETECTED, set()) if pair[1] is not None}
    declared = session.info.get(_DECLARED, set())
    missing = sorted(detected - declared)
    problems = []
    if missing:
        problems.append('undeclared source changes ' + ', '.join(f'{kind}:{key}' for kind, key in missing[:20]))
    if not problems:
        return
    message = 'Derived data may be stale: ' + '; '.join(problems)
    if strict():
        raise RuntimeError(message)
    LOG.error(message)


def _reset(session: Session) -> None:
    for key in (
        _DECLARED,
        _DETECTED,
        _DIRTY,
        _PRERANK_INPUT_CHANGED,
        _FLUSHED_FEEDS,
        _MATCH_FEEDS,
        _FLUSHED_COMPANIES,
        _MATCH_COMPANIES,
        'source_changes_finished',
    ):
        session.info.pop(key, None)


def _before_commit(session: Session) -> None:
    # SQLAlchemy also fires this when a savepoint is released: verify and
    # publish only at the outer commit.
    if session.in_nested_transaction():
        return
    session.flush()
    _verify(session)
    finish(session)  # only acts when this transaction declared changes


def _transaction_end(session: Session, transaction) -> None:
    # Savepoint rollbacks/releases keep the outer transaction's bookkeeping.
    if transaction.parent is None:
        _reset(session)


event.listen(Session, "before_flush", _invalidate_ingestion_hashes)
event.listen(Session, "after_flush", _detect)
event.listen(Session, "before_commit", _before_commit)
event.listen(Session, "after_transaction_end", _transaction_end)
