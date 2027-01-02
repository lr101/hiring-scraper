from __future__ import annotations

import hashlib
import json
import logging
from http.client import HTTPException
import math
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.request import Request, urlopen

from sqlalchemy import and_, delete, exists, func, not_, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import aliased, lazyload, selectinload

from hiring_scraper.app import laptop_gpu, matching_budget, scrape_filter, source_changes
from hiring_scraper.app.analysis_gate import (
    AGE_PENALTY_PER_DAY,
    RULED_OUT_SIMILARITY,
    TITLE_BOOST,
    title_role_fit,
    analysis_rule_out,
    current_profile_set_hash,
    explore_every,
    feedback_adjustment,
    fresh_job_clause,
    recent_publication_clause,
    load_feedback_centroids,
    min_similarity,
    potentially_german_workplace_clause,
    prerank_order,
    prerank_score,
    profile_embedding_hash,
    profile_embedding_text,
    title_roles,
    user_intent_job_exists,
)
from hiring_scraper.app.board_scope import geographic_scope
from hiring_scraper.app.database import SessionLocal, engine, log_worker_failure
from hiring_scraper.app.local_llm import (
    ModelRequestRejected, analyse_lines, llm_parallel, rerank, rerank_parallel,
)
from hiring_scraper.app.match_documents import USABLE_ANALYSIS_STATUSES
from hiring_scraper.app.models import (
    Job, JobAnalysis, JobAnalysisQueue, JobApplication, JobLocation, MatchEvidence, MatchEvidenceQueue,
    ProfileEvidenceUnits, SemanticSearchDocument, UserProfile, utcnow,
)
from hiring_scraper.gates.language_boost import boosted_language_request
from hiring_scraper.job_directions import direction_for_title
from hiring_scraper.job_analysis import (
    VERSION as ANALYSIS_VERSION, analysis_payload, job_line_entries, job_lines, prompt_lines, result_hash, source_hash,
)
from hiring_scraper.matching_v3.evidence import (
    UNITS_VERSION,
    VERSION as EVIDENCE_VERSION,
    compute_evidence,
    embed_units,
    units_hash,
    units_source,
)
from hiring_scraper.matching_v3.static_analysis import PROVIDER as STATIC_PROVIDER, static_analysis
from hiring_scraper.semantic_matching import MODEL_KEY as EMBEDDING_MODEL_KEY
from hiring_scraper.semantic_matching import EMBED_MAX_CHARS

LOG = logging.getLogger(__name__)
POLL_SECONDS = max(1.0, float(os.getenv('JOB_ANALYSIS_POLL_SECONDS', '5')))
EVIDENCE_PAIRS_PER_CYCLE = max(1, int(os.getenv('JOB_ANALYSIS_EVIDENCE_PAIRS', '6')))
PRERANK_BATCH_SIZE = max(50, int(os.getenv('JOB_ANALYSIS_PRERANK_BATCH', '500')))
CANDIDATE_WINDOW = 400
RECENT_EDIT_EVERY = 10
_SCORED_PICKS = 0
MAX_RETRY_HOURS = 24
_DEFAULT_AREA = (49.0068705, 8.4034195, 15.0)
STOP = threading.Event()
_COUNTRY_LABELS = {'de', 'germany', 'deutschland'}


