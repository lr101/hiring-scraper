"""Background model analysis: job duties/requirements, CV units and pair evidence.

Uses the matching model selected in Settings: GPT-6 Luna through the ChatGPT login, or
the local ``llm`` and ``llm-reranker`` containers (which may be stopped while Luna is
selected). Every stage is small
and restartable: results are written per job or pair, so a crash or a model
outage loses at most the item in flight. Jobs inside a profile's search area
(and remote jobs) are analysed first, newest first; the rest follow. Model
calls run outside database transactions, and each result is published only if
its inputs are unchanged.

While the laptop GPU serves the local models (Settings, see ``laptop_gpu``), the worker
sends as many postings and pairs at once as the laptop has slots, and checks evidence
in a second thread while postings are analysed, so the GPU never waits for the
reranker. The homelab containers keep one call at a time.
"""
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
from datetime import timedelta
from urllib.request import Request, urlopen

from sqlalchemy import and_, delete, exists, func, not_, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import lazyload, selectinload

from hiring_scraper.app import laptop_gpu, scrape_filter, source_changes
from hiring_scraper.app.analysis_gate import (
    RULED_OUT_SIMILARITY,
    analysis_rule_out,
    current_profile_set_hash,
    explore_every,
    feedback_adjustment,
    fresh_job_clause,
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
from hiring_scraper.semantic_matching import MODEL_KEY as EMBEDDING_MODEL_KEY

LOG = logging.getLogger(__name__)
POLL_SECONDS = max(1.0, float(os.getenv('JOB_ANALYSIS_POLL_SECONDS', '5')))
EVIDENCE_PAIRS_PER_CYCLE = max(1, int(os.getenv('JOB_ANALYSIS_EVIDENCE_PAIRS', '6')))
PRERANK_BATCH_SIZE = max(50, int(os.getenv('JOB_ANALYSIS_PRERANK_BATCH', '500')))
CANDIDATE_WINDOW = 400
EMBED_MAX_CHARS = 2400
_SCORED_PICKS = 0  # scored LLM slots handed out by this process (exploration rotation)
MAX_RETRY_HOURS = 24
_DEFAULT_AREA = (49.0068705, 8.4034195, 15.0)
# Set by SIGTERM/SIGINT: the worker finishes the batch in flight, starts no new stage, and exits.
STOP = threading.Event()
_COUNTRY_LABELS = {'de', 'germany', 'deutschland'}


# --- model access ----------------------------------------------------------------

def embed(texts: list[str], kind: str) -> list[list[float]]:
    """E5 vectors from the semantic search worker (prefixes are added there)."""
    base = os.getenv('SEMANTIC_EMBEDDING_URL', 'http://127.0.0.1:8001/embed').rstrip('/')
    url = base.removesuffix('/embed') + '/embed/batch'
    # The service truncates to the model's 512-token window; this only bounds the request.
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


# --- profile inputs ---------------------------------------------------------------

_PROFILE_CACHE: dict[int, tuple[tuple, dict]] = {}


def _profiles(session) -> list[UserProfile]:
    # CV rows load only on a cache miss (parsing a LaTeX CV is the expensive part).
    return session.scalars(select(UserProfile).options(lazyload(UserProfile.cv)).order_by(UserProfile.id)).all()


def _profile_inputs(profile) -> dict:
    """Matching preferences, CV evidence units, and query text, cached per profile revision.

    Every profile or CV edit bumps ``source_version`` (source_changes.profile_changed),
    so idle polls do not re-parse CVs every few seconds.
    """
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


# Journey feedback centroids per profile. A short TTL instead of a revision check: decisions
# change often and only nudge the pre-rank, so a few minutes of lag costs nothing.
FEEDBACK_TTL_SECONDS = 300.0
_FEEDBACK_CACHE: dict = {'loaded_at': None, 'centroids': {}}


def _feedback_centroids(session, profile_ids: list[int]) -> dict:
    loaded_at = _FEEDBACK_CACHE['loaded_at']
    if loaded_at is None or time.monotonic() - loaded_at >= FEEDBACK_TTL_SECONDS:
        try:
            centroids = load_feedback_centroids(session)
        except Exception as error:  # Feedback is optional: pre-ranking goes on without it.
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


# --- scope and priority -------------------------------------------------------------

def _areas(profiles) -> list[tuple[float, float, float, str | None, str]]:
    """Real (non-country-wide) profile search areas used for in-area preference."""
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
    """Cheap SQL prefilter: remote jobs or a location inside any profile's bounding box."""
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


def next_jobs_to_analyse(session, profiles, limit: int = 1) -> list[Job]:
    """Next queued jobs for the LLM: priority/user-intent first, then gated fresh jobs best
    pre-rank score first (preferring real local areas when set). Every Nth scored slot is
    ordered by plain E5 similarity, so fits whose title names no target role still get read."""
    now = utcnow()
    ready = or_(JobAnalysisQueue.retry_at.is_(None), JobAnalysisQueue.retry_at <= now)
    order_priority = (JobAnalysisQueue.similarity.desc().nulls_last(), Job.id.desc())

    # 1. Explicit priority rows (saved, moved stage, or opened on job page) bypass age and similarity.
    found: list[Job] = list(session.scalars(
        select(Job).join(JobAnalysisQueue, JobAnalysisQueue.job_id == Job.id)
        .where(JobAnalysisQueue.priority.is_(True), ready)
        .options(selectinload(Job.locations))
        .order_by(*order_priority)
        .limit(limit)
    ).all())
    if len(found) >= limit:
        return found[:limit]

    # Catch user-intent applications that were queued before their priority flag was promoted.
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

    # 2. Fresh postings scored against current profile embeddings above the similarity threshold.
    profile_hash = current_profile_set_hash(session)
    threshold = min_similarity()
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

    def take(explore: bool, count: int) -> None:
        if count <= 0:
            return
        wanted = len(found) + count
        ordered = scored_base.order_by(*orders[explore])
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

    slots = [_next_slot_explores() if True in orders else False for _ in range(limit - len(found))]
    take(False, slots.count(False))
    take(True, slots.count(True))
    take(False, limit - len(found))  # an exploration slot with nothing new to explore
    return found[:limit]


def _next_slot_explores() -> bool:
    """Whether the next scored LLM slot is an exploration slot (every Nth, see ``explore_every``)."""
    global _SCORED_PICKS
    every = explore_every()
    _SCORED_PICKS += 1
    return every > 0 and _SCORED_PICKS % every == 0


def _requeue_evidence(statement):
    """Insert pair requests; an existing request gets a new revision, so a worker that is
    still computing the old inputs keeps it queued instead of acknowledging it."""
    return statement.on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={'queued_at': func.clock_timestamp(), 'retry_at': None, 'attempts': 0})


