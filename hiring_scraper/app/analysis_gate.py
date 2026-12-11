"""Freshness, workplace, embedding pre-rank, and user-intent gates for job analysis.

Every enqueue path, startup reconciliation, worker selection, and progress counter
uses these helpers so gated-out postings neither consume LLM time nor inflate
the remaining-work ETA.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import Integer, and_, case, cast, exists, func, literal_column, not_, or_, select, union
from sqlalchemy.dialects.postgresql import insert as pg_insert

from hiring_scraper.app.job_location_scope import germany_bounds
from hiring_scraper.app.models import (
    Job, JobAnalysis, JobAnalysisQueue, JobApplication, JobLocation, SemanticSearchDocument, UserProfile, utcnow,
)
from hiring_scraper.job_analysis import VERSION as ANALYSIS_VERSION
from hiring_scraper.matching_v3.profile_text import profile_roles, profile_sources
from hiring_scraper.matching_v3.score import FEEDBACK_MAX_POINTS
from hiring_scraper.semantic_matching import MODEL_KEY as EMBEDDING_MODEL_KEY

DEFAULT_MAX_AGE_DAYS = 14
# intfloat/multilingual-e5-small cosine similarities are anisotropic (concentrated
# in ~0.75-0.93). On the public eval set, grade-3 fits score >= 0.831 and grade-2
# fits score >= 0.808, while unrelated German postings cluster around 0.76-0.79.
# 0.80 keeps full recall on relevant roles while dropping the unrelated tail;
# descending similarity order keeps the ~800/day LLM budget on the best candidates.
DEFAULT_MIN_SIMILARITY = 0.80
ISO_DATE_PREFIX_PG = r'^[0-9]{4}-[0-9]{2}-[0-9]{2}'
# Free-text evidence is limited to a named country or a single city, country pair.
# Two-letter tokens in unstructured text could be state or region abbreviations.
_FOREIGN_COUNTRY = (
    r"^([[:alpha:][:blank:].’'-]+,[[:blank:]]*)?"
    r'(argentina|argentinien|australia|australien|austria|belgien|belgium|brasilien|brazil|'
    r'bulgaria|bulgarien|canada|chile|china|colombia|costa rica|croatia|czech republic|czechia|'
    r'denmark|dänemark|england|estland|estonia|finland|finnland|france|frankreich|greece|'
    r'griechenland|großbritannien|hungary|india|indien|ireland|irland|israel|italien|italy|'
    r'japan|kanada|kolumbien|kroatien|latvia|lettland|litauen|lithuania|luxembourg|luxemburg|'
    r'mexico|mexiko|netherlands|neuseeland|new zealand|niederlande|norway|norwegen|philippines|'
    r'philippinen|poland|polen|portugal|romania|rumänien|schweden|schweiz|scotland|singapore|'
    r'singapur|slovakia|slovenia|slowakei|slowenien|south africa|south korea|spain|spanien|'
    r'sweden|switzerland|südafrika|südkorea|taiwan|tschechien|turkey|türkei|uae|uk|ungarn|'
    r'united kingdom|united states|usa|vereinigte staaten|vereinigtes königreich|österreich)$'
)
_AMBIGUOUS_LOCATION = r'[/;|&+\n]|\m(and|or|und|oder|remote|anywhere|worldwide|germany|deutschland|de)\M'
DISMISSED_APPLICATION_STATUSES = ('not_interested', 'rejected', 'closed')
# Pre-rank score stored for a posting that cheap rules rule out (see ``analysis_rule_out``):
# below any configurable threshold, so it is skipped exactly like a low-similarity posting.
RULED_OUT_SIMILARITY = -2.0
# Bump when ``analysis_rule_out`` changes so queued postings are checked again.
RULE_OUT_VERSION = 'rule-out-2'
DEFAULT_ANALYSIS_COUNTRY = 'DE'
# Below this many description characters the model has nothing to read: the posting
# would be "Not enough text to score" anyway.
MIN_DESCRIPTION_CHARS = 40

# Title and workplace fields read by analysis_rule_out and the pre-rank title boost.
PRERANK_JOB_FIELDS = ('title', 'location_text', 'is_remote', 'work_arrangement')
PRERANK_LOCATION_FIELDS = ('job_id', 'label', 'country_code', 'latitude', 'longitude')


def rule_out_posting_text_inputs(description: str | None, metadata: dict | None) -> tuple:
    """Inputs beyond title/workplace columns that can change analysis_rule_out."""
    from hiring_scraper.app.board_scope import REMOTE_SCOPE_METADATA_FIELDS
    from hiring_scraper.gates import job_requirement_texts

    raw = metadata or {}
    return (
        job_requirement_texts({'description': description, 'raw_metadata': raw}),
        raw.get('visa_sponsorship') is True,
        tuple(raw.get(key) for key in REMOTE_SCOPE_METADATA_FIELDS),
    )


# Pre-rank boost for a job title that names a target role. E5 similarities of whole postings
# are compressed (unrelated engineering postings reach 0.84-0.87, like many real fits), while
# the title is the clearest cheap signal of the role. 0.06 lifts a title naming a desired
# role above almost every posting without one; partial or past-title matches get less.
TITLE_BOOST = 0.06
# Order of the LLM queue loses this much per day since first seen: a fresh posting is
# open longer, so the same LLM time buys more days of a visible score.
AGE_PENALTY_PER_DAY = 0.003
# One LLM pick in this many from the scored queue is ordered by plain E5 similarity instead,
# so postings that fit without naming a target role in their title ("Warehouse Team Leader"
# for "Teamleiter Logistik") are still read while the queue exceeds capacity.
DEFAULT_EXPLORE_EVERY = 4
TITLE_ROLE_FACTORS = {'desired': 1.0, 'secondary': 0.85, 'past': 0.7, 'past_excluded': 0.0}
_TITLE_WORD_RE = re.compile(r'\w+')
# Level, gender and stop words carry no role meaning ("Senior", "(m/w/d)").
_TITLE_NOISE = frozenset({
    'senior', 'sr', 'junior', 'jr', 'of', 'and', 'und', 'the', 'der', 'die', 'das', 'for', 'für', 'in', 'im',
    'm', 'w', 'd', 'f', 'x', 'mwd', 'all', 'genders', 'gn', 'r',
})
# German role-word stems and their English equivalents, so a role in one language finds a
# title in the other: "Produktmanager" names "Product Manager", "Requirements Manager" names
# "Anforderungsmanager". Words spelled the same in both (Manager, Analyst, Owner) need no entry.
ROLE_WORDS_DE_EN = (
    ('anforderung', 'requirement'), ('analytiker', 'analyst'), ('berater', 'consultant'),
    ('beratung', 'consulting'), ('buchhalter', 'accountant'), ('daten', 'data'),
    ('digitalisierung', 'digitalization'), ('einkauf', 'purchasing'), ('elektrotechnik', 'electrical engineering'),
    ('entwickler', 'developer'), ('entwicklung', 'development'), ('fertigung', 'manufacturing'),
    ('forscher', 'researcher'), ('forschung', 'research'), ('ingenieur', 'engineer'),
    ('innovation', 'innovation'), ('koordinator', 'coordinator'), ('lager', 'warehouse'),
    ('leiter', 'lead'), ('logistik', 'logistics'), ('maschinenbau', 'mechanical engineering'),
    ('produkt', 'product'), ('produktion', 'production'), ('projekt', 'project'), ('prozess', 'process'),
    ('qualität', 'quality'), ('spezialist', 'specialist'), ('technisch', 'technical'),
    ('technologie', 'technology'), ('vertrieb', 'sales'),
)


def _translator(pairs, *, linking_s: bool):
    table = dict(pairs)
    # Longest first, so "produktion" is not read as "produkt"; German compounds may add a linking s.
    keys = sorted(table, key=len, reverse=True)
    pattern = re.compile('(' + '|'.join(re.escape(key) for key in keys) + ')' + ('s?' if linking_s else ''))
    return lambda text: pattern.sub(lambda match: f' {table[match.group(1)]} ', text)


_TO_ENGLISH = _translator(ROLE_WORDS_DE_EN, linking_s=True)
_TO_GERMAN = _translator([(english, german) for german, english in ROLE_WORDS_DE_EN], linking_s=False)


def _role_words(text: str) -> list[str]:
    return [word for word in _TITLE_WORD_RE.findall(str(text or '').casefold())
            if len(word) > 1 and word not in _TITLE_NOISE]


def _role_variants(role: str) -> list[list[str]]:
    """The role's words as written, read as English, and read as German. Leftover inflection
    fragments of a split compound ("technisch|er") are dropped."""
    original = _role_words(role)
    variants = [original]
    for translate in (_TO_ENGLISH, _TO_GERMAN):
        words = [word for word in _role_words(translate(' '.join(original)))
                 if len(word) > 3 or word in original]
        if words and words not in variants:
            variants.append(words)
    return variants


def _word_found(part: str, title_words: list[str]) -> bool:
    # German compounds: "Projektmanager" is in "IT-Projektmanagerin" and "Softwareentwickler"
    # is in "Fullstack-Softwareentwickler"; short words must start a title word.
    return any(word.startswith(part) or (len(part) >= 5 and part in word) for word in title_words)


def title_roles(preferences: dict) -> list[tuple[str, float]]:
    """(role, factor) for each target role a title can name: desired, secondary, then past titles."""
    localized = [content for content in (preferences.get('localized_content') or {}).values()
                 if isinstance(content, dict)]
    roles: list[tuple[str, float]] = []
    for kind, field in (('desired', 'desired_roles'), ('secondary', 'secondary_roles')):
        for role in [*(preferences.get(field) or []), *(r for c in localized for r in c.get(field) or [])]:
            if isinstance(role, str) and role.strip():
                roles.append((role, TITLE_ROLE_FACTORS[kind]))
    excluded = [term.casefold() for term in preferences.get('excluded_terms') or [] if isinstance(term, str) and term.strip()]
    for entry in ((preferences.get('cv_career_facts') or {}).get('experiences') or [])[:12]:
        title = entry.get('title') if isinstance(entry, dict) else None
        if isinstance(title, str) and title.strip():
            kind = 'past_excluded' if any(re.search(rf'(?<!\w){re.escape(term)}(?!\w)', title.casefold())
                                          for term in excluded) else 'past'
            roles.append((title, TITLE_ROLE_FACTORS[kind]))
    return roles


def title_role_fit(title: str, roles: list[tuple[str, float]]) -> float:
    """0..1: how fully the job title names a target role in English or German (role words
    found in the title, squared so one shared generic word such as "Engineer" counts little),
    times the role's factor."""
    title_words = _role_words(title)
    best = 0.0
    for role, factor in roles:
        if factor <= 0:
            continue
        for parts in _role_variants(role):
            if parts:
                share = sum(_word_found(part, title_words) for part in parts) / len(parts)
                best = max(best, factor * share * share)
    return best