def embed(texts: list[str], kind: str) -> list[list[float]]:
    base = os.getenv('SEMANTIC_EMBEDDING_URL', 'http://127.0.0.1:8001/embed').rstrip('/')
    url = base.removesuffix('/embed') + '/embed/batch'
    texts = [text.strip()[:EMBED_MAX_CHARS] or '-' for text in texts]
    request = Request(url, data=json.dumps({'texts': texts, 'kind': kind}).encode(),
                      headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urlopen(request, timeout=60) as response:
            payload = json.loads(response.read(4_000_000))
    except (OSError, ValueError, HTTPException) as error:
        raise OSError(f'Local embedding service unavailable: {error}') from error
    if payload.get('model') != EMBEDDING_MODEL_KEY or len(payload.get('embeddings') or []) != len(texts):
        raise OSError('Local embedding service returned an incompatible model or batch')
    return payload['embeddings']


_PROFILE_CACHE: dict[int, tuple[tuple, dict]] = {}


def _profiles(session) -> list[UserProfile]:
    return session.scalars(
        select(UserProfile)
        .options(lazyload(UserProfile.cv), lazyload(UserProfile.attachments))
        .order_by(UserProfile.id)
    ).all()


def _profile_inputs(profile) -> dict:
    stamp = (profile.source_version, str(profile.created_at), str(profile.updated_at),
             json.dumps(profile.preferences or {}, sort_keys=True, default=str))
    cached = _PROFILE_CACHE.get(profile.id)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    preferences = profile.matching_preferences or {}
    source = units_source(preferences)
    embed_text = profile_embedding_text(preferences)
    embed_hash = profile_embedding_hash(embed_text) if embed_text else None
    value = {
        'preferences': preferences,
        'title_roles': title_roles(preferences),
        'source': source,
        'digest': units_hash(source),
        'embed_text': embed_text,
        'embed_hash': embed_hash,
    }
    _PROFILE_CACHE[profile.id] = (stamp, value)
    return value


FEEDBACK_TTL_SECONDS = 300.0
_FEEDBACK_CACHE: dict = {'loaded_at': None, 'centroids': {}}


def _feedback_centroids(session, profile_ids: list[int]) -> dict:
    loaded_at = _FEEDBACK_CACHE['loaded_at']
    if loaded_at is None or time.monotonic() - loaded_at >= FEEDBACK_TTL_SECONDS:
        try:
            centroids = load_feedback_centroids(session)
        except Exception as error:
            log_worker_failure(LOG, 'Could not load Journey feedback for pre-ranking', error)
            session.rollback()
            centroids = {}
        _FEEDBACK_CACHE.update(loaded_at=time.monotonic(), centroids=centroids)
        active = sorted(pid for pid, value in centroids.items() if value.active)
        if active:
            LOG.info('Journey feedback shapes the pre-rank for profiles %s', active)
    return {pid: value for pid, value in _FEEDBACK_CACHE['centroids'].items()
            if pid in profile_ids and value.active}


def _job_embeddings(session, job_ids) -> dict[int, list[float]]:
    return {entity_id: embedding for entity_id, embedding in session.execute(
        select(SemanticSearchDocument.entity_id, SemanticSearchDocument.embedding).where(
            SemanticSearchDocument.entity_type == 'job',
            SemanticSearchDocument.model_revision == EMBEDDING_MODEL_KEY,
            SemanticSearchDocument.entity_id.in_(list(job_ids)),
        ))}


def _areas(profiles) -> list[tuple[float, float, float, str | None, str]]:
    areas = []
    for profile in profiles:
        area = _profile_inputs(profile)['preferences'].get('search_area')
        if not isinstance(area, dict) or not area:
            continue
        if area.get('search_scope') in ('country', 'state') or area.get('type') in ('country', 'state'):
            continue
        label = (area.get('label') or '').strip().casefold()
        city = area.get('city')
        if not city and label in _COUNTRY_LABELS:
            continue
        if area.get('latitude') is None or area.get('longitude') is None:
            continue
        try:
            latitude = float(area['latitude'])
            longitude = float(area['longitude'])
            radius = float(area.get('radius_km', _DEFAULT_AREA[2]))
        except (TypeError, ValueError):
            continue
        if (latitude == 0.0 and longitude == 0.0) or not (0.0 < radius <= 250.0):
            continue
        areas.append((latitude, longitude, radius, city, area.get('country_code') or 'DE'))
    return areas


def _nearby_condition(areas):
    boxes = []
    for latitude, longitude, radius, _city, _country in areas:
        dlat = radius / 111.0
        dlon = radius / max(1.0, 111.0 * math.cos(math.radians(latitude)))
        boxes.append(and_(JobLocation.latitude.between(latitude - dlat, latitude + dlat),
                          JobLocation.longitude.between(longitude - dlon, longitude + dlon)))
    located = exists(select(1).where(JobLocation.job_id == Job.id, or_(*boxes))) if boxes else None
    remote = or_(Job.is_remote.is_(True), Job.work_arrangement == 'remote')
    return or_(remote, located) if located is not None else remote


def _in_scope(job, areas) -> bool:
    return any(geographic_scope(job, lat, lon, radius, city, country)['eligible']
               for lat, lon, radius, city, country in areas)


def next_jobs_to_analyse(session, profiles, limit: int = 1, *, priority_only: bool = False) -> list[Job]:
    now = utcnow()
    ready = or_(JobAnalysisQueue.retry_at.is_(None), JobAnalysisQueue.retry_at <= now)
    order_priority = (JobAnalysisQueue.similarity.desc().nulls_last(), Job.id.desc())

    found: list[Job] = list(session.scalars(
        select(Job).join(JobAnalysisQueue, JobAnalysisQueue.job_id == Job.id)
        .where(JobAnalysisQueue.priority.is_(True), ready)
        .options(selectinload(Job.locations))
        .order_by(*order_priority)
        .limit(limit)
    ).all())
    if len(found) >= limit:
        return found[:limit]

    seen = {job.id for job in found}
    intent_ids = select(JobApplication.job_id).where(
        not_(and_(JobApplication.auto_created.is_(True), JobApplication.status == 'new'))
    )
    for job in session.scalars(
        select(Job).join(JobAnalysisQueue, JobAnalysisQueue.job_id == Job.id)
        .where(JobAnalysisQueue.priority.is_(False), Job.id.in_(intent_ids), ready)
        .options(selectinload(Job.locations))
        .order_by(*order_priority)
        .limit(limit + len(seen))
    ):
        if job.id not in seen:
            found.append(job)
            seen.add(job.id)
            if len(found) >= limit:
                return found[:limit]

    profile_hash = current_profile_set_hash(session)
    threshold = min_similarity()
    if priority_only:
        threshold = max(threshold, PRIORITY_SCORE)
    if profile_hash is None:
        if threshold >= 0.0:
            return found
        scored_base = (
            select(Job).join(JobAnalysisQueue, JobAnalysisQueue.job_id == Job.id)
            .where(ready, fresh_job_clause(), potentially_german_workplace_clause())
            .options(selectinload(Job.locations))
        )
        orders = {False: (Job.id.desc(),)}
    else:
        scored_base = (
            select(Job).join(JobAnalysisQueue, JobAnalysisQueue.job_id == Job.id)
            .where(
                JobAnalysisQueue.profile_set_hash == profile_hash,
                JobAnalysisQueue.similarity.is_not(None),
                JobAnalysisQueue.similarity >= threshold,
                ready,
                fresh_job_clause(),
                potentially_german_workplace_clause(),
            )
            .options(selectinload(Job.locations))
        )
        orders = {False: (prerank_order(), Job.id.desc()), True: (prerank_order(explore=True), Job.id.desc())}
    areas = _areas(profiles)

    def take(explore: bool, count: int, *, prefer_edits: bool = False) -> None:
        if count <= 0:
            return
        wanted = len(found) + count
        published = recent_publication_clause()
        ordered = scored_base.order_by(published.asc() if prefer_edits else published.desc(), *orders[explore])
        if areas:
            for job in session.scalars(ordered.where(_nearby_condition(areas)).limit(CANDIDATE_WINDOW)):
                if job.id not in seen and _in_scope(job, areas):
                    found.append(job)
                    seen.add(job.id)
                    if len(found) >= wanted:
                        return
        for job in session.scalars(ordered.limit(count + len(seen))):
            if job.id not in seen:
                found.append(job)
                seen.add(job.id)
                if len(found) >= wanted:
                    return

    if priority_only:
        take(False, limit - len(found))
        return found[:limit]

    slots = []
    edits = 0
    for _ in range(limit - len(found)):
        explore = _next_slot_explores()
        if _SCORED_PICKS % RECENT_EDIT_EVERY == 0:
            edits += 1
        else:
            slots.append(explore and True in orders)
    take(False, edits, prefer_edits=True)
    take(False, slots.count(False))
    take(True, slots.count(True))
    take(False, limit - len(found))
    return found[:limit]


def _next_slot_explores() -> bool:
    global _SCORED_PICKS
    every = explore_every()
    _SCORED_PICKS += 1
    return every > 0 and _SCORED_PICKS % every == 0


def _requeue_evidence(statement):
    return statement.on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={'queued_at': func.clock_timestamp(), 'retry_at': None, 'attempts': 0})


def queue_evidence(session, *, job_ids=None, profile_id: int | None = None) -> None:
    pairs = (select(UserProfile.id, JobAnalysis.job_id, func.clock_timestamp())
             .select_from(JobAnalysis).join(Job, Job.id == JobAnalysis.job_id).join(UserProfile, true())
             .where(JobAnalysis.status.in_(USABLE_ANALYSIS_STATUSES), Job.is_active.is_(True),
                    scrape_filter.visible_clause(JobAnalysis.job_id))
             .order_by(UserProfile.id, JobAnalysis.job_id))
    if job_ids is not None:
        pairs = pairs.where(JobAnalysis.job_id.in_(list(job_ids)))
    if profile_id is not None:
        pairs = pairs.where(UserProfile.id == profile_id)
    session.execute(_requeue_evidence(
        pg_insert(MatchEvidenceQueue).from_select(['profile_id', 'job_id', 'queued_at'], pairs)))