def queue_evidence(session, *, job_ids=None, profile_id: int | None = None) -> None:
    """Queue pair evidence for analysed active jobs (all profiles, or one profile)."""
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
    """Remove inactive, already-analysed, or age-expired non-priority rows from the queue."""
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
            # Hidden by the profile filter (scrape_filter) and not saved by the user.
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
            # Cleanup supplies a bounded queue page. Fence concurrent source
            # edits on candidate victims before retesting in a fresh snapshot.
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
    """Once per start: prune gated-out queue rows, queue fresh or user-intent active postings
    missing a current analysis, and queue missing pair evidence for analysed postings.

    A one-time pass at startup, not a poll: normal operation only touches queues.
    """
    with SessionLocal() as session:
        # Promote queued postings with user intent so they bypass age/similarity gates.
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
        matching = exists(select(1).where(
            MatchEvidence.profile_id == UserProfile.id, MatchEvidence.job_id == JobAnalysis.job_id,
            MatchEvidence.version == EVIDENCE_VERSION, MatchEvidence.analysis_hash == JobAnalysis.result_hash))
        missing = (select(UserProfile.id, JobAnalysis.job_id, func.clock_timestamp())
                   .select_from(JobAnalysis).join(Job, Job.id == JobAnalysis.job_id).join(UserProfile, true())
                   .where(JobAnalysis.status.in_(USABLE_ANALYSIS_STATUSES), Job.is_active.is_(True), ~matching,
                          scrape_filter.visible_clause(JobAnalysis.job_id)))
        session.execute(pg_insert(MatchEvidenceQueue).from_select(
            ['profile_id', 'job_id', 'queued_at'], missing).on_conflict_do_nothing())
        session.commit()


