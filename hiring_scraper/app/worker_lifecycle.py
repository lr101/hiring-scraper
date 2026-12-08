"""Graceful stop signals and lease heartbeats shared by the background workers."""
from __future__ import annotations

import logging
import os
import random
import signal
import sys
import threading
import time
from collections.abc import Callable

LOG = logging.getLogger("hiring_scraper.worker_lifecycle")


# After the first stop signal the worker gets this long to drain before the
# process exits anyway. Every claim is lease-based, so abandoned work is
# recovered when its lease expires; a crawl or a database call stuck behind a
# slow disk must not hold up `docker stop` (compose stop_grace_period is 15 s).
STOP_GRACE_SECONDS = max(1.0, float(os.getenv("WORKER_STOP_GRACE_SECONDS", "8")))


def _stderr(message: str) -> None:
    try:
        os.write(2, message.encode("utf-8", "replace"))
    except OSError:
        pass


def install_stop_handlers(stop: threading.Event, *, name: str = "worker",
                          grace_seconds: float | None = None) -> bool:
    """Turn the first SIGTERM/SIGINT into ``stop.set()`` so the loop drains.

    The worker finishes its current unit of work (and its transaction) if it
    can do so within ``grace_seconds`` (WORKER_STOP_GRACE_SECONDS); after that
    the process exits regardless. A second signal exits immediately. Signal
    handlers can only be installed from the main thread; elsewhere this is a
    no-op and returns False. ``grace_seconds=0`` disables the deadline.

    The handler itself only writes one byte to a pipe. A watchdog thread
    started here does everything that takes a lock (``stop.set()``, logging)
    and owns the deadline: the signal can arrive while the main thread holds
    the event's or a log handler's lock, and the deadline must still fire.
    """
    grace = STOP_GRACE_SECONDS if grace_seconds is None else grace_seconds
    if threading.current_thread() is not threading.main_thread():
        return False
    read_fd, write_fd = os.pipe()
    signalled: list[int] = []

    def request_stop(signum: int) -> None:
        LOG.info("%s received %s; finishing the current work for up to %.0fs before exiting",
                 name, signal.Signals(signum).name, grace)
        stop.set()

    def watchdog() -> None:
        signum = os.read(read_fd, 1)[0]
        # stop.set() and logging can block on a lock the interrupted thread
        # holds; the deadline below must not wait for them.
        threading.Thread(target=request_stop, args=(signum,), name=f"{name}-stop", daemon=True).start()
        if grace <= 0:
            return
        time.sleep(grace)
        # No logging here: a thread stuck inside a log handler holds its lock.
        _stderr(f"{name} did not stop within {grace:.0f}s; exiting and leaving leased work to expire\n")
        os._exit(0)

    threading.Thread(target=watchdog, name=f"{name}-stop-deadline", daemon=True).start()

    def handle(signum, frame):  # noqa: ARG001 - signal handler signature
        if signalled:
            _stderr(f"{name} received a second stop signal; exiting now\n")
            if signum == signal.SIGINT:
                raise KeyboardInterrupt
            sys.exit(128 + signum)
        signalled.append(signum)
        os.write(write_fd, bytes([signum]))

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


class Backoff:
    """Poll delay that grows while there is no work or the database is unavailable.

    ``idle()`` stretches the idle poll from ``base`` towards ``idle_max`` so a
    quiet worker stops hammering claim queries; ``failure()`` grows faster and
    further (database restart, crash recovery, ``57P03``) with jitter so seven
    workers do not reconnect in lockstep. ``reset()`` after real work.
    """

    def __init__(self, base: float, *, idle_max: float, failure_max: float = 120.0) -> None:
        self.base = max(0.01, float(base))
        self.idle_max = max(self.base, float(idle_max))
        self.failure_max = max(self.base, float(failure_max))
        self.idle_streak = 0
        self.failure_streak = 0

    def reset(self) -> None:
        self.idle_streak = 0
        self.failure_streak = 0

    # Streaks stop counting long after every delay has reached its cap, so a
    # worker idle for days never raises 1.5 ** n past float range.
    _STREAK_CAP = 64

    def idle(self) -> float:
        self.failure_streak = 0
        delay = min(self.idle_max, self.base * (1.5 ** self.idle_streak))
        self.idle_streak = min(self.idle_streak + 1, self._STREAK_CAP)
        return delay

    def failure(self) -> float:
        delay = min(self.failure_max, self.base * (2.0 ** self.failure_streak))
        self.failure_streak = min(self.failure_streak + 1, self._STREAK_CAP)
        return delay * random.uniform(0.75, 1.25)
