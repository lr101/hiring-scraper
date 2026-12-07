import sys
import types
import unittest
from unittest.mock import patch

from hiring_scraper.browser import render_public_page
from tests.perf_baseline import assert_within_baselines


class BrowserTransportTests(unittest.TestCase):
    def test_all_browser_requests_use_the_pinned_transport_without_disabling_sandbox(self):
        page_url = "https://jobs.example/careers"
        xhr_url = "https://api.example/jobs"
        script_urls = [f"https://cdn.example/jobs-{index}.js" for index in range(10)]
        html = b"<html><script src='https://cdn.example/jobs.js'></script></html>"

        class FakeClient:
            user_agent = "HiringScraper test"

            def __init__(self):
                self.calls = []

            def get(self, url):
                return {"state": "ok", "status": 200, "final_url": url}, html

            def _raw(self, url, headers):
                self.calls.append((url, headers))
                if url == xhr_url:
                    return {"state": "ok", "status": 403,
                            "headers": {"content-type": "text/html; charset=utf-8"}}, \
                        b"<!doctype html><title>Verify you are human</title>"
                body = html if url == page_url else b"window.jobs = []; // verify you are human"
                content_type = "text/html" if url == page_url else "application/javascript"
                return {"state": "ok", "status": 200,
                        "headers": {"content-type": content_type}}, body

        class Request:
            def __init__(self, url, resource_type="document", method="GET"):
                self.url = url
                self.resource_type = resource_type
                self.method = method
                self.headers = {"accept": "text/html", "cookie": "must-not-forward"}
                self.frame = types.SimpleNamespace(parent_frame=None if resource_type == "document" else object())

            def is_navigation_request(self):
                return self.resource_type == "document"

        class Route:
            def __init__(self, request):
                self.request = request
                self.response = None
                self.aborted = False

            def fulfill(self, **response):
                self.response = response

            def abort(self):
                self.aborted = True

        class Response:
            status = 200
            headers = {"content-type": "text/html"}

        class Page:
            url = page_url

            def __init__(self):
                self.late_method = None
                self.trigger_xhr = False

            def route(self, _pattern, handler):
                self.handler = handler

            def route_web_socket(self, _pattern, handler):
                self.websocket_handler = handler

            def set_default_navigation_timeout(self, _timeout):
                pass

            def goto(self, _url, **_options):
                self.document_route = Route(Request(page_url))
                self.handler(self.document_route)
                self.asset_routes = []
                for script_url in script_urls:
                    route = Route(Request(script_url, "script"))
                    self.handler(route)
                    self.asset_routes.append(route)
                self.image_route = Route(Request("https://jobs.example/logo.png", "image"))
                self.handler(self.image_route)
                if self.trigger_xhr:
                    self.xhr_route = Route(Request(xhr_url, "xhr"))
                    self.handler(self.xhr_route)
                self.websocket = types.SimpleNamespace(close=lambda **kwargs: setattr(self, "websocket_close", kwargs))
                self.websocket_handler(self.websocket)
                return Response()

            def content(self):
                return html.decode("utf-8")

            def wait_for_load_state(self, *_args, **_kwargs):
                if self.late_method:
                    self.late_route = Route(Request("https://api.example/jobs", "xhr", self.late_method))
                    self.handler(self.late_route)
                else:
                    raise TimeoutError("No further events")

        page = Page()

        class Context:
            def new_page(self):
                return page

        class Browser:
            def new_context(self, **_options):
                return Context()

            def close(self):
                pass

        launch_calls = []

        class Chromium:
            def launch(self, **options):
                launch_calls.append(options)
                return Browser()

        class Manager:
            def __enter__(self):
                return types.SimpleNamespace(chromium=Chromium())

            def __exit__(self, *_args):
                return False
        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = lambda: Manager()
        playwright = types.ModuleType("playwright")
        playwright.__path__ = []
        client = FakeClient()

        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}), \
                patch("hiring_scraper.browser.os.geteuid", return_value=10001):
            metadata, body = render_public_page(client, page_url)

        self.assertEqual(metadata["state"], "ok")
        self.assertTrue(metadata["rendered"])
        self.assertEqual(body, html)
        self.assertEqual(len(client.calls), 11)
        self.assertEqual([url for url, _headers in client.calls], [page_url, *script_urls])
        self.assertNotIn("cookie", client.calls[0][1])
        self.assertTrue(page.document_route.response)
        self.assertTrue(all(route.response for route in page.asset_routes))
        self.assertTrue(page.image_route.aborted)
        self.assertEqual(page.websocket_close["code"], 1008)
        self.assertTrue(launch_calls[0]["chromium_sandbox"])
        self.assertNotIn("--no-sandbox", launch_calls[0]["args"])

        page.late_method = "HEAD"
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}), \
                patch("hiring_scraper.browser.os.geteuid", return_value=10001):
            late_metadata, late_body = render_public_page(client, page_url)
        self.assertEqual(late_metadata["state"], "browser_error")
        self.assertIn("unsupported HTTP method", late_metadata["error"])
        self.assertTrue(page.late_route.aborted)
        self.assertEqual(late_body, b"")

        page.late_method = None
        page.trigger_xhr = True
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}), \
                patch("hiring_scraper.browser.os.geteuid", return_value=10001):
            challenge_metadata, challenge_body = render_public_page(client, page_url)
        self.assertEqual(challenge_metadata["state"], "bot_challenge")
        self.assertEqual(challenge_body, b"")
        self.assertTrue(page.xhr_route.response)

    def test_root_process_fails_closed_instead_of_disabling_chromium_sandbox(self):
        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = lambda: (_ for _ in ()).throw(AssertionError("Chromium must not launch as root"))
        playwright = types.ModuleType("playwright")
        playwright.__path__ = []
        client = types.SimpleNamespace(user_agent="HiringScraper test",
                                       get=lambda url: ({"state": "ok", "status": 200,
                                                         "final_url": url}, b"<html></html>"))
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}), \
                patch("hiring_scraper.browser.os.geteuid", return_value=0):
            metadata, body = render_public_page(client, "https://jobs.example/careers")
        self.assertEqual(metadata["state"], "browser_unavailable")
        self.assertIn("sandbox", metadata["error"])
        self.assertEqual(body, b"<html></html>")

    def test_blocked_assets_do_not_consume_request_limit_and_browser_is_reused(self):
        from hiring_scraper import browser as browser_mod
        page_url = "https://jobs.example/careers"
        script_url = "https://cdn.example/app.js"
        html = b"<html><body>Jobs</body></html>"

        class FakeClient:
            user_agent = "HiringScraper test"

            def __init__(self):
                self.calls = []

            def get(self, url):
                return {"state": "ok", "status": 200, "final_url": url}, html

            def _raw(self, url, headers):
                self.calls.append(url)
                body = html if url == page_url else b"window.ready = true;"
                ct = "text/html" if url == page_url else "application/javascript"
                return {"state": "ok", "status": 200, "headers": {"content-type": ct}}, body

        class Request:
            def __init__(self, url, resource_type="document"):
                self.url = url
                self.resource_type = resource_type
                self.method = "GET"
                self.headers = {}
                self.frame = types.SimpleNamespace(parent_frame=None if resource_type == "document" else object())

            def is_navigation_request(self):
                return self.resource_type == "document"

        class Route:
            def __init__(self, request):
                self.request = request
                self.aborted = False
                self.fulfilled = False

            def fulfill(self, **_response):
                self.fulfilled = True

            def abort(self):
                self.aborted = True

        state = {"launches": 0, "pages_closed": 0, "contexts_closed": 0, "fail_goto": False}

        class Page:
            url = page_url

            def route(self, _pattern, handler):
                self.handler = handler

            def route_web_socket(self, _pattern, handler):
                self.ws_handler = handler

            def set_default_navigation_timeout(self, _timeout):
                pass

            def goto(self, _url, **_options):
                if state["fail_goto"]:
                    raise RuntimeError("page crashed")
                self.handler(Route(Request(page_url, "document")))
                for i in range(50):
                    r = Route(Request(f"https://cdn.example/img-{i}.png", "image" if i % 2 == 0 else "font"))
                    self.handler(r)
                    assert r.aborted
                s = Route(Request(script_url, "script"))
                self.handler(s)
                assert s.fulfilled
                return types.SimpleNamespace(status=200, headers={"content-type": "text/html"})

            def content(self):
                return html.decode("utf-8")

            def wait_for_load_state(self, *_args, **_kwargs):
                pass

            def close(self):
                state["pages_closed"] += 1

        class Context:
            def new_page(self):
                return Page()

            def close(self):
                state["contexts_closed"] += 1

        class Browser:
            def is_connected(self):
                return True

            def new_context(self, **_options):
                return Context()

            def close(self):
                pass

        class Chromium:
            def launch(self, **_options):
                state["launches"] += 1
                return Browser()

        class Manager:
            def __enter__(self):
                return types.SimpleNamespace(chromium=Chromium())

            def __exit__(self, *_args):
                return False

        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = lambda: Manager()
        playwright = types.ModuleType("playwright")
        playwright.__path__ = []
        client = FakeClient()

        browser_mod.close_browser_pool()
        try:
            with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}), \
                    patch("hiring_scraper.browser.os.geteuid", return_value=10001):
                # 50 blocked assets + 2 real requests must succeed even with request_limit=5.
                m1, b1 = render_public_page(client, page_url, request_limit=5)
                m2, b2 = render_public_page(client, page_url, request_limit=5)
                self.assertEqual(m1["state"], "ok")
                self.assertEqual(m2["state"], "ok")
                self.assertEqual(b1, html)
                self.assertEqual(b2, html)
                self.assertEqual(m1["browser_requests"], 2)
                self.assertEqual(state["launches"], 1)
                self.assertEqual(state["pages_closed"], 2)
                self.assertEqual(state["contexts_closed"], 2)

                # A crash resets the pooled browser so the next render relaunches cleanly.
                state["fail_goto"] = True
                m3, _ = render_public_page(client, page_url, request_limit=5)
                self.assertEqual(m3["state"], "browser_error")
                state["fail_goto"] = False
                m4, _ = render_public_page(client, page_url, request_limit=5)
                self.assertEqual(m4["state"], "ok")
                self.assertEqual(state["launches"], 2)
        finally:
            browser_mod.close_browser_pool()