def analysis_country() -> str | None:
    """Country a workplace must be in (or open remotely to) for LLM analysis; empty disables."""
    value = os.getenv('RADIUS_ANALYSIS_COUNTRY', DEFAULT_ANALYSIS_COUNTRY).strip().upper()
    return value or None


def analysis_rule_out(job: Job, profiles) -> str | None:
    """Why the LLM should not read this posting, or None. Only cheap, rule-based reasons that
    hide the posting for every profile regardless of what the model would extract:

    - ``no_description``: nothing beyond the title to analyse;
    - ``foreign_only``: every stated workplace is outside the analysis country and the
      posting is not open to remote work from it (missing locations are not evidence);
    - ``gated_out``: the eligibility gates (excluded title terms, explicit language,
      location or work-permit conflicts) hide it for every profile.
    """
    from hiring_scraper.app.board_scope import workplace_outside_country
    from hiring_scraper.app.enrichment import current_enrichment, job_input
    from hiring_scraper.gates import evaluate_gates

    if len((job.description or '').strip()) < MIN_DESCRIPTION_CHARS:
        return 'no_description'
    if workplace_outside_country(job, analysis_country()):
        return 'foreign_only'
    preferences = [profile.matching_preferences for profile in profiles]
    if preferences:
        source, enrichment = job_input(job), current_enrichment(job)
        if all(not evaluate_gates(source, prefs, enrichment)['eligible'] for prefs in preferences):
            return 'gated_out'
    return None