def prune_expired_queue_rows(*, batch_size: int = 5000, session=None, job_ids=None) -> int:
    def _run(active_session) -> int:
        current = exists(select(1).where(
            JobAnalysis.job_id == Job.id,
            JobAnalysis.version == ANALYSIS_VERSION,
            JobAnalysis.status == 'ok',
        ))
        stale_row = or_(
            Job.is_active.is_(False),
            current,
            and_(
                JobAnalysisQueue.priority.is_(False),
                ~user_intent_job_exists(Job.id),
                ~fresh_job_clause(),
            ),
            and_(JobAnalysisQueue.priority.is_(False), ~scrape_filter.visible_clause(Job.id)),
        )
        victims = (
            select(JobAnalysisQueue.job_id)
            .join(Job, Job.id == JobAnalysisQueue.job_id)
            .where(stale_row)
            .order_by(JobAnalysisQueue.job_id)
            .limit(batch_size)
            .with_for_update(of=JobAnalysisQueue, skip_locked=True)
        )
        if job_ids is not None:
            locked_ids = list(active_session.scalars(
                select(Job.id).join(JobAnalysisQueue, JobAnalysisQueue.job_id == Job.id)
                .where(Job.id.in_(job_ids), stale_row).order_by(Job.id)
                .with_for_update(of=Job, read=True, skip_locked=True),
            ))
            if not locked_ids:
                return 0
            victims = victims.where(JobAnalysisQueue.job_id.in_(locked_ids))
        result = active_session.execute(delete(JobAnalysisQueue).where(JobAnalysisQueue.job_id.in_(victims)))
        return int(result.rowcount or 0)

    if session is not None:
        return _run(session)
    with SessionLocal() as owned_session:
        count = _run(owned_session)
        owned_session.commit()
        return count


def reconcile_queues() -> None:
    with SessionLocal() as session:
        session.execute(
            update(JobAnalysisQueue)
            .where(JobAnalysisQueue.priority.is_(False), user_intent_job_exists(JobAnalysisQueue.job_id))
            .values(priority=True)
        )
        session.commit()

    while prune_expired_queue_rows() > 0:
        pass

    with SessionLocal() as session:
        current = exists(select(1).where(JobAnalysis.job_id == Job.id, JobAnalysis.version == ANALYSIS_VERSION,
                                         JobAnalysis.status == 'ok'))
        intent = user_intent_job_exists(Job.id)
        eligible_source = or_(intent, fresh_job_clause())
        session.execute(pg_insert(JobAnalysisQueue).from_select(
            ['job_id', 'queued_at', 'priority'],
            select(Job.id, func.clock_timestamp(), intent).where(
                Job.is_active.is_(True), ~current, eligible_source, scrape_filter.visible_clause(Job.id),
            ),
        ).on_conflict_do_nothing())
        source_changes.queue_missing_evidence(session, extra_where=(
            exists(select(1).where(Job.id == JobAnalysis.job_id, Job.is_active.is_(True))),
            scrape_filter.visible_clause(JobAnalysis.job_id)))
        requeue_static_work(session)
        session.commit()


def requeue_static_work(session=None) -> None:
    """Queue statically scored jobs and pairs for the selected model; static results stay until replaced."""
    from hiring_scraper.app import remote_matching
    if remote_matching.mode() == STATIC_PROVIDER:
        return
    if session is None:
        with SessionLocal() as own:
            requeue_static_work(own)
            own.commit()
        return
    static_analysis_row = and_(JobAnalysis.job_id == Job.id, JobAnalysis.payload['provider'].as_string() == STATIC_PROVIDER)
    intent = user_intent_job_exists(Job.id)
    session.execute(pg_insert(JobAnalysisQueue).from_select(
        ['job_id', 'queued_at', 'priority'],
        select(Job.id, func.clock_timestamp(), intent).where(
            Job.is_active.is_(True), exists(select(1).where(static_analysis_row)),
            or_(intent, fresh_job_clause()), scrape_filter.visible_clause(Job.id)),
    ).on_conflict_do_nothing())
    session.execute(pg_insert(MatchEvidenceQueue).from_select(
        ['profile_id', 'job_id', 'queued_at'],
        select(MatchEvidence.profile_id, MatchEvidence.job_id, func.clock_timestamp()).where(
            MatchEvidence.payload['provider'].as_string() == STATIC_PROVIDER,
            exists(select(1).where(Job.id == MatchEvidence.job_id, Job.is_active.is_(True))),
            scrape_filter.visible_clause(MatchEvidence.job_id)),
    ).on_conflict_do_nothing())


def with_role_history(source, previous):
    if (previous is None or previous.version != UNITS_VERSION
            or previous.payload.get('units') != source['units']):
        return source
    compatible = [previous.source_hash, *previous.payload.get('role_revisions', [])]
    return {**source, 'role_revisions': list(dict.fromkeys(compatible))[:4]}


def reusable_duties(existing, analysis_hash, source, provider):
    if (existing is not None and existing.version == EVIDENCE_VERSION
            and existing.analysis_hash == analysis_hash and payload_provider(existing.payload) == provider
            and existing.units_hash in source.get('role_revisions', [])):
        return dict(existing.payload)
    return None


def refresh_role(previous, analysis, title, source, embed_fn, rerank_fn):
    roles = source['roles']
    if not roles or not title:
        return {**previous, 'role': None}
    old = (previous.get('role') or {}).get('role')
    if old in roles and title_role_fit(title, [(old, 1.0)]) >= title_role_fit(title, [(r, 1.0) for r in roles]):
        return previous
    field = {k: analysis.get(k) for k in ('occupation', 'industry')}
    result = _evidence(field, title, {'units': [], 'roles': roles}, b'', embed_fn, rerank_fn)
    return {**previous, 'role': result['role']}


