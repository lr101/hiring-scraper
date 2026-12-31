from __future__ import annotations

from datetime import timedelta
import logging
import sys
import time
from uuid import uuid4

from hiring_scraper.app.http_errors import http_exception, http_exception_types
from sqlalchemy import and_, case, delete, func, or_, select, text

from hiring_scraper.app.database import SessionLocal, is_transient_database_error, retry_transient
from hiring_scraper.app.models import (
    ApplicationDocument, ApplicationDocumentRender, ApplicationPreparationTask as Task,
    ApplicationRenderTask as RenderTask, ProfileIndexChanged, hold_profiles, utcnow,
)

LOG = logging.getLogger(__name__)
ACTIVE = ('running', 'cancelling')
V2_KINDS = ('prepare', 'revise')
LEASE = timedelta(minutes=6)
RENEW_EVERY = 60.0
RETENTION = timedelta(days=7)
BACKOFF = (timedelta(minutes=2), timedelta(minutes=10))
MAX_ATTEMPTS = len(BACKOFF) + 1
MAX_ACTIVE = 8
MAX_BATCH_ACTIVE = 50
_IS_BATCH_SQL = text("COALESCE((record::jsonb->>'batch')::boolean, false)")
_IS_TOP_MATCH_SQL = text("COALESCE((record::jsonb->>'top_match')::boolean, false)")
_IS_AUTOMATIC_SQL = text("COALESCE((record::jsonb->>'automatic')::boolean, false)")
_NOT_BATCH_SQL = text("NOT COALESCE((record::jsonb->>'batch')::boolean, false)")

RENDER_LEASE = timedelta(minutes=2)
RENDER_BACKOFF = (timedelta(seconds=15), timedelta(minutes=1))


class TaskError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.message = message
        self.retryable = retryable


def retry_delay(attempts: int, schedule=BACKOFF) -> timedelta | None:
    if attempts < 1 or attempts > len(schedule):
        return None
    return schedule[attempts - 1]


class RenewalClock:
    def __init__(self, interval: float = RENEW_EVERY, clock=time.monotonic):
        self.interval = interval
        self.clock = clock
        self.last = clock()

    def due(self) -> bool:
        now = self.clock()
        if now - self.last >= self.interval:
            self.last = now
            return True
        return False

    def reset(self) -> None:
        self.last = self.clock()


def classify(error: BaseException) -> tuple[str, bool, str]:
    if isinstance(error, TaskError):
        return error.code, error.retryable, error.message
    pipeline = sys.modules.get('hiring_scraper.app.application_pipeline')
    render = sys.modules.get('hiring_scraper.app.application_pdf')
    if pipeline is not None and isinstance(error, getattr(pipeline, 'GenerationError', ())):
        code = str(getattr(error, 'code', None) or 'generation_failed')[:64]
        retryable = bool(getattr(error, 'retryable', False))
        if code == 'invalid_response':
            message = 'The AI service returned an invalid response.'
        elif retryable:
            message = 'The AI service did not answer in time.'
        else:
            message = 'The AI service could not prepare these documents.'
        return code, retryable, message
    if render is not None and isinstance(error, getattr(render, 'RenderUnavailable', ())):
        return 'render_unavailable', False, 'PDF rendering is not available on this server.'
    if render is not None and isinstance(error, getattr(render, 'RenderFailed', ())):
        if error.code == 'document_too_large':
            return error.code, False, 'The document is too large to export as a PDF.'
        return (str(getattr(error, 'code', None) or 'render_failed')[:64], True,
                'The document could not be rendered.')
    if isinstance(error, ProfileIndexChanged) or is_transient_database_error(error):
        return 'database_contention', True, 'The database was busy.'
    return 'unexpected', False, 'Preparation failed unexpectedly. Check server logs and try again.'


def _store(row, **changes):
    now = utcnow()
    row.record = {**row.record, **changes, 'updated_at': now.timestamp()}
    row.state = row.record['state']
    row.updated_at = now