def max_age_days() -> int:
    raw = os.getenv('RADIUS_ANALYSIS_MAX_AGE_DAYS', str(DEFAULT_MAX_AGE_DAYS)).strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_AGE_DAYS
    return max(0, value)


def min_similarity() -> float:
    raw = os.getenv('RADIUS_ANALYSIS_MIN_SIMILARITY', str(DEFAULT_MIN_SIMILARITY)).strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MIN_SIMILARITY
    return max(-1.0, min(1.0, value))


def explore_every() -> int:
    """Every Nth LLM pick from the scored queue ignores the title boost (0 disables)."""
    raw = os.getenv('RADIUS_ANALYSIS_EXPLORE_EVERY', str(DEFAULT_EXPLORE_EVERY)).strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_EXPLORE_EVERY


def prerank_order(*, explore: bool = False):
    """LLM queue order for pre-ranked postings: stored pre-rank score (plain E5 similarity for
    an exploration slot), minus a small amount per day since first seen, so among similar fits
    the posting with more open days left goes first."""
    age_days = func.extract('epoch', func.now() - Job.first_seen_at) / 86400.0
    score = JobAnalysisQueue.raw_similarity if explore else JobAnalysisQueue.similarity
    return (score - AGE_PENALTY_PER_DAY * age_days).desc().nulls_last()