def _descendant_commands(root_pid: int) -> list[str]:
    """Command names of every live descendant process (Linux /proc)."""
    return [name for _, name in _descendants(root_pid)]


def _chromium_pss_kib(root_pid: int) -> int:
    """Proportional set size of every Chromium descendant (shared pages split between them)."""
    total = 0
    for pid, name in _descendants(root_pid):
        if "chrom" not in name:
            continue
        try:
            with open(f"/proc/{pid}/smaps_rollup", encoding="utf-8") as handle:
                total += next(int(line.split()[1]) for line in handle if line.startswith("Pss:"))
        except (OSError, StopIteration):
            continue
    return total


def _descendants(root_pid: int) -> list[tuple[int, str]]:
    import os
    children: dict[int, list[int]] = {}
    names: dict[int, str] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as handle:
                stat = handle.read()
        except OSError:
            continue
        name = stat[stat.index("(") + 1:stat.rindex(")")]
        fields = stat[stat.rindex(")") + 2:].split()
        if fields[0] == "Z":
            continue
        children.setdefault(int(fields[1]), []).append(int(entry))
        names[int(entry)] = name
    found, pending = [], list(children.get(root_pid, []))
    while pending:
        pid = pending.pop()
        found.append((pid, names[pid]))
        pending.extend(children.get(pid, []))
    return found