def _failure_state(record):
    return 'partial' if record.get('kind') == 'prepare' and (record.get('held') or record.get('published')) else 'failed'


def _reset_row(session, row, profile_id, job_id):
    if row is None:
        row = Task(profile_id=profile_id, job_id=job_id, record={})
        session.add(row)
    row.record = {}
    row.lease_token = row.lease_until = row.next_attempt_at = None
    return row


def _check_capacity(session, *, batch: bool = False):
    stmt = select(func.count()).select_from(Task).where(Task.state.in_(ACTIVE))
    if not batch:
        stmt = stmt.where(_NOT_BATCH_SQL)
    active = int(session.scalar(stmt) or 0)
    limit = MAX_BATCH_ACTIVE if batch else MAX_ACTIVE
    if active >= limit:
        raise http_exception(429, 'Too many applications are being prepared. Please try again shortly.')


def enqueue_task(profile_id, job_id, kind, request, *, extra=None, automatic=False, batch=False):
    if kind not in V2_KINDS:
        raise ValueError(f'Unknown task kind: {kind!r}')
    with SessionLocal.begin() as session:
        session.execute(text('SELECT pg_advisory_xact_lock(85793011, 8)'))
        row = session.get(Task, (profile_id, job_id), with_for_update=True, populate_existing=True)
        previous = row.record if row else {}
        same = previous.get('kind') == kind and previous.get('request') == request
        if row and row.state in ACTIVE:
            if batch or same:
                return previous
            raise http_exception(409, 'Another preparation or revision is already running for this job.')
        _check_capacity(session, batch=batch)
        row = _reset_row(session, row, profile_id, job_id)
        old_request = previous.get('request') or {}
        same_inputs = same or (kind == previous.get('kind') == 'prepare'
                               and {k: v for k, v in old_request.items() if k != 'mode'}
                               == {k: v for k, v in request.items() if k != 'mode'})
        resume = same_inputs and previous.get('state') in ('failed', 'partial', 'cancelled')
        resumed = {}
        if resume:
            resumed = {key: previous.get(key) or {} for key in (
                'checkpoints', 'held', 'published', 'published_revisions', 'base_revisions',
            )}
        _store(row, **{**(extra or {}), **resumed}, id=uuid4().hex, kind=kind, state='running', stage='queued',
               started_at=time.time(), request=request, automatic=automatic, batch=bool(batch), attempts=0,
               next_attempt_at=None, error_code=None, error=None, stages={})
        return row.record


def enqueue_batch_prepare(profile_id: int, items: list[dict], *, limit: int = MAX_BATCH_ACTIVE) -> dict[str, int]:
    """Queue up to ``limit`` batch document preparation tasks atomically without starving interactive slots."""
    cap = max(1, min(int(limit), MAX_BATCH_ACTIVE))
    if not items:
        return {'queued': 0, 'already_running': 0, 'remaining': 0}
    with SessionLocal.begin() as session:
        session.execute(text('SELECT pg_advisory_xact_lock(85793011, 8)'))
        active = int(session.scalar(select(func.count()).select_from(Task).where(Task.state.in_(ACTIVE))) or 0)
        slots = max(0, MAX_BATCH_ACTIVE - active)
        slots = min(slots, cap)
        job_ids = [int(item['job_id']) for item in items]
        existing = {
            row.job_id: row
            for row in session.scalars(
                select(Task)
                .where(Task.profile_id == profile_id, Task.job_id.in_(job_ids))
                .order_by(Task.job_id)
                .with_for_update()
            ).all()
        }
        queued = 0
        already_running = 0
        remaining = 0
        started_at = time.time()
        for item in items:
            job_id = int(item['job_id'])
            row = existing.get(job_id)
            if row is not None and row.state in ACTIVE:
                already_running += 1
                continue
            if queued >= slots:
                remaining += 1
                continue
            row = _reset_row(session, row, profile_id, job_id)
            _store(
                row,
                base_revisions=dict(item.get('base_revisions') or {}),
                id=uuid4().hex,
                kind='prepare',
                state='running',
                stage='queued',
                started_at=started_at,
                request=dict(item['request']),
                automatic=False,
                batch=True,
                attempts=0,
                next_attempt_at=None,
                error_code=None,
                error=None,
                stages={},
            )
            queued += 1
        return {'queued': queued, 'already_running': already_running, 'remaining': remaining}