def prerank_score(similarity: float, title: str, roles_by_profile: list[list[tuple[str, float]]],
                  feedback: float = 0.0) -> float:
    """Stored pre-rank score: best profile E5 similarity plus the title boost of the best profile,
    plus the (bounded) Journey feedback adjustment from ``feedback_adjustment``."""
    fit = max((title_role_fit(title, roles) for roles in roles_by_profile), default=0.0)
    return float(similarity) + TITLE_BOOST * fit + _clamp_feedback(feedback)


# --- Journey feedback ------------------------------------------------------------------
# What the user does with postings is the most direct taste signal there is. Stages that show
# interest pull similar postings up; "not interested" pushes similar ones down. Rejected and
# closed are left out: the employer or a closed posting decided those, not the user's taste.
POSITIVE_FEEDBACK_WEIGHTS = {
    'open': 1.0, 'in_gots_hand': 1.0, 'waiting_for_reply': 1.0, 'automated_application': 1.0,
    'interview': 2.0, 'accepted': 2.0,
}
NEGATIVE_FEEDBACK_WEIGHTS = {'not_interested': 1.0}
FEEDBACK_STATUSES = tuple(sorted({*POSITIVE_FEEDBACK_WEIGHTS, *NEGATIVE_FEEDBACK_WEIGHTS}))
# Fewer embedded examples than this on a side leave that side out: one stray click is noise.
FEEDBACK_MIN_SAMPLES = 2
# Most recent decisions per profile that shape the centroids (bounds the query and lets taste drift).
FEEDBACK_MAX_EXAMPLES = 200
# E5 cosines are compressed (~0.75-0.93, see DEFAULT_MIN_SIMILARITY); only similarity above this
# to a centroid counts as "like those postings". At the gain below, 0.93 gives about +0.04.
FEEDBACK_NEUTRAL_SIMILARITY = 0.85
FEEDBACK_GAIN = 0.5
# Bound in cosine space: below TITLE_BOOST, so feedback reorders close fits but never outranks
# a title naming a target role on its own.
FEEDBACK_MAX_PRERANK = 0.04


def _clamp_feedback(value) -> float:
    try:
        value = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(-FEEDBACK_MAX_PRERANK, min(FEEDBACK_MAX_PRERANK, value))


def _unit(vector: Sequence[float]) -> tuple[float, ...] | None:
    values = tuple(float(x) for x in vector)
    norm = math.sqrt(sum(x * x for x in values))
    if not norm or not math.isfinite(norm):
        return None
    return tuple(x / norm for x in values)