# --- stage 1: profile evidence units & profile query vectors ----------------------

def refresh_profile_units_once(*, embed_fn=embed) -> bool:
    """Embed one profile's changed CV lines and profile query vector, then queue its evidence."""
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
            return True  # Edited meanwhile; the next cycle embeds the new version.
        if needs_units and vectors is not None:
            row = session.get(ProfileEvidenceUnits, profile_id) or ProfileEvidenceUnits(profile_id=profile_id)
            row.version, row.source_hash, row.payload, row.vectors = UNITS_VERSION, digest, source, vectors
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
    """Pre-rank a bounded batch of queued postings: best profile E5 cosine similarity plus a
    boost when the title names a target role (``prerank_score``). Postings that cheap rules
    hide for every profile are ruled out instead (``analysis_rule_out``).

    Postings without a job embedding yet stay unscored until ``semantic_search_worker``
    indexes them; they neither block scored rows nor get dropped.
    """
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
    """One ``UPDATE ... FROM (VALUES ...)`` per batch instead of one statement per posting.
    A re-queued posting or one whose vector was replaced keeps its reset score for the next batch."""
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
    # Lock the vector revision before writing its score. Vector publishers take
    # the same vector-before-queue order and clear a score published ahead of them.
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
    """Pre-rank score per posting; ``RULED_OUT_SIMILARITY`` for postings above the threshold
    that cheap rules hide for every profile, so they never consume LLM time."""
    profiles = _profiles(session)
    # Cached per profile revision: parsing the CV for every batch is the expensive part.
    roles = [_profile_inputs(profile)['title_roles'] for profile in profiles]
    jobs = session.scalars(select(Job).where(Job.id.in_(list(similarities)))
                           .options(selectinload(Job.locations))).all()
    threshold = min_similarity()
    scores = dict(similarities)
    reasons: dict[str, int] = {}
    feedback = _feedback_centroids(session, [profile.id for profile in profiles])
    vectors = _job_embeddings(session, similarities) if feedback else {}
    for job in jobs:
        # Best profile wins, as for similarity: a posting liked by one profile is not buried by another.
        delta = max((feedback_adjustment(vectors.get(job.id), centroids) for centroids in feedback.values()),
                    default=0.0)
        score = prerank_score(similarities[job.id], job.title or '', roles, delta)
        if score >= threshold and (reason := analysis_rule_out(job, profiles)):
            score = RULED_OUT_SIMILARITY
            reasons[reason] = reasons.get(reason, 0) + 1
        scores[job.id] = score
    if reasons:
        LOG.info('Ruled out %d queued postings before LLM analysis: %s', sum(reasons.values()), reasons)
    return scores


# --- stage 2: job analysis ---------------------------------------------------------

MIN_TRIMMED_LINES = 12


def _job_source(job) -> dict:
    return {'title': job.title, 'description': job.description, 'raw_metadata': job.raw_metadata}


def _analyse_fitting(lines: list[str], scopes: list[str], analyse) -> dict:
    """Analyse, shortening the prompt while the model rejects it as too long."""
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
        # Line numbers stay valid: only the tail was cut, and the full lines are stored.
        return analysis_payload(lines, output, scopes)


def payload_provider(payload) -> str:
    """Model that produced an analysis or evidence payload: ``luna`` or ``local`` (unstamped)."""
    return 'luna' if isinstance(payload, dict) and payload.get('provider') == 'luna' else 'local'


def active_provider(*, injected: bool = False) -> str:
    """Model that new analyses and evidence come from right now."""
    return 'luna' if _luna_selected(injected) else 'local'