class RealChromiumLifecycleTests(unittest.TestCase):
    """Discovery batches use a fresh thread pool each time; Chromium must not pile up."""

    def setUp(self):
        import os
        # CI's browser job sets this, so a missing browser fails there instead of skipping.
        required = os.getenv("RADIUS_BROWSER_LIFECYCLE_REQUIRED") == "1"
        unavailable = self.fail if required else self.skipTest
        if not sys.platform.startswith("linux") or os.geteuid() == 0:
            unavailable("needs Linux /proc and an unprivileged user for Chromium's sandbox")
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                playwright.chromium.launch(headless=True).close()
        except Exception as error:  # noqa: BLE001 - browser not installed on this host
            unavailable(f"headless Chromium unavailable: {error}")

    def test_no_chromium_processes_remain_after_many_batches(self):
        import os
        import time
        from concurrent.futures import ThreadPoolExecutor
        from hiring_scraper import browser as browser_mod

        html = (b"<html><body><ul id=jobs></ul><script>document.getElementById('jobs')"
                b".innerHTML='<li>Engineer (m/w/d)</li>'</script></body></html>")

        class Client:
            user_agent = "HiringScraper test"

            def get(self, url):
                return {"state": "ok", "status": 200, "final_url": url}, html

            def _raw(self, url, headers):
                return {"state": "ok", "status": 200, "headers": {"content-type": "text/html"}}, html

        def chromium_count():
            return sum("chrom" in name for name in _descendant_commands(os.getpid()))

        browser_mod.close_browser_pool()
        self.assertEqual(chromium_count(), 0)
        peak = peak_pss = 0
        try:
            for batch in range(6):
                # Mirrors process_batch: a new executor whose threads exit after the batch.
                with ThreadPoolExecutor(max_workers=4) as pool:
                    states = list(pool.map(
                        lambda index: browser_mod.render_public_page(
                            Client(), f"https://jobs.example/{batch}/{index}")[0]["state"],
                        range(4)))
                self.assertEqual(set(states), {"ok"})
                peak = max(peak, chromium_count())
                peak_pss = max(peak_pss, _chromium_pss_kib(os.getpid()))
            launches = browser_mod._pool().launches
            self.assertEqual(launches, 1, "one browser serves every batch")
            # Short-lived helpers make the peak count vary by one; the idle
            # browser's process tree is the stable shape to compare.
            time.sleep(1.0)
            steady = chromium_count()
        finally:
            browser_mod.close_browser_pool()
        # One headless shell is a handful of processes; the old per-thread cache
        # added that many per thread and per batch (about 24 per batch here).
        self.assertLessEqual(peak, 8 * browser_mod.BROWSER_SLOTS)
        deadline = time.monotonic() + 10
        while chromium_count() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(chromium_count(), 0, _descendant_commands(os.getpid()))
        assert_within_baselines(self, {
            "browser.render_pool.launches_after_6_batches": (launches, "launches"),
            "browser.render_pool.idle_chromium_processes": (steady, "processes"),
            "browser.render_pool.peak_chromium_pss_kib": (peak_pss, "KiB"),
        })


if __name__ == "__main__":
    unittest.main()
