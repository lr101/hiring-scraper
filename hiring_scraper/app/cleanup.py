"""Bounded background cleanup of expired postings, history, caches and queues.

Every category runs in its own short transaction guarded by a non-blocking
advisory lock (``pg_try_advisory_xact_lock(85793011, 10)``), so only one
process cleans at a time and no transaction holds locks for long.

Hard invariants:
- Never delete ``application_momentum_events`` or any job referenced by one.
- Never delete a job with a ``JobApplication`` where ``auto_created IS FALSE``
  or ``status <> 'new'``.
- Never delete a job with a user-edited/accepted ``ApplicationDocument``
  (``origin <> 'ai'``) or an active/held preparation or render task.
- Never delete a vacancy-group anchor job while surviving siblings share its
  ``vacancy_group_id``.
- Never delete a job referenced by ``auto_applications``,
  ``auto_apply_send_receipts``, or ``auto_apply_notified_jobs`` (which also
  preserves their vacancy identity rows).
- Never delete active jobs.
- Keep semantic vectors of jobs with user feedback statuses
  (``analysis_gate.FEEDBACK_STATUSES``).
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import os
import threading

from sqlalchemy import Integer, Text, bindparam, delete, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import ARRAY

from hiring_scraper.app import (
    application_documents_v2,
    application_preparation_queue,
    job_analysis_worker,
    source_changes,
    worker as feed_worker,
)
from hiring_scraper.app.analysis_gate import FEEDBACK_STATUSES
from hiring_scraper.app.application_deduplication import reserve_vacancy_identity_writer
from hiring_scraper.app.database import SessionLocal, is_transient_database_error, log_worker_failure
from hiring_scraper.app.models import (
    ApplicationDocument, ApplicationDocumentRender, ApplicationEmail, ApplicationPreparationTask, DiscoveryJobCompany,
    DiscoveryRun, Job, JobAnalysisQueue, JobApplication, JobLocationScopeDirty, JobSearchResult, JobSearchSnapshot,
    MatchDirtyJob, MatchEvidenceQueue, ProfileJobMatch, ScanRun, utcnow,
)
from hiring_scraper.app.search_snapshots import SEARCH_SNAPSHOT_FRESHNESS_BUCKET_SECONDS

LOG = logging.getLogger(__name__)

CLEANUP_LOCK_NAMESPACE = 85793011
CLEANUP_LOCK_KEY = 10

DEFAULT_INTERVAL_SECONDS = 900
DEFAULT_BUSY_SECONDS = 30
DEFAULT_JOB_BATCH_SIZE = 200
DEFAULT_FLAT_BATCH_SIZE = 500
DEFAULT_SNAPSHOT_BATCH_SIZE = 20

DEFAULT_CLOSED_JOB_DAYS = 30
DEFAULT_SCAN_RUN_DAYS = 14
DEFAULT_DISCOVERY_RUN_DAYS = 14
DEFAULT_DISCOVERY_CAMPAIGN_DAYS = 14
DEFAULT_RENDER_DAYS = 7
DEFAULT_DOCUMENT_VERSION_DAYS = 14
DEFAULT_DOCUMENT_KEEP_VERSIONS = 3
DEFAULT_TASK_DAYS = 7
DEFAULT_CLOSED_JOB_VECTOR_DAYS = 7
DEFAULT_SNAPSHOT_HOURS = 24
DEFAULT_EMAIL_SNIPPET_DAYS = 180

_CURSOR_LOCK = threading.Lock()
_CURSORS: dict[str, tuple] = {}


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError:
            value = default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def cleanup_interval_seconds() -> int:
    return _env_int('CLEANUP_INTERVAL_SECONDS', DEFAULT_INTERVAL_SECONDS, minimum=1)


def cleanup_busy_seconds() -> int:
    return min(
        _env_int('CLEANUP_BUSY_SECONDS', DEFAULT_BUSY_SECONDS, minimum=1),
        cleanup_interval_seconds(),
    )


def flat_batch_size() -> int:
    return _env_int('CLEANUP_BATCH_SIZE', DEFAULT_FLAT_BATCH_SIZE, minimum=1)


def job_batch_size() -> int:
    if os.getenv('CLEANUP_JOB_BATCH_SIZE', '').strip():
        return _env_int('CLEANUP_JOB_BATCH_SIZE', DEFAULT_JOB_BATCH_SIZE, minimum=1)
    if os.getenv('CLEANUP_BATCH_SIZE', '').strip():
        return _env_int('CLEANUP_BATCH_SIZE', DEFAULT_JOB_BATCH_SIZE, minimum=1)
    return DEFAULT_JOB_BATCH_SIZE


def snapshot_batch_size(flat_limit: int | None = None) -> int:
    base = flat_batch_size() if flat_limit is None else max(1, int(flat_limit))
    return min(base, _env_int('CLEANUP_SNAPSHOT_BATCH_SIZE', DEFAULT_SNAPSHOT_BATCH_SIZE, minimum=1))


def closed_job_days() -> int:
    return _env_int('CLEANUP_CLOSED_JOB_DAYS', DEFAULT_CLOSED_JOB_DAYS, minimum=1)


def scan_run_days() -> int:
    return _env_int('CLEANUP_SCAN_RUN_DAYS', DEFAULT_SCAN_RUN_DAYS, minimum=1)


def discovery_run_days() -> int:
    return _env_int('CLEANUP_DISCOVERY_RUN_DAYS', DEFAULT_DISCOVERY_RUN_DAYS, minimum=1)


def discovery_campaign_days() -> int:
    return _env_int('CLEANUP_DISCOVERY_CAMPAIGN_DAYS', DEFAULT_DISCOVERY_CAMPAIGN_DAYS, minimum=1)


def render_days() -> int:
    return _env_int('CLEANUP_RENDER_DAYS', DEFAULT_RENDER_DAYS, minimum=1)


def document_version_days() -> int:
    return _env_int('CLEANUP_DOCUMENT_VERSION_DAYS', DEFAULT_DOCUMENT_VERSION_DAYS, minimum=1)


def document_keep_versions() -> int:
    return _env_int(
        'CLEANUP_DOCUMENT_KEEP_VERSIONS',
        DEFAULT_DOCUMENT_KEEP_VERSIONS,
        minimum=1,
        maximum=application_documents_v2.KEEP_VERSIONS,
    )


def task_days() -> int:
    return _env_int('CLEANUP_TASK_DAYS', DEFAULT_TASK_DAYS, minimum=1)


def closed_job_vector_days() -> int:
    return _env_int('CLEANUP_CLOSED_JOB_VECTOR_DAYS', DEFAULT_CLOSED_JOB_VECTOR_DAYS, minimum=1)


def snapshot_hours() -> int:
    return _env_int('CLEANUP_SNAPSHOT_HOURS', DEFAULT_SNAPSHOT_HOURS, minimum=1)


def email_snippet_days() -> int:
    return _env_int('CLEANUP_EMAIL_SNIPPET_DAYS', DEFAULT_EMAIL_SNIPPET_DAYS, minimum=1)


def reset_cursors() -> None:
    """Reset in-memory keyset sweep cursors (intended for tests)."""
    with _CURSOR_LOCK:
        _CURSORS.clear()


def _try_cleanup_lock(session) -> bool:
    return bool(session.scalar(text(
        f'SELECT pg_try_advisory_xact_lock({CLEANUP_LOCK_NAMESPACE}, {CLEANUP_LOCK_KEY})'
    )))


def _page(session, name, order, predicates, limit):
    """Read an index range before checking any cross-table retention predicates."""
    statement = select(*order).where(*predicates)
    with _CURSOR_LOCK:
        cursor = _CURSORS.get(name)
    if cursor is not None:
        statement = statement.where(tuple_(*order) > tuple_(*cursor))
    return list(session.execute(statement.order_by(*order).limit(limit)))


def _remember_page(name, page, limit):
    # Advance only after commit. Wrap so rows skipped for contention or
    # newly eligible for deletion get another pass.
    with _CURSOR_LOCK:
        if len(page) == limit:
            _CURSORS[name] = tuple(page[-1])
        else:
            _CURSORS.pop(name, None)


def _run_page(name, order, predicates, limit, consume):
    with SessionLocal.begin() as session:
        if not _try_cleanup_lock(session):
            return None
        page = _page(session, name, order, predicates, limit)
        count = consume(session, page) if page else 0
    _remember_page(name, page, limit)
    return count


# Protection predicates shared by candidate selection and locked recheck.

# An automatic New entry nobody touched, also after closing the posting moved it to
# Closed (``applications.close_job_applications`` keeps ``previous_status='new'``).
_UNTOUCHED_AUTOMATIC = """(ja.auto_created IS TRUE AND (ja.status = 'new'
        OR (ja.status = 'closed' AND ja.previous_status IS NOT DISTINCT FROM 'new')))"""

_JOB_PROTECTION_SQL = f"""
    AND NOT EXISTS (
        SELECT 1 FROM application_momentum_events ame
         WHERE ame.job_id = j.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM job_applications ja
         WHERE ja.job_id = j.id
           AND NOT {_UNTOUCHED_AUTOMATIC}
    )
    AND NOT EXISTS (
        SELECT 1 FROM job_application_deduplication_archive ja
         WHERE ja.job_id = j.id
           AND NOT {_UNTOUCHED_AUTOMATIC}
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_documents ad
         WHERE ad.job_id = j.id
           AND ad.origin <> 'ai'
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_preparation_tasks legacy WHERE legacy.job_id = j.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_document_preparation_tasks t
         WHERE t.job_id = j.id
           AND (
               t.state IN ('running', 'cancelling')
               OR {application_preparation_queue.HELD_DRAFT_SQL}
           )
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_documents ad
        JOIN application_render_tasks rt USING (profile_id, job_id, kind, version)
         WHERE ad.job_id = j.id
           AND rt.state IN ('queued', 'running')
    )
    AND NOT EXISTS (
        SELECT 1 FROM job_vacancy_groups jvg
         WHERE jvg.vacancy_group_id = j.id
           AND jvg.job_id <> j.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM auto_applications aa
         WHERE aa.job_id = j.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM auto_apply_send_receipts r
         WHERE r.job_id = j.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM auto_apply_notified_jobs nj
         WHERE nj.job_id = j.id
    )
