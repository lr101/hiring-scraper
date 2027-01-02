import logging
import os
import threading
import time

from hiring_scraper.app import application_preparation_queue as queue
from hiring_scraper.app.database import log_worker_failure

LOG = logging.getLogger(__name__)
DEFAULT_LANES = 2
MAX_LANES = 2
DEFAULT_PARALLEL_QUOTA_PERCENT = 70
QUOTA_CHECK_SECONDS = 60
EXTRA_LANE_IDLE_SECONDS = 2


def _bounded_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return min(high, max(low, value))


def lanes() -> int:
    return _bounded_env('RADIUS_PREPARATION_LANES', DEFAULT_LANES, 1, MAX_LANES)


class SpareQuota:
    """Whether measured AI usage is low enough for a second preparation; unknown usage never is."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.next_check = float('-inf')
        self.available = False

    def check(self) -> bool:
        if self.clock() >= self.next_check:
            from hiring_scraper.app import codex_runtime

            limit = _bounded_env('RADIUS_PARALLEL_PREPARATION_QUOTA_PERCENT', DEFAULT_PARALLEL_QUOTA_PERCENT, 1, 100)
            try:
                usage = codex_runtime.subscription_usage(limit_percent=limit)
                self.available = bool(usage.get('available') and usage.get('allowed'))
            except Exception as error:
                LOG.warning('Could not read AI usage; preparing one application at a time (%s)', type(error).__name__)
                self.available = False
            self.next_check = self.clock() + QUOTA_CHECK_SECONDS
        return self.available


def run(profile_id, payload, progress):
    from hiring_scraper.app import application_documents_v2 as documents
    kind = getattr(progress, 'kind', None)
    if kind == 'prepare':
        return documents.run_prepare(profile_id, payload, progress)
    if kind == 'revise':
        return documents.run_revise(profile_id, payload, progress)
    raise queue.TaskError('unknown_kind', 'This task type is not supported by this server version.')


def render(profile_id, kind, body):
    from hiring_scraper.app import application_documents_v2 as documents
    return documents.render_for_worker(profile_id, kind, body)


def _render_loop(stop: threading.Event):
    while not stop.is_set():
        try:
            busy = queue.process_render_once(render)
        except Exception as error:
            log_worker_failure(LOG, 'Render lane cycle failed', error)
            busy = False
        if not busy:
            stop.wait(1)


def _form_inspection_loop(stop: threading.Event):
    from hiring_scraper.app import form_inspection

    while not stop.is_set():
        try:
            busy = form_inspection.process_form_inspection_once()
        except Exception as error:
            log_worker_failure(LOG, 'Form inspection lane cycle failed', error)
            busy = False
        if not busy:
            stop.wait(2)


def process_extra_once(quota: SpareQuota) -> bool:
    return queue.has_parallel_work() and quota.check() and queue.process_once(run)


def _extra_lane_loop(stop: threading.Event):
    quota = SpareQuota()
    while not stop.is_set():
        try:
            busy = process_extra_once(quota)
        except Exception as error:
            log_worker_failure(LOG, 'Second preparation lane cycle failed', error)
            busy = False
        if not busy:
            stop.wait(EXTRA_LANE_IDLE_SECONDS)


def main():
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    threading.Thread(target=_render_loop, args=(stop,), name='render-lane', daemon=True).start()
    threading.Thread(target=_form_inspection_loop, args=(stop,), name='form-inspection-lane', daemon=True).start()
    if lanes() > 1:
        threading.Thread(target=_extra_lane_loop, args=(stop,), name='preparation-lane-2', daemon=True).start()
    next_cleanup = time.monotonic()
    while True:
        try:
            if time.monotonic() >= next_cleanup:
                queue.prune_finished()
                next_cleanup = time.monotonic() + 3600
            busy = queue.process_once(run)
        except Exception as error:
            log_worker_failure(LOG, 'Preparation lane cycle failed', error)
            busy = False
        if not busy:
            time.sleep(1)


if __name__ == '__main__':
    main()