def enqueue_repair(session, profile_id, job_id, request, revisions, previous_id):
    session.execute(text('SELECT pg_advisory_xact_lock(85793011, 8)'))
    row = session.get(Task, (profile_id, job_id), with_for_update=True, populate_existing=True)
    previous = row.record if row else {}
    if previous.get('id') != previous_id or previous.get('held') or (row and row.state in ACTIVE):
        raise http_exception(409, 'Document preparation changed.')
    _check_capacity(session)
    row = _reset_row(session, row, profile_id, job_id)
    _store(row, id=uuid4().hex, kind='prepare', state='running', stage='queued',
           started_at=time.time(), request=request, automatic=True, base_revisions=revisions,
           attempts=0, next_attempt_at=None, error_code=None, error=None, stages={})


def status(session, profile_id, job_id):
    row = session.get(Task, (profile_id, job_id))
    return row.record if row else None


def cancel(session, profile_id, job_id, expected_id):
    row = session.get(Task, (profile_id, job_id), with_for_update=True, populate_existing=True)
    if row is None or row.record['id'] != expected_id:
        raise http_exception(409, 'This preparation changed. Reload to see its current state.')
    if row.state == 'running':
        state = 'cancelling' if row.lease_token else 'cancelled'
        row.next_attempt_at = None
        _store(row, state=state, stage=state, next_attempt_at=None)
    session.commit()
    return row.record


def clear(session, profile_id, job_id=None):
    statement = delete(Task).where(Task.profile_id == profile_id)
    if job_id is not None:
        statement = statement.where(Task.job_id == job_id)
    session.execute(statement)


def active_top_matches(session) -> int:
    return int(session.scalar(select(func.count()).select_from(Task).where(
        Task.state.in_(ACTIVE), _IS_TOP_MATCH_SQL)) or 0)


def _claimable(now):
    return (Task.state.in_(ACTIVE), or_(Task.lease_until.is_(None), Task.lease_until <= now),
            or_(Task.next_attempt_at.is_(None), Task.next_attempt_at <= now))


def has_parallel_work() -> bool:
    """Whether one preparation is running while another is waiting."""
    now = utcnow()
    with SessionLocal() as session:
        return bool(session.scalar(select(and_(
            select(Task.job_id).where(Task.state.in_(ACTIVE), Task.lease_until > now).exists(),
            select(Task.job_id).where(*_claimable(now)).exists(),
        ))))


def _claim():
    now = utcnow()
    with SessionLocal.begin() as session:
        candidate = session.scalars(select(Task).where(*_claimable(now)).order_by(
            case((_IS_BATCH_SQL, 3), (_IS_TOP_MATCH_SQL, 1), (_IS_AUTOMATIC_SQL, 2), else_=0), Task.updated_at).limit(1).with_for_update(skip_locked=True)).first()
        if candidate is None:
            return None
        if candidate.state == 'cancelling':
            _store(candidate, state='cancelled', stage='cancelled')
            candidate.lease_token = candidate.lease_until = candidate.next_attempt_at = None
            return None
        record = candidate.record
        attempts = int(record.get('attempts') or 0)
        if record.get('kind') in V2_KINDS and attempts >= MAX_ATTEMPTS:
            _store(candidate, state=_failure_state(record), stage='failed', failed_stage=record.get('stage'),
                   error_code='lease_expired', error='Preparation stopped responding. Try again.')
            candidate.lease_token = candidate.lease_until = candidate.next_attempt_at = None
            return None
        candidate.lease_token = uuid4().hex
        candidate.lease_until = now + LEASE
        candidate.next_attempt_at = None
        _store(candidate, attempts=attempts + 1, next_attempt_at=None, stage='starting')
        return (candidate.profile_id, candidate.job_id), candidate.lease_token, candidate.record