@dataclass(frozen=True)
class FeedbackCentroids:
    """Normalised weighted centroids of a profile's Journey decisions (None below the minimum)."""
    positive: tuple[float, ...] | None = None
    negative: tuple[float, ...] | None = None
    positive_count: int = 0
    negative_count: int = 0

    @property
    def active(self) -> bool:
        return self.positive is not None or self.negative is not None


def feedback_centroids(examples: Iterable[tuple[str, Sequence[float]]], *,
                       min_samples: int = FEEDBACK_MIN_SAMPLES) -> FeedbackCentroids:
    """Centroids from ``(status, job embedding)`` pairs. Interview and accepted count double;
    statuses outside the feedback sets (new, rejected, closed) and empty vectors are ignored."""
    sums: dict[str, list[float]] = {}
    counts = {'positive': 0, 'negative': 0}
    for status, vector in examples:
        side, weight = (('positive', POSITIVE_FEEDBACK_WEIGHTS[status]) if status in POSITIVE_FEEDBACK_WEIGHTS
                        else ('negative', NEGATIVE_FEEDBACK_WEIGHTS[status]) if status in NEGATIVE_FEEDBACK_WEIGHTS
                        else (None, 0.0))
        unit = _unit(vector) if side and vector is not None else None
        if unit is None:
            continue
        total = sums.setdefault(side, [0.0] * len(unit))
        if len(total) != len(unit):
            continue  # A vector of another model; never mix dimensions.
        for index, value in enumerate(unit):
            total[index] += weight * value
        counts[side] += 1

    def centroid(side: str) -> tuple[float, ...] | None:
        return _unit(sums[side]) if counts[side] >= max(1, min_samples) and side in sums else None

    return FeedbackCentroids(centroid('positive'), centroid('negative'), counts['positive'], counts['negative'])


def feedback_adjustment(vector: Sequence[float] | None, centroids: FeedbackCentroids | None) -> float:
    """Bounded pre-rank delta: closeness to liked postings minus closeness to dismissed ones,
    counting only cosine above ``FEEDBACK_NEUTRAL_SIMILARITY``. 0.0 without enough feedback."""
    if vector is None or centroids is None or not centroids.active:
        return 0.0
    unit = _unit(vector)
    if unit is None:
        return 0.0

    def pull(centroid) -> float:
        if centroid is None or len(centroid) != len(unit):
            return 0.0
        return max(0.0, sum(a * b for a, b in zip(unit, centroid)) - FEEDBACK_NEUTRAL_SIMILARITY)

    return _clamp_feedback(FEEDBACK_GAIN * (pull(centroids.positive) - pull(centroids.negative)))


def feedback_score_points(adjustment: float) -> float:
    """A pre-rank feedback delta in match-score points (``match_job_v3(feedback_adjustment=...)``)."""
    return round(_clamp_feedback(adjustment) / FEEDBACK_MAX_PRERANK * FEEDBACK_MAX_POINTS, 2)


def load_feedback_centroids(session, profile_ids: Iterable[int] | None = None, *,
                            max_examples: int = FEEDBACK_MAX_EXAMPLES) -> dict[int, FeedbackCentroids]:
    """Per-profile feedback centroids from Journey decisions joined to current job embeddings.

    Auto-created ``new`` rows and untouched ``automated_application`` rows are excluded before
    ranking so auto-apply's own mid-band selections never skew the applicant's taste centroid.
    Employer-confirmed ``interview``/``accepted`` rows and user-progressed rows remain included.
    """
    ranked = (
        select(
            JobApplication.profile_id.label('profile_id'),
            JobApplication.status.label('status'),
            SemanticSearchDocument.embedding.label('embedding'),
            func.row_number().over(partition_by=JobApplication.profile_id,
                                   order_by=(JobApplication.updated_at.desc(), JobApplication.id.desc()))
            .label('rank'),
        )
        .join(SemanticSearchDocument, and_(
            SemanticSearchDocument.entity_type == 'job',
            SemanticSearchDocument.entity_id == JobApplication.job_id,
            SemanticSearchDocument.model_revision == EMBEDDING_MODEL_KEY,
        ))
        .where(
            JobApplication.status.in_(FEEDBACK_STATUSES),
            not_(and_(JobApplication.auto_created.is_(True), JobApplication.status == 'automated_application')),
        )
    )
    if profile_ids is not None:
        ranked = ranked.where(JobApplication.profile_id.in_(list(profile_ids)))
    ranked = ranked.subquery()
    examples: dict[int, list[tuple[str, Sequence[float]]]] = {}
    for profile_id, status, embedding in session.execute(
            select(ranked.c.profile_id, ranked.c.status, ranked.c.embedding).where(ranked.c.rank <= max_examples)):
        examples.setdefault(profile_id, []).append((status, embedding))
    return {profile_id: feedback_centroids(rows) for profile_id, rows in examples.items()}


