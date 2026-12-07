"""Render public, JavaScript-driven job pages without evading access controls."""
from __future__ import annotations

import atexit
import os
import queue
import re
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from urllib.parse import urlsplit
from .challenges import is_bot_challenge


BROWSER_REQUEST_LIMIT = 40
BROWSER_CLIENT_REQUEST_BUDGET = BROWSER_REQUEST_LIMIT + 5  # allow the initial six-hop redirect chain
_MAX_HTML_BYTES = 3_000_000
_MAX_PAGES_PER_BROWSER = 25
_BLOCKED_RESOURCE_TYPES = {"font", "image", "media", "websocket"}
# Every render in this process shares at most this many Chromium instances, no
# matter how many crawl threads ask for one. Each slot is a long-lived thread
# that owns its Playwright driver and browser (the sync API is thread-bound);
# callers hand renders to it and wait. One headless shell needs about
# 150-300 MB, so keep this small inside a 768 MB worker.
BROWSER_SLOTS = min(4, max(1, int(os.getenv("BROWSER_RENDER_SLOTS", "1"))))
# Close an idle browser (and its driver) so a quiet worker holds no Chromium.
BROWSER_IDLE_SECONDS = max(1.0, float(os.getenv("BROWSER_IDLE_SECONDS", "60")))
# Upper bound on queueing plus rendering for one page; goto, network idle and
# each proxied request carry their own shorter timeouts.
_RENDER_WAIT_SECONDS = 180.0
_LAUNCH_ARGS = [
    "--disable-dev-shm-usage",
    "--disable-gpu",
    # Bound renderer processes and each renderer's JavaScript heap. Site
    # isolation stays on, and Playwright's own --disable-features list is not
    # overridden.
    "--renderer-process-limit=2",
    "--js-flags=--max-old-space-size=256",
]
# After a caller gives up waiting, the render may still be running on its
# slot: give it this long to notice the cancel flag and stop using the
# caller's HTTP client before the crawl continues with it.
_CANCEL_GRACE_SECONDS = 40.0


class _BrowserSlot:
    """One thread that owns a Playwright driver and at most one Chromium."""

    def __init__(self, pool: "_BrowserPool", index: int):
        self.pool = pool
        self.session: dict | None = None
        self.thread = threading.Thread(target=self._run, name=f"browser-slot-{index}", daemon=True)
        self.thread.start()

    def _browser(self, sync_playwright):
        session = self.session
        if session is not None:
            browser = session["browser"]
            connected = getattr(browser, "is_connected", None)
            still_alive = connected() if callable(connected) else True
            if (session["factory"] is sync_playwright and still_alive
                    and session["uses"] < _MAX_PAGES_PER_BROWSER):
                session["uses"] += 1
                return browser
            self.reset()
        manager = sync_playwright()
        playwright = manager.__enter__()
        try:
            browser = playwright.chromium.launch(headless=True, chromium_sandbox=True, args=list(_LAUNCH_ARGS))
        except Exception:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass
            raise
        self.session = {"factory": sync_playwright, "manager": manager, "browser": browser, "uses": 1}
        self.pool.launches += 1
        return browser

    def reset(self) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        try:
            session["browser"].close()
        except Exception:
            pass
        try:
            session["manager"].__exit__(None, None, None)
        except Exception:
            pass

    def _run(self) -> None:
        tasks = self.pool.tasks
        try:
            while True:
                with self.pool.lock:
                    self.pool.idle += 1
                try:
                    task = tasks.get(timeout=BROWSER_IDLE_SECONDS if self.session is not None else None)
                except queue.Empty:
                    self.reset()
                    continue
                finally:
                    with self.pool.lock:
                        self.pool.idle -= 1
                if task is None:
                    return
                function, args, future = task
                task = None
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(function(self, *args))
                    except BaseException as error:  # noqa: BLE001 - reported to the waiting crawl
                        self.reset()
                        future.set_exception(error)
                # Drop the finished crawl's client and result before idling.
                function = args = future = None
        finally:
            self.reset()


class _BrowserPool:
    def __init__(self, slots: int):
        self.slots = slots
        self.tasks: queue.Queue = queue.Queue()
        self.workers: list[_BrowserSlot] = []
        self.launches = 0
        self.idle = 0
        self._closed_workers: list[_BrowserSlot] = []
        self.lock = threading.Lock()
        self.closed = False

    def submit(self, function, *args) -> Future:
        future: Future = Future()
        with self.lock:
            if self.closed:
                raise RuntimeError("The browser pool is shut down.")
            # Start slots lazily: a worker that never renders never starts
            # Chromium, and a second slot starts only when the first is busy.
            if len(self.workers) < self.slots and self.tasks.qsize() >= self.idle:
                self.workers.append(_BrowserSlot(self, len(self.workers)))
            self.tasks.put((function, args, future))
        return future

    def alive(self) -> bool:
        return any(worker.thread.is_alive() for worker in self.workers or self._closed_workers)

    def close(self, timeout: float = 10.0) -> None:
        with self.lock:
            self.closed = True
            workers, self.workers = self.workers, []
            self._closed_workers = workers
            for _ in workers:
                self.tasks.put(None)
        deadline = time.monotonic() + timeout
        for worker in workers:
            worker.thread.join(max(0.0, deadline - time.monotonic()))