class Progress:
    def __init__(self, key, token, checkpoints, *, task_id=None, record=None, clock=time.monotonic):
        self.key = key
        self.token = token
        self.task_id = task_id
        self.record = dict(record or {})
        self.kind = self.record.get('kind')
        self.checkpoints = dict(checkpoints)
        self.stages = dict(self.record.get('stages') or {})
        self._renewal = RenewalClock(RENEW_EVERY, clock)

    def _owns(self, row):
        return (row is not None and row.lease_token == self.token
                and (self.task_id is None or row.record.get('id') == self.task_id))

    def cancelled(self):
        if self._renewal.due():
            return not self._renew()
        with SessionLocal() as session:
            row = session.get(Task, self.key)
            return not self._owns(row) or row.state != 'running'

    def _renew(self):
        with SessionLocal.begin() as session:
            row = session.get(Task, self.key, with_for_update=True, populate_existing=True)
            if not self._owns(row) or row.state != 'running':
                return False
            row.lease_until = utcnow() + LEASE
            return True

    def _update(self, *, finish=False, retry_at=None, **changes):
        return retry_transient(lambda: self._update_once(finish, retry_at, dict(changes)),
                               action='saving application task progress')

    def _update_once(self, finish, retry_at, changes):
        with SessionLocal.begin() as session:
            row = session.get(Task, self.key, with_for_update=True, populate_existing=True)
            if not self._owns(row):
                return False
            if finish and row.state == 'cancelling':
                changes = {'state': 'cancelled', 'stage': 'cancelled', 'next_attempt_at': None}
                retry_at = None
            elif row.state != 'running':
                return False
            if changes.get('state') == 'failed' or retry_at is not None:
                changes['failed_stage'] = row.record.get('stage')
            if changes.get('state') == 'failed':
                changes['state'] = _failure_state(row.record)
            if retry_at is not None:
                changes['next_attempt_at'] = retry_at.isoformat()
            _store(row, **changes)
            row.lease_token = None if finish else self.token
            row.lease_until = None if finish else utcnow() + LEASE
            row.next_attempt_at = retry_at if finish else None
            self._renewal.reset()
            return True

    def __call__(self, stage):
        self.stages[stage] = time.time()
        if not self._update(stage=stage, stages=self.stages):
            raise http_exception(409, 'Preparation cancelled.')

    def checkpoint(self, name, value):
        self.checkpoints[name] = value
        if not self._update(checkpoints=self.checkpoints):
            raise http_exception(409, 'Preparation cancelled.')

    def load(self, name):
        return self.checkpoints.get(name)

    def fenced(self, session):
        row = session.get(Task, self.key, with_for_update=True, populate_existing=True)
        return row if self._owns(row) and row.state == 'running' else None

    def store(self, session, row, **changes):
        _store(row, **changes)
        row.lease_until = utcnow() + LEASE
        self.record.update(changes)
        self._renewal.reset()


def process_once(run):
    claimed = _claim()
    if claimed is None:
        return False
    key, token, record = claimed
    progress = Progress(key, token, record.get('checkpoints') or {}, task_id=record['id'], record=record)
    v2 = record.get('kind') in V2_KINDS
    try:
        if not v2:
            raise TaskError('obsolete_preparation', 'Start a new preparation to use the current document editor.')
        result = run(key[0], record['request'], progress)
    except http_exception_types() as error:
        detail = error.detail if isinstance(error.detail, str) else 'Could not prepare this application.'
        code = 'cancelled' if error.status_code == 409 and detail == 'Preparation cancelled.' else f'http_{error.status_code}'
        progress._update(finish=True, state='failed', stage='failed', error=detail, error_code=code)
    except Exception as error:
        code, retryable, message = classify(error)
        attempts = int(record.get('attempts') or 1)
        delay = retry_delay(attempts) if retryable else None
        if delay is not None:
            LOG.warning('Application task %s attempt %s failed (%s); retrying in %s',
                        record.get('kind'), attempts, code, delay)
            progress._update(finish=True, retry_at=utcnow() + delay, state='running', stage='retry_wait',
                             error_code=code, error=message)
        else:
            if code == 'unexpected':
                LOG.error('Application preparation failed unexpectedly (%s)', type(error).__name__)
            else:
                LOG.warning('Application task %s failed (%s)', record.get('kind') or 'legacy', code)
            progress._update(finish=True, state='failed', stage='failed', error=message, error_code=code)
    else:
        progress._update(finish=True, state='completed', stage='completed', result=result,
                         error_code=None, error=None, failed_stage=None)
    return True