"""

_VECTOR_PROTECTION_SQL = """
    AND EXISTS (
        SELECT 1 FROM semantic_search_documents s
         WHERE s.entity_type = 'job' AND s.entity_id = j.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM job_applications ja
         WHERE ja.job_id = j.id AND ja.status = ANY(:feedback_statuses)
    )
    AND NOT EXISTS (
        SELECT 1 FROM job_application_deduplication_archive ja
         WHERE ja.job_id = j.id AND ja.status = ANY(:feedback_statuses)
    )
"""


def _closed_job_query(vectors: bool, *, lock: bool):
    protections = _VECTOR_PROTECTION_SQL if vectors else _JOB_PROTECTION_SQL
    lock_clause = 'FOR UPDATE OF j SKIP LOCKED' if lock else ''
    statement = text(f"""
        SELECT j.id FROM jobs j
         WHERE j.id = ANY(:ids)
           AND j.is_active IS FALSE
           AND j.closed_at < :cutoff
           {protections}
         ORDER BY j.id
         {lock_clause}
    """).bindparams(bindparam('ids', type_=ARRAY(Integer)))
    if vectors:
        statement = statement.bindparams(bindparam('feedback_statuses', type_=ARRAY(Text)))
    return statement


def _jobs_with_available_children(session, model, ids):
    """Exclude jobs whose existing child rows are in use by another writer."""
    table = model.__table__
    key = list(table.primary_key.columns)
    locked = (
        select(*key).where(table.c.job_id.in_(ids))
        .order_by(*key).with_for_update(skip_locked=True).cte('locked').prefix_with('MATERIALIZED')
    )
    skipped = select(table.c.job_id).where(
        table.c.job_id.in_(ids),
        ~select(1).where(*(column == locked.c[column.key] for column in key)).exists(),
    )
    return sorted(set(ids).difference(session.scalars(skipped)))


_DELETE_SCAN_RUNS_SQL = text("""
    WITH victims AS (
        SELECT sr.id FROM scan_runs sr
         WHERE sr.id = ANY(:ids)
           AND sr.status <> 'running'
           AND sr.finished_at < :cutoff
           AND (
               sr.http_status IS NULL
               OR NOT EXISTS (
                   SELECT 1 FROM job_feeds jf WHERE jf.id = sr.feed_id AND jf.enabled IS TRUE
               )
               OR EXISTS (
                   SELECT 1 FROM scan_runs sr2
                    WHERE sr2.feed_id = sr.feed_id AND sr2.id > sr.id
                      AND sr2.status <> 'running' AND sr2.http_status IS NOT NULL
                    OFFSET :keep_offset LIMIT 1
               )
           )
         FOR UPDATE OF sr SKIP LOCKED
    )
    DELETE FROM scan_runs sr USING victims v WHERE sr.id = v.id
