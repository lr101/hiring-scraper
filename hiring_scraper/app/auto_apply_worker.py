"""Background worker for auto-apply, the sheet import and the read-only inbox.

Each cycle: import the sheet when due and poll the inbox when due (both also while auto-apply is
off), mark stale ``sending`` rows ``uncertain``, then, when auto-apply is enabled, plan, prepare,
submit at most one email or website application (with a pause between attempts) and send a batched update digest when due.
"""
from __future__ import annotations

from datetime import timedelta
import logging
import os
import signal
import threading
import time

from hiring_scraper.app import auto_apply, auto_apply_inbox
from hiring_scraper.app.database import SessionLocal, log_worker_failure
from hiring_scraper.app.models import AutoApplySettings, utcnow

LOG = logging.getLogger(__name__)
POLL_SECONDS = max(2, int(os.getenv('AUTO_APPLY_POLL_SECONDS', '10')))
SEND_PAUSE_SECONDS = max(0, int(os.getenv('AUTO_APPLY_SEND_PAUSE_SECONDS', '30')))
STOP = threading.Event()


def install_stop_handlers(stop: threading.Event = STOP) -> bool:
    """SIGTERM/SIGINT set ``stop``; a second signal exits at once. Main thread only."""
    if threading.current_thread() is not threading.main_thread():
        return False

    def handle(signum, _frame) -> None:
        if stop.is_set():
            raise SystemExit(128 + signum)
        LOG.info('Received %s; finishing the current auto-apply step', signal.Signals(signum).name)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handle)
    return True


def import_sheet_if_due(*, session_factory=None, fetch_fn=None) -> bool:
    factory = session_factory or SessionLocal
    with factory() as session:
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.sheet_url:
            return False
        interval = timedelta(minutes=max(5, int(settings.sheet_interval_minutes or 30)))
        if settings.sheet_last_attempt_at is not None and utcnow() - settings.sheet_last_attempt_at < interval:
            return False
        sheet_url = settings.sheet_url
    result = auto_apply.import_sheet_now(session_factory=factory, sheet_url=sheet_url, fetch_fn=fetch_fn)
    if result.get('coalesced') or result.get('discarded'):
        return False
    LOG.info('Imported application sheet: %s rows (%s matched)', result['imported'], result['matched'])
    return True


def poll_inbox_if_due(*, session_factory=None, connect=None) -> bool:
    """Poll the inbox every 5 minutes, only when the applicant switched it on."""
    factory = session_factory or SessionLocal
    with factory() as session:
        if not auto_apply_inbox.inbox_enabled(session):
            return False
        state = auto_apply_inbox.inbox_state(session)
        if (state is not None and state.last_attempt_at is not None
                and utcnow() - state.last_attempt_at < timedelta(seconds=auto_apply_inbox.INBOX_POLL_SECONDS)):
            return False
    result = auto_apply_inbox.poll_inbox_once(session_factory=factory, connect=connect)
    if result['error']:
        LOG.warning('Application inbox poll stopped (%s); retrying next poll', result['error'])
    return True


def run_cycle(state: dict, *, session_factory=None, fetch_fn=None, smtp_connect=None, imap_connect=None,
              send_pause_seconds: float | None = None) -> bool:
    """One pass; returns True when the loop should wait before the next cycle."""
    factory = session_factory or SessionLocal
    worked = failed = False

    def step(label: str, fn) -> object:
        nonlocal worked, failed
        if STOP.is_set():
            return None
        try:
            result = fn()
        except Exception as error:  # noqa: BLE001 - every step retries on the next cycle
            failed = True
            log_worker_failure(LOG, f'Auto-apply {label} failed; retrying next cycle', error)
            return None
        worked = worked or (bool(result) and result not in ('noop', 'deferred'))
        return result

    step('sheet import', lambda: import_sheet_if_due(session_factory=factory, fetch_fn=fetch_fn))
    step('inbox poll', lambda: poll_inbox_if_due(session_factory=factory, connect=imap_connect))
    step('reconcile', lambda: auto_apply.reconcile_sending_once(session_factory=factory))
    with factory() as session:
        settings = session.get(AutoApplySettings, 1)
        enabled = bool(settings and settings.enabled)
    if enabled:
        step('planning', lambda: auto_apply.plan_candidates_once(session_factory=factory))
        step('preparing', lambda: auto_apply.advance_preparing_once(session_factory=factory))
        if time.monotonic() >= state.get('next_send_at', 0.0):
            outcome = step('send', lambda: auto_apply.send_next_ready_once(session_factory=factory,
                                                                          smtp_connect=smtp_connect))
            if outcome in ('sent', 'dry_run_done', 'uncertain', 'needs_manual'):
                pause = SEND_PAUSE_SECONDS if send_pause_seconds is None else send_pause_seconds
                state['next_send_at'] = time.monotonic() + pause
        step('digest', lambda: auto_apply.send_form_ready_notifications_once(
            session_factory=factory, smtp_connect=smtp_connect, respect_interval=True,
        ))
    return failed or not worked


def run_once(*, session_factory=None) -> bool:
    """One idle-safe cycle (used by the PostgreSQL idle-cost check)."""
    return not run_cycle({}, session_factory=session_factory)


def run_forever() -> None:
    state: dict = {}
    while not STOP.is_set():
        if run_cycle(state):
            STOP.wait(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    install_stop_handlers()
    LOG.info('auto-apply worker started')
    run_forever()
    LOG.info('auto-apply worker stopped')


if __name__ == '__main__':
    main()