HELD_DRAFT_SQL = """
    COALESCE(jsonb_typeof(t.record::jsonb->'held') = 'object'
             AND t.record::jsonb->'held' <> '{}'::jsonb, false)
"""

_PRUNE_PREP_TASKS_SQL = text(f"""
    WITH victims AS (
        SELECT profile_id, job_id
          FROM application_document_preparation_tasks t
         WHERE state NOT IN ('running', 'cancelling')
           AND updated_at < :cutoff
           AND NOT ({HELD_DRAFT_SQL})
         ORDER BY updated_at ASC, profile_id ASC, job_id ASC
         LIMIT :limit
         FOR UPDATE SKIP LOCKED
    )
    DELETE FROM application_document_preparation_tasks t
     USING victims v
     WHERE t.profile_id = v.profile_id
       AND t.job_id = v.job_id
""")

_PRUNE_RENDER_TASKS_SQL = text("""
    WITH victims AS (
        SELECT profile_id, job_id, kind, version, template
          FROM application_render_tasks
         WHERE state = 'failed'
           AND updated_at < :cutoff
         ORDER BY updated_at ASC, profile_id ASC, job_id ASC, kind ASC, version ASC, template ASC
         LIMIT :limit
         FOR UPDATE SKIP LOCKED
    )
    DELETE FROM application_render_tasks rt
     USING victims v
     WHERE rt.profile_id = v.profile_id
       AND rt.job_id = v.job_id
       AND rt.kind = v.kind
       AND rt.version = v.version
       AND rt.template = v.template
""")


def prune_finished(
    *,
    now=None,
    retention: timedelta | None = None,
    batch_size: int = 500,
    session=None,
) -> tuple[int, int]:
    if session is None:
        from hiring_scraper.app.cleanup import _try_cleanup_lock, flat_batch_size, task_days

        with SessionLocal.begin() as owned_session:
            if not _try_cleanup_lock(owned_session):
                return 0, 0
            return prune_finished(
                now=now, retention=retention if retention is not None else timedelta(days=task_days()),
                batch_size=min(batch_size, flat_batch_size()), session=owned_session,
            )

    cutoff = (now or utcnow()) - (RETENTION if retention is None else retention)
    limit = max(1, int(batch_size))
    params = {'cutoff': cutoff, 'limit': limit}
    prep = session.execute(_PRUNE_PREP_TASKS_SQL, params)
    renders = session.execute(_PRUNE_RENDER_TASKS_SQL, params)
    return int(prep.rowcount or 0), int(renders.rowcount or 0)


def render_failure_detail(code):
    return {
        'render_verification_failed': 'The PDF did not pass its readability checks. Review the name, contact details and text before retrying.',
        'document_too_large': 'The document is too large to export as a PDF. Shorten it and try again.',
        'render_unavailable': 'PDF rendering is unavailable on this server.',
        'timeout': 'PDF rendering timed out. Try again.',
    }.get(code, 'This document could not be rendered. Try again, or edit the document.')


def render_status(session, profile_id, job_id, kind, version, template):
    row = session.get(RenderTask, (profile_id, job_id, kind, version, template))
    return None if row is None else {'state': row.state, 'attempts': row.attempts, 'error_code': row.error_code}