def fresh_job_clause(max_days: int | None = None):
    """SQL predicate for postings within the freshness window.

    Uses ``jobs.date_posted`` when it starts with ``YYYY-MM-DD`` and compares as
    TEXT against ``to_char(current_date - N, 'YYYY-MM-DD')`` without ever casting
    ``date_posted`` to ``date`` (production contains invalid dates like
    ``2026-98-12``). Falls back to ``jobs.first_seen_at`` otherwise.
    """
    days = max_age_days() if max_days is None else max(0, int(max_days))
    cutoff_ts = utcnow() - timedelta(days=days)
    has_iso = and_(Job.date_posted.is_not(None), Job.date_posted.op('~')(ISO_DATE_PREFIX_PG))
    no_iso = or_(Job.date_posted.is_(None), Job.date_posted.op('!~')(ISO_DATE_PREFIX_PG))
    cutoff_text = func.to_char(literal_column('current_date') - cast(days, Integer), 'YYYY-MM-DD')
    return or_(
        and_(has_iso, func.left(Job.date_posted, 10) >= cutoff_text),
        and_(no_iso, Job.first_seen_at >= cutoff_ts),
    )


def user_intent_job_exists(job_id_col=Job.id):
    """Whether any profile saved or progressed this posting (excluding dismissed/terminal states)."""
    return exists(select(1).where(
        JobApplication.job_id == job_id_col,
        JobApplication.status.not_in(DISMISSED_APPLICATION_STATUSES),
        not_(and_(JobApplication.auto_created.is_(True), JobApplication.status == 'new')),
    ))


def potentially_german_workplace_clause():
    """Keep jobs unless every stated workplace provides positive foreign evidence."""
    location_text = func.btrim(func.coalesce(Job.location_text, ''))
    label = func.btrim(JobLocation.label)
    code = func.upper(func.btrim(func.coalesce(JobLocation.country_code, '')))
    evidence = [code.op('~')(r'^[A-Z]{2}$') & code.not_in(('DE', 'EU', 'XX', 'ZZ'))]
    if bounds := germany_bounds():
        west, south, east, north = bounds
        evidence.append(and_(
            code == '',
            JobLocation.precision == 'source_coordinates',
            JobLocation.latitude.between(-90, 90),
            JobLocation.longitude.between(-180, 180),
            or_(JobLocation.latitude != 0, JobLocation.longitude != 0),
            not_(and_(JobLocation.latitude.between(south, north),
                      JobLocation.longitude.between(west, east))),
        ))
    evidence.append(and_(code != 'DE', label.op('~*')(_FOREIGN_COUNTRY)))
    # Keep these as per-job index lookups. Without the fence PostgreSQL can
    # turn EXISTS into hashed subplans that regex-scan every location, even
    # when only a handful of queued jobs pass the cheap gates.
    locations = select(1).where(JobLocation.job_id == Job.id).correlate(Job).offset(0)
    foreign_locations = and_(
        locations.exists(),
        ~locations.where(or_(label.op('~*')(_AMBIGUOUS_LOCATION),
                             func.coalesce(JobLocation.precision == 'company_address', False),
                             ~func.coalesce(or_(*evidence), False))).exists(),
    )
    raw_foreign = and_(location_text.op('!~*')(_AMBIGUOUS_LOCATION),
                       location_text.op('~*')(_FOREIGN_COUNTRY))
    foreign_only = or_(
        and_(raw_foreign, ~locations.exists()),
        # A separate raw location can advertise an additional workplace.
        and_(foreign_locations, or_(
            location_text == '',
            raw_foreign,
            locations.where(func.lower(label) == func.lower(location_text)).exists(),
        )),
    )
    return or_(Job.is_remote.is_(True), Job.work_arrangement.is_not_distinct_from('remote'),
               ~foreign_only)