def refresh_profile_units_once(*, embed_fn=embed) -> bool:
    with SessionLocal() as session:
        profiles = _profiles(session)
        stored_units = {row.profile_id: (row.version, row.source_hash) for row in session.execute(
            select(ProfileEvidenceUnits.profile_id, ProfileEvidenceUnits.version, ProfileEvidenceUnits.source_hash))}
        stored_docs = {row.entity_id: row.content_hash for row in session.execute(
            select(SemanticSearchDocument.entity_id, SemanticSearchDocument.content_hash).where(
                SemanticSearchDocument.entity_type == 'profile',
                SemanticSearchDocument.model_revision == EMBEDDING_MODEL_KEY,
            ))}
        work = None
        for profile in profiles:
            inputs = _profile_inputs(profile)
            source, digest = inputs['source'], inputs['digest']
            embed_text, embed_hash = inputs['embed_text'], inputs['embed_hash']
            needs_units = stored_units.get(profile.id) != (UNITS_VERSION, digest)
            needs_doc = stored_docs.get(profile.id) != embed_hash
            if needs_units or needs_doc:
                work = (profile.id, source, digest, embed_text, embed_hash, needs_units, needs_doc)
                break
    if work is None:
        return False
    profile_id, source, digest, embed_text, embed_hash, needs_units, needs_doc = work
    vectors = embed_units(source, embed_fn) if needs_units else None
    profile_vector = embed_fn([embed_text], 'query')[0] if (needs_doc and embed_text) else None
    with SessionLocal() as session:
        profile = session.get(UserProfile, profile_id)
        if profile is None:
            return True
        current_inputs = _profile_inputs(profile)
        if current_inputs['digest'] != digest or current_inputs['embed_hash'] != embed_hash:
            return True
        if needs_units and vectors is not None:
            row = session.get(ProfileEvidenceUnits, profile_id) or ProfileEvidenceUnits(profile_id=profile_id)
            payload = with_role_history(source, row) if row.version else source
            row.version, row.source_hash, row.payload, row.vectors = UNITS_VERSION, digest, payload, vectors
            row.updated_at = utcnow()
            session.merge(row)
            queue_evidence(session, profile_id=profile_id)
        if needs_doc:
            if profile_vector is not None and embed_hash is not None:
                now = utcnow()
                session.execute(pg_insert(SemanticSearchDocument).values(
                    entity_type='profile',
                    entity_id=profile_id,
                    content_hash=embed_hash,
                    model_revision=EMBEDDING_MODEL_KEY,
                    embedding=profile_vector,
                    indexed_at=now,
                ).on_conflict_do_update(
                    index_elements=['entity_type', 'entity_id'],
                    set_={
                        'content_hash': embed_hash,
                        'model_revision': EMBEDDING_MODEL_KEY,
                        'embedding': profile_vector,
                        'indexed_at': now,
                    },
                ))
            else:
                session.execute(delete(SemanticSearchDocument).where(
                    SemanticSearchDocument.entity_type == 'profile',
                    SemanticSearchDocument.entity_id == profile_id,
                ))
        session.commit()
    if needs_units:
        LOG.info('Embedded %d CV evidence units for profile %d', len(source['units']), profile_id)
    if needs_doc:
        LOG.info('Updated pre-rank embedding for profile %d', profile_id)
    return True


def refresh_prerank_scores_once(*, batch_size: int = PRERANK_BATCH_SIZE) -> int:
    with SessionLocal() as session:
        profile_hash = current_profile_set_hash(session)
        if profile_hash is None:
            return 0
        rows = session.execute(
            text("""
                SELECT q.job_id, q.queued_at, jd.indexed_at AS vector_indexed_at, jd.content_hash AS vector_hash,
                       (
                           SELECT MAX(COALESCE(
                               NULLIF(1.0 - (jd.embedding <=> pd.embedding), 'NaN'::double precision),
                               0.0
                           ))
                             FROM semantic_search_documents AS pd
                            WHERE pd.entity_type = 'profile'
                              AND pd.model_revision = :model
                       ) AS max_sim
                  FROM job_analysis_queue AS q
                  JOIN semantic_search_documents AS jd
                    ON jd.entity_type = 'job'
                   AND jd.entity_id = q.job_id
                   AND jd.model_revision = :model
                 WHERE q.profile_set_hash IS NULL
                    OR q.profile_set_hash < :profile_hash
                    OR q.profile_set_hash > :profile_hash
                 LIMIT :batch_size
            """),
            {'model': EMBEDDING_MODEL_KEY, 'profile_hash': profile_hash, 'batch_size': batch_size},
        ).all()
        rows = [row for row in rows if row.max_sim is not None]
        if not rows:
            return 0
        scores = _prerank_scores(session, {row.job_id: row.max_sim for row in rows})
        _store_prerank_scores(session, rows, scores, profile_hash)
        session.commit()
        return len(rows)


def _store_prerank_scores(session, rows, scores: dict[int, float], profile_hash: str) -> None:
    if not rows:
        return
    params: dict[str, object] = {'profile_hash': profile_hash, 'model': EMBEDDING_MODEL_KEY}
    values = []
    for index, row in enumerate(rows):
        values.append(f'(CAST(:j{index} AS bigint), CAST(:q{index} AS timestamptz), '
                      f'CAST(:t{index} AS timestamptz), CAST(:h{index} AS text), CAST(:s{index} AS double precision), '
                      f'CAST(:r{index} AS double precision))')
        params.update({f'j{index}': row.job_id, f'q{index}': row.queued_at, f't{index}': row.vector_indexed_at,
                       f'h{index}': row.vector_hash, f's{index}': float(scores[row.job_id]), f'r{index}': float(row.max_sim)})
    session.execute(text(f"""
        WITH current_vectors AS MATERIALIZED (
            SELECT v.*
              FROM (VALUES {', '.join(values)}) AS v(job_id, queued_at, indexed_at, content_hash, similarity, raw_similarity)
              JOIN semantic_search_documents AS d
                ON d.entity_type = 'job' AND d.entity_id = v.job_id AND d.model_revision = :model
               AND d.indexed_at = v.indexed_at AND d.content_hash = v.content_hash
             ORDER BY d.entity_id
             FOR SHARE OF d
        )
        UPDATE job_analysis_queue AS q
           SET similarity = v.similarity, raw_similarity = v.raw_similarity, profile_set_hash = :profile_hash
          FROM current_vectors AS v
         WHERE q.job_id = v.job_id AND q.queued_at = v.queued_at
    """), params)


