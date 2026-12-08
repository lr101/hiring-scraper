"""Background worker for automatic applications and manual-application sheet imports.

Loop order:
1. Import Google Sheet when due (runs even when auto-apply is disabled), then poll the
   application inbox when due and ``inbox_enabled`` is on.
2. Reconcile any leftover ``sending`` rows into ``uncertain`` (crash recovery, never retried).
3. Plan highest-scoring eligible candidates in a bounded batch.
4. Advance ``queued`` / ``preparing`` rows once their AI documents and verified PDFs exist.
5. Send at most one ``ready`` application per cycle, with a pause between sends.
6. Send one digest notification email for un-notified ``form_ready`` rows (requires
   ``settings.enabled``, ``NOTIFY_TO`` and SMTP; does not depend on live mode or
   ``RADIUS_AUTO_APPLY_LIVE``).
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
from hiring_scraper.auto_apply_inbox import ImapPollError, imap_config

LOG = logging.getLogger(__name__)
POLL_SECONDS = max(2, int(os.getenv('AUTO_APPLY_POLL_SECONDS', '10')))
SEND_PAUSE_SECONDS = max(0, int(os.getenv('AUTO_APPLY_SEND_PAUSE_SECONDS', '30')))
INBOX_POLL_SECONDS = max(30, int(os.getenv('AUTO_APPLY_INBOX_POLL_SECONDS', '300')))
RECONCILE_INTERVAL_SECONDS = max(10, int(os.getenv('AUTO_APPLY_RECONCILE_INTERVAL_SECONDS', '60')))
STOP = threading.Event()


def install_stop_handlers(stop: threading.Event = STOP) -> bool:
    """SIGTERM/SIGINT set ``stop``; a second signal exits at once. Main thread only."""
    if threading.current_thread() is not threading.main_thread():
        return False

    def handle(signum, _frame) -> None:
        if stop.is_set():
            raise SystemExit(128 + signum)
        LOG.info('Received %s; finishing current auto-apply step before exiting', signal.Signals(signum).name)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handle)
    return True


def import_sheet_if_due(*, session_factory=None, fetch_fn=None) -> bool:
    """Import the configured Google Sheet when its interval has elapsed."""
    factory = session_factory or SessionLocal
    now = utcnow()
    with factory() as session:
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.sheet_url:
            return False
        interval = timedelta(minutes=max(5, int(settings.sheet_interval_minutes or 30)))
        if settings.sheet_last_attempt_at is not None and now - settings.sheet_last_attempt_at < interval:
            return False
        sheet_url = settings.sheet_url
    result = auto_apply.import_sheet_now(session_factory=factory, sheet_url=sheet_url, fetch_fn=fetch_fn)
    if result.get('coalesced'):
        LOG.info('Manual application sheet import already running; coalesced')
        return False
    if result.get('discarded'):
        LOG.info('Manual application sheet fetch was stale (a newer import published); discarded')
        return False
    LOG.info('Imported manual application sheet: %s rows (%s matched)', result['imported'], result['matched'])
    return True


def poll_inbox_if_due(*, session_factory=None, imap_factory=None) -> bool:
    """Poll the configured IMAP application inbox every 5 minutes (read-only).

    Round 5 (1.2): only when the applicant switched the inbox on (``inbox_enabled``); the
    ``RADIUS_APPLY_IMAP_*`` variables alone never start IMAP polling or model calls.
    """
    factory = session_factory or SessionLocal
    with factory() as session:
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.inbox_enabled:
            return False
    if imap_config() is None:
        return False
    now = utcnow()
    with factory() as session:
        # Round 29 (item 1): the configured account's own cursor row.
        state = auto_apply_inbox.active_inbox_state(session)
        if state is not None and state.last_attempt_at is not None:
            if now - state.last_attempt_at < timedelta(seconds=INBOX_POLL_SECONDS):
                return False
    result = auto_apply_inbox.poll_inbox_once(session_factory=factory, imap_factory=imap_factory, now=now)
    if result.get('fetched') or result.get('ingested'):
        LOG.info('Polled application inbox: %s fetched (%s new)', result['fetched'], result['ingested'])
    return True


def run_cycle(
    state: dict,
    *,
    session_factory=None,
    fetch_fn=None,
    smtp_send_fn=None,
    imap_factory=None,
    send_pause_seconds: float | None = None,
) -> bool:
    """Run one worker pass; returns True when the loop should pause before the next cycle."""
    factory = session_factory or SessionLocal
    pause_between = SEND_PAUSE_SECONDS if send_pause_seconds is None else send_pause_seconds
    worked = False
    failed = False

    # 1. Import manual-application sheet when due (even when enabled=False).
    if not STOP.is_set():
        try:
            if import_sheet_if_due(session_factory=factory, fetch_fn=fetch_fn):
                worked = True
        except Exception as error:  # noqa: BLE001
            failed = True
            log_worker_failure(LOG, 'Auto-apply sheet import failed; keeping last good set', error)

    # 1b. Poll application inbox read-only when due and switched on (even when enabled=False).
    if not STOP.is_set():
        try:
            if poll_inbox_if_due(session_factory=factory, imap_factory=imap_factory):
                worked = True
        except ImapPollError as error:
            failed = True
            LOG.warning('Application inbox poll failed (%s); retrying next cycle', error.category)
        except Exception as error:  # noqa: BLE001
            failed = True
            log_worker_failure(LOG, 'Application inbox poll failed; retrying next cycle', error)

    # 2. Startup and periodic recovery: mark only 'sending' rows older than 45 minutes as 'uncertain'.
    now_mono = time.monotonic()
    if not STOP.is_set() and (not state.get('reconciled') or now_mono >= state.get('next_reconcile_at', 0.0)):
        try:
            recovered = auto_apply.reconcile_sending_once(session_factory=factory)
            if recovered:
                LOG.warning('Marked %s stale sending row(s) (>45 min) as uncertain', recovered)
                worked = True
            state['reconciled'] = True
            state['next_reconcile_at'] = now_mono + RECONCILE_INTERVAL_SECONDS
        except Exception as error:  # noqa: BLE001
            failed = True
            log_worker_failure(LOG, 'Could not reconcile sending rows; retrying next cycle', error)

    # Check master switch before planning/preparing/sending.
    if STOP.is_set():
        return False
    enabled = False
    try:
        with factory() as session:
            settings = session.get(AutoApplySettings, 1)
            enabled = bool(settings and settings.enabled)
    except Exception as error:  # noqa: BLE001
        failed = True
        log_worker_failure(LOG, 'Could not read auto-apply settings', error)

    if enabled:
        # 3. Plan eligible candidates (best score first, bounded batch).
        if not STOP.is_set():
            try:
                if auto_apply.plan_candidates_once(session_factory=factory):
                    worked = True
            except Exception as error:  # noqa: BLE001
                failed = True
                log_worker_failure(LOG, 'Could not plan auto-apply candidates', error)

        # 4. Advance queued / preparing rows once documents & PDFs exist.
        if not STOP.is_set():
            try:
                if auto_apply.advance_preparing_once(session_factory=factory):
                    worked = True
            except Exception as error:  # noqa: BLE001
                failed = True
                log_worker_failure(LOG, 'Could not advance preparing auto-apply rows', error)

        # 5. Send at most one ready application per cycle, with a pause between sends.
        if not STOP.is_set() and time.monotonic() >= state.get('next_send_at', 0.0):
            try:
                outcome = auto_apply.send_next_ready_once(
                    session_factory=factory,
                    smtp_send_fn=smtp_send_fn,
                )
                if outcome and outcome not in ('noop', 'deferred'):
                    worked = True
                    if outcome in ('sent', 'dry_run_done', 'uncertain', 'needs_manual'):
                        state['next_send_at'] = time.monotonic() + pause_between
            except Exception as error:  # noqa: BLE001
                failed = True
                log_worker_failure(LOG, 'Auto-apply send step failed; retrying next cycle', error)

        # 6. Send one digest notification email per cycle for un-notified form_ready rows
        # (requires settings.enabled + NOTIFY_TO + SMTP; does not need live mode or RADIUS_AUTO_APPLY_LIVE).
        if not STOP.is_set():
            try:
                notified = auto_apply.send_form_ready_notifications_once(
                    session_factory=factory,
                    smtp_send_fn=smtp_send_fn,
                )
                if notified:
                    LOG.info('Sent form-ready digest notification for %s application(s)', notified)
                    worked = True
            except Exception as error:  # noqa: BLE001
                failed = True
                log_worker_failure(LOG, 'Form-ready digest notification failed; retrying next cycle', error)

    return bool(failed or not worked)


def run_once(*, session_factory=None) -> bool:
    """Single idle-safe cycle helper (also used by PostgreSQL idle-cost checks)."""
    return not run_cycle({'reconciled': False}, session_factory=session_factory)


def run_forever() -> None:
    state: dict = {'reconciled': False, 'next_send_at': 0.0}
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