def queue_row_eligible_clause(
    *,
    max_days: int | None = None,
    min_sim: float | None = None,
    profile_set_hash: str | None = None,
    require_current_hash: bool = False,
):
    """Whether a ``job_analysis_queue`` row (joined to ``jobs``) passes the analysis gate."""
    threshold = min_similarity() if min_sim is None else float(min_sim)
    override = or_(JobAnalysisQueue.priority.is_(True), user_intent_job_exists(JobAnalysisQueue.job_id))
    scored = [
        fresh_job_clause(max_days=max_days),
        JobAnalysisQueue.similarity.is_not(None),
        JobAnalysisQueue.similarity >= threshold,
    ]
    if require_current_hash:
        if profile_set_hash is None:
            return override
        scored.append(JobAnalysisQueue.profile_set_hash == profile_set_hash)
    # PostgreSQL can reorder AND/OR. CASE keeps regex workplace checks
    # off low-similarity/expired rows when progress aggregates inspect queues.
    return case((override, True), (and_(*scored), potentially_german_workplace_clause()), else_=False)


def eligible_analysis_queue_statement(*, max_days: int | None = None, min_sim: float | None = None):
    """Active eligible queue rows, narrowing on queue fields before loading jobs.

    A single OR across priority, saved jobs and similarity makes PostgreSQL
    assume a large fraction of the inventory matches and hash the whole jobs
    table. UNION keeps the small candidate paths independently indexable.
    """
    threshold = min_similarity() if min_sim is None else float(min_sim)
    intent_ids = select(JobApplication.job_id).where(
        JobApplication.status.not_in(DISMISSED_APPLICATION_STATUSES),
        not_(and_(JobApplication.auto_created.is_(True), JobApplication.status == 'new')),
    )
    candidates = union(
        select(JobAnalysisQueue.job_id).where(JobAnalysisQueue.priority.is_(True)),
        select(JobAnalysisQueue.job_id).where(JobAnalysisQueue.job_id.in_(intent_ids)),
        select(JobAnalysisQueue.job_id).where(JobAnalysisQueue.similarity >= threshold),
    ).cte('analysis_candidates').prefix_with('MATERIALIZED')
    return (
        select(JobAnalysisQueue.job_id, JobAnalysisQueue.retry_at)
        .join(candidates, candidates.c.job_id == JobAnalysisQueue.job_id)
        .join(Job, Job.id == JobAnalysisQueue.job_id)
        .where(Job.is_active.is_(True), queue_row_eligible_clause(max_days=max_days, min_sim=threshold))
    )


def enqueue_priority_analysis(session, job_id: int) -> None:
    """Queue a job with priority override so it bypasses the automatic gates."""
    statement = pg_insert(JobAnalysisQueue).values(
        job_id=job_id,
        queued_at=utcnow(),
        priority=True,
    ).on_conflict_do_update(
        index_elements=['job_id'],
        set_={'priority': True},
        where=JobAnalysisQueue.priority.is_(False),
    )
    session.execute(statement)


def enqueue_priority_if_needed(session, job_id: int, *, is_active: bool) -> bool:
    """Priority-queue an active job unless it already has a current ``ok`` analysis."""
    if not is_active:
        return False
    has_current = session.scalar(select(JobAnalysis.job_id).where(
        JobAnalysis.job_id == job_id,
        JobAnalysis.version == ANALYSIS_VERSION,
        JobAnalysis.status == 'ok',
    )) is not None
    if has_current:
        # A posting the profile filter hid has no pair evidence yet: queue it now.
        from hiring_scraper.app.source_changes import queue_missing_evidence
        queue_missing_evidence(session, [job_id])
        return False
    enqueue_priority_analysis(session, job_id)
    return True


