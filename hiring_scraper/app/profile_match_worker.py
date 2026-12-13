from __future__ import annotations

import logging
import signal
import threading
import time

from hiring_scraper.app import cleanup, scrape_filter
from hiring_scraper.app.auto_preparation import prepare_once
from hiring_scraper.app.database import log_worker_failure
from hiring_scraper.app.job_search import (
    ProfileIndexChanged,
    refresh_dirty_job_matches_once,
    refresh_profile_match_indexes_once,
)

LOG = logging.getLogger(__name__)
POLL_SECONDS = 2
STOP = threading.Event()


def _run_match_stage(refresh) -> tuple[bool, bool]:
    try:
        return bool(refresh()), False
    except ProfileIndexChanged:
        LOG.warning("Matching inputs changed; retrying the affected page next cycle")
    except Exception as error:
        log_worker_failure(LOG, "Could not refresh profile matches; retrying next cycle", error)
    return False, True


def install_stop_handlers(stop: threading.Event = STOP) -> bool:
    if threading.current_thread() is not threading.main_thread():
        return False

    def handle(signum, _frame) -> None:
        if stop.is_set():
            raise SystemExit(128 + signum)
        LOG.info("Received %s; finishing the current match cycle before exiting", signal.Signals(signum).name)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handle)
    return True


def run_cycle(state: dict) -> bool:
    index_worked, index_failed = _run_match_stage(refresh_profile_match_indexes_once)
    if STOP.is_set():
        return False
    dirty_worked, dirty_failed = _run_match_stage(refresh_dirty_job_matches_once)
    filter_worked, filter_failed = (False, False) if STOP.is_set() else _run_match_stage(scrape_filter.reconcile_once)
    if not STOP.is_set() and time.monotonic() >= state.get('next_preparation_attempt', 0.0):
        try:
            prepare_once()
        except Exception as error:
            log_worker_failure(LOG, 'Could not schedule automatic application preparation', error)
        state['next_preparation_attempt'] = time.monotonic() + 30
    if not STOP.is_set() and time.monotonic() >= state.get('next_cleanup_attempt', 0.0):
        delay = cleanup.cleanup_interval_seconds()
        try:
            counts = cleanup.cleanup_once(should_stop=STOP.is_set)
            if cleanup.is_busy(counts):
                delay = cleanup.cleanup_busy_seconds()
            total = sum(counts.values())
            if total > 0:
                summary = ', '.join(f'{name}={value}' for name, value in counts.items() if value)
                LOG.info('Background cleanup removed %s rows (%s)', total, summary)
        except Exception as error:
            log_worker_failure(LOG, 'Background cleanup failed; retrying next interval', error)
        state['next_cleanup_attempt'] = time.monotonic() + delay
    return bool(index_failed or dirty_failed or filter_failed
                or not (index_worked or dirty_worked or filter_worked))


def run_forever() -> None:
    state: dict = {}
    while not STOP.is_set():
        if run_cycle(state):
            STOP.wait(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    install_stop_handlers()
    LOG.info("profile match worker started")
    run_forever()
    LOG.info("profile match worker stopped")


if __name__ == '__main__':
    main()