""").bindparams(bindparam('ids', type_=ARRAY(Integer)))

_DELETE_DISCOVERY_JOB_COMPANIES_SQL = text("""
    WITH victims AS (
        SELECT t.id FROM discovery_job_companies t
         WHERE t.id = ANY(:ids)
           AND EXISTS (
               SELECT 1 FROM discovery_jobs dj
                WHERE dj.id = t.discovery_job_id
                  AND dj.status IN ('completed', 'partial', 'failed', 'cancelled')
                  AND dj.finished_at < :cutoff
                  AND NOT (dj.status = 'failed' AND dj.search_scope = 'country'
                           AND dj.stage = 'company_homepage_discovery')
           )
           AND NOT EXISTS (
               SELECT 1 FROM discovery_runs dr WHERE dr.id = t.discovery_run_id AND dr.status = 'running'
           )
         FOR UPDATE OF t SKIP LOCKED
    )
    DELETE FROM discovery_job_companies t USING victims v WHERE t.id = v.id
""").bindparams(bindparam('ids', type_=ARRAY(Integer)))

# A document may be saved before its first PDF exists. Retain the newest
# available render for each stream, even if it is for an older version.
_NEWER_RENDER_SQL = """
    SELECT 1 FROM application_document_renders newer
     WHERE newer.profile_id = r.profile_id AND newer.job_id = r.job_id AND newer.kind = r.kind
       AND (newer.version > r.version OR (
           newer.version = r.version AND (newer.created_at, newer.template) > (r.created_at, r.template)
       ))
