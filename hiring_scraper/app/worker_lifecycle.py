"""Graceful stop signals and lease heartbeats shared by the background workers."""
from __future__ import annotations

import logging
import signal
import sys
import threading
from collections.abc import Callable

LOG = logging.getLogger("hiring_scraper.worker_lifecycle")


def install_stop_handlers(stop: threading.Event, *, name: str = "worker") -> bool:
    """Turn the first SIGTERM/SIGINT into ``stop.set()`` so the loop drains.

    The worker finishes its current unit of work (and its transaction) and then
    exits instead of dying mid-write. A second signal falls back to the default
    behaviour, so an operator can still force the process down. Signal handlers
    can only be installed from the main thread; elsewhere this is a no-op and
    returns False.
    """
    if threading.current_thread() is not threading.main_thread():
        return False

    def handle(signum, frame):  # noqa: ARG001 - signal handler signature
        if stop.is_set():
            LOG.warning("%s received a second stop signal; exiting now", name)
            if signum == signal.SIGINT:
                raise KeyboardInterrupt
            sys.exit(128 + signum)
        LOG.info("%s received %s; finishing the current work before exiting",
                 name, signal.Signals(signum).name)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handle)
    return True


class LeaseHeartbeat:
    """Renew a database lease from a daemon thread while long work runs.

    ``renew`` returns False once the lease is no longer ours (stopping the
    heartbeat); exceptions are logged and retried on the next beat, because a
    transient database error must not abort a healthy crawl. Use as a context
    manager so the thread always stops in ``finally``.
    """

    def __init__(self, renew: Callable[[], bool | None], interval_seconds: float, *, name: str = "lease") -> None:
        self.renew = renew
        self.interval = max(0.01, float(interval_seconds))
        self.name = name
        self.beats = 0
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                kept = self.renew()
            except Exception:  # noqa: BLE001 - keep crawling; the next beat retries
                LOG.warning("%s heartbeat failed; retrying on the next beat", self.name, exc_info=True)
                continue
            self.beats += 1
            if kept is False:
                self.lost = True
                LOG.warning("%s lease is no longer owned; heartbeat stopped", self.name)
                return

    def start(self) -> "LeaseHeartbeat":
        self._thread = threading.Thread(target=self._run, name=f"{self.name}-heartbeat", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self.interval))

    def __enter__(self) -> "LeaseHeartbeat":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()