def _reusable_payload(session, job, lines: list[str], scopes: list[str], digest: str,
                      provider: str = 'local') -> dict | None:
    """A current analysis of identical posting text, so the LLM never reads the same posting
    twice: the same text on another board, or the same description under another title (one
    posting per city). The title line never yields items, so only the stored lines change.

    Only an analysis by the active ``provider`` is reused: Luna and the local model extract
    differently, and a copied payload would silently score with the other model's items.
    The version strings stay provider-free (the API and source tracking compare them), so
    the provider is read from the stored payload instead."""
    same_text = (select(JobAnalysis.job_id, JobAnalysis.payload)
                 .where(JobAnalysis.source_hash == digest, JobAnalysis.job_id != job.id))
    statements = [same_text]
    if job.feed_id is not None and job.description:
        # Match ``ix_jobs_feed_description_md5`` (``feed_id, md5(description) WHERE description IS NOT NULL``)
        # before comparing full text, so identical-description reuse (one posting per city)
        # uses the expression index instead of scanning every job on the feed.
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
    """Luna when selected in Settings; an injected model (tests, tools) always runs locally."""
    from hiring_scraper.app import remote_matching
    return not injected and remote_matching.use_luna()


def _analyse(lines: list[str], scopes: list[str], analyse) -> dict:
    """Analyse with the selected model. No fallback: the other model's containers may be off.
    An unreachable model raises ``OSError`` so the job stays queued."""
    if _luna_selected(analyse is not analyse_lines):
        from hiring_scraper.app import remote_matching

        def luna(prompt: list[str]) -> str:
            try:
                return remote_matching.analyse_lines(prompt)
            except remote_matching.LunaContextLimit as error:
                raise ModelRequestRejected(str(error)) from error  # Trimmed and retried below.

        payload = _analyse_fitting(lines, scopes, luna)
        payload['provider'] = 'luna'
        return payload
    return _analyse_fitting(lines, scopes, _homelab_gated('llm', analyse) if analyse is analyse_lines else analyse)


# One call at a time on each homelab container: a batch sized for the laptop's slots that
# fails over mid-way (laptop asleep) must not flood the single-slot homelab CPU.
_HOMELAB_LOCKS = {'llm': threading.Lock(), 'reranker': threading.Lock()}


def _homelab_gated(kind: str, call):
    """``call`` serialised while ``kind`` is served by the homelab container, parallel on the laptop."""
    def gated(*args, **kwargs):
        if laptop_gpu.endpoint(kind)[1] > 1:
            return call(*args, **kwargs)
        with _HOMELAB_LOCKS[kind]:
            return call(*args, **kwargs)
    return gated


def _evidence(payload_in, title, source, vectors, embed_fn, rerank_fn, rerank_workers: int = 1) -> dict:
    """Pair evidence from the selected model (Luna, or the local reranker)."""
    if _luna_selected(rerank_fn is not rerank):
        from hiring_scraper.app import remote_matching
        return remote_matching.compute_evidence(payload_in, title, source)
    if rerank_fn is rerank:
        return compute_evidence(payload_in, title, source, vectors, embed=embed_fn,
                                rerank=_homelab_gated('reranker', rerank_fn), rerank_workers=rerank_workers)
    return compute_evidence(payload_in, title, source, vectors, embed=embed_fn, rerank=rerank_fn)


def _run_parallel(step, items: list, workers: int) -> list:
    """Run ``step`` per item on up to ``workers`` threads. A model outage (``OSError``)
    leaves that item queued; it is raised only when no item got through, so the stage
    backs off exactly as with one call at a time."""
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
    """Analyse the next queued job. Returns its id, or None when the queue is idle."""
    done = analyse_next_jobs(1, analyse=analyse)
    return done[0] if done else None


DEFAULT_LUNA_PARALLEL = 4


def luna_parallel() -> int:
    """Concurrent Luna calls for background scoring, bounded by Codex inference slots."""
    from hiring_scraper.app import codex_runtime
    raw = os.getenv('JOB_ANALYSIS_LUNA_PARALLEL', str(DEFAULT_LUNA_PARALLEL)).strip()
    try:
        configured = max(1, int(raw))
    except ValueError:
        configured = DEFAULT_LUNA_PARALLEL
    return min(configured, codex_runtime.inference_concurrency())


def analysis_parallel(*, analyse=analyse_lines) -> int:
    """Postings to analyse at once: Luna workers, laptop GPU slots, or one in tests."""
    if analyse is not analyse_lines:
        return 1
    if _luna_selected(False):
        return luna_parallel()
    return llm_parallel()