def _prerank_scores(session, similarities: dict[int, float]) -> dict[int, float]:
    profiles = _profiles(session)
    roles = [_profile_inputs(profile)['title_roles'] for profile in profiles]
    boosted = [language for profile in profiles
               for language in _profile_inputs(profile)['preferences'].get('boosted_languages') or []]
    directions = [row for profile in profiles
                  for row in _profile_inputs(profile)['preferences'].get('job_directions') or []]
    jobs = session.scalars(select(Job).where(Job.id.in_(list(similarities)))
                           .options(selectinload(Job.locations))).all()
    threshold = min_similarity()
    scores = dict(similarities)
    reasons: dict[str, int] = {}
    feedback = _feedback_centroids(session, [profile.id for profile in profiles])
    vectors = _job_embeddings(session, similarities) if feedback else {}
    for job in jobs:
        delta = max((feedback_adjustment(vectors.get(job.id), centroids) for centroids in feedback.values()),
                    default=0.0)
        asks_boosted = bool(boosted) and boosted_language_request(_job_source(job), boosted) is not None
        score = prerank_score(similarities[job.id], job.title or '', roles, delta, language_boosted=asks_boosted,
                              in_direction=direction_for_title(job.title, directions) is not None)
        if score >= threshold and (reason := analysis_rule_out(job, profiles)):
            score = RULED_OUT_SIMILARITY
            reasons[reason] = reasons.get(reason, 0) + 1
        scores[job.id] = score
    if reasons:
        LOG.info('Ruled out %d queued postings before LLM analysis: %s', sum(reasons.values()), reasons)
    return scores


MIN_TRIMMED_LINES = 12


def _job_source(job) -> dict:
    return {'title': job.title, 'description': job.description, 'raw_metadata': job.raw_metadata}


