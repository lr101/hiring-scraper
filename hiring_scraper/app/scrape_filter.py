"""Apply the profile's deterministic filters when postings are scraped.

Only rules that already hide a posting from the profile, whatever the local LLM
would extract, are applied here, so filtering changes no visible result:

- ``foreign_only``: every stated workplace is outside the analysis country and
  the posting is not open to remote work from it;
- ``gated_out``: the eligibility gates (excluded title terms, explicit language,
  location or work-permit conflicts) hide it for the profile;
- ``outside_area``: the profile set a search area and the posting is outside it
  (after the unknown-location fallback Journey uses);
- ``expired``: its stated deadline has passed.

Two tiers:

1. A **new** posting whose every workplace is abroad is not stored at all
   (:func:`drop_new_posting`). It still counts as seen, so the closure invariant is
   untouched, and a stored posting is never dropped.
2. A stored posting the filter hides gets a ``job_filters`` row. It skips LLM
   analysis, pair evidence and match rows, unless the user saved or progressed
   it. :func:`reconcile_once` re-checks active postings in bounded pages
   after the profile's filter inputs change, so widening the search area rematches
   stored postings within minutes instead of waiting for their next scan (their
   analysis follows the usual freshness rules).

A posting without a description is not filtered: it stays matchable as before,
and the analysis pre-rank already skips it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import delete, exists, func, or_, select, true, update
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy.dialects.postgresql import insert as pg_insert

from hiring_scraper.app.models import Job, JobFeed, JobFilter, ScrapeFilterProgress, UserProfile, utcnow

LOG = logging.getLogger(__name__)

FILTER_VERSION = 'scrape-filter-2'
RECONCILE_PAGE_SIZE = 500
# Ingestion transactions that loaded the old spec commit well within this.
RECHECK_WINDOW = timedelta(minutes=15)
# ``job_filters.spec_hash`` value asking for a re-check (feed or company edits);
# a partial index keeps finding them cheap.
RECHECK_MARK = ''
# Verdicts that can depend on the company's country and state.
LOCATION_REASONS = ('foreign_only', 'outside_area')
_PROGRESS_KEY = 'jobs'
_SESSION_SPEC = 'scrape_filter_spec'


def enabled() -> bool:
    return os.getenv('SCRAPE_FILTER', '1').strip().lower() not in {'0', 'false', 'no', 'off'}


def drop_foreign_enabled() -> bool:
    return enabled() and os.getenv('INGEST_SKIP_FOREIGN_ONLY', '1').strip().lower() not in {
        '0', 'false', 'no', 'off'}


class FilterSpec:
    """The filter inputs of every profile, loaded once per transaction."""

    def __init__(self, profiles):
        from hiring_scraper.app.analysis_gate import analysis_country
        self.profiles = list(profiles)
        self.country = analysis_country()
        self.preferences = [profile.matching_preferences for profile in self.profiles]
        self.areas = [prefs.get('search_area') for prefs in self.preferences]
        payload = {
            'version': FILTER_VERSION,
            'enabled': enabled(),
            'country': self.country,
            'gates': [_gate_inputs(profile) for profile in self.profiles],
            'areas': [_area_inputs(area) for area in self.areas],
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str)
        self.hash = hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:16]

    def reason(self, job) -> str | None:
        """Why this posting is hidden for every profile, or None."""
        from hiring_scraper.app.board_scope import expiry
        from hiring_scraper.app.enrichment import current_enrichment, job_input
        from hiring_scraper.app.job_search import profile_area_scope
        from hiring_scraper.gates import evaluate_gates

        if not self.profiles or not enabled():
            return None
        if works_only_abroad(job, self.country):
            return 'foreign_only'
        if expiry(job)['expired']:
            return 'expired'
        source, enrichment = job_input(job), current_enrichment(job)
        if all(not evaluate_gates(source, prefs, enrichment)['eligible'] for prefs in self.preferences):
            return 'gated_out'
        if all(_has_area(area) and not profile_area_scope(job, prefs)['eligible']
               for area, prefs in zip(self.areas, self.preferences)):
            return 'outside_area'
        return None


def works_only_abroad(job, country) -> bool:
    """Stricter than ``board_scope.workplace_outside_country``: filtering is not shown
    to the user (and tier 1 discards the posting), so a remote posting counts as
    abroad only when every stated restriction resolves to countries without ``country``.
    An unrecognised region ("Europe", "EMEA") keeps the posting."""
    from hiring_scraper.app.board_scope import _remote_scope, country_code, fully_remote, workplace_outside_country
    country = country_code(country)
    if not country:
        return False
    if fully_remote(job):
        countries, unresolved = _remote_scope(job)
        return bool(countries) and not unresolved and country not in countries
    return workplace_outside_country(job, country)


def _gate_inputs(profile) -> dict:
    from hiring_scraper.app.analysis_gate import profile_prerank_inputs
    return profile_prerank_inputs(profile)


def _has_area(area) -> bool:
    """A real local search area (country- or state-wide searches are not filtered)."""
    if not isinstance(area, dict):
        return False
    if area.get('search_scope') in ('country', 'state') or area.get('type') in ('country', 'state'):
        return False
    try:
        float(area['latitude']), float(area['longitude']), float(area['radius_km'])
    except (KeyError, TypeError, ValueError):
        return False
    return True


def _area_inputs(area) -> dict | None:
    if not _has_area(area):
        return None
    return {name: area.get(name) for name in ('latitude', 'longitude', 'radius_km', 'city', 'country_code',
                                         'search_scope', 'type')}


def load_spec(session: Session) -> FilterSpec:
    """The current filter spec, cached for the rest of this transaction."""
    spec = session.info.get(_SESSION_SPEC)
    if spec is None:
        spec = FilterSpec(session.scalars(select(UserProfile).order_by(UserProfile.id)).all())
        session.info[_SESSION_SPEC] = spec
    return spec


def forget_spec(session: Session) -> None:
    session.info.pop(_SESSION_SPEC, None)


def drop_new_posting(fields: dict, locations: list[dict], country: str | None = None) -> bool:
    """Whether a posting that is not stored yet works only abroad (tier 1)."""
    from hiring_scraper.app.analysis_gate import analysis_country
    if not drop_foreign_enabled():
        return False
    country = analysis_country() if country is None else country
    if not country:
        return False
    candidate = SimpleNamespace(
        title=fields.get('title'),
        location_text=fields.get('location_text'),
        is_remote=bool(fields.get('is_remote')),
        work_arrangement=fields.get('work_arrangement'),
        raw_metadata=fields.get('raw_metadata') or {},
        description=fields.get('description'),
        locations=[SimpleNamespace(
            label=row.get('label'), latitude=row.get('latitude'), longitude=row.get('longitude'),
            precision=row.get('precision'), country_code=row.get('country_code'),
        ) for row in locations],
    )
    return works_only_abroad(candidate, country)


def stamp(session: Session, jobs: list[Job]) -> dict[int, tuple[str | None, str | None]]:
    """Store the current filter verdict of ``jobs``; return ``{id: (old, new)}`` for changed ones.

    Only filtered postings have a ``job_filters`` row, and only changed verdicts
    are written. A closed posting keeps its last verdict. The caller holds the
    job rows (ingestion and source declarations already lock them).
    """
    changed = _changes(session, jobs)
    cleared = sorted(job_id for job_id, (_, new) in changed.items() if new is None)
    if cleared:
        session.execute(delete(JobFilter).where(JobFilter.job_id.in_(cleared)))
    spec_hash = load_spec(session).hash
    rows = [{'job_id': job_id, 'reason': new, 'spec_hash': spec_hash, 'checked_at': utcnow()}
            for job_id, (_, new) in sorted(changed.items()) if new is not None]
    if rows:
        statement = pg_insert(JobFilter).values(rows)
        session.execute(statement.on_conflict_do_update(index_elements=['job_id'], set_={
            'reason': statement.excluded.reason, 'spec_hash': statement.excluded.spec_hash,
            'checked_at': statement.excluded.checked_at}))
    return changed


def _changes(session: Session, jobs: list[Job]) -> dict[int, tuple[str | None, str | None]]:
    active = [job for job in jobs if job.is_active]
    if not active:
        return {}
    spec = load_spec(session)
    current = dict(session.execute(select(JobFilter.job_id, JobFilter.reason).where(
        JobFilter.job_id.in_(sorted({job.id for job in active})))).all())
    changed = {}
    for job in active:
        reason = spec.reason(job)
        if reason != current.get(job.id):
            changed[job.id] = (current.get(job.id), reason)
    return changed


def filtered_ids(session: Session, job_ids) -> set[int]:
    """Jobs the profile filter currently hides."""
    ids = sorted({int(job_id) for job_id in job_ids})
    if not ids or not enabled():
        return set()
    return set(session.scalars(select(JobFilter.job_id).where(JobFilter.job_id.in_(ids))))


def visible_clause(job_id_col):
    """SQL: the filter does not hide this posting, or the user saved or progressed it.

    Every queue writer uses it, so a worker restart cannot re-queue filtered postings.
    With ``SCRAPE_FILTER=0`` stored verdicts are ignored at once; the sweep then
    clears them.
    """
    from hiring_scraper.app.analysis_gate import user_intent_job_exists
    if not enabled():
        return true()
    return or_(~exists(select(1).where(JobFilter.job_id == job_id_col)), user_intent_job_exists(job_id_col))


def _profiles_key(session: Session) -> str:
    from hiring_scraper.app.analysis_gate import analysis_country
    rows = session.execute(select(UserProfile.id, UserProfile.source_version).order_by(UserProfile.id)).all()
    payload = [FILTER_VERSION, analysis_country(), enabled(), [list(row) for row in rows]]
    return hashlib.sha256(json.dumps(payload, default=str).encode()).hexdigest()[:16]


def _load(session: Session, ids) -> list[Job]:
    return session.scalars(select(Job).where(Job.id.in_(list(ids)), Job.is_active.is_(True)).options(
        selectinload(Job.locations), joinedload(Job.feed).joinedload(JobFeed.company),
        joinedload(Job.employer_company)).order_by(Job.id).execution_options(populate_existing=True)).unique().all()


def reconcile_once(session_factory=None) -> bool:
    """Re-check one page of active postings after the filter inputs changed.

    Idle cost is two tiny queries: the profiles' source versions are compared with
    the last completed sweep before any filter is evaluated. A profile edit that
    leaves the filter inputs alone completes at once. For ``RECHECK_WINDOW`` after a
    sweep completes, verdicts stamped under an older spec (an ingestion that loaded
    the profile before the edit and committed after the sweep passed it) are re-checked.
    """
    from hiring_scraper.app.database import SessionLocal

    with (session_factory or SessionLocal)() as session:
        if not session.scalar(select(func.pg_try_advisory_xact_lock(85793011, 11))):
            return False
        key = _profiles_key(session)
        progress = session.get(ScrapeFilterProgress, _PROGRESS_KEY)
        now = utcnow()
        if progress is not None and progress.profiles_key == key and progress.cursor is None:
            if progress.recheck_until is not None and progress.recheck_until > now:
                stale = JobFilter.spec_hash != progress.spec_hash
            else:
                stale = JobFilter.spec_hash == RECHECK_MARK
            ids = session.scalars(select(JobFilter.job_id).where(stale)
                                  .order_by(JobFilter.job_id).limit(RECONCILE_PAGE_SIZE)).all()
            if not ids:
                return False
            spec = load_spec(session)
            _recheck(session, ids, spec)
            session.commit()
            return True
        spec = load_spec(session)
        recheck_until = progress.recheck_until if progress is not None else None
        if progress is None or progress.spec_hash != spec.hash:
            cursor = 0
        elif progress.cursor is None:
            # Profiles changed, but not their filter inputs: nothing to re-check.
            _save_progress(session, key, spec.hash, None, recheck_until)
            session.commit()
            return False
        else:
            cursor = progress.cursor
        ids = session.scalars(select(Job.id).where(Job.is_active.is_(True), Job.id > cursor)
                              .order_by(Job.id).limit(RECONCILE_PAGE_SIZE)).all()
        if ids:
            _recheck(session, ids, spec)
        next_cursor = ids[-1] if len(ids) == RECONCILE_PAGE_SIZE else None
        if next_cursor is None:
            recheck_until = now + RECHECK_WINDOW
        _save_progress(session, key, spec.hash, next_cursor, recheck_until)
        session.commit()
        return True


def _recheck(session: Session, ids, spec: FilterSpec) -> None:
    """Evaluate without locks; lock and re-evaluate only postings whose verdict moves."""
    from hiring_scraper.app import source_changes
    from hiring_scraper.app.models import reserve_job_source_rows

    moving = sorted(_changes(session, _load(session, ids)))
    if moving:
        reserve_job_source_rows(session, moving)
        jobs = _load(session, moving)
        changed = stamp(session, jobs)
        if changed:
            source_changes.filters_changed(session, [job for job in jobs if job.id in changed])
    # Unchanged verdicts on this page now hold under the current spec.
    session.execute(update(JobFilter).where(JobFilter.job_id.in_(list(ids)), JobFilter.spec_hash != spec.hash)
                    .values(spec_hash=spec.hash))


def _save_progress(session: Session, key: str, spec_hash: str, cursor: int | None, recheck_until=None) -> None:
    statement = pg_insert(ScrapeFilterProgress).values(
        key=_PROGRESS_KEY, profiles_key=key, spec_hash=spec_hash, cursor=cursor, recheck_until=recheck_until,
        updated_at=utcnow())
    session.execute(statement.on_conflict_do_update(index_elements=['key'], set_={
        'profiles_key': statement.excluded.profiles_key,
        'spec_hash': statement.excluded.spec_hash,
        'cursor': statement.excluded.cursor,
        'recheck_until': statement.excluded.recheck_until,
        'updated_at': statement.excluded.updated_at,
    }))
