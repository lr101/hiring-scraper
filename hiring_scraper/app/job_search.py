from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from tempfile import SpooledTemporaryFile
from typing import Callable

from sqlalchemy import Text, and_, case, cast, delete, func, or_, select, text, tuple_
from sqlalchemy.orm import Session, joinedload, lazyload, selectinload

from hiring_scraper.app import source_changes
from hiring_scraper.app.database import dialect_insert, SessionLocal
from hiring_scraper.app.analysis_gate import load_feedback_centroids, load_journey_feedback
from hiring_scraper.app.board_scope import geographic_scope, unknown_location_scope
from hiring_scraper.app.application_deduplication import (
    consolidate_application_duplicates, index_vacancy_identities, reserve_vacancy_identity_writer,
)
from hiring_scraper.app.enrichment import current_enrichment, job_input
from hiring_scraper.app.match_compute import (
    active_matcher_version,
    compute_match,
    current_score_version,
    job_revision,
    load_stored_match_snapshots,
    match_input_hash,
    match_row_payload,
    snapshot_explanation_is_current,
)
from hiring_scraper.app.models import (
    ProfileIndexChanged, hold_profiles,
    Company, Job, JobApplication, JobFeed, JobLocation, JobSearchState, MatchDirtyJob,
    JobAnalysis, JobFilter, MatchEvidence, ProfileMatchProgress, ProfileJobMatch, UserProfile, utcnow,
    reserve_job_source_rows,
)
from hiring_scraper.app.match_documents import load_match_documents
from hiring_scraper.matching_v3 import match_job_v3

match_job = match_job_v3
_DEFAULT_MATCH_JOB = match_job
PRESENTATION_MATCHING_DEFAULT_KEYS = frozenset({"min_match_score", "include_unknown"})

_PENDING_MATCH_MAX_BYTES = 1_048_576
_MATCH_JOB_BATCH_SIZE = 500
_MATCH_PROFILE_BATCH_SIZE = 100
_MATCH_WORK_PAGE_SIZE = 100
FEEDBACK_CHECK_SECONDS = 60.0
_FEEDBACK_SWEEP_PREFIX = 'feedback:'
_FEEDBACK_CLOCK = {'next_check': 0.0}


_JOB_MATCH_FIELDS = {
    "feed_id", "employer_company_id", "title", "url", "description", "location_text",
    "is_remote", "work_arrangement", "employment_type", "schedule", "department",
    "seniority", "date_posted", "salary", "raw_metadata", "enrichment", "first_seen_at",
    "is_active",
}


def job_search_signature(job: Job) -> str:
    fields = {name: getattr(job, name) for name in _JOB_MATCH_FIELDS}
    locations = [(
        location.label, location.latitude, location.longitude,
        location.precision, location.country_code,
    ) for location in job.locations]
    if len(locations) > 1:
        locations.sort(key=lambda row: json.dumps(row, default=str))
    fields["locations"] = locations
    return json.dumps(fields, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)


def replace_job_locations(job: Job, rows: list[dict]) -> None:
    def key(value):
        return tuple(value.get(name) for name in
                     ("label", "latitude", "longitude", "precision", "country_code"))

    previous: dict[tuple, list[JobLocation]] = {}
    for location in job.locations:
        previous.setdefault(key({
            "label": location.label,
            "latitude": location.latitude,
            "longitude": location.longitude,
            "precision": location.precision,
            "country_code": location.country_code,
        }), []).append(location)
    updated = []
    for row in rows:
        identity = key(row)
        matches = previous.get(identity)
        if matches:
            updated.append(matches.pop())
        else:
            updated.append(JobLocation(**{name: row.get(name) for name in
                ("label", "latitude", "longitude", "precision", "country_code")}))
    if len(updated) != len(job.locations) or any(previous.values()):
        job.locations[:] = updated


def scoring_preferences(matching_preferences: dict) -> dict:
    prefs = dict(matching_preferences or {})
    defaults = prefs.get("matching_defaults")
    if isinstance(defaults, dict):
        scoring_defaults = {
            key: value for key, value in defaults.items()
            if key not in PRESENTATION_MATCHING_DEFAULT_KEYS
        }
        if scoring_defaults:
            prefs["matching_defaults"] = scoring_defaults
        else:
            prefs.pop("matching_defaults", None)
    return prefs