def _analyse_fitting(lines: list[str], scopes: list[str], analyse) -> dict:
    keep = len(lines) - 1
    while True:
        try:
            output = analyse(prompt_lines(lines, scopes)[:keep + 1]) if keep > 0 else ''
        except ModelRequestRejected:
            if keep <= MIN_TRIMMED_LINES:
                raise
            keep = max(MIN_TRIMMED_LINES, keep // 2)
            LOG.info('Posting too long for the model; retrying with %d lines', keep)
            continue
        return analysis_payload(lines, output, scopes)


_REMOTE_PROVIDERS = frozenset({'luna', 'claude', 'antigravity'})
_STORED_PROVIDERS = _REMOTE_PROVIDERS | {STATIC_PROVIDER}
STATIC_ANALYSIS_BATCH = max(1, int(os.getenv('JOB_ANALYSIS_STATIC_BATCH', '25')))
STATIC_EVIDENCE_PAIRS = max(1, int(os.getenv('JOB_ANALYSIS_STATIC_EVIDENCE_PAIRS', '25')))


def payload_provider(payload) -> str:
    if isinstance(payload, dict) and payload.get('provider') in _STORED_PROVIDERS:
        return payload['provider']
    return 'local'


def _static_selected(injected: bool = False) -> bool:
    from hiring_scraper.app import remote_matching
    return not injected and remote_matching.mode() == STATIC_PROVIDER


def active_provider(*, injected: bool = False) -> str:
    if _static_selected(injected):
        return STATIC_PROVIDER
    if not _luna_selected(injected):
        return 'local'
    from hiring_scraper.app import remote_matching
    current = remote_matching.mode()
    return current if current in _REMOTE_PROVIDERS else 'luna'


def _reusable_payload(session, job, lines: list[str], scopes: list[str], digest: str,
                      provider: str = 'local') -> dict | None:
    same_text = (select(JobAnalysis.job_id, JobAnalysis.payload)
                 .where(JobAnalysis.source_hash == digest, JobAnalysis.job_id != job.id))
    statements = [same_text]
    if job.feed_id is not None and job.description:
        description_md5 = hashlib.md5(job.description.encode('utf-8')).hexdigest()
        statements.append(
            select(JobAnalysis.job_id, JobAnalysis.payload)
            .join(Job, Job.id == JobAnalysis.job_id)
            .where(Job.feed_id == job.feed_id, Job.id != job.id,
                   Job.description.is_not(None),
                   func.md5(Job.description) == description_md5,
                   Job.description == job.description))
    for statement in statements:
        for source_id, stored in session.execute(statement.where(
                JobAnalysis.version == ANALYSIS_VERSION, JobAnalysis.status == 'ok').limit(5)):
            if (isinstance(stored, dict) and payload_provider(stored) == provider
                    and stored.get('lines', [None])[1:] == lines[1:] and len(lines) > 1):
                payload = {**stored, 'lines': lines, 'scopes': scopes, 'reused_from': source_id}
                payload['duties'] = [item for item in stored.get('duties') or [] if item.get('line', 0) > 0]
                payload['requirements'] = [item for item in stored.get('requirements') or [] if item.get('line', 0) > 0]
                return payload
    return None


def _luna_selected(injected: bool) -> bool:
    from hiring_scraper.app import remote_matching
    return not injected and remote_matching.use_luna()


def _analyse(lines: list[str], scopes: list[str], analyse) -> dict:
    if _static_selected(analyse is not analyse_lines):
        return static_analysis(lines, scopes)
    if _luna_selected(analyse is not analyse_lines):
        from hiring_scraper.app import remote_matching

        def luna(prompt: list[str]) -> str:
            try:
                return remote_matching.analyse_lines(prompt)
            except remote_matching.LunaContextLimit as error:
                raise ModelRequestRejected(str(error)) from error

        payload = _analyse_fitting(lines, scopes, luna)
        current = remote_matching.mode()
        payload['provider'] = current if current in _REMOTE_PROVIDERS else 'luna'
        return payload
    return _analyse_fitting(lines, scopes, _homelab_gated('llm', analyse) if analyse is analyse_lines else analyse)


_HOMELAB_LOCKS = {'llm': threading.Lock(), 'reranker': threading.Lock()}


def _homelab_gated(kind: str, call):
    def gated(*args, **kwargs):
        if laptop_gpu.endpoint(kind)[1] > 1:
            return call(*args, **kwargs)
        with _HOMELAB_LOCKS[kind]:
            return call(*args, **kwargs)
    return gated


def _evidence(payload_in, title, source, vectors, embed_fn, rerank_fn, rerank_workers: int = 1) -> dict:
    if _static_selected(rerank_fn is not rerank):
        evidence = compute_evidence(payload_in, title, source, vectors, embed=embed_fn, rerank=None)
        return {**evidence, 'provider': STATIC_PROVIDER}
    if _luna_selected(rerank_fn is not rerank):
        from hiring_scraper.app import remote_matching
        return remote_matching.compute_evidence(payload_in, title, source)
    if rerank_fn is rerank:
        return compute_evidence(payload_in, title, source, vectors, embed=embed_fn,
                                rerank=_homelab_gated('reranker', rerank_fn), rerank_workers=rerank_workers)
    return compute_evidence(payload_in, title, source, vectors, embed=embed_fn, rerank=rerank_fn)


def _run_parallel(step, items: list, workers: int) -> list:
    if workers <= 1 or len(items) <= 1:
        return [step(item) for item in items]
    results, outage = [], None
    with ThreadPoolExecutor(min(workers, len(items))) as pool:
        for future in [pool.submit(step, item) for item in items]:
            try:
                results.append(future.result())
            except OSError as error:
                outage = outage or error
    if outage is not None and not results:
        raise outage
    return results


def analyse_next_job(*, analyse=analyse_lines) -> int | None:
    done = analyse_next_jobs(1, analyse=analyse)
    return done[0] if done else None


DEFAULT_LUNA_PARALLEL = 4


def luna_parallel() -> int:
    from hiring_scraper.app import codex_runtime
    raw = os.getenv('JOB_ANALYSIS_LUNA_PARALLEL', str(DEFAULT_LUNA_PARALLEL)).strip()
    try:
        configured = max(1, int(raw))
    except ValueError:
        configured = DEFAULT_LUNA_PARALLEL
    return min(configured, codex_runtime.inference_concurrency())


def analysis_parallel(*, analyse=analyse_lines) -> int:
    if analyse is not analyse_lines:
        return 1
    if _static_selected():
        return STATIC_ANALYSIS_BATCH
    if _luna_selected(False):
        return luna_parallel()
    return llm_parallel()


def analyse_next_jobs(limit: int, *, analyse=analyse_lines, priority_only: bool = False) -> list[int]:
    with SessionLocal() as session:
        job_ids = [job.id for job in next_jobs_to_analyse(session, _profiles(session), limit, priority_only=priority_only)]
    workers = 1 if _static_selected(analyse is not analyse_lines) else limit
    return _run_parallel(lambda job_id: analyse_job(job_id, analyse=analyse), job_ids, workers)


def analyse_job(job_id: int, *, analyse=analyse_lines) -> int:
    with SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            return job_id
        if not job.is_active:
            session.execute(delete(JobAnalysisQueue).where(JobAnalysisQueue.job_id == job_id))
            session.commit()
            return job_id
        entries = job_line_entries(_job_source(job))
        queued_at = session.scalar(select(JobAnalysisQueue.queued_at).where(JobAnalysisQueue.job_id == job_id))
        previous = session.get(JobAnalysis, job_id)
        attempts = previous.attempts if previous is not None and previous.version == ANALYSIS_VERSION else 0
        lines, scopes = [line for line, _ in entries], [scope for _, scope in entries]
        digest = source_hash(lines)
        reused = _reusable_payload(session, job, lines, scopes, digest,
                                   active_provider(injected=analyse is not analyse_lines))
    started = time.monotonic()
    try:
        payload = reused if reused is not None else _analyse(lines, scopes, analyse)
        error = None
    except OSError:
        raise
    except Exception as failure:
        payload, error = None, f'{type(failure).__name__}: {failure}'[:300]
    with SessionLocal() as session:
        job = session.execute(select(Job).where(Job.id == job_id).with_for_update(read=True)).scalar_one_or_none()
        queued = session.execute(select(JobAnalysisQueue).where(JobAnalysisQueue.job_id == job_id)
                                 .with_for_update()).scalar_one_or_none()
        if job is None or queued is None:
            return job_id
        if source_hash(job_lines(_job_source(job))) != digest:
            return job_id
        current_request = queued.queued_at == queued_at
        row = session.get(JobAnalysis, job_id)
        if payload is not None:
            if row is None:
                row = JobAnalysis(job_id=job_id, payload={}, attempts=0)
                session.add(row)
            row.version, row.source_hash, row.status, row.payload = ANALYSIS_VERSION, digest, 'ok', payload
            row.result_hash = result_hash(ANALYSIS_VERSION, payload)
            row.attempts, row.error, row.retry_at = 0, None, None
            if current_request:
                session.delete(queued)
            session.flush()
            queue_evidence(session, job_ids=[job_id])
        else:
            if not current_request:
                return job_id
            if row is None:
                row = JobAnalysis(job_id=job_id, payload={}, attempts=0)
                session.add(row)
            row.attempts = attempts + 1
            row.error = error
            row.retry_at = utcnow() + timedelta(hours=min(MAX_RETRY_HOURS, 2 ** min(row.attempts, 5)))
            queued.retry_at = row.retry_at
            if row.status not in USABLE_ANALYSIS_STATUSES or not row.payload:
                row.version, row.source_hash, row.status, row.payload = ANALYSIS_VERSION, digest, 'failed', {}
                row.result_hash = ''
        row.analysed_at = utcnow()
        source_changes.analysis_changed(session, [job_id])
        session.commit()
    if reused is not None:
        LOG.info('Reused the analysis of job %d for identical job %d', reused['reused_from'], job_id)
    elif payload is not None:
        LOG.info('Analysed job %d in %.0fs: %d duties, %d requirements', job_id, time.monotonic() - started,
                 len(payload['duties']), len(payload['requirements']))
    else:
        LOG.warning('Job analysis for %d failed (%s); retrying later', job_id, error)
    return job_id


PRIORITY_SCORE = 0.88
_EVIDENCE_CURSORS: dict[int, int] = {}


def rank_evidence(rows, roles, now, *, priority_only):
    ranked = []
    for row in rows:
        try:
            posted = date.fromisoformat((row.date_posted or '')[:10])
        except ValueError:
            posted = row.first_seen_at.date()
        age = max(0, (now.date() - posted).days)
        fit = title_role_fit(row.title, roles)
        similarity = row.similarity
        if similarity is None or not math.isfinite(similarity):
            similarity = min_similarity()
        score = similarity + TITLE_BOOST * fit - AGE_PENALTY_PER_DAY * min(age, 60)
        if priority_only and not row.intent and score < PRIORITY_SCORE and not (fit >= .85 and age <= 14):
            continue
        ranked.append((row.intent, score, row))
    ranked.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [row for _, _, row in ranked]


def _queued_pairs(session, limit: int, job_ids: list[int] | None = None, *, priority_only=False):
    profiles = _profiles(session)
    units = dict(session.execute(select(ProfileEvidenceUnits.profile_id, ProfileEvidenceUnits.source_hash).where(
        ProfileEvidenceUnits.version == UNITS_VERSION)).all())
    now = utcnow()
    per_profile = []
    for profile in profiles:
        inputs = _profile_inputs(profile)
        if units.get(profile.id) != inputs['digest']:
            continue
        queue = MatchEvidenceQueue
        query = (select(queue.job_id, queue.queued_at).where(
            queue.profile_id == profile.id, or_(queue.retry_at.is_(None), queue.retry_at <= now),
            scrape_filter.visible_clause(queue.job_id)))
        if job_ids is not None:
            query = query.where(queue.job_id.in_(job_ids))
        elif profile.id in _EVIDENCE_CURSORS:
            query = query.where(queue.job_id < _EVIDENCE_CURSORS[profile.id])
        window = query.order_by(queue.job_id.desc()).limit(CANDIDATE_WINDOW).subquery()
        doc, cv = aliased(SemanticSearchDocument), aliased(SemanticSearchDocument)
        similarity = (1 - doc.embedding.cosine_distance(cv.embedding)).label('similarity')
        areas = _areas([profile])
        candidates = (select(Job.id, Job.title, Job.date_posted, Job.first_seen_at, window.c.queued_at,
                             similarity, user_intent_job_exists().label('intent'))
                      .select_from(window).join(Job, Job.id == window.c.job_id)
                      .outerjoin(doc, and_(doc.entity_type == 'job', doc.entity_id == Job.id,
                                           doc.model_revision == EMBEDDING_MODEL_KEY))
                      .outerjoin(cv, and_(cv.entity_type == 'profile', cv.entity_id == profile.id,
                                          cv.model_revision == EMBEDDING_MODEL_KEY,
                                          cv.content_hash == inputs['embed_hash'])))
        if areas:
            candidates = candidates.order_by(_nearby_condition(areas).desc())
        rows = list(session.execute(candidates.order_by(Job.id.desc())))
        if job_ids is None:
            if len(rows) == CANDIDATE_WINDOW:
                _EVIDENCE_CURSORS[profile.id] = min(row.id for row in rows)
            else:
                _EVIDENCE_CURSORS.pop(profile.id, None)
        ranked = rank_evidence(rows, inputs['title_roles'], now, priority_only=priority_only)
        if ranked:
            selected = ranked[:limit]
            if not priority_only and len(ranked) > limit and limit > 1:
                oldest = min(rows, key=lambda row: (row.queued_at, row.id))
                if oldest not in selected and not selected[-1].intent:
                    selected[-1] = oldest
            per_profile.append([(profile.id, row.id, row.queued_at) for row in selected])
    return interleave(per_profile, limit)


def interleave(groups: list[list], limit: int) -> list:
    result: list = []
    for index in range(max((len(group) for group in groups), default=0)):
        for group in groups:
            if index < len(group):
                result.append(group[index])
                if len(result) >= limit:
                    return result
    return result


def _locked_request(session, profile_id: int, job_id: int, queued_at):
    queued = session.execute(select(MatchEvidenceQueue).where(
        MatchEvidenceQueue.profile_id == profile_id, MatchEvidenceQueue.job_id == job_id).with_for_update()
    ).scalar_one_or_none()
    return queued if queued is not None and queued.queued_at == queued_at else None


def evidence_parallel(*, rerank_fn=rerank) -> int:
    if rerank_fn is not rerank:
        return 1
    if _luna_selected(False):
        return luna_parallel()
    return rerank_parallel()


def refresh_evidence_once(*, limit: int = EVIDENCE_PAIRS_PER_CYCLE, job_ids: list[int] | None = None,
                          embed_fn=embed, rerank_fn=rerank, priority_only=False) -> int:
    workers = evidence_parallel(rerank_fn=rerank_fn)
    if _static_selected(rerank_fn is not rerank):
        workers, limit = 1, max(limit, STATIC_EVIDENCE_PAIRS)
    with SessionLocal() as session:
        size = 1 if priority_only else max(limit, 2 * workers)
        pairs = _queued_pairs(session, size, job_ids, priority_only=priority_only)
    per_pair = max(1, workers // max(1, len(pairs))) if rerank_fn is rerank and not _luna_selected(False) else 1
    return len(_run_parallel(lambda pair: _evidence_pair(*pair, embed_fn=embed_fn, rerank_fn=rerank_fn,
                                                         rerank_workers=per_pair),
                             pairs, workers))


def _evidence_pair(profile_id: int, job_id: int, queued_at, *, embed_fn, rerank_fn, rerank_workers: int = 1) -> None:
    with SessionLocal() as session:
        analysis = session.get(JobAnalysis, job_id)
        unit_row = session.get(ProfileEvidenceUnits, profile_id)
        job = session.get(Job, job_id)
        existing = session.get(MatchEvidence, (profile_id, job_id))
        usable = (analysis is not None and analysis.status in USABLE_ANALYSIS_STATUSES and unit_row is not None
                  and job is not None and job.is_active)
        current = (existing is not None and usable and existing.version == EVIDENCE_VERSION
                   and payload_provider(existing.payload) == active_provider(injected=rerank_fn is not rerank)
                   and (existing.analysis_hash, existing.units_hash) == (analysis.result_hash, unit_row.source_hash))
        if not usable or current:
            queued = _locked_request(session, profile_id, job_id, queued_at)
            if queued is not None:
                session.delete(queued)
            session.commit()
            return
        inputs = (analysis.result_hash, unit_row.source_hash)
        payload_in, title = dict(analysis.payload), job.title or ''
        source, vectors = dict(unit_row.payload), bytes(unit_row.vectors)
        reusable = reusable_duties(existing, inputs[0], source, active_provider(injected=rerank_fn is not rerank))
    try:
        evidence = (_evidence(payload_in, title, source, vectors, embed_fn, rerank_fn, rerank_workers)
                    if reusable is None else refresh_role(reusable, payload_in, title, source, embed_fn, rerank_fn))
    except OSError:
        raise
    except Exception as error:
        log_worker_failure(LOG, f'Evidence for profile {profile_id} and job {job_id} failed; retrying later', error)
        with SessionLocal() as session:
            queued = _locked_request(session, profile_id, job_id, queued_at)
            if queued is not None:
                queued.attempts += 1
                queued.retry_at = utcnow() + timedelta(hours=min(MAX_RETRY_HOURS, 2 ** min(queued.attempts, 5)))
            session.commit()
        return
    with SessionLocal() as session:
        queued = _locked_request(session, profile_id, job_id, queued_at)
        analysis = session.get(JobAnalysis, job_id)
        unit_row = session.get(ProfileEvidenceUnits, profile_id)
        if (queued is None or analysis is None or unit_row is None
                or (analysis.result_hash, unit_row.source_hash) != inputs):
            return
        row = session.get(MatchEvidence, (profile_id, job_id)) or MatchEvidence(profile_id=profile_id, job_id=job_id)
        row.version, row.analysis_hash, row.units_hash = EVIDENCE_VERSION, inputs[0], inputs[1]
        row.payload, row.computed_at = evidence, utcnow()
        session.merge(row)
        session.delete(queued)
        source_changes.analysis_changed(session, [job_id])
        session.commit()


class _Stage:
    def __init__(self, name: str) -> None:
        self.name, self.paused_until, self.backoff = name, 0.0, POLL_SECONDS

    def run(self, step) -> bool:
        if time.monotonic() < self.paused_until:
            return False
        try:
            worked = bool(step())
        except OSError as error:
            LOG.warning('%s: matching model unavailable (%s); pausing %.0fs', self.name, error, self.backoff)
            self.paused_until = time.monotonic() + self.backoff
            self.backoff = min(300.0, self.backoff * 2)
            return False
        self.backoff = POLL_SECONDS
        return worked

    def reset(self) -> None:
        self.paused_until, self.backoff = 0.0, POLL_SECONDS


_STAGES = {name: _Stage(name) for name in ('profile units', 'evidence', 'job analysis')}
_ROUTE: tuple | None = None


def _model_route() -> tuple:
    from hiring_scraper.app import remote_matching
    if remote_matching.mode() == STATIC_PROVIDER:
        return (STATIC_PROVIDER,)
    if remote_matching.use_luna():
        current = remote_matching.mode()
        return (current if current in _REMOTE_PROVIDERS else 'luna',)
    return ('local', laptop_gpu.serving())


def reset_backoff_on_route_change() -> bool:
    global _ROUTE
    try:
        route = _model_route()
    except Exception:
        return False
    changed = _ROUTE is not None and route != _ROUTE
    left_static = changed and _ROUTE == (STATIC_PROVIDER,)
    _ROUTE = route
    if left_static:
        requeue_static_work()
    if changed:
        for stage in _STAGES.values():
            stage.reset()
        LOG.info('Matching model route changed to %s; outage pauses cleared', '/'.join(map(str, route)))
    return changed
PRUNE_INTERVAL_SECONDS = 3600.0


_EVIDENCE_LOCK = threading.Lock()


def _exclusive(step) -> bool:
    if not _EVIDENCE_LOCK.acquire(blocking=False):
        return False
    try:
        return bool(step())
    finally:
        _EVIDENCE_LOCK.release()


def laptop_serving() -> bool:
    from hiring_scraper.app import remote_matching
    return remote_matching.mode() == 'local' and laptop_gpu.serving()


def run_evidence_cycle(budget=matching_budget.Budget()) -> bool:
    def cycle() -> bool:
        worked = _STAGES['profile units'].run(refresh_profile_units_once)
        if STOP.is_set():
            return worked
        worked = bool(refresh_prerank_scores_once()) or worked
        if STOP.is_set():
            return worked
        if budget.mode == 'paused':
            return worked
        return _STAGES['evidence'].run(lambda: refresh_evidence_once(priority_only=budget.mode == 'priority')) or worked
    return _exclusive(cycle)


def run_cycle(*, with_evidence: bool = True, budget=matching_budget.Budget()) -> bool:
    reset_backoff_on_route_change()
    worked = run_evidence_cycle(budget) if with_evidence else False
    if STOP.is_set() or budget.mode == 'paused':
        return worked
    analysed: list[int] = []
    limit = analysis_parallel()

    def analyse_step() -> bool:
        done = analyse_next_jobs(1, priority_only=True) if budget.mode == 'priority' else analyse_next_jobs(limit)
        analysed.extend(done)
        return bool(done)

    if _STAGES['job analysis'].run(analyse_step):
        worked = True
        if with_evidence and not STOP.is_set():
            _exclusive(lambda: _STAGES['evidence'].run(lambda: refresh_evidence_once(
                limit=50, job_ids=analysed, priority_only=budget.mode == 'priority')))
    return worked


def _laptop_evidence_loop() -> None:
    while not STOP.is_set():
        try:
            worked = laptop_serving() and run_evidence_cycle()
        except Exception as error:
            log_worker_failure(LOG, 'Evidence cycle failed; retrying', error)
            worked = False
        if not worked:
            STOP.wait(POLL_SECONDS)


def _hold_single_worker_lock():
    while not STOP.is_set():
        try:
            connection = engine.connect()
            if connection.scalar(text('SELECT pg_try_advisory_lock(85793011, 9)')):
                connection.commit()
                return connection
            connection.close()
            LOG.info('Another job analysis worker is active; waiting')
        except Exception as error:
            log_worker_failure(LOG, 'Could not take the job analysis worker lock; retrying', error)
        STOP.wait(30)
    return None


def install_stop_handlers(stop: threading.Event = STOP, logger: logging.Logger = LOG) -> bool:
    if threading.current_thread() is not threading.main_thread():
        return False

    def handle(signum, _frame) -> None:
        if stop.is_set():
            raise SystemExit(128 + signum)
        logger.info('Received %s; finishing the work in flight before exiting', signal.Signals(signum).name)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handle)
    return True


def run_forever(*, prune_interval: float = PRUNE_INTERVAL_SECONDS) -> None:
    monitor = matching_budget.Monitor()
    last_status = None
    heartbeat = 0.0
    next_prune = time.monotonic() + prune_interval
    while not STOP.is_set():
        try:
            now = time.monotonic()
            budget = monitor.check(_luna_selected(False), now)
            backoff = [name for name, stage in _STAGES.items() if stage.paused_until > now]
            if now >= heartbeat or last_status != (budget, backoff):
                matching_budget.publish(budget, backoff, utcnow())
                heartbeat = now + matching_budget.HEARTBEAT_SECONDS
                last_status = (budget, backoff)
            worked = run_cycle(with_evidence=not laptop_serving(), budget=budget)
            if not STOP.is_set() and time.monotonic() >= next_prune:
                prune_expired_queue_rows()
                next_prune = time.monotonic() + prune_interval
        except Exception as error:
            log_worker_failure(LOG, 'Job analysis cycle failed; retrying', error)
            worked = False
        if not worked:
            STOP.wait(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    install_stop_handlers()
    LOG.info('job analysis worker started (%s)', ANALYSIS_VERSION)
    lock_connection = _hold_single_worker_lock()
    if lock_connection is None:
        LOG.info('job analysis worker stopped before taking its lock')
        return
    try:
        while not STOP.is_set():
            try:
                reconcile_queues()
                break
            except Exception as error:
                log_worker_failure(LOG, 'Could not reconcile job analysis queues; retrying', error)
                STOP.wait(POLL_SECONDS)
        evidence_thread = threading.Thread(target=_laptop_evidence_loop, name='laptop-evidence', daemon=True)
        evidence_thread.start()
        run_forever()
        evidence_thread.join(timeout=60)
    finally:
        try:
            lock_connection.close()
        except Exception:
            pass
    LOG.info('job analysis worker stopped')


if __name__ == '__main__':
    main()