_POOL_LOCK = threading.Lock()
_POOL: _BrowserPool | None = None


_DRAINING: list[_BrowserPool] = []


def _pool() -> _BrowserPool:
    global _POOL
    with _POOL_LOCK:
        # A closed pool whose slot is still finishing a render keeps its
        # Chromium; do not start another one beside it.
        _DRAINING[:] = [pool for pool in _DRAINING if pool.alive()]
        if _DRAINING:
            raise RuntimeError("The headless browser is shutting down.")
        if _POOL is None or _POOL.closed:
            _POOL = _BrowserPool(BROWSER_SLOTS)
        return _POOL


def close_browser_pool(timeout: float = 10.0) -> None:
    """Close every cached headless Chromium session (shutdown and tests)."""
    global _POOL
    with _POOL_LOCK:
        pool, _POOL = _POOL, None
    if pool is not None:
        pool.close(timeout)
        if pool.alive():
            with _POOL_LOCK:
                _DRAINING.append(pool)


atexit.register(close_browser_pool)


def render_public_page(client, url: str, *, request_limit: int = BROWSER_REQUEST_LIMIT) -> tuple[dict, bytes]:
    """Fetch HTML, then render it with a bounded headless browser.

    The plain HTTP request is intentional: a 401/403, challenge, or rate limit is
    returned as-is and never followed by a browser attempt. All browser network
    requests are fetched by the client's address-pinned public HTTP transport,
    then supplied to Chromium through Playwright's route handler.
    """
    request_limit = max(1, min(BROWSER_REQUEST_LIMIT, int(request_limit)))
    metadata, initial_body = client.get(url)
    if metadata.get("state") == "bot_challenge":
        return metadata, initial_body
    if metadata.get("state") != "ok" or metadata.get("status") != 200:
        return metadata, initial_body

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {**metadata, "state": "browser_unavailable",
                "error": "Install the Playwright browser dependency to render this page."}, initial_body
    if getattr(os, "geteuid", lambda: 1)() == 0:
        return {**metadata, "state": "browser_unavailable",
                "error": "Run the scanner as an unprivileged user so Chromium can keep its sandbox enabled."}, initial_body

    final_url = metadata.get("final_url") or url
    cancelled = threading.Event()
    future = None
    try:
        future = _pool().submit(_render_in_slot, sync_playwright, client, final_url, metadata,
                                request_limit, cancelled)
        return future.result(timeout=_RENDER_WAIT_SECONDS)
    except FutureTimeout:
        # Queued: drop it. Running: its route handler aborts every further
        # request instead of calling the client, and navigation timeouts end
        # it soon after; wait for that so the crawl owns its client again.
        cancelled.set()
        if not future.cancel():
            try:
                future.result(timeout=_CANCEL_GRACE_SECONDS)
            except Exception:
                pass
        return {**metadata, "state": "browser_error",
                "error": "The headless browser did not finish rendering in time."}, b""
    except Exception as error:
        message = re.sub(r"\s+", " ", str(error)).strip()[:500]
        return {**metadata, "state": "browser_error",
                "error": message or "The headless browser could not render the page."}, b""