def enqueue_render(session, profile_id, job_id, kind, version, template, *, retry=False):
    from hiring_scraper.app.database import dialect_insert
    now = utcnow()
    insert = dialect_insert(session)
    session.execute(insert(RenderTask).values(
        profile_id=profile_id, job_id=job_id, kind=kind, version=version, template=template,
        state='queued', attempts=0, available_at=now, updated_at=now,
    ).on_conflict_do_nothing())
    row = session.get(RenderTask, (profile_id, job_id, kind, version, template),
                      with_for_update=True, populate_existing=True)
    if row.state == 'failed' and retry:
        row.state, row.attempts, row.available_at = 'queued', 0, now
        row.error_code = row.lease_token = None
        row.updated_at = now
    return {'state': row.state, 'attempts': row.attempts, 'error_code': row.error_code}


def _claim_render():
    now = utcnow()
    with SessionLocal.begin() as session:
        row = session.scalars(select(RenderTask).where(RenderTask.available_at <= now)
                              .order_by(RenderTask.available_at).limit(1)
                              .with_for_update(skip_locked=True)).first()
        if row is None:
            return None
        key = (row.profile_id, row.job_id, row.kind, row.version, row.template)
        if session.get(ApplicationDocumentRender, key) is not None:
            session.delete(row)
            return None
        if row.attempts >= MAX_ATTEMPTS:
            row.state, row.available_at, row.lease_token = 'failed', None, None
            row.error_code, row.updated_at = 'lease_expired', now
            return None
        document = session.get(ApplicationDocument, (row.profile_id, row.job_id, row.kind, row.version))
        row.state, row.attempts = 'running', row.attempts + 1
        row.lease_token = uuid4().hex
        row.available_at = now + RENDER_LEASE
        row.updated_at = now
        return key, row.lease_token, row.attempts, document.body


def _finish_render(key, token, result=None, *, retry_at=None, error_code=None):
    from hiring_scraper.app.database import dialect_insert
    with SessionLocal.begin() as session:
        if result is not None:
            if key[2] == 'cv' and not hold_profiles(session, [key[0]]):
                return False
            document = session.get(ApplicationDocument, key[:4],
                                   with_for_update={'read': True, 'key_share': True})
            if document is None:
                return False
        row = session.get(RenderTask, key, with_for_update=True, populate_existing=True)
        if row is None or row.lease_token != token:
            return False
        if result is not None:
            from hiring_scraper.app.application_documents_v2 import render_key

            if render_key(session, key[0], key[2], document.body) != key[4]:
                session.delete(row)
                return False
            insert = dialect_insert(session)
            profile_id, job_id, kind, version, template = key
            session.execute(insert(ApplicationDocumentRender).values(
                profile_id=profile_id, job_id=job_id, kind=kind, version=version, template=template,
                pdf=result.pdf, pages=result.pages, checks=list(result.checks or []), created_at=utcnow(),
            ).on_conflict_do_nothing())
            session.delete(row)
            return True
        row.lease_token = None
        row.error_code = error_code
        row.updated_at = utcnow()
        if retry_at is not None:
            row.state, row.available_at = 'queued', retry_at
        else:
            row.state, row.available_at = 'failed', None
        return True


def process_render_once(render):
    from hiring_scraper.app.application_pdf import export_verified

    claimed = _claim_render()
    if claimed is None:
        return False
    key, token, attempts, body = claimed
    try:
        result = render(key[0], key[2], body)
        if not export_verified(result.checks):
            raise TaskError('render_verification_failed', 'The PDF did not pass its readability checks.')
    except Exception as error:
        code, retryable, _ = classify(error)
        delay = retry_delay(attempts, RENDER_BACKOFF) if retryable else None
        LOG.warning('Document render attempt %s failed (%s)', attempts, code)
        retry_transient(lambda: _finish_render(
            key, token, retry_at=utcnow() + delay if delay else None, error_code=code),
            action='recording a render failure')
    else:
        retry_transient(lambda: _finish_render(key, token, result), action='storing a rendered PDF')
    return True


def __getattr__(name: str):
    if name == 'HTTPException':
        from fastapi import HTTPException
        return HTTPException
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