"""

_RENDER_KEY = ('profile_id', 'job_id', 'kind', 'version', 'template')
_DOCUMENT_KEY = _RENDER_KEY[:-1]

_DOC_RETENTION_SQL = f"""
    ad.origin = 'ai'
    AND ad.created_at < :cutoff
    AND EXISTS (
        SELECT 1 FROM application_documents newer
         WHERE newer.profile_id = ad.profile_id AND newer.job_id = ad.job_id
           AND newer.kind = ad.kind AND newer.version > ad.version
         OFFSET :keep_offset LIMIT 1
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_render_tasks rt
         WHERE (rt.profile_id, rt.job_id, rt.kind, rt.version)
               = (ad.profile_id, ad.job_id, ad.kind, ad.version)
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_document_preparation_tasks t
         WHERE t.profile_id = ad.profile_id AND t.job_id = ad.job_id
           AND (t.state IN ('running', 'cancelling')
                OR t.record::jsonb->'published'->>ad.kind = ad.version::text
                OR (t.record::jsonb->'request'->>'document' = ad.kind
                    AND t.record::jsonb->'request'->>'base_version' = ad.version::text))
    )
    AND NOT EXISTS (
        SELECT 1 FROM application_document_renders r
         WHERE (r.profile_id, r.job_id, r.kind, r.version)
               = (ad.profile_id, ad.job_id, ad.kind, ad.version)
           AND NOT EXISTS ({_NEWER_RENDER_SQL})
    )