def _render_in_slot(slot: _BrowserSlot, sync_playwright, client, final_url: str, metadata: dict,
                    request_limit: int, cancelled: threading.Event | None = None) -> tuple[dict, bytes]:
    """Render on a browser slot's own thread; Playwright objects never leave it."""
    parsed_final = urlsplit(final_url)
    request_count = 0
    request_error = None
    challenge_detected = False
    context = None
    page = None
    try:
        browser = slot._browser(sync_playwright)
        context = browser.new_context(user_agent=client.user_agent, accept_downloads=False,
                                      ignore_https_errors=False, service_workers="block")
        page = context.new_page()
        page.set_default_navigation_timeout(20_000)

        def guard(route):
            nonlocal request_count, request_error, challenge_detected
            request = route.request
            if cancelled is not None and cancelled.is_set():
                request_error = "The render was cancelled."
                route.abort()
                return
            if request.resource_type in _BLOCKED_RESOURCE_TYPES:
                route.abort()
                return
            request_count += 1
            target = request.url
            if request_count > request_limit:
                request_error = "Rendered page exceeded its request limit."
                route.abort()
                return
            if request.method.upper() != "GET":
                request_error = "Rendered page attempted an unsupported HTTP method."
                route.abort()
                return
            parts = urlsplit(target)
            if (parts.scheme not in {"http", "https"} or not parts.hostname or
                    parts.username or parts.password or parts.port not in (None, 80, 443)):
                request_error = "Rendered page targeted an invalid or unsupported address."
                route.abort()
                return
            allowed_headers = {"accept", "accept-language", "origin", "referer"}
            headers = {key: value for key, value in request.headers.items()
                       if key.casefold() in allowed_headers}
            metadata, body = client._raw(target, headers)
            response_headers = metadata.get("headers") or {}
            is_main_document = (request.resource_type == "document" and
                                request.is_navigation_request() and
                                request.frame.parent_frame is None)
            content_type = next((value for key, value in response_headers.items()
                                 if key.casefold() == "content-type"), "").casefold()
            is_html_response = ("text/html" in content_type or
                                "application/xhtml+xml" in content_type)
            marker_present = is_bot_challenge(body)
            if ((metadata.get("cf_mitigated") or "").casefold() == "challenge" or
                    (is_main_document and marker_present) or
                    (is_html_response and marker_present)):
                challenge_detected = True
            if metadata.get("status") is None or metadata.get("state") in {
                    "network_error", "body_too_large", "request_budget_exhausted", "origin_backoff"}:
                request_error = metadata.get("error") or metadata.get("state") or "Browser request failed."
                route.abort()
                return
            route.fulfill(status=metadata["status"], headers=response_headers, body=body)

        page.route("**/*", guard)
        page.route_web_socket("**/*", lambda websocket: websocket.close(
            code=1008, reason="WebSocket access is disabled for public job-page rendering."))
        response = page.goto(final_url, wait_until="domcontentloaded", timeout=20_000)
        if response is None:
            return {**metadata, "state": "browser_error", "error": "The browser received no page response."}, b""
        response_headers = response.headers
        status = response.status
        content = page.content()
        if challenge_detected or is_bot_challenge(content, response_headers.get("cf-mitigated")):
            return {**metadata, "state": "bot_challenge", "status": status,
                    "error": "The rendered page is a bot challenge."}, b""
        if status == 429:
            return {**metadata, "state": "throttled", "status": status,
                    "error": "The source rate-limited the browser request."}, b""
        if status in {401, 403}:
            return {**metadata, "state": "blocked", "status": status,
                    "error": f"The source denied the browser request (HTTP {status})."}, b""
        if status >= 400:
            return {**metadata, "state": "http_error", "status": status,
                    "error": f"The browser received HTTP {status}."}, b""
        rendered_url = page.url
        if (urlsplit(rendered_url).hostname or "").casefold() != (parsed_final.hostname or "").casefold():
            return {**metadata, "state": "browser_error", "status": status,
                    "error": "The rendered page redirected to a different host."}, b""
        body = content.encode("utf-8")
        if len(body) > _MAX_HTML_BYTES:
            return {**metadata, "state": "body_too_large", "status": status,
                    "error": "The rendered page exceeded the 3 MB capture limit."}, b""
        if request_error:
            return {**metadata, "state": "browser_error", "status": status,
                    "error": request_error}, b""
        # Let client-side job-board widgets finish their first data load.
        try:
            page.wait_for_load_state("networkidle", timeout=4_000)
            body = page.content().encode("utf-8")
        except Exception:
            pass
        if request_error:
            return {**metadata, "state": "browser_error", "status": status,
                    "error": request_error}, b""
        if challenge_detected or is_bot_challenge(body, response_headers.get("cf-mitigated")):
            return {**metadata, "state": "bot_challenge", "status": status,
                    "error": "The rendered page is a bot challenge."}, b""
        if len(body) > _MAX_HTML_BYTES:
            return {**metadata, "state": "body_too_large", "status": status,
                    "error": "The rendered page exceeded the 3 MB capture limit."}, b""
        return {**metadata, "state": "ok", "status": status, "final_url": rendered_url,
                "rendered": True, "browser_requests": request_count,
                "cf_mitigated": response_headers.get("cf-mitigated")}, body
    except Exception as error:
        slot.reset()
        message = re.sub(r"\s+", " ", str(error)).strip()[:500]
        return {**metadata, "state": "browser_error",
                "error": message or "The headless browser could not render the page."}, b""
    finally:
        if page is not None and hasattr(page, "close"):
            try:
                page.close()
            except Exception:
                pass
        if context is not None and hasattr(context, "close"):
            try:
                context.close()
            except Exception:
                pass