# Characters of profile text for the pre-rank vector: about the 512-token window of the
# shared multilingual E5 model (which truncates the rest), so work history is not cut off.
PROFILE_EMBEDDING_CHARS = 1800
# Per-snippet cap, so one long job description cannot crowd out the rest of the history.
_PROFILE_SNIPPET_CHARS = 280
_PROFILE_SUMMARY_CHARS = 420


def _clip(text: str, limit: int) -> str:
    """``text`` cut at a word boundary to at most ``limit`` characters."""
    text = ' '.join(text.split()).rstrip(' .')
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(' ')
    return (cut[:space] if space > limit // 2 else cut).rstrip(' ,;:.')


def profile_embedding_text(preferences: dict) -> str:
    """Compact career-fact query text for embedding a profile with the shared E5 model.

    Target roles and skills come first, then the summary and every past role (title and
    the start of its description), so the pre-rank similarity reflects the whole work
    history, not only the first job, within the model's input window."""
    parts: list[str] = []
    roles = profile_roles(preferences)
    if roles:
        parts.append('Target roles: ' + ', '.join(roles[:10]))
    skills = [skill.strip() for skill in (preferences.get('skills') or [])
              if isinstance(skill, str) and skill.strip()]
    if skills:
        parts.append('Skills: ' + ', '.join(skills[:30]))
    summary = preferences.get('summary')
    if isinstance(summary, str) and summary.strip():
        parts.append('Summary: ' + _clip(summary, _PROFILE_SUMMARY_CHARS))
    seen = {part.casefold() for part in parts} | {role.casefold() for role in roles[:10]}
    for source_key, snippet in profile_sources(preferences):
        if source_key in ('summary', 'skills'):
            continue
        clean = _clip(snippet, _PROFILE_SNIPPET_CHARS)
        if clean and clean.casefold() not in seen:
            seen.add(clean.casefold())
            parts.append(clean)
        if sum(len(part) + 2 for part in parts) >= PROFILE_EMBEDDING_CHARS:
            break
    return _clip('. '.join(parts).strip(), PROFILE_EMBEDDING_CHARS)


def profile_embedding_hash(text: str) -> str:
    """Content digest matching the E5 ``query:`` representation."""
    return hashlib.sha256(f'query: {text}'.encode('utf-8')).hexdigest()


_PRERANK_APP_PREF_KEYS = (
    'authorization_country',
    'authorized_to_work',
    'sponsorship_required',
    'willing_to_work_onsite',
)


def profile_prerank_inputs(profile: UserProfile) -> dict:
    """Only the profile fields that can change pre-rank scores or eligibility rule-outs."""
    prefs = profile.matching_preferences
    app_prefs = prefs.get('application_preferences') or {}
    return {
        'title_roles': title_roles(prefs),
        'excluded_terms': list(prefs.get('excluded_terms') or []),
        'languages': list(prefs.get('languages') or []),
        'language_levels': dict(prefs.get('language_levels') or {}),
        'certifications': list(prefs.get('certifications') or []),
        'application_preferences': {
            key: app_prefs[key]
            for key in _PRERANK_APP_PREF_KEYS
            if app_prefs.get(key) not in ('', None)
        },
    }


def current_profile_set_hash(session) -> str | None:
    """Digest of everything a queued posting's pre-rank depends on: all current profile
    embeddings, the profiles' title-role and gate/rule-out inputs, and the rule-out
    constants. None when no profile is embedded."""
    rows = session.execute(
        select(SemanticSearchDocument.entity_id, SemanticSearchDocument.content_hash)
        .where(
            SemanticSearchDocument.entity_type == 'profile',
            SemanticSearchDocument.model_revision == EMBEDDING_MODEL_KEY,
        )
        .order_by(SemanticSearchDocument.entity_id)
    ).all()
    if not rows:
        return None
    profiles = session.scalars(select(UserProfile).order_by(UserProfile.id)).all()
    payload = json.dumps({
        'embeddings': [[entity_id, content_hash] for entity_id, content_hash in rows],
        'profiles': [[profile.id, profile_prerank_inputs(profile)] for profile in profiles],
        'rule_out': [RULE_OUT_VERSION, analysis_country(), MIN_DESCRIPTION_CHARS, TITLE_BOOST],
    }, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()