"""


_DELETE_JOB_VECTORS_SQL = text("""
    DELETE FROM semantic_search_documents
     WHERE entity_type = 'job' AND entity_id = ANY(:ids)
""").bindparams(bindparam('ids', type_=ARRAY(Integer)))


def _cleanup_application_tasks(now: datetime, limit: int) -> tuple[int, int] | None:
    retention = timedelta(days=task_days())
    with SessionLocal.begin() as session:
        if not _try_cleanup_lock(session):
            return None
        return application_preparation_queue.prune_finished(
            now=now, retention=retention, batch_size=limit, session=session,
        )


def _cleanup_document_renders(now: datetime, limit: int) -> int | None:
    renders = ApplicationDocumentRender.__table__.alias('r')
    key = tuple(renders.c[name] for name in _RENDER_KEY)
    cutoff = now - timedelta(days=render_days())

    def prune(session, page):
        victims = select(*key).where(
            tuple_(*key).in_([tuple(row[1:]) for row in page]),
            renders.c.created_at < cutoff, text(f'EXISTS ({_NEWER_RENDER_SQL})'),
        ).with_for_update(skip_locked=True)
        return session.execute(delete(renders).where(tuple_(*key).in_(victims))).rowcount

    return _run_page('application_document_renders', (renders.c.created_at, *key),
                     (renders.c.created_at < cutoff,), limit, prune)


def _cleanup_application_documents(now: datetime, limit: int) -> int | None:
    documents = ApplicationDocument.__table__.alias('ad')
    key = tuple(documents.c[name] for name in _DOCUMENT_KEY)
    cutoff = now - timedelta(days=document_version_days())
    params = {'cutoff': cutoff, 'keep_offset': document_keep_versions() - 1}

    def prune(session, page):
        job_ids = sorted({row.job_id for row in page})
        locked = list(session.scalars(select(Job.id).where(Job.id.in_(job_ids)).order_by(Job.id)
                                      .with_for_update(skip_locked=True)))
        safe_jobs = set(_jobs_with_available_children(session, ApplicationPreparationTask, locked)) if locked else set()
        keys = [tuple(row[1:]) for row in page if row.job_id in safe_jobs]
        if not keys:
            return 0
        victims = list(session.execute(select(*key).where(
            tuple_(*key).in_(keys), text(_DOC_RETENTION_SQL),
        ).order_by(*key).with_for_update(skip_locked=True), params))
        if not victims:
            return 0
        # A concurrent PDF request can have inserted a task just before the
        # document lock landed. Check again in a fresh snapshot.
        return session.execute(delete(documents).where(
            tuple_(*key).in_(victims), text(_DOC_RETENTION_SQL),
        ), params).rowcount

    return _run_page('application_documents', (documents.c.created_at, *key),
                     (text("ad.origin = 'ai'"), documents.c.created_at < cutoff), limit, prune)


def _cleanup_closed_jobs(now: datetime, limit: int, *, vectors: bool = False) -> int | None:
    name = 'closed_job_vectors' if vectors else 'jobs'
    cutoff = now - timedelta(days=closed_job_vector_days() if vectors else closed_job_days())

    def prune(session, page):
        if not vectors and not reserve_vacancy_identity_writer(session, wait=False):
            return 0
        params = {'ids': [row.id for row in page], 'cutoff': cutoff}
        if vectors:
            params['feedback_statuses'] = list(FEEDBACK_STATUSES)
        ids = list(session.scalars(_closed_job_query(vectors, lock=True), params))
        children = (JobApplication,) if vectors else (
            JobApplication, ApplicationPreparationTask, ApplicationDocument,
        )
        for model in children:
            if not ids:
                return 0
            ids = _jobs_with_available_children(session, model, ids)
        if not ids:
            return 0
        # A fresh READ COMMITTED snapshot includes changes committed just
        # before the locks landed. Job locks fence new direct child rows.
        # Document locks also fence PDF requests, whose FK points to a version.
        safe_ids = list(session.scalars(_closed_job_query(vectors, lock=False), {**params, 'ids': ids}))
        if not safe_ids:
            return 0
        if vectors:
            return session.execute(_DELETE_JOB_VECTORS_SQL, {'ids': safe_ids}).rowcount
        deleted_ids = list(session.scalars(delete(Job).where(Job.id.in_(safe_ids)).returning(Job.id)))
        # Cascading location deletes trigger scope marks without a job FK.
        session.execute(delete(JobLocationScopeDirty).where(JobLocationScopeDirty.job_id.in_(deleted_ids)))
        source_changes.jobs_changed(session, deleted_ids)
        return len(deleted_ids)

    return _run_page(name, (Job.closed_at, Job.id), (
        Job.is_active.is_(False), Job.closed_at.is_not(None), Job.closed_at < cutoff,
    ), limit, prune)


def _cleanup_scan_runs(now: datetime, limit: int) -> int | None:
    cutoff = now - timedelta(days=scan_run_days())

    def prune(session, page):
        # The current scan supplies the last response; keep N-1 prior responses.
        return session.execute(_DELETE_SCAN_RUNS_SQL, {
            'ids': [row.id for row in page], 'cutoff': cutoff,
            'keep_offset': feed_worker.GONE_FEED_CONSECUTIVE_SCANS - 2,
        }).rowcount

    return _run_page('scan_runs', (ScanRun.finished_at, ScanRun.id), (
        text("scan_runs.status <> 'running'"), ScanRun.finished_at.is_not(None), ScanRun.finished_at < cutoff,
    ), limit, prune)


def _cleanup_discovery_job_companies(now: datetime, limit: int) -> int | None:
    cutoff = now - timedelta(days=discovery_campaign_days())
    return _run_page('discovery_job_companies', (DiscoveryJobCompany.id,), (), limit,
                     lambda session, page: session.execute(_DELETE_DISCOVERY_JOB_COMPANIES_SQL, {
                         'ids': [row.id for row in page], 'cutoff': cutoff,
                     }).rowcount)


def _cleanup_discovery_runs(now: datetime, limit: int) -> int | None:
    cutoff = now - timedelta(days=discovery_run_days())
    run = DiscoveryRun.__table__

    def prune(session, page):
        referenced = select(1).where(DiscoveryJobCompany.discovery_run_id == run.c.id).exists()
        ids = list(session.scalars(select(run.c.id).where(
            run.c.id.in_([row.id for row in page]), run.c.status != 'running',
            run.c.finished_at < cutoff, ~referenced,
        ).with_for_update(skip_locked=True)))
        if not ids:
            return 0
        # Locking the run fences new references. Recheck in a fresh snapshot
        # before deleting so SET NULL never detaches a newly attached task.
        return session.execute(delete(run).where(run.c.id.in_(ids), ~referenced)).rowcount

    return _run_page('discovery_runs', (DiscoveryRun.finished_at, DiscoveryRun.id), (
        text("discovery_runs.status <> 'running'"), DiscoveryRun.finished_at.is_not(None),
        DiscoveryRun.finished_at < cutoff,
    ), limit, prune)


def _cleanup_search_snapshots(now: datetime, snapshot_limit: int, result_limit: int) -> tuple[int, int] | None:
    snapshot = JobSearchSnapshot.__table__
    result = JobSearchResult.__table__
    with SessionLocal.begin() as session:
        if not _try_cleanup_lock(session):
            return None
        keys = []
        for prewarmed, cutoff in (
            (True, now - timedelta(seconds=2 * SEARCH_SNAPSHOT_FRESHNESS_BUCKET_SECONDS)),
            (False, now - timedelta(hours=snapshot_hours())),
        ):
            expired = (snapshot.c.is_prewarmed.is_(prewarmed), snapshot.c.created_at < cutoff)
            page = select(snapshot.c.key).where(*expired).order_by(
                snapshot.c.created_at, snapshot.c.key,
            ).limit(snapshot_limit - len(keys))
            keys.extend(session.scalars(select(snapshot.c.key).where(
                snapshot.c.key.in_(page), *expired,
            ).with_for_update(skip_locked=True)))
            if len(keys) == snapshot_limit:
                break
        if not keys:
            return 0, 0
        # Expire the criteria before draining potentially large result sets.
        # The API rejects old cursor IDs without criteria, and fallback lookup
        # excludes empty criteria hashes. Parent locks fence new result rows.
        session.execute(update(snapshot).where(
            snapshot.c.key.in_(keys),
            or_(snapshot.c.criteria_hash != '', snapshot.c.payload['criteria'].is_not(None)),
        ).values(criteria_hash='', payload={}))
        row_key = (result.c.snapshot_key, result.c.job_id)
        page = select(*row_key).where(result.c.snapshot_key.in_(keys)).order_by(
            *row_key,
        ).limit(result_limit)
        victims = select(*row_key).where(tuple_(*row_key).in_(page)).with_for_update(skip_locked=True)
        deleted_results = session.execute(delete(result).where(tuple_(*row_key).in_(victims))).rowcount
        deleted_snapshots = session.execute(delete(snapshot).where(
            snapshot.c.key.in_(keys),
            ~select(1).where(result.c.snapshot_key == snapshot.c.key).exists(),
        )).rowcount
        return deleted_snapshots, deleted_results


def _cleanup_orphan_scope_dirty(limit: int) -> int | None:
    table = JobLocationScopeDirty.__table__
    key = (table.c.job_id, table.c.change_xid)

    def prune(session, page):
        victims = select(*key).where(
            tuple_(*key).in_(page),
            ~select(1).where(Job.id == table.c.job_id).exists(),
        ).with_for_update(skip_locked=True)
        return session.execute(delete(table).where(tuple_(*key).in_(victims))).rowcount

    return _run_page('job_location_scope_dirty', key, (), limit, prune)


def _cleanup_inactive_queue(model, limit, *protections):
    table = model.__table__
    key = tuple(table.primary_key.columns)

    def prune(session, page):
        # Lock jobs before queue rows so a reopen cannot lose freshly queued work.
        locked = list(session.scalars(select(Job.id).where(
            Job.id.in_(sorted({row.job_id for row in page})), Job.is_active.is_(False),
        ).order_by(Job.id).with_for_update(read=True, skip_locked=True)))
        if not locked:
            return 0
        victims = select(*key).where(
            tuple_(*key).in_(page), table.c.job_id.in_(locked), *protections,
        ).with_for_update(skip_locked=True)
        return session.execute(delete(table).where(tuple_(*key).in_(victims))).rowcount

    return _run_page(table.name, key, (), limit, prune)


def _cleanup_inactive_match_dirty(limit: int) -> int | None:
    return _cleanup_inactive_queue(
        MatchDirtyJob, limit,
        ~select(1).where(ProfileJobMatch.job_id == MatchDirtyJob.job_id).exists(),
        ~select(1).where(
            JobApplication.job_id == MatchDirtyJob.job_id,
            JobApplication.auto_created.is_(True), JobApplication.status == 'new',
        ).exists(),
    )


def _cleanup_job_analysis_queue(limit: int) -> int | None:
    return _run_page('job_analysis_queue', (JobAnalysisQueue.job_id,), (), limit,
                     lambda session, page: job_analysis_worker.prune_expired_queue_rows(
                         batch_size=limit, session=session, job_ids=[row.job_id for row in page],
                     ))


def _cleanup_email_snippets(now: datetime, limit: int) -> int | None:
    """Clear inbox email snippets and model evidence quotes older than 180 days; keep row metadata."""
    cutoff = now - timedelta(days=email_snippet_days())

    def prune(session, page):
        ids = [row.id for row in page]
        victims = select(ApplicationEmail.id).where(
            ApplicationEmail.id.in_(ids),
            ApplicationEmail.snippet != '',
            ApplicationEmail.received_at < cutoff,
        ).with_for_update(skip_locked=True)
        return session.execute(
            update(ApplicationEmail)
            .where(ApplicationEmail.id.in_(victims))
            .values(snippet='', evidence_quote=None, updated_at=now)
        ).rowcount

    return _run_page(
        'application_email_snippets',
        (ApplicationEmail.received_at, ApplicationEmail.id),
        (ApplicationEmail.snippet != '', ApplicationEmail.received_at < cutoff),
        limit,
        prune,
    )


CATEGORIES: tuple[str, ...] = (
    'application_preparation_tasks',
    'application_render_tasks',
    'application_document_renders',
    'application_documents',
    'jobs',
    'scan_runs',
    'discovery_job_companies',
    'discovery_runs',
    'job_search_snapshots',
    'job_search_results',
    'closed_job_vectors',
    'job_location_scope_dirty',
    'match_dirty_jobs',
    'match_evidence_queue',
    'job_analysis_queue',
    'application_email_snippets',
)


def is_busy(counts: dict[str, int]) -> bool:
    """Whether any category deleted a full batch or has more rows to sweep."""
    job_limit = job_batch_size()
    flat_limit = flat_batch_size()
    snap_limit = snapshot_batch_size(flat_limit)
    with _CURSOR_LOCK:
        if _CURSORS:
            # A sweep read a full page and has more to read: keep the short
            # interval so whole-table queue sweeps finish in hours, not days.
            return True
    for category, deleted in counts.items():
        if category == 'jobs':
            limit = job_limit
        elif category == 'job_search_snapshots':
            limit = snap_limit
        else:
            limit = flat_limit
        if deleted >= limit:
            return True
    return False


def cleanup_once(now: datetime | None = None, *, should_stop: Callable[[], bool] | None = None) -> dict[str, int]:
    """Run one bounded batch per category; return deleted row counts per category."""
    now = now or utcnow()
    job_limit = job_batch_size()
    flat_limit = flat_batch_size()
    snap_limit = snapshot_batch_size(flat_limit)
    counts = dict.fromkeys(CATEGORIES, 0)

    if should_stop and should_stop():
        return counts
    try:
        task_counts = _cleanup_application_tasks(now, flat_limit)
    except Exception as error:
        if is_transient_database_error(error):
            raise
        log_worker_failure(LOG, 'Background cleanup failed for application tasks', error)
    else:
        if task_counts is None:
            return counts
        counts['application_preparation_tasks'], counts['application_render_tasks'] = task_counts

    def prune_snapshots():
        removed = _cleanup_search_snapshots(now, snap_limit, flat_limit)
        if removed is None:
            return None
        snapshots, counts['job_search_results'] = removed
        return snapshots

    steps = (
        ('application_document_renders', lambda: _cleanup_document_renders(now, flat_limit)),
        ('application_documents', lambda: _cleanup_application_documents(now, flat_limit)),
        ('jobs', lambda: _cleanup_closed_jobs(now, job_limit)),
        ('scan_runs', lambda: _cleanup_scan_runs(now, flat_limit)),
        ('discovery_job_companies', lambda: _cleanup_discovery_job_companies(now, flat_limit)),
        ('discovery_runs', lambda: _cleanup_discovery_runs(now, flat_limit)),
        ('job_search_snapshots', prune_snapshots),
        ('closed_job_vectors', lambda: _cleanup_closed_jobs(now, flat_limit, vectors=True)),
        ('job_location_scope_dirty', lambda: _cleanup_orphan_scope_dirty(flat_limit)),
        ('match_dirty_jobs', lambda: _cleanup_inactive_match_dirty(flat_limit)),
        ('match_evidence_queue', lambda: _cleanup_inactive_queue(MatchEvidenceQueue, flat_limit)),
        ('job_analysis_queue', lambda: _cleanup_job_analysis_queue(flat_limit)),
        ('application_email_snippets', lambda: _cleanup_email_snippets(now, flat_limit)),
    )
    for category, run in steps:
        if should_stop and should_stop():
            return counts
        try:
            deleted = run()
        except Exception as error:
            if is_transient_database_error(error):
                raise
            log_worker_failure(LOG, f'Background cleanup failed for {category}', error)
            continue
        if deleted is None:
            return counts
        counts[category] = deleted
    return counts