def _profile_index_version(profile: UserProfile) -> str:
    payload = json.dumps({
        "matcher": active_matcher_version(),
        "preferences": scoring_preferences(profile.matching_preferences),
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def profile_match_index_stale(profile: UserProfile) -> bool:
    return profile.match_index_version != _profile_index_version(profile)


def _match_worker_owner(session: Session) -> bool:
    return bool(session.scalar(text('SELECT pg_try_advisory_xact_lock(85793011, 4)')))


def refresh_profile_match_indexes_once() -> bool:
    with SessionLocal() as session:
        if not _match_worker_owner(session):
            return False
        profiles = session.scalars(
            select(UserProfile)
            .options(lazyload(UserProfile.cv), lazyload(UserProfile.attachments))
            .order_by(UserProfile.id)
        ).all()
        progress = {row.profile_id: row for row in session.scalars(select(ProfileMatchProgress))}
        stale = [p for p in profiles if profile_match_index_stale(p)]
        pending = [p for p in profiles if p.presentation_refresh_pending and not profile_match_index_stale(p)]
        if pending:
            return _apply_pending_presentation_refresh(session, pending[0])
        if not stale:
            return _refresh_feedback_matches(session, profiles, progress)
        profile = min(stale, key=lambda p: (p.id in progress,
            progress[p.id].advanced_at.isoformat() if p.id in progress else '', p.id))
        version = _profile_index_version(profile)
        expected_source = {profile.id: profile.source_version}
        state = progress.get(profile.id)
        checkpoint = ((state.version, state.cursor, state.high_water, state.advanced_at)
                      if state is not None else None)
        if state is None or state.version != version:
            state = ProfileMatchProgress(profile_id=profile.id, version=version, cursor=0,
                high_water=int(session.scalar(select(func.max(Job.id)).where(Job.is_active.is_(True))) or 0))
        ids = session.scalars(select(Job.id).where(
            Job.is_active.is_(True),
            Job.id > state.cursor, Job.id <= state.high_water).order_by(Job.id)
            .limit(_MATCH_WORK_PAGE_SIZE)).all()
        _refresh_application_matches_for_jobs(session, ids, profile_ids=[profile.id], verify_sources=True,
                                              exclusive_profiles=True)
        hold_profiles(session, expected_source, wait=False, exclusive=True)
        locked = session.get(UserProfile, profile.id, populate_existing=True)
        if locked is None or _profile_index_version(locked) != version:
            raise ProfileIndexChanged('Profile changed during inventory page')
        persisted = session.execute(select(ProfileMatchProgress.version, ProfileMatchProgress.cursor,
            ProfileMatchProgress.high_water, ProfileMatchProgress.advanced_at).where(
                ProfileMatchProgress.profile_id == profile.id)).one_or_none()
        if (tuple(persisted) if persisted is not None else None) != checkpoint:
            raise ProfileIndexChanged('Backfill checkpoint was reset during matching')
        state.cursor = ids[-1] if ids else state.high_water
        state.advanced_at = utcnow()
        if len(ids) < _MATCH_WORK_PAGE_SIZE or state.cursor >= state.high_water:
            locked.match_index_version = version
            session.flush()
            if locked.presentation_refresh_pending:
                reevaluate_profile_new_applications(session, locked)
            session.execute(delete(ProfileMatchProgress).where(ProfileMatchProgress.profile_id == profile.id))
            _FEEDBACK_CLOCK['next_check'] = 0.0
        else:
            session.merge(state)
        session.commit()
        return True


def _next_feedback_sweep(session: Session, profiles, progress, centroids) -> ProfileMatchProgress | None:
    states = {profile_id: row for profile_id, row in progress.items()
              if row.version.startswith(_FEEDBACK_SWEEP_PREFIX)}
    for profile in profiles:
        state = states.get(profile.id)
        if state is not None and state.cursor < state.high_water:
            return state
    for profile in profiles:
        state = states.get(profile.id)
        fingerprint = centroids[profile.id].fingerprint if profile.id in centroids else None
        version = f"{_FEEDBACK_SWEEP_PREFIX}{fingerprint or 'none'}"
        if (state is None and fingerprint is None) or (state is not None and state.version == version):
            continue
        high_water = int(session.scalar(select(func.max(ProfileJobMatch.job_id)).where(
            ProfileJobMatch.profile_id == profile.id)) or 0)
        return ProfileMatchProgress(profile_id=profile.id, version=version, cursor=0, high_water=high_water)
    return None


def _refresh_feedback_matches(session: Session, profiles, progress) -> bool:
    if time.monotonic() < _FEEDBACK_CLOCK['next_check']:
        return False
    centroids = load_feedback_centroids(session, [profile.id for profile in profiles]) if profiles else {}
    state = _next_feedback_sweep(session, profiles, progress, centroids)
    if state is None:
        _FEEDBACK_CLOCK['next_check'] = time.monotonic() + FEEDBACK_CHECK_SECONDS
        return False
    ids = session.scalars(
        select(ProfileJobMatch.job_id).join(Job, Job.id == ProfileJobMatch.job_id).where(
            ProfileJobMatch.profile_id == state.profile_id, Job.is_active.is_(True),
            ProfileJobMatch.job_id > state.cursor, ProfileJobMatch.job_id <= state.high_water,
        ).order_by(ProfileJobMatch.job_id).limit(_MATCH_WORK_PAGE_SIZE)).all()
    _refresh_application_matches_for_jobs(session, ids, profile_ids=[state.profile_id], verify_sources=True,
                                          centroids=centroids)
    state.cursor = ids[-1] if len(ids) == _MATCH_WORK_PAGE_SIZE else state.high_water
    state.advanced_at = utcnow()
    session.merge(state)
    session.commit()
    return True


def _apply_pending_presentation_refresh(session: Session, profile: UserProfile) -> bool:
    expected_source = {profile.id: profile.source_version}
    hold_profiles(session, expected_source, wait=False, exclusive=True)
    locked = session.get(UserProfile, profile.id, populate_existing=True)
    if locked is None or not locked.presentation_refresh_pending:
        session.rollback()
        return False
    reevaluate_profile_new_applications(session, locked)
    session.commit()
    return True


def refresh_dirty_job_matches_once(session_factory=None) -> bool:
    with (session_factory or SessionLocal)() as session:
        if not _match_worker_owner(session):
            return False
        pending = session.execute(select(MatchDirtyJob.job_id, MatchDirtyJob.revision)
            .order_by(MatchDirtyJob.queued_at, MatchDirtyJob.job_id).limit(_MATCH_WORK_PAGE_SIZE)).all()
        if not pending:
            return False
        _refresh_application_matches_for_jobs(session, [row.job_id for row in pending], verify_sources=True)
        for job_id, revision in pending:
            session.execute(delete(MatchDirtyJob).where(MatchDirtyJob.job_id == job_id,
                                                       MatchDirtyJob.revision == revision))
        session.commit()
        return True


def _batch_source_snapshot(session: Session, ids, profile_ids) -> str:
    job_feeds = select(Job.feed_id).where(Job.id.in_(ids))
    feed_companies = select(JobFeed.company_id).where(JobFeed.id.in_(job_feeds))
    employers = select(Job.employer_company_id).where(Job.id.in_(ids))
    statements = [
        select(Job.id, *(getattr(Job, name) for name in sorted(_JOB_MATCH_FIELDS)))
            .where(Job.id.in_(ids)).order_by(Job.id),
        select(JobFilter.job_id, JobFilter.reason).where(JobFilter.job_id.in_(ids)).order_by(JobFilter.job_id),
        select(JobLocation.__table__).where(JobLocation.job_id.in_(ids)).order_by(JobLocation.id),
        select(JobFeed.id, JobFeed.company_id, JobFeed.provider, JobFeed.tenant)
            .where(JobFeed.id.in_(job_feeds)).order_by(JobFeed.id),
        select(Company.id, Company.state, Company.country_code,
               Company.category, Company.source)
            .where(Company.id.in_(employers) | Company.id.in_(feed_companies)).order_by(Company.id),
        select(JobAnalysis.job_id, JobAnalysis.version, JobAnalysis.status, JobAnalysis.result_hash)
            .where(JobAnalysis.job_id.in_(ids)).order_by(JobAnalysis.job_id),
        select(MatchEvidence.profile_id, MatchEvidence.job_id, MatchEvidence.version,
               MatchEvidence.analysis_hash, MatchEvidence.units_hash, func.md5(cast(MatchEvidence.payload, Text)))
            .where(MatchEvidence.job_id.in_(ids), MatchEvidence.profile_id.in_(profile_ids))
            .order_by(MatchEvidence.profile_id, MatchEvidence.job_id),
    ]
    return json.dumps([[list(row) for row in session.execute(query)] for query in statements], default=str,
                      sort_keys=True, separators=(',', ':'))


def _filtered_without_user_state(session: Session, job_ids) -> set[int]:
    from hiring_scraper.app import scrape_filter
    if not scrape_filter.enabled():
        return set()
    acted = select(1).where(
        JobApplication.job_id == Job.id,
        ~((JobApplication.auto_created.is_(True)) & (JobApplication.status == "new")),
    ).exists()
    return set(session.scalars(select(Job.id).join(JobFilter, JobFilter.job_id == Job.id).where(
        Job.id.in_(list(job_ids)), ~acted)))


def refresh_application_matches_for_jobs(session: Session, job_ids, *, before_publish=None, sources_reserved=False) -> None:
    ids = sorted({int(job_id) for job_id in job_ids if job_id is not None})
    if not ids:
        return
    if not sources_reserved:
        session.flush()
        reserve_job_source_rows(session, ids)
    source_changes.jobs_changed(session, ids)
    if before_publish is not None:
        hold_profiles(session, session.scalars(select(JobApplication.profile_id).distinct()
                                               .where(JobApplication.job_id.in_(ids))).all())
        before_publish(session)


def _is_country_wide_area(area: dict) -> bool:
    if not isinstance(area, dict) or not area:
        return False
    if area.get("search_scope") == "country" or area.get("type") == "country":
        return True
    city = (area.get("city") or "").strip()
    label = (area.get("label") or "").strip().casefold()
    if not city and area.get("latitude") is None and area.get("longitude") is None:
        return bool(area.get("country_code")) or label in {"de", "germany", "deutschland"}
    return False


def profile_area_scope(job: Job, preferences: dict) -> dict:
    area = preferences.get("search_area") or {}
    area_country = area.get("country_code") or "DE"
    if _is_country_wide_area(area):
        latitude, longitude, radius_km, city = None, None, None, None
    else:
        try:
            latitude = float(area.get("latitude", 49.0068705))
            longitude = float(area.get("longitude", 8.4034195))
            radius_km = float(area.get("radius_km", 15))
        except (TypeError, ValueError):
            latitude, longitude, radius_km = 49.0068705, 8.4034195, 15
        city = area.get("city")
    scope = geographic_scope(
        job, latitude, longitude, radius_km,
        city, area_country,
    )
    if scope.get("reason") == "outside_area":
        scope = unknown_location_scope(job, country=area_country) or scope
    return scope


def application_match_allowed(job: Job, profile: UserProfile, result: dict) -> bool:
    preferences = profile.matching_preferences
    scope = profile_area_scope(job, preferences)
    defaults = preferences.get("matching_defaults") or {}
    min_score = defaults.get("min_match_score", 0)
    try:
        min_score = int(min_score)
    except (TypeError, ValueError):
        min_score = 0
    include_unknown = defaults.get("include_unknown", True) is not False
    uncertain = bool(result.get("uncertain") or scope.get("unknowns"))
    return bool(not result.get("pending") and not result.get("unscorable") and scope["eligible"] and result.get("eligible") and
                result.get("score", 0) >= min_score and
                (include_unknown or not uncertain))


def evaluate_stored_new_application(
    job: Job,
    profile: UserProfile,
    match_row,
    *,
    is_current: bool,
) -> str:
    if not is_current or match_row is None:
        return "defer"
    explanation = getattr(match_row, "explanation", None)
    if not isinstance(explanation, dict):
        return "defer"
    stored_result = {
        "eligible": bool(explanation.get("eligible", True)),
        "pending": bool(explanation.get("pending", False)),
        "unscorable": bool(explanation.get("unscorable", False)),
        "score": match_row.match_score,
        "uncertain": bool(match_row.match_uncertain),
    }
    if application_match_allowed(job, profile, stored_result):
        return "qualifies"
    return "retract"


def upsert_new_match_states(session: Session, matches: list[dict]) -> None:
    if not matches:
        return
    insert = dialect_insert(session)(JobApplication)
    matches = [{**match, "auto_created": True} for match in matches]
    for start in range(0, len(matches), 80):
        statement = insert.values(matches[start:start + 80])
        session.execute(statement.on_conflict_do_nothing(
            index_elements=["profile_id", "job_id"],
        ))


def _upsert_profile_matches(session: Session, matches: list[dict]) -> None:
    if not matches:
        return
    insert = dialect_insert(session)(ProfileJobMatch)
    for start in range(0, len(matches), 100):
        statement = insert.values(matches[start:start + 100])
        session.execute(statement.on_conflict_do_update(
            index_elements=["profile_id", "job_id"],
            set_={
                "match_score": statement.excluded.match_score,
                "match_tier": statement.excluded.match_tier,
                "match_uncertain": statement.excluded.match_uncertain,
                "explanation": statement.excluded.explanation,
                "score_version": statement.excluded.score_version,
                "match_input_hash": statement.excluded.match_input_hash,
            },
        ))


def _encode_pending_datetime(item):
    if isinstance(item, datetime):
        return {"__datetime__": item.isoformat()}
    raise TypeError(f"Cannot spool {type(item).__name__}")


def _decode_pending_datetime(item):
    if set(item) == {"__datetime__"}:
        return datetime.fromisoformat(item["__datetime__"])
    return item


def _write_pending(spool, value) -> None:
    spool.write(json.dumps(value, default=_encode_pending_datetime, separators=(",", ":")))
    spool.write("\n")


def _iter_pending(spool):
    spool.seek(0)
    for line in spool:
        yield json.loads(line, object_hook=_decode_pending_datetime)


def _iter_pending_batches(spool, batch_size: int = 500):
    batch = []
    for row in _iter_pending(spool):
        batch.append(row)
        if len(batch) >= batch_size:
            yield batch
            batch = []
    if batch:
        yield batch


def ensure_profile_match_indexes(session: Session, profiles: list[UserProfile]) -> bool:
    profile_ids = sorted({profile.id for profile in profiles})
    if not profile_ids:
        return False
    current_profiles = session.scalars(
        select(UserProfile).where(UserProfile.id.in_(profile_ids)).order_by(UserProfile.id)
        .execution_options(populate_existing=True)
    ).all()
    stale_profiles = [profile for profile in current_profiles
                      if profile.match_index_version != _profile_index_version(profile)]
    if not stale_profiles:
        profiles_by_id = {profile.id: profile for profile in current_profiles}
        profiles[:] = [profiles_by_id[profile_id] for profile_id in profile_ids]
        return False

    expected_versions = {profile.id: _profile_index_version(profile) for profile in stale_profiles}
    expected_sources = {profile.id: profile.source_version for profile in stale_profiles}
    search_generation = int(session.scalar(select(func.max(JobSearchState.id))) or 0)
    active_job_ids = session.scalars(
        select(Job.id).where(Job.is_active.is_(True)).order_by(Job.id)
    ).all()
    centroids = load_feedback_centroids(session, list(expected_versions))
    pending_matches: list[dict] = []
    pending_states: list[dict] = []
    now = utcnow()
    with (SpooledTemporaryFile(max_size=_PENDING_MATCH_MAX_BYTES, mode="w+t", encoding="utf-8") as match_spool,
          SpooledTemporaryFile(max_size=_PENDING_MATCH_MAX_BYTES, mode="w+t", encoding="utf-8") as state_spool):
        for start in range(0, len(active_job_ids), _MATCH_JOB_BATCH_SIZE):
            jobs = session.scalars(
                select(Job).where(Job.id.in_(active_job_ids[start:start + _MATCH_JOB_BATCH_SIZE])).options(
                    joinedload(Job.feed).joinedload(JobFeed.company),
                    joinedload(Job.employer_company),
                    selectinload(Job.locations),
                    lazyload(Job.vacancy_group),
                )
            ).unique().all()
            match_documents = load_match_documents(session, jobs, stale_profiles)
            feedback = load_journey_feedback(session, [job.id for job in jobs], expected_versions,
                                             centroids=centroids)
            score_version = current_score_version()
            matcher = None if match_job is _DEFAULT_MATCH_JOB else match_job
            for job in jobs:
                source = job_input(job)
                enrichment = current_enrichment(job)
                job_rev = job_revision(job, source=source)
                for profile in stale_profiles:
                    pair_feedback = feedback.for_pair(profile.id, job.id)
                    result = compute_match(
                        job, profile, match_documents,
                        source=source, enrichment=enrichment, matcher=matcher, feedback=pair_feedback,
                    )
                    if not result.get("eligible"):
                        continue
                    pair_hash = match_input_hash(
                        job, profile, match_documents,
                        profile_index_version=expected_versions[profile.id],
                        score_version=score_version,
                        source=source, job_rev=job_rev, feedback=pair_feedback,
                    )
                    pending_matches.append(
                        match_row_payload(
                            profile.id, job.id, result, score_version,
                            job=job, documents=match_documents, source=source,
                            input_hash=pair_hash,
                        )
                    )
                    if application_match_allowed(job, profile, result):
                        pending_states.append({
                            "profile_id": profile.id,
                            "job_id": job.id,
                            "status": "new",
                            "previous_status": None,
                            "created_at": now,
                            "updated_at": now,
                        })
                    if len(pending_matches) >= 500:
                        for row in pending_matches:
                            _write_pending(match_spool, row)
                        pending_matches.clear()
                    if len(pending_states) >= 500:
                        for row in pending_states:
                            _write_pending(state_spool, row)
                        pending_states.clear()
        for row in pending_matches:
            _write_pending(match_spool, row)
        for row in pending_states:
            _write_pending(state_spool, row)

        if not reserve_vacancy_identity_writer(session, wait=False):
            raise ProfileIndexChanged('Vacancy identities are being indexed')
        index_vacancy_identities(session, active_job_ids)
        reserve_job_source_rows(session, active_job_ids)
        hold_profiles(session, expected_sources, exclusive=True)
        locked_profiles = session.scalars(
            select(UserProfile).where(UserProfile.id.in_(list(expected_versions))).order_by(UserProfile.id)
            .execution_options(populate_existing=True)
        ).all()
        current_by_id = {profile.id: profile for profile in current_profiles}
        locked_by_id = {profile.id: profile for profile in locked_profiles}
        for profile_id in expected_versions:
            if profile_id in locked_by_id:
                current_by_id[profile_id] = locked_by_id[profile_id]
            else:
                current_by_id.pop(profile_id, None)
        for profile_id, expected_version in expected_versions.items():
            profile = current_by_id.get(profile_id)
            if profile is None or _profile_index_version(profile) != expected_version:
                raise ProfileIndexChanged("Profile changed while its matches were being rebuilt")

        current_generation = int(session.scalar(select(func.max(JobSearchState.id))) or 0)
        if current_generation != search_generation:
            raise ProfileIndexChanged("Job inventory changed while profile matches were being rebuilt")

        stable_profiles = [
            current_by_id[profile_id]
            for profile_id in expected_versions
            if profile_id in current_by_id
            and current_by_id[profile_id].match_index_version != expected_versions[profile_id]
        ]
        stable_ids = {profile.id for profile in stable_profiles}
        if stable_ids:
            session.execute(delete(ProfileJobMatch).where(ProfileJobMatch.profile_id.in_(stable_ids)))
            session.execute(delete(JobApplication).where(
                JobApplication.profile_id.in_(stable_ids),
                JobApplication.status == "new",
                JobApplication.auto_created.is_(True),
            ))
            for batch in _iter_pending_batches(match_spool):
                _upsert_profile_matches(session, [row for row in batch if row["profile_id"] in stable_ids])
            for batch in _iter_pending_batches(state_spool):
                upsert_new_match_states(session, [row for row in batch if row["profile_id"] in stable_ids])
            consolidate_application_duplicates(session, stable_ids)
            for profile in stable_profiles:
                profile.match_index_version = expected_versions[profile.id]
                profile.presentation_refresh_pending = False

        profiles[:] = [current_by_id.get(profile_id) for profile_id in profile_ids]
        session.flush()
        return bool(stable_ids)


def _refresh_application_matches_for_jobs(
    session: Session,
    job_ids: set[int] | list[int],
    *,
    before_publish: Callable[[Session], None] | None = None,
    profile_ids: list[int] | None = None,
    verify_sources: bool = False,
    exclusive_profiles: bool = False,
    centroids: dict | None = None,
) -> None:
    ids = sorted({int(job_id) for job_id in job_ids if job_id is not None})
    if not ids:
        return
    session.flush()
    profile_query = select(UserProfile).order_by(UserProfile.id).execution_options(populate_existing=True)
    if profile_ids is not None:
        profile_query = profile_query.where(UserProfile.id.in_(profile_ids))
    profiles = session.scalars(profile_query).all()
    if not profiles:
        if not reserve_vacancy_identity_writer(session, wait=False):
            raise ProfileIndexChanged('Vacancy identities are being indexed')
        index_vacancy_identities(session, ids)
        if before_publish is not None:
            before_publish(session)
        return
    profile_versions = {profile.id: _profile_index_version(profile) for profile in profiles}
    profile_sources = {profile.id: profile.source_version for profile in profiles}
    source_snapshot = _batch_source_snapshot(session, ids, list(profile_versions)) if verify_sources else None
    if centroids is None:
        centroids = load_feedback_centroids(session, list(profile_versions))
    search_generation = int(session.scalar(select(func.max(JobSearchState.id))) or 0)
    now = utcnow()
    explanation = ProfileJobMatch.explanation
    journey_flags = case(
        (func.jsonb_typeof(explanation) == "object", func.jsonb_strip_nulls(func.jsonb_build_object(
            "eligible", explanation["eligible"], "pending", explanation["pending"],
            "unscorable", explanation["unscorable"],
        ))),
    ).label("explanation")
    with SpooledTemporaryFile(max_size=_PENDING_MATCH_MAX_BYTES, mode="w+t", encoding="utf-8") as pending_spool:
        for start in range(0, len(ids), _MATCH_JOB_BATCH_SIZE):
            job_batch = ids[start:start + _MATCH_JOB_BATCH_SIZE]
            jobs = session.scalars(
                select(Job).where(Job.id.in_(job_batch)).options(
                    joinedload(Job.feed).joinedload(JobFeed.company),
                    joinedload(Job.employer_company),
                    selectinload(Job.locations),
                ).execution_options(populate_existing=True)
            ).unique().all()
            match_documents = load_match_documents(session, jobs, profiles)
            feedback = load_journey_feedback(session, [job.id for job in jobs], profile_versions,
                                             centroids=centroids)
            score_version = current_score_version()
            matcher = None if match_job is _DEFAULT_MATCH_JOB else match_job
            hidden = _filtered_without_user_state(session, job_batch)
            matching_jobs = [
                (job, job_input(job), current_enrichment(job))
                for job in jobs if job.is_active and job.id not in hidden
            ]
            active_job_ids = {job.id for job, _, _ in matching_jobs}
            inactive_job_ids = [job_id for job_id in job_batch if job_id not in active_job_ids]
            job_revisions = {job.id: job_revision(job, source=source) for job, source, _ in matching_jobs}
            for profile_start in range(0, len(profiles), _MATCH_PROFILE_BATCH_SIZE):
                profile_batch = profiles[profile_start:profile_start + _MATCH_PROFILE_BATCH_SIZE]
                profile_batch_ids = [profile.id for profile in profile_batch]
                existing_matches = {
                    (row.profile_id, row.job_id): row
                    for row in session.execute(
                        select(
                            ProfileJobMatch.profile_id, ProfileJobMatch.job_id, ProfileJobMatch.match_input_hash,
                            ProfileJobMatch.match_score, ProfileJobMatch.match_uncertain, journey_flags,
                            JobApplication.id.label("application_id"), JobApplication.status, JobApplication.auto_created,
                        ).outerjoin(JobApplication, and_(
                            JobApplication.profile_id == ProfileJobMatch.profile_id,
                            JobApplication.job_id == ProfileJobMatch.job_id,
                        )).where(
                            ProfileJobMatch.profile_id.in_(profile_batch_ids),
                            ProfileJobMatch.job_id.in_(job_batch),
                        )
                    )
                }
                matches: list[dict] = []
                states: list[dict] = []
                delete_match_pairs: list[list[int]] = []
                retract_app_pairs: list[list[int]] = []
                for job_id in inactive_job_ids:
                    for profile in profile_batch:
                        if (profile.id, job_id) in existing_matches:
                            delete_match_pairs.append([profile.id, job_id])
                        retract_app_pairs.append([profile.id, job_id])
                for job, source, enrichment in matching_jobs:
                    job_rev = job_revisions[job.id]
                    for profile in profile_batch:
                        pair_feedback = feedback.for_pair(profile.id, job.id)
                        pair_hash = match_input_hash(
                            job, profile, match_documents,
                            profile_index_version=profile_versions[profile.id],
                            score_version=score_version,
                            source=source, job_rev=job_rev, feedback=pair_feedback,
                        )
                        pair_key = (profile.id, job.id)
                        stored = existing_matches.get(pair_key)
                        is_current = stored is not None and stored.match_input_hash == pair_hash
                        decision = evaluate_stored_new_application(job, profile, stored, is_current=is_current)
                        if decision == "defer":
                            result = compute_match(
                                job, profile, match_documents,
                                source=source, enrichment=enrichment, matcher=matcher, feedback=pair_feedback,
                            )
                            if not result.get("eligible"):
                                if pair_key in existing_matches:
                                    delete_match_pairs.append([profile.id, job.id])
                                retract_app_pairs.append([profile.id, job.id])
                                continue
                            matches.append(
                                match_row_payload(
                                    profile.id, job.id, result, score_version,
                                    job=job, documents=match_documents, source=source,
                                    input_hash=pair_hash,
                                )
                            )
                            qualifies = application_match_allowed(job, profile, result)
                        else:
                            if decision == "retract" and stored.status == "new" and stored.auto_created:
                                retract_app_pairs.append([profile.id, job.id])
                            if decision != "qualifies" or stored.application_id is not None:
                                continue
                            qualifies = True
                        if qualifies:
                            states.append({
                                "profile_id": profile.id,
                                "job_id": job.id,
                                "status": "new",
                                "previous_status": None,
                                "created_at": now,
                                "updated_at": now,
                            })
                        else:
                            retract_app_pairs.append([profile.id, job.id])
                if matches or states or delete_match_pairs or retract_app_pairs:
                    _write_pending(pending_spool, {
                        "profile_ids": profile_batch_ids,
                        "matches": matches,
                        "states": states,
                        "delete_match_pairs": delete_match_pairs,
                        "retract_app_pairs": retract_app_pairs,
                    })

        if not reserve_vacancy_identity_writer(session, wait=False):
            raise ProfileIndexChanged('Vacancy identities are being indexed')
        changed_memberships: set[int] = set()
        affected_vacancy_groups = index_vacancy_identities(session, ids, changed_memberships=changed_memberships)
        if verify_sources:
            reserve_job_source_rows(session, ids)
        held = hold_profiles(session, profile_sources if verify_sources else list(profile_sources),
                             wait=not verify_sources, exclusive=exclusive_profiles)
        current_profiles = session.scalars(select(UserProfile).where(
            UserProfile.id.in_(list(held))
        ).order_by(UserProfile.id).execution_options(populate_existing=True)).all()
        if before_publish is not None:
            before_publish(session)
        if verify_sources:
            if _batch_source_snapshot(session, ids, list(profile_versions)) != source_snapshot:
                raise ProfileIndexChanged("Batch sources or evidence changed during matching")
            if any(_profile_index_version(profile) != profile_versions[profile.id] for profile in current_profiles):
                raise ProfileIndexChanged("Profile changed during matching")
        elif int(session.scalar(select(func.max(JobSearchState.id))) or 0) != search_generation:
            raise ProfileIndexChanged("Search evidence changed during incremental matching")
        stable_profiles = [profile for profile in current_profiles
                           if held[profile.id] == profile_sources[profile.id]
                           and _profile_index_version(profile) == profile_versions[profile.id]]
        stable_ids = {profile.id for profile in stable_profiles}
        if not stable_ids:
            return

        wrote_states = False
        for pending in _iter_pending(pending_spool):
            delete_match_pairs = [
                (int(pid), int(jid))
                for pid, jid in pending["delete_match_pairs"]
                if int(pid) in stable_ids
            ]
            retract_app_pairs = [
                (int(pid), int(jid))
                for pid, jid in pending["retract_app_pairs"]
                if int(pid) in stable_ids
            ]
            matches = [match for match in pending["matches"] if match["profile_id"] in stable_ids]
            states = [state for state in pending["states"] if state["profile_id"] in stable_ids]
            if delete_match_pairs:
                for start in range(0, len(delete_match_pairs), 500):
                    session.execute(delete(ProfileJobMatch).where(
                        tuple_(ProfileJobMatch.profile_id, ProfileJobMatch.job_id).in_(
                            delete_match_pairs[start:start + 500]
                        )
                    ))
            if retract_app_pairs:
                for start in range(0, len(retract_app_pairs), 500):
                    session.execute(delete(JobApplication).where(
                        tuple_(JobApplication.profile_id, JobApplication.job_id).in_(
                            retract_app_pairs[start:start + 500]
                        ),
                        JobApplication.status == "new",
                        JobApplication.auto_created.is_(True),
                    ))
            if matches:
                _upsert_profile_matches(session, matches)
            if states:
                upsert_new_match_states(session, states)
                wrote_states = True
        if wrote_states or changed_memberships or before_publish is not None:
            consolidate_application_duplicates(
                session, stable_ids, vacancy_group_ids=affected_vacancy_groups,
            )


def clear_profile_match_scores(session: Session, profile_id: int) -> None:
    session.execute(delete(ProfileMatchProgress).where(ProfileMatchProgress.profile_id == profile_id))
    session.execute(delete(ProfileJobMatch).where(ProfileJobMatch.profile_id == profile_id))
    session.execute(delete(JobApplication).where(
        JobApplication.profile_id == profile_id,
        JobApplication.status == "new",
        JobApplication.auto_created.is_(True),
    ))


def reevaluate_profile_new_applications(
    session: Session,
    profile: UserProfile,
    *,
    batch_size: int = 200,
) -> dict[str, int]:
    expected_index_version = _profile_index_version(profile)
    session.flush()
    session.refresh(profile, ['match_index_version'])
    if profile.match_index_version != expected_index_version:
        profile.presentation_refresh_pending = True
        return {"evaluated": 0, "added": 0, "retracted": 0, "deferred": 0}
    now = utcnow()
    cursor = 0
    evaluated = 0
    added = 0
    retracted = 0
    deferred = 0
    while True:
        batch_job_ids = list(session.scalars(
            select(ProfileJobMatch.job_id)
            .join(Job, Job.id == ProfileJobMatch.job_id)
            .where(
                ProfileJobMatch.profile_id == profile.id,
                Job.is_active.is_(True),
                ProfileJobMatch.job_id > cursor,
            )
            .order_by(ProfileJobMatch.job_id)
            .limit(batch_size)
        ))
        if not batch_job_ids:
            break
        cursor = batch_job_ids[-1]
        jobs_by_id = {job.id: job for job in session.scalars(
            select(Job).where(Job.id.in_(batch_job_ids)).options(selectinload(Job.locations)))}
        snapshots = load_stored_match_snapshots(
            session, [(profile.id, job_id) for job_id in batch_job_ids],
        )
        retract_ids: list[int] = []
        stale_to_queue: list[int] = []
        states: list[dict] = []
        for job in (jobs_by_id[job_id] for job_id in batch_job_ids if job_id in jobs_by_id):
            snapshot = snapshots.get((profile.id, job.id))
            is_current = snapshot_explanation_is_current(
                snapshot,
                job,
                profile,
                expected_profile_index_version=expected_index_version,
            )
            decision = evaluate_stored_new_application(
                job,
                profile,
                snapshot.match if snapshot is not None else None,
                is_current=is_current,
            )
            if decision == "defer":
                deferred += 1
                if snapshot is None or not snapshot.dirty:
                    stale_to_queue.append(job.id)
                continue
            evaluated += 1
            if decision == "qualifies":
                states.append({
                    "profile_id": profile.id,
                    "job_id": job.id,
                    "status": "new",
                    "previous_status": None,
                    "created_at": now,
                    "updated_at": now,
                })
            else:
                retract_ids.append(job.id)
        if retract_ids:
            stale = delete(JobApplication).where(
                JobApplication.profile_id == profile.id,
                JobApplication.job_id.in_(retract_ids),
                JobApplication.status == "new",
                JobApplication.auto_created.is_(True),
            )
            deleted = session.execute(stale)
            retracted += int(deleted.rowcount or 0)
        if states:
            upsert_new_match_states(session, states)
            added += len(states)
        if stale_to_queue:
            source_changes.queue_stale_rematch(session, stale_to_queue)
    if added:
        consolidate_application_duplicates(session, {profile.id})
    profile.presentation_refresh_pending = False
    return {
        "evaluated": evaluated,
        "added": added,
        "retracted": retracted,
        "deferred": deferred,
    }