def analyse_next_jobs(limit: int, *, analyse=analyse_lines) -> list[int]:
    """Analyse up to ``limit`` queued jobs at once; returns the ids handled."""
    with SessionLocal() as session:
        job_ids = [job.id for job in next_jobs_to_analyse(session, _profiles(session), limit)]
    return _run_parallel(lambda job_id: analyse_job(job_id, analyse=analyse), job_ids, limit)


def analyse_job(job_id: int, *, analyse=analyse_lines) -> int:
    """Analyse one queued job and publish the result if its inputs are unchanged."""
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
        raise  # Model container down: the caller pauses this stage, the job stays queued.
    except Exception as failure:  # A malformed answer or rejected input must not stop the queue.
        payload, error = None, f'{type(failure).__name__}: {failure}'[:300]
    with SessionLocal() as session:
        # Lock order (job, then its request) matches the crawler, which updates the job
        # row and then re-queues it: an edit either lands before this check or waits
        # until the result is published and then queues the new text.
        job = session.execute(select(Job).where(Job.id == job_id).with_for_update(read=True)).scalar_one_or_none()
        queued = session.execute(select(JobAnalysisQueue).where(JobAnalysisQueue.job_id == job_id)
                                 .with_for_update()).scalar_one_or_none()
        if job is None or queued is None:
            return job_id  # Deleted, or another worker already handled this request.
        if source_hash(job_lines(_job_source(job))) != digest:
            return job_id  # Edited during inference; it stays queued for the new text.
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
                session.delete(queued)  # A newer request (re-queue during inference) stays.
            session.flush()
            queue_evidence(session, job_ids=[job_id])
        else:
            if not current_request:
                return job_id  # A newer request supersedes this failed attempt.
            if row is None:
                row = JobAnalysis(job_id=job_id, payload={}, attempts=0)
                session.add(row)
            row.attempts = attempts + 1
            row.error = error
            row.retry_at = utcnow() + timedelta(hours=min(MAX_RETRY_HOURS, 2 ** min(row.attempts, 5)))
            queued.retry_at = row.retry_at
            # A usable earlier analysis (ok or stale) stays in use until a retry succeeds.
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


# --- stage 3: pair evidence --------------------------------------------------------

def _queued_pairs(session, limit: int, job_ids: list[int] | None = None) -> list[tuple[int, int, object]]:
    """Queued (profile, job, queued_at) pairs whose profile units are current, in-area jobs
    first within each profile. Profiles take turns, so a large backlog for the first profile
    never starves the others."""
    profiles = _profiles(session)
    units = dict(session.execute(select(ProfileEvidenceUnits.profile_id, ProfileEvidenceUnits.source_hash).where(
        ProfileEvidenceUnits.version == UNITS_VERSION)).all())
    now = utcnow()
    per_profile: list[list[tuple[int, int, object]]] = []
    for profile in profiles:
        if units.get(profile.id) != _profile_inputs(profile)['digest']:
            continue  # Units are refreshed first; evidence waits for them.
        query = (select(Job, MatchEvidenceQueue.queued_at)
                 .join(MatchEvidenceQueue, MatchEvidenceQueue.job_id == Job.id)
                 .where(MatchEvidenceQueue.profile_id == profile.id,
                        or_(MatchEvidenceQueue.retry_at.is_(None), MatchEvidenceQueue.retry_at <= now))
                 .options(selectinload(Job.locations)).order_by(Job.id.desc()))
        if job_ids is not None:
            query = query.where(Job.id.in_(job_ids))
        areas = _areas([profile])
        rows = ([(job, queued_at) for job, queued_at in session.execute(
            query.where(_nearby_condition(areas)).limit(CANDIDATE_WINDOW)) if _in_scope(job, areas)]
            if areas else [])
        if len(rows) < limit:
            seen = {job.id for job, _ in rows}
            rows += [(job, queued_at) for job, queued_at in session.execute(query.limit(limit + len(seen)))
                     if job.id not in seen]
        if rows:
            per_profile.append([(profile.id, job.id, queued_at) for job, queued_at in rows[:limit]])
    return interleave(per_profile, limit)


def interleave(groups: list[list], limit: int) -> list:
    """Round-robin over ``groups`` (first of each, then second of each, ...) up to ``limit``."""
    result: list = []
    for index in range(max((len(group) for group in groups), default=0)):
        for group in groups:
            if index < len(group):
                result.append(group[index])
                if len(result) >= limit:
                    return result
    return result


def _locked_request(session, profile_id: int, job_id: int, queued_at):
    """The pair request, locked, if it is still the revision this worker started from."""
    queued = session.execute(select(MatchEvidenceQueue).where(
        MatchEvidenceQueue.profile_id == profile_id, MatchEvidenceQueue.job_id == job_id).with_for_update()
    ).scalar_one_or_none()
    return queued if queued is not None and queued.queued_at == queued_at else None


def evidence_parallel(*, rerank_fn=rerank) -> int:
    """Pairs to check at once: Luna workers, laptop reranker slots, or one in tests."""
    if rerank_fn is not rerank:
        return 1
    if _luna_selected(False):
        return luna_parallel()
    return rerank_parallel()


def refresh_evidence_once(*, limit: int = EVIDENCE_PAIRS_PER_CYCLE, job_ids: list[int] | None = None,
                          embed_fn=embed, rerank_fn=rerank) -> int:
    """Compute queued pair evidence. Returns the number of pairs handled."""
    workers = evidence_parallel(rerank_fn=rerank_fn)
    with SessionLocal() as session:
        pairs = _queued_pairs(session, max(limit, 2 * workers), job_ids)
    # Fewer pairs than reranker slots: pipeline each pair's reranker calls over the spare
    # slots, so total concurrency never exceeds the slots.
    per_pair = max(1, workers // max(1, len(pairs))) if rerank_fn is rerank and not _luna_selected(False) else 1
    return len(_run_parallel(lambda pair: _evidence_pair(*pair, embed_fn=embed_fn, rerank_fn=rerank_fn,
                                                         rerank_workers=per_pair),
                             pairs, workers))


def _evidence_pair(profile_id: int, job_id: int, queued_at, *, embed_fn, rerank_fn, rerank_workers: int = 1) -> None:
    """Compute and publish one pair's evidence (dropped when it is current or unusable)."""
    with SessionLocal() as session:
        analysis = session.get(JobAnalysis, job_id)
        unit_row = session.get(ProfileEvidenceUnits, profile_id)
        job = session.get(Job, job_id)
        existing = session.get(MatchEvidence, (profile_id, job_id))
        usable = (analysis is not None and analysis.status in USABLE_ANALYSIS_STATUSES and unit_row is not None
                  and job is not None and job.is_active)
        # Evidence by the other model is recomputed when its pair is queued: Luna and the
        # reranker support lines differently, and each score uses its provider's calibration.
        current = (existing is not None and usable and existing.version == EVIDENCE_VERSION
                   and payload_provider(existing.payload) == active_provider(injected=rerank_fn is not rerank)
                   and (existing.analysis_hash, existing.units_hash) == (analysis.result_hash, unit_row.source_hash))
        if not usable or current:
            # Closed postings are re-queued on reopen (source_changes), so dropping is safe.
            queued = _locked_request(session, profile_id, job_id, queued_at)
            if queued is not None:
                session.delete(queued)
            session.commit()
            return
        inputs = (analysis.result_hash, unit_row.source_hash)
        payload_in, title = dict(analysis.payload), job.title or ''
        source, vectors = dict(unit_row.payload), bytes(unit_row.vectors)
    try:
        evidence = _evidence(payload_in, title, source, vectors, embed_fn, rerank_fn, rerank_workers)
    except OSError:
        raise
    except Exception as error:  # A poison pair must not block the queue; retry it later.
        log_worker_failure(LOG, f'Evidence for profile {profile_id} and job {job_id} failed; retrying later', error)
        with SessionLocal() as session:
            queued = _locked_request(session, profile_id, job_id, queued_at)
            if queued is not None:
                queued.attempts += 1
                queued.retry_at = utcnow() + timedelta(hours=min(MAX_RETRY_HOURS, 2 ** min(queued.attempts, 5)))
            session.commit()
        return
    with SessionLocal() as session:
        # A CV or posting change bumps the request revision; publishing then waits for it.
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
    """Independent backoff: an unavailable reranker must not stop job analysis, and the
    other way round. Luna being unreachable (``LunaUnavailable``) pauses the same way."""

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
    """Which machine serves the models: Luna, the laptop GPU, or the homelab containers."""
    from hiring_scraper.app import remote_matching
    if remote_matching.use_luna():
        return ('luna',)
    return ('local', laptop_gpu.serving())


def reset_backoff_on_route_change() -> bool:
    """A switch between Luna, laptop and homelab ends every outage pause at once: the
    new model is a different service, so its stages start fresh. True when it switched."""
    global _ROUTE
    try:
        route = _model_route()
    except Exception:  # Settings unreadable: keep the current pauses.
        return False
    changed = _ROUTE is not None and route != _ROUTE
    _ROUTE = route
    if changed:
        for stage in _STAGES.values():
            stage.reset()
        LOG.info('Matching model route changed to %s; outage pauses cleared', '/'.join(map(str, route)))
    return changed
PRUNE_INTERVAL_SECONDS = 3600.0


_EVIDENCE_LOCK = threading.Lock()


def _exclusive(step) -> bool:
    """CV units, preranking and evidence run in one thread at a time: the main loop, or
    the evidence thread while the laptop serves (they hand over when it comes or goes)."""
    if not _EVIDENCE_LOCK.acquire(blocking=False):
        return False
    try:
        return bool(step())
    finally:
        _EVIDENCE_LOCK.release()


def laptop_serving() -> bool:
    """True while the local models are selected and at least one runs on the laptop GPU."""
    from hiring_scraper.app import remote_matching
    return not remote_matching.use_luna() and laptop_gpu.serving()


def run_evidence_cycle() -> bool:
    def cycle() -> bool:
        worked = _STAGES['profile units'].run(refresh_profile_units_once)
        if STOP.is_set():
            return worked
        worked = bool(refresh_prerank_scores_once()) or worked
        if STOP.is_set():
            return worked
        return _STAGES['evidence'].run(refresh_evidence_once) or worked
    return _exclusive(cycle)


def run_cycle(*, with_evidence: bool = True) -> bool:
    """One bounded pass; returns True when any work was done. Without evidence, only
    postings are analysed (the evidence thread handles the rest)."""
    reset_backoff_on_route_change()
    worked = run_evidence_cycle() if with_evidence else False
    if STOP.is_set():
        return worked  # Draining: start no new model batch.
    analysed: list[int] = []
    limit = analysis_parallel()

    def analyse_step() -> bool:
        done = analyse_next_jobs(limit)
        analysed.extend(done)
        return bool(done)

    if _STAGES['job analysis'].run(analyse_step):
        worked = True
        if with_evidence and not STOP.is_set():
            # New postings become visible fastest when their evidence follows directly.
            _exclusive(lambda: _STAGES['evidence'].run(lambda: refresh_evidence_once(limit=50, job_ids=analysed)))
    return worked


def _laptop_evidence_loop() -> None:
    """While the laptop serves, check evidence alongside job analysis so the GPU keeps
    analysing postings instead of waiting for the reranker."""
    while not STOP.is_set():
        try:
            worked = laptop_serving() and run_evidence_cycle()
        except Exception as error:
            log_worker_failure(LOG, 'Evidence cycle failed; retrying', error)
            worked = False
        if not worked:
            STOP.wait(POLL_SECONDS)


def _hold_single_worker_lock():
    """One active analysis worker: overlapping instances (a rolling deploy) would repeat
    the same minutes of inference. The session-level lock lives as long as this connection.
    Returns None when asked to stop while waiting."""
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
    """SIGTERM/SIGINT set ``stop`` so the loop drains the batch in flight and exits; a second
    signal exits at once. Only the main thread can install handlers (False elsewhere)."""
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
    """Analysis loop until ``STOP`` is set; each pass finishes before the flag is checked."""
    next_prune = time.monotonic() + prune_interval
    while not STOP.is_set():
        try:
            worked = run_cycle(with_evidence=not laptop_serving())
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
        # The evidence thread finishes its pair batch; daemon, so a hung model call cannot block exit.
        evidence_thread.join(timeout=60)
    finally:
        try:
            lock_connection.close()  # Releases the advisory lock for the next instance at once.
        except Exception:
            pass
    LOG.info('job analysis worker stopped')


if __name__ == '__main__':
    main()
