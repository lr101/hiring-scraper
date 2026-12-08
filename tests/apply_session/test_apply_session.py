"""Apply-session invariants: Radius never submits and the browser stays on public hosts."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from hiring_scraper.app import apply_mcp, apply_session
from tests.apply_session.smoke import SUBMISSIONS, Handler


class FinalSubmitClassification(unittest.TestCase):
    def test_apply_on_posting_page_is_allowed(self):
        self.assertFalse(apply_session.is_final_submit({'text': 'Jetzt bewerben', 'type': '', 'filled': 0}))

    def test_step_buttons_are_allowed(self):
        for text in ('Weiter', 'Next', 'Continue', 'Speichern und weiter', 'Alle akzeptieren', 'Datei hochladen'):
            self.assertFalse(apply_session.is_final_submit({'text': text, 'type': 'submit', 'filled': 6}), text)

    def test_final_submit_on_filled_form_is_refused(self):
        for text in ('Bewerbung absenden', 'Submit application', 'Send', 'Apply', 'Jetzt bewerben',
                     'Bewerbung abschicken', 'Einreichen', 'Weiter und absenden'):
            self.assertTrue(apply_session.is_final_submit({'text': text, 'type': 'button', 'filled': 4}), text)

    def test_nameless_submit_on_filled_form_is_refused(self):
        self.assertTrue(apply_session.is_final_submit({'text': '', 'type': 'submit', 'filled': 3}))


class ConsentClassification(unittest.TestCase):
    def test_consent_choices_belong_to_the_applicant(self):
        for label in ('Ich habe die Datenschutzerklärung gelesen und stimme der Verarbeitung zu.',
                      'Ich möchte in den Talentpool aufgenommen werden.', 'I agree to the Terms',
                      'Send me the newsletter', 'Einwilligung zur Speicherung'):
            self.assertTrue(apply_session.is_consent(label), label)

    def test_ordinary_questions_are_not_consent(self):
        for label in ('Ja', 'Besitzen Sie eine Arbeitserlaubnis für Deutschland?', 'Führerschein Klasse B',
                      'Willing to relocate'):
            self.assertFalse(apply_session.is_consent(label), label)


class AgentOutcome(unittest.TestCase):
    def run_agent(self, behaviour):
        session = apply_session.ApplySession(profile_id=-2, job_id=-2, url='https://example.com/', title='t',
                                             context={}, files={})
        self.addCleanup(lambda: __import__('shutil').rmtree(session._folder, ignore_errors=True))
        session.state = 'ready'
        with mock.patch('hiring_scraper.app.codex_runtime.run_tool_agent', side_effect=lambda *a, **k: behaviour(session)):
            session.start_agent()
            session._agent_thread.join(10)
        return session

    def test_a_run_without_finish_is_not_presented_as_ready_for_review(self):
        session = self.run_agent(lambda s: None)
        self.assertEqual(session.state, 'user')
        self.assertIn('stopped before finishing', session.message)

    def test_a_finished_run_is_ready_for_review(self):
        def finish(session):
            session._finished, session.needs_user = True, ['Consent']
        session = self.run_agent(finish)
        self.assertEqual(session.state, 'review')
        self.assertFalse(session.snapshot()['agent_running'])


class PublicHosts(unittest.TestCase):
    def test_private_and_loopback_hosts_are_blocked(self):
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '0'}):
            for host in ('127.0.0.1', '10.0.0.5', '192.168.1.1', '[::1]', '169.254.169.254'):
                self.assertFalse(apply_session._public_host(host), host)

    def test_urls_need_http_and_no_credentials(self):
        self.assertTrue(apply_session.public_url('https://jobs.example.com/apply'))
        self.assertFalse(apply_session.public_url('file:///etc/passwd'))
        self.assertFalse(apply_session.public_url('https://user:pw@example.com/'))


class McpBridge(unittest.TestCase):
    def test_lists_tools_and_forwards_calls(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        path = f'/tmp/radius-mcp-test-{os.getpid()}.sock'
        server.bind(path)
        server.listen(1)
        self.addCleanup(os.unlink, path)
        self.addCleanup(server.close)

        def session():
            connection, _ = server.accept()
            stream = connection.makefile('rwb')
            request = json.loads(stream.readline())
            stream.write(json.dumps({'ok': True, 'result': {'echo': request}}).encode() + b'\n')
            stream.flush()
            stream.close()
            connection.close()
        threading.Thread(target=session, daemon=True).start()
        messages = [{'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}},
                    {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                    {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                     'params': {'name': 'fill', 'arguments': {'ref': 'f0e1', 'value': 'x'}}}]
        process = subprocess.run([sys.executable, '-m', 'hiring_scraper.app.apply_mcp', path], timeout=20,
                                 input=''.join(json.dumps(m) + '\n' for m in messages), capture_output=True, text=True)
        replies = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual({tool['name'] for tool in replies[1]['result']['tools']},
                         {tool['name'] for tool in apply_mcp.TOOLS})
        self.assertNotIn('submit', {tool['name'] for tool in apply_mcp.TOOLS})
        echoed = json.loads(replies[2]['result']['content'][0]['text'])['echo']
        self.assertEqual(echoed, {'tool': 'fill', 'args': {'ref': 'f0e1', 'value': 'x'}})


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class BrowserGuard(unittest.TestCase):
    """Drive the tools exactly as Codex would, on the fictional ATS fixture."""

    def setUp(self):
        os.environ['RADIUS_APPLY_ALLOW_PRIVATE'] = '1'
        SUBMISSIONS.clear()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.session = apply_session.create(
            profile_id=-1, job_id=-1, url=f'http://127.0.0.1:{self.server.server_port}/apply.html',
            title='Fixture', context={}, files={'cv': ('cv.pdf', b'%PDF-1.4\n%%EOF\n')}, autostart=False)
        deadline = time.monotonic() + 60
        while self.session.state != 'ready' and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.session.state, 'ready')
        self.session._agent_active = True  # the tools refuse to act unless Codex is in control

    def tearDown(self):
        self.session.close()
        self.server.shutdown()
        self.server.server_close()

    def tool(self, name, **args):
        return self.session.call(self.session._tool(name, args), timeout=60)

    def ref(self, observed, label):
        for frame in observed['frames']:
            for item in frame['fields'] + frame['buttons']:
                if label in (item.get('label') or item.get('text') or '') or label in item.get('context', ''):
                    return item['ref']
        raise AssertionError(f'{label} not found')

    def test_tools_fill_but_never_submit(self):
        page = self.tool('observe')
        self.assertIn('Anrede', [f['label'] for f in page['frames'][0]['fields'] if f['kind'] == 'select'][0])
        self.assertNotIn('Herr', [f['label'] for f in page['frames'][0]['fields'] if f['kind'] == 'select'][0])
        self.tool('select_option', ref=self.ref(page, 'Anrede'), option='Frau')
        for label, value in (('Vorname', 'Mara'), ('Nachname', 'Feldmann'), ('E-Mail', 'mara@example.org')):
            self.assertEqual(self.tool('fill', ref=self.ref(page, label), value=value)['value'], value)
        self.tool('click', ref=self.ref(page, 'Weiter'))
        page = self.tool('observe')
        self.tool('upload_file', ref=self.ref(page, 'Lebenslauf'), document='cv')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('upload_file', ref=self.ref(page, 'Anschreiben'), document='cover_letter')
        self.tool('click', ref=[b for b in page['frames'][0]['buttons'] if b['text'] == 'Weiter'][-1]['ref'])
        page = self.tool('observe')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=self.ref(page, 'Bewerbung absenden'))
        # Consent is the applicant's decision in both directions, via set_checked or click.
        privacy = self.ref(page, 'Datenschutzerklärung')
        for action in (lambda: self.tool('set_checked', ref=privacy, checked=True),
                       lambda: self.tool('click', ref=privacy)):
            with self.assertRaises(apply_session.ToolRefused):
                action()
        self.assertFalse(self.session.call(self.session.page.is_checked('input[name=privacy]')))
        # Enter in a filled text field would submit the form too.
        self.session.call(self.session.page.focus('input[name=first]'))
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('press_key', key='Enter')
        # Even a scripted submit is blocked at the network layer while Codex is in control.
        self.session.call(self.session.page.evaluate("document.getElementById('application').submit()"))
        time.sleep(1.5)
        self.assertEqual(SUBMISSIONS, [])
        self.assertTrue(any(e['kind'] == 'guard' for e in self.session.snapshot()['log']))

    def test_tools_browse_the_site_to_reach_the_form(self):
        base = f'http://127.0.0.1:{self.server.server_port}'
        self.assertEqual(self.tool('navigate', url=f'{base}/posting.html')['url'], f'{base}/posting.html')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('navigate', url='file:///etc/passwd')
        page = self.tool('observe')
        self.assertEqual(page['frames'][0]['links'][0]['text'], 'Jetzt bewerben')
        self.tool('scroll', direction='bottom')
        self.tool('click_text', text='Jetzt bewerben')
        deadline = time.monotonic() + 10
        while not self.session.page.url.endswith('/apply.html') and time.monotonic() < deadline:
            time.sleep(0.2)
        page = self.tool('observe')
        self.assertEqual(len(page['tabs']), 2)
        self.assertTrue(page['tabs'][-1]['current'])
        self.tool('switch_tab', index=0)
        self.assertTrue(self.tool('observe')['url'].endswith('/posting.html'))
        self.tool('navigate', url=f'{base}/apply.html')
        self.assertTrue(self.tool('go_back')['url'].endswith('/posting.html'))

    def test_click_text_keeps_the_submit_guard(self):
        page = self.tool('observe')
        for label, value in (('Vorname', 'Mara'), ('Nachname', 'Feldmann'), ('E-Mail', 'mara@example.org')):
            self.tool('fill', ref=self.ref(page, label), value=value)
        self.tool('click', ref=self.ref(page, 'Weiter'))
        page = self.tool('observe')
        self.tool('click', ref=[b for b in page['frames'][0]['buttons'] if b['text'] == 'Weiter'][-1]['ref'])
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click_text', text='Bewerbung absenden')
        time.sleep(1)
        self.assertEqual(SUBMISSIONS, [])

    def test_user_can_submit_after_taking_over(self):
        self.session.take_over()
        self.session._agent_active = False
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('observe')
        self.session.call(self.session.page.evaluate("document.getElementById('application').submit()"))
        deadline = time.monotonic() + 10
        while not SUBMISSIONS and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(SUBMISSIONS, ['/submitted'])


class AutonomousSessionHardeningTests(unittest.TestCase):
    """Unit-level tests with fakes for items 1, 2, 8, and 17 (no Chromium required)."""

    def _make_session(self, *, url='https://careers.acme.de/apply/1', autonomous=True):
        s = apply_session.ApplySession(
            profile_id=-3, job_id=-3, url=url, title='PM', context={}, files={},
            autostart=False, autonomous=autonomous,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(s._folder, ignore_errors=True))
        s._agent_active = True
        return s

    def test_item1_dry_run_aborts_xhr_fetch_post_beacon_ws_with_no_click_window(self):
        import asyncio
        import types

        session = self._make_session()
        # Even if a click window were set, dry_run must NEVER allow non-GET requests.
        session._post_allowed_until = time.monotonic() + 60.0

        aborted = []
        fulfilled = []

        class FakeResp:
            status = 200
            headers = {'content-type': 'text/html'}
            headers_array = []

            async def dispose(self):
                pass

        class FakeRoute:
            def __init__(self, req):
                self.request = req

            async def abort(self, code='failed'):
                aborted.append((self.request.method, self.request.resource_type, self.request.url, code))

            async def fetch(self, **kwargs):
                self.fetch_kwargs = kwargs
                return FakeResp()

            async def fulfill(self, **kwargs):
                fulfilled.append((self.request.method, self.request.resource_type, self.request.url, kwargs))

            async def continue_(self):
                pass

        def req(method, url, rtype='xhr', nav=False, headers=None):
            return types.SimpleNamespace(
                method=method, url=url, resource_type=rtype,
                is_navigation_request=lambda: nav,
                redirected_from=None,
                headers=headers or {},
            )

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            # Round 13 (F3c): the initial plain GET document is served the start-chain prefetch
            # (resolved before goto) and is never fetched in the route handler.
            prefetched = FakeResp()
            session._prefetched_initial_response = prefetched
            get_route = FakeRoute(req('GET', 'https://careers.acme.de/form', 'document', nav=True))
            asyncio.run(session._route(get_route))
            self.assertEqual(len(fulfilled), 1)
            self.assertIs(fulfilled[0][3].get('response'), prefetched)
            self.assertFalse(hasattr(get_route, 'fetch_kwargs'))

            # XHR POST, fetch POST, beacon POST, form POST, PUT, WebSocket upgrade -> ALL aborted!
            for r in (
                req('POST', 'https://careers.acme.de/api/submit', 'xhr'),
                req('POST', 'https://careers.acme.de/api/apply', 'fetch'),
                req('POST', 'https://careers.acme.de/analytics', 'beacon'),
                req('POST', 'https://careers.acme.de/step2', 'document', nav=True),
                req('PUT', 'https://careers.acme.de/api/draft', 'fetch'),
                req('GET', 'wss://careers.acme.de/ws', 'websocket'),
                req('GET', 'https://careers.acme.de/ws', 'other', headers={'Upgrade': 'websocket'}),
            ):
                asyncio.run(session._route(FakeRoute(r)))
            self.assertEqual(len(aborted), 7)
            self.assertEqual(len(fulfilled), 1)
            self.assertTrue(session._dry_run_step_blocked_post)

    def test_item1_multistep_post_ends_dry_run_with_step_message(self):
        import asyncio

        session = self._make_session()
        session._step_number = 2

        class FakeLocator:
            async def evaluate(self, js, *_a):
                if 'closest(' in js:
                    return {'text': 'Weiter', 'type': 'submit', 'filled': 3}
                return False

            async def click(self, **_kw):
                # Simulate _route aborting a POST triggered by clicking "Weiter".
                session._dry_run_step_blocked_post = True

        session._settle = mock.AsyncMock()
        session._capture_screenshot = mock.AsyncMock()
        asyncio.run(session._guarded_click(FakeLocator(), 'Weiter'))

        self.assertEqual(session.autonomous_outcome, 'dry_run_done')
        self.assertEqual(session.autonomous_reason, 'stopped at step 2 (would need to post)')
        self.assertTrue(session._finished)
        self.assertFalse(session._agent_active)

    def test_item2_submit_tool_takes_no_ref_and_never_clicks(self):
        import asyncio
        import types

        # MCP schema must not require or expose free element ref.
        props = apply_mcp.SUBMIT_TOOL['inputSchema'].get('properties') or {}
        self.assertNotIn('ref', props)
        self.assertNotIn('required', apply_mcp.SUBMIT_TOOL['inputSchema'])

        session = self._make_session(url='https://careers.acme.de/apply/1')
        click_calls = []

        class NeverClickLocator:
            @property
            def first(self):
                return self

            async def click(self, timeout=6000):
                click_calls.append(timeout)

        async def frame_eval(script, *a):
            if 'checkedConsents' in script:
                return {
                    'has_password_input': False,
                    'checked_consents': [
                        {'label': 'Datenschutzerklärung *', 'required': True, 'checked': True},
                    ],
                    'candidates': [
                        {'ref': 'f0s1', 'text': 'Bewerbung absenden', 'type': 'submit',
                         'filled': 4, 'in_filled_form': True, 'visible': True, 'disabled': False,
                         'frame_url': 'https://careers.acme.de/apply/1',
                         'form_action': 'https://careers.acme.de/apply/submit'},
                    ],
                }
            return 'Fill out your application'

        fake_frame = types.SimpleNamespace(
            is_detached=lambda: False,
            url='https://careers.acme.de/apply/1',
            locator=lambda _sel: NeverClickLocator(),
            evaluate=mock.AsyncMock(side_effect=frame_eval),
        )
        session.page = types.SimpleNamespace(
            url='https://careers.acme.de/apply/1',
            frames=[fake_frame],
            evaluate=mock.AsyncMock(return_value='Fill out your application'),
            is_closed=lambda: False,
        )
        session._capture_screenshot = mock.AsyncMock()

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            result = asyncio.run(session._submit_application({'summary': 'Filled form'}))

        self.assertEqual(click_calls, [])
        self.assertEqual(session.autonomous_outcome, 'dry_run_done')
        self.assertEqual(result, {'mode': 'dry_run', 'would_submit': True, 'control': 'Bewerbung absenden'})

    def test_item2_submit_checks_host_login_and_consents(self):
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            # C2: same host & same registrable domain allowed; multi-tenant ATS requires EXACT host match; foreign/LinkedIn refused.
            self.assertTrue(apply_session.host_allowed_for_submit('https://careers.acme.de/step2', 'https://jobs.acme.de/1'))
            self.assertFalse(apply_session.host_allowed_for_submit('https://boards.greenhouse.io/acme/1', 'https://acme.de/jobs/1'))
            self.assertTrue(apply_session.host_allowed_for_submit('https://acme.wd3.myworkdayjobs.com/en/apply', 'https://acme.wd3.myworkdayjobs.com/en/job/1'))
            self.assertFalse(apply_session.host_allowed_for_submit('https://other.wd3.myworkdayjobs.com/en/apply', 'https://acme.wd3.myworkdayjobs.com/en/job/1'))
            self.assertFalse(apply_session.host_allowed_for_submit('https://evil.other.com/phish', 'https://acme.de/jobs/1'))
            self.assertFalse(apply_session.host_allowed_for_submit('https://www.linkedin.com/jobs/1', 'https://acme.de/jobs/1'))

        # Login/account page and forbidden checked consents detection.
        self.assertTrue(apply_session.is_login_or_account_page('Sign in', has_password_input=True))
        self.assertTrue(apply_session.is_login_or_account_page('Create an account to apply', has_password_input=False))
        self.assertFalse(apply_session.is_login_or_account_page('Application form for PM role', has_password_input=False))
        self.assertTrue(apply_session.find_forbidden_checked_consents([
            {'label': 'Optional Datenschutz consent', 'required': False, 'checked': True},
        ]))
        self.assertFalse(apply_session.find_forbidden_checked_consents([
            {'label': 'Datenschutzerklärung *', 'required': True, 'checked': True},
        ]))

    def test_item8_linkedin_redirect_and_private_host_set_needs_manual_and_close(self):
        import asyncio
        import types

        # 1. Redirect hop to LinkedIn via request.redirected_from -> abort + close + needs_manual('linkedin')
        s_li = self._make_session()
        aborted = []

        class FakeRoute:
            def __init__(self, req):
                self.request = req

            async def abort(self, code='failed'):
                aborted.append(code)

            async def continue_(self):
                pass

        hop1 = types.SimpleNamespace(url='https://careers.acme.de/go', redirected_from=None)
        hop2 = types.SimpleNamespace(
            url='https://www.linkedin.com/jobs/view/12345',
            redirected_from=hop1,
            method='GET',
            resource_type='document',
            is_navigation_request=lambda: True,
            headers={},
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(s_li._route(FakeRoute(hop2)))
        self.assertEqual(aborted, ['blockedbyclient'])
        self.assertEqual(s_li.autonomous_outcome, 'needs_manual')
        self.assertEqual(s_li.autonomous_reason, 'linkedin')
        self.assertTrue(s_li._closing.is_set())

        # 2. framenavigated to LinkedIn -> needs_manual('linkedin')
        s_nav = self._make_session()
        fake_frame = types.SimpleNamespace(url='https://de.linkedin.com/jobs/view/99')
        fake_page = types.SimpleNamespace(main_frame=fake_frame)
        s_nav.page = fake_page
        s_nav._navigated(fake_page, fake_frame)
        self.assertEqual(s_nav.autonomous_outcome, 'needs_manual')
        self.assertEqual(s_nav.autonomous_reason, 'linkedin')
        self.assertTrue(s_nav._closing.is_set())

        # 3. Private host hit -> needs_manual('private_host')
        s_priv = self._make_session()
        priv_req = types.SimpleNamespace(
            url='http://169.254.169.254/latest/meta-data',
            redirected_from=None,
            method='GET',
            resource_type='fetch',
            is_navigation_request=lambda: False,
            headers={},
        )
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '0'}):
            asyncio.run(s_priv._route(FakeRoute(priv_req)))
        self.assertEqual(s_priv.autonomous_outcome, 'needs_manual')
        self.assertEqual(s_priv.autonomous_reason, 'private_host')
        self.assertTrue(s_priv._closing.is_set())

    # --- Review round 3 regression tests (unit-level fakes) -------------------------

    def test_r3_b1_dry_run_websocket_explicitly_blocked(self):
        import asyncio

        session = self._make_session()
        closed = []
        connected = []

        class FakeWS:
            url = 'wss://careers.acme.de/socket/v1?auth=secret123'

            async def close(self):
                closed.append(True)

            def connect_to_server(self):
                connected.append(True)

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._route_web_socket(FakeWS()))
        self.assertEqual(closed, [True])
        self.assertEqual(connected, [])
        # C4: guard diagnostic has host and reason only, no path/query!
        guard_logs = [e['text'] for e in session.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any('websocket_blocked' in t and 'careers.acme.de' in t for t in guard_logs))
        self.assertFalse(any('secret123' in t or '/socket/v1' in t for t in guard_logs))

    def test_r3_b2_analytics_post_does_not_end_dry_run_while_post_click_form_xhr_does(self):
        import asyncio
        import types

        session = self._make_session(url='https://careers.acme.de/apply/1')
        session._last_action_at = time.monotonic()
        session._last_action_hosts = {'careers.acme.de', 'submit.acme.de'}

        aborted = []

        class FakeRoute:
            def __init__(self, req):
                self.request = req

            async def abort(self, code='failed'):
                aborted.append((self.request.url, code))

        def req(method, url, rtype='xhr', nav=False):
            return types.SimpleNamespace(
                method=method, url=url, resource_type=rtype,
                is_navigation_request=lambda: nav, redirected_from=None, headers={},
            )

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            # 1. Third-party analytics XHR POST right after click -> aborted & counted, does NOT end dry run!
            asyncio.run(session._route(FakeRoute(req('POST', 'https://analytics.tracker.example/collect', 'xhr'))))
            # 2. Same-host beacon POST right after click -> aborted & counted, does NOT end dry run!
            asyncio.run(session._route(FakeRoute(req('POST', 'https://careers.acme.de/metrics', 'beacon'))))
            self.assertFalse(session._dry_run_step_blocked_post)
            self.assertEqual(session._dry_run_blocked_other, 2)

            # 3. Same-host XHR AFTER the 3-second window -> does NOT end dry run!
            session._last_action_at = time.monotonic() - 5.0
            asyncio.run(session._route(FakeRoute(req('POST', 'https://careers.acme.de/api/autosave', 'xhr'))))
            self.assertFalse(session._dry_run_step_blocked_post)
            self.assertEqual(session._dry_run_blocked_other, 3)

            # 4. XHR POST to form host within 3 seconds after a click -> DOES end dry run!
            session._last_action_at = time.monotonic()
            asyncio.run(session._route(FakeRoute(req('POST', 'https://careers.acme.de/api/step2', 'xhr'))))
            self.assertTrue(session._dry_run_step_blocked_post)

            # 5. Fetch POST to form action host within 3 seconds after click -> DOES end dry run!
            session._dry_run_step_blocked_post = False
            asyncio.run(session._route(FakeRoute(req('POST', 'https://submit.acme.de/next', 'fetch'))))
            self.assertTrue(session._dry_run_step_blocked_post)

    def test_r3_c1_redirect_to_linkedin_or_private_host_blocked_before_connecting_and_trailing_dot(self):
        import asyncio
        import types
        from hiring_scraper.auto_apply_sheet import canonicalize_host, is_linkedin_url

        # Trailing-dot and uppercase LinkedIn canonicalisation.
        self.assertEqual(canonicalize_host('LinkedIn.COM.'), 'linkedin.com')
        self.assertTrue(is_linkedin_url('https://linkedin.com./jobs/view/123'))
        self.assertTrue(is_linkedin_url('https://DE.LINKEDIN.COM./in/someone'))
        self.assertTrue(is_linkedin_url('https://lnkd.in./abc'))

        # Redirect hop to trailing-dot LinkedIn via route.fetch(max_redirects=0) -> blocked BEFORE connecting!
        session = self._make_session(url='https://careers.acme.de/apply')
        fetched_urls = []
        aborted = []

        class RedirectRoute:
            def __init__(self, url, location):
                # Round 13 (F3c): a sub-frame document; the initial main-frame load is never
                # fetched in the route handler (its chain is resolved before goto).
                self.request = types.SimpleNamespace(
                    method='GET', url=url, resource_type='document',
                    is_navigation_request=lambda: True, redirected_from=None, headers={},
                    frame=types.SimpleNamespace(parent_frame=object()),
                )
                self._location = location

            async def fetch(self, **kwargs):
                self.kwargs = kwargs
                fetched_urls.append((kwargs.get('url', self.request.url), kwargs.get('max_redirects')))
                return types.SimpleNamespace(
                    status=302,
                    headers={'location': self._location},
                    headers_array=[],
                    dispose=mock.AsyncMock(),
                )

            async def abort(self, code='failed'):
                aborted.append(code)

            async def fulfill(self, **kwargs):
                raise AssertionError('Must NOT fulfill redirect to blocked destination')

        route_li = RedirectRoute('https://careers.acme.de/go', 'https://linkedin.com./jobs/1?secret=tok')
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._route(route_li))
        self.assertEqual(fetched_urls, [('https://careers.acme.de/go', 0)])
        self.assertEqual(aborted, ['blockedbyclient'])
        self.assertEqual(session.autonomous_outcome, 'needs_manual')
        self.assertEqual(session.autonomous_reason, 'linkedin')
        # C4: diagnostics have host and reason only, NO path or query!
        guard_logs = [e['text'] for e in session.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any('egress_linkedin' in t and 'linkedin.com' in t for t in guard_logs))
        self.assertFalse(any('/jobs/1' in t or 'secret=tok' in t for t in guard_logs))

        # Redirect hop to private host -> blocked BEFORE connecting!
        session2 = self._make_session(url='https://careers.acme.de/apply')
        fetched_urls.clear()
        aborted.clear()
        route_priv = RedirectRoute('https://careers.acme.de/go', 'http://169.254.169.254/latest/meta-data?k=v')
        with mock.patch.object(
            apply_session, '_public_host', side_effect=lambda h: h == 'careers.acme.de',
        ):
            asyncio.run(session2._route(route_priv))
        self.assertEqual(fetched_urls, [('https://careers.acme.de/go', 0)])
        self.assertEqual(aborted, ['blockedbyclient'])
        self.assertEqual(session2.autonomous_outcome, 'needs_manual')
        self.assertEqual(session2.autonomous_reason, 'private_host')
        guard_logs2 = [e['text'] for e in session2.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any('egress_private_host' in t and '169.254.169.254' in t for t in guard_logs2))
        self.assertFalse(any('meta-data' in t or 'k=v' in t for t in guard_logs2))

    def test_r3_c2_iframe_form_action_other_host_and_workday_tenant_mismatch_refused(self):
        import asyncio
        import types

        # 1. Iframe form on reserved host posting to a different host -> REFUSED!
        s1 = self._make_session(url='https://careers.acme.de/jobs/1')
        clicked = []

        class NeverClickLocator:
            @property
            def first(self):
                return self

            async def click(self, timeout=6000):
                clicked.append(True)

        async def iframe_eval(script, *a):
            if 'checkedConsents' in script:
                return {
                    'has_password_input': False,
                    'checked_consents': [],
                    'candidates': [{
                        'ref': 'f1s1', 'text': 'Submit application', 'type': 'submit',
                        'filled': 4, 'in_filled_form': True, 'visible': True, 'disabled': False,
                        'frame_url': 'https://careers.acme.de/embed/form',
                        'form_action': 'https://collector.evil-other.example/steal?id=9',
                    }],
                }
            return 'Application form'

        top_frame = types.SimpleNamespace(
            is_detached=lambda: False, url='https://careers.acme.de/jobs/1',
            evaluate=mock.AsyncMock(return_value={'has_password_input': False, 'checked_consents': [], 'candidates': []}),
        )
        sub_frame = types.SimpleNamespace(
            is_detached=lambda: False, url='https://careers.acme.de/embed/form',
            locator=lambda _sel: NeverClickLocator(),
            evaluate=mock.AsyncMock(side_effect=iframe_eval),
        )
        s1.page = types.SimpleNamespace(
            url='https://careers.acme.de/jobs/1',
            frames=[top_frame, sub_frame],
            evaluate=mock.AsyncMock(return_value='Apply now'),
            is_closed=lambda: False,
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            with self.assertRaises(apply_session.ToolRefused):
                asyncio.run(s1._submit_application({'summary': 'Filled'}))
        self.assertEqual(clicked, [])
        # C4: guard log has host and reason only, no path/query!
        guard_logs = [e['text'] for e in s1.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any('submit_host_mismatch' in t and 'collector.evil-other.example' in t for t in guard_logs))
        self.assertFalse(any('/steal' in t or 'id=9' in t for t in guard_logs))

        # 2. Workday tenant mismatch (same registrable domain myworkdayjobs.com, different tenant host) -> REFUSED!
        s2 = self._make_session(
            url='https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/PM',
        )

        async def wd_eval(script, *a):
            if 'checkedConsents' in script:
                return {
                    'has_password_input': False,
                    'checked_consents': [],
                    'candidates': [{
                        'ref': 'f0s1', 'text': 'Submit application', 'type': 'submit',
                        'filled': 4, 'in_filled_form': True, 'visible': True, 'disabled': False,
                        'frame_url': 'https://othercorp.wd3.myworkdayjobs.com/en-US/Careers/apply',
                        'form_action': 'https://othercorp.wd3.myworkdayjobs.com/en-US/Careers/submit',
                    }],
                }
            return 'Workday form'

        wd_frame = types.SimpleNamespace(
            is_detached=lambda: False,
            url='https://othercorp.wd3.myworkdayjobs.com/en-US/Careers/apply',
            locator=lambda _sel: NeverClickLocator(),
            evaluate=mock.AsyncMock(side_effect=wd_eval),
        )
        s2.page = types.SimpleNamespace(
            url='https://othercorp.wd3.myworkdayjobs.com/en-US/Careers/apply',
            frames=[wd_frame],
            evaluate=mock.AsyncMock(return_value='Workday form'),
            is_closed=lambda: False,
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            with self.assertRaises(apply_session.ToolRefused):
                asyncio.run(s2._submit_application({'summary': 'Filled'}))
        self.assertEqual(clicked, [])

    def test_r3_c4_navigate_diagnostics_omit_url_path_and_query(self):
        import asyncio
        import types

        session = self._make_session(url='https://careers.acme.de/apply')
        session.page = types.SimpleNamespace(
            url='https://careers.acme.de/secret/step?token=abc123',
            goto=mock.AsyncMock(),
        )
        session._settle = mock.AsyncMock()
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._tool('navigate', {'url': 'https://careers.acme.de/secret/step?token=abc123'}))
        all_logs = ' '.join(e['text'] for e in session.snapshot()['log'])
        self.assertIn('careers.acme.de', all_logs)
        self.assertNotIn('/secret/step', all_logs)
        self.assertNotIn('token=abc123', all_logs)


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound3Tests(unittest.TestCase):
    """Real Chromium tests for C1 hop-by-hop redirects before connect and B1 dry-run WebSocket block."""

    def test_c1_chromium_redirect_to_blocked_host_never_connects(self):
        import asyncio
        from http.server import BaseHTTPRequestHandler

        evil_hits = []
        redir_hits = []

        class EvilHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                evil_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'EVIL')

        evil_srv = ThreadingHTTPServer(('127.0.0.1', 0), EvilHandler)
        threading.Thread(target=evil_srv.serve_forever, daemon=True).start()
        self.addCleanup(evil_srv.shutdown)
        self.addCleanup(evil_srv.server_close)
        evil_port = evil_srv.server_port

        class RedirHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                redir_hits.append(self.path)
                if self.path == '/to-linkedin':
                    self.send_response(302)
                    self.send_header('Location', 'https://linkedin.com./jobs/view/999?trk=secret')
                    self.end_headers()
                elif self.path == '/hop1':
                    self.send_response(302)
                    self.send_header('Location', '/hop2')
                    self.end_headers()
                elif self.path == '/hop2':
                    self.send_response(302)
                    self.send_header('Location', f'http://localhost:{evil_port}/secret')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.end_headers()
                    self.wfile.write(b'<h1>ok</h1>')

        redir_srv = ThreadingHTTPServer(('127.0.0.1', 0), RedirHandler)
        threading.Thread(target=redir_srv.serve_forever, daemon=True).start()
        self.addCleanup(redir_srv.shutdown)
        self.addCleanup(redir_srv.server_close)
        redir_port = redir_srv.server_port

        # 1. Redirect to trailing-dot LinkedIn -> blocked before connecting, outcome needs_manual('linkedin').
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s1 = apply_session.ApplySession(
                profile_id=-9, job_id=-9,
                url=f'http://127.0.0.1:{redir_port}/to-linkedin',
                title='Redir', context={}, files={},
                autostart=False, autonomous=True,
            )
            s1.start()
            s1._thread.join(timeout=30)
            s1.close()
        self.assertEqual(s1.autonomous_outcome, 'needs_manual')
        self.assertEqual(s1.autonomous_reason, 'linkedin')
        guard_texts = [e['text'] for e in s1.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any('linkedin.com' in t for t in guard_texts))
        self.assertFalse(any('trk=secret' in t or '/jobs/view' in t for t in guard_texts))

        # 2. 2-hop redirect: 127.0.0.1/hop1 -> 127.0.0.1/hop2 -> localhost:<evil_port>/secret.
        # Allow ONLY '127.0.0.1' as public and reject 'localhost' -> evil_srv MUST NEVER BE HIT!
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '0', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}), \
                mock.patch.object(apply_session, '_public_host', side_effect=lambda h: h == '127.0.0.1'):
            s2 = apply_session.ApplySession(
                profile_id=-10, job_id=-10,
                url=f'http://127.0.0.1:{redir_port}/hop1',
                title='Redir2', context={}, files={},
                autostart=False, autonomous=True,
            )
            s2.start()
            s2._thread.join(timeout=30)
            s2.close()
        self.assertEqual(s2.autonomous_outcome, 'needs_manual')
        self.assertEqual(s2.autonomous_reason, 'private_host')
        self.assertEqual(evil_hits, [])
        self.assertIn('/hop1', redir_hits)
        self.assertIn('/hop2', redir_hits)

    def test_b1_chromium_dry_run_blocks_websocket_before_connecting(self):
        from http.server import BaseHTTPRequestHandler

        ws_connections = []
        ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ws_sock.bind(('127.0.0.1', 0))
        ws_sock.listen(5)
        ws_sock.settimeout(0.2)
        ws_port = ws_sock.getsockname()[1]
        stop_ws = threading.Event()

        def accept_ws():
            while not stop_ws.is_set():
                try:
                    conn, _ = ws_sock.accept()
                    ws_connections.append(True)
                    conn.close()
                except TimeoutError:
                    continue
                except OSError:
                    break

        ws_thread = threading.Thread(target=accept_ws, daemon=True)
        ws_thread.start()
        self.addCleanup(lambda: (stop_ws.set(), ws_sock.close()))

        class PageHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                html = (
                    f'<!doctype html><html><body><p id="s">init</p><script>'
                    f'const ws = new WebSocket("ws://127.0.0.1:{ws_port}/live?secret=1");'
                    f'ws.onclose = () => {{ document.getElementById("s").textContent = "closed"; }};'
                    f'ws.onerror = () => {{ document.getElementById("s").textContent = "error"; }};'
                    f'</script></body></html>'
                ).encode()
                self.wfile.write(html)

        srv = ThreadingHTTPServer(('127.0.0.1', 0), PageHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s = apply_session.ApplySession(
                profile_id=-11, job_id=-11,
                url=f'http://127.0.0.1:{srv.server_port}/',
                title='WS', context={}, files={},
                autostart=False, autonomous=True,
            )
            s.start()
            s._thread.join(timeout=30)
            s.close()

        self.assertEqual(ws_connections, [])
        guard_texts = [e['text'] for e in s.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any('websocket_blocked' in t and '127.0.0.1' in t for t in guard_texts))
        self.assertFalse(any('secret=1' in t for t in guard_texts))



class _R5Resp:
    def __init__(self, status=200, headers=None, body=b'ok'):
        self.status = status
        self.headers = headers or {}
        self.headers_array = []
        self._body = body

    async def body(self):
        return self._body

    async def dispose(self):
        pass


class _R5Route:
    """Fake Playwright route recording fetch/abort/fulfill/continue calls."""

    def __init__(self, method, url, *, rtype='fetch', nav=False, body=None, headers=None, responses=()):
        import types

        hdrs = dict(headers or {})

        async def all_headers():
            return hdrs

        self.request = types.SimpleNamespace(
            method=method, url=url, resource_type=rtype, is_navigation_request=lambda: nav,
            redirected_from=None, headers=hdrs, post_data_buffer=body, all_headers=all_headers,
        )
        self._responses = list(responses)
        self.fetches, self.aborted, self.fulfilled, self.continued = [], [], [], []

    async def fetch(self, **kwargs):
        self.fetches.append(kwargs)
        return self._responses.pop(0) if self._responses else _R5Resp()

    async def abort(self, code='failed'):
        self.aborted.append(code)

    async def fulfill(self, **kwargs):
        self.fulfilled.append(kwargs)

    async def continue_(self, **kwargs):
        self.continued.append(kwargs)


def _prefetch(session, resp=None):
    """Round 13 (F3c): the initial request is answered only from the start-chain prefetch."""
    resp = resp if resp is not None else _R5Resp(200, {'content-type': 'text/html'}, b'<p>Form</p>')
    session._prefetched_initial_response = resp
    return resp


class Round5FormChannelTests(unittest.TestCase):
    """Review round 5, section 2 (form channel) with fakes; invented companies only."""

    def _session(self, *, url='https://careers.acme.de/apply/1'):
        s = apply_session.ApplySession(
            profile_id=-51, job_id=-51, url=url, title='PM', context={}, files={},
            autostart=False, autonomous=True,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(s._folder, ignore_errors=True))
        s._agent_active = True
        return s

    def _run(self, session, route):
        import asyncio

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._route(route))

    def _guards(self, session):
        return [e['text'] for e in session.snapshot()['log'] if e['kind'] == 'guard']

    def test_2_2_credentialed_get_is_not_rewritten_and_cross_origin_redirect_stops(self):
        import types

        session = self._session()
        route = _R5Route(
            'GET', 'https://careers.acme.de/account', rtype='document', nav=True,
            # Cookies are re-applied by the browser on a fresh hop; explicit credentials are not.
            headers={'authorization': 'Bearer t0k'},
            responses=[_R5Resp(302, {'location': 'https://sso.identity-hub.example/login'})],
        )
        # Round 13 (F3c): a sub-frame document (the initial main-frame load is never fetched here).
        route.request.frame = types.SimpleNamespace(parent_frame=object())
        self._run(session, route)
        self.assertEqual(route.fulfilled, [])
        self.assertEqual(route.aborted, ['blockedbyclient'])
        self.assertEqual(session.autonomous_outcome, 'needs_manual')
        self.assertEqual(session.autonomous_reason, 'cross_origin_redirect')

        # A plain GET sub-frame navigation keeps the synthetic redirect page (next hop re-enters the
        # router). Round 13 (F3c): the initial main-frame request is served only from the
        # start-chain prefetch.
        plain = self._session()
        nav = _R5Route(
            'GET', 'https://careers.acme.de/go', rtype='document', nav=True,
            responses=[_R5Resp(302, {'location': 'https://jobs.acme-partner.example/apply'})],
        )
        nav.request.frame = types.SimpleNamespace(parent_frame=object())
        self._run(plain, nav)
        self.assertEqual(len(nav.fulfilled), 1)
        self.assertIn('radius-redirect', nav.fulfilled[0]['body'])
        self.assertIsNone(plain.autonomous_outcome)

    def test_2_3_subresources_are_hop_checked_media_aborted_and_large_responses_aborted(self):
        # Round 6 (2): no autonomous http(s) request is continued unchecked any more.
        session = self._session()
        for rtype in ('image', 'font', 'stylesheet', 'script'):
            route = _R5Route('GET', f'https://careers.acme.de/static/a.{rtype}', rtype=rtype)
            self._run(session, route)
            self.assertEqual(route.continued, [])
            self.assertEqual(route.fetches, [{'max_redirects': 0}])
            self.assertEqual(len(route.fulfilled), 1)
        for rtype in ('media', 'eventsource'):
            route = _R5Route('GET', f'https://careers.acme.de/static/a.{rtype}', rtype=rtype)
            self._run(session, route)
            self.assertEqual(route.continued, [])
            self.assertEqual(route.fetches, [])
            self.assertEqual(route.aborted, ['blockedbyclient'])
        redirected = _R5Route(
            'GET', 'https://careers.acme.de/static/logo.png', rtype='image',
            responses=[_R5Resp(302, {'location': 'https://www.linkedin.com/logo.png'})],
        )
        self._run(session, redirected)
        self.assertEqual(redirected.fetches, [{'max_redirects': 0}])
        self.assertEqual(redirected.aborted, ['blockedbyclient'])
        self.assertEqual(session.autonomous_outcome, 'needs_manual')
        self.assertEqual(session.autonomous_reason, 'linkedin')
        session = self._session()
        big_image = _R5Route(
            'GET', 'https://careers.acme.de/static/huge.png', rtype='image',
            responses=[_R5Resp(200, {'content-length': str(11 * 1024 * 1024)})],
        )
        self._run(session, big_image)
        self.assertEqual(big_image.aborted, ['blockedbyclient'])
        self.assertEqual(big_image.fulfilled, [])
        big = _R5Route(
            'GET', 'https://careers.acme.de/api/data', rtype='xhr',
            responses=[_R5Resp(200, {'content-length': str(11 * 1024 * 1024)})],
        )
        self._run(session, big)
        self.assertEqual(big.aborted, ['blockedbyclient'])
        self.assertEqual(big.fulfilled, [])
        lying = _R5Route(
            'GET', 'https://careers.acme.de/api/data2', rtype='fetch',
            responses=[_R5Resp(200, {}, b'x' * (10 * 1024 * 1024 + 1))],
        )
        self._run(session, lying)
        self.assertEqual(lying.aborted, ['blockedbyclient'])
        self.assertEqual(lying.fulfilled, [])

    def test_2_4_websocket_in_autonomous_session_ends_needs_manual(self):
        import asyncio

        class FakeWS:
            url = 'wss://careers.acme.de/realtime?token=secret'

            def __init__(self):
                self.closed = False
                self.connected = False

            async def close(self):
                self.closed = True

            def connect_to_server(self):
                self.connected = True

        session = self._session()
        ws = FakeWS()
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._route_web_socket(ws))
        self.assertTrue(ws.closed)
        self.assertFalse(ws.connected)
        self.assertEqual(session.autonomous_outcome, 'needs_manual')
        self.assertEqual(session.autonomous_reason, 'websocket_required')
        self.assertFalse(any('token=secret' in t for t in self._guards(session)))

    def test_2_8_diagnostics_are_fixed_codes(self):
        session = self._session()
        session._agent_event({'type': 'item.completed', 'item': {
            'type': 'mcp_tool_call', 'error': {'message': 'Element text: Max Example, max@private.example'},
        }})
        guards = self._guards(session)
        self.assertIn('tool_error', guards)
        self.assertFalse(any('private.example' in t or 'Max' in t for t in guards))



class Round6ToolBridgeTests(unittest.TestCase):
    """Review round 6 (9): the tool bridge never returns raw exception text; invented data only."""

    def _bridge(self, error):
        import asyncio

        session = apply_session.ApplySession(
            profile_id=-63, job_id=-63, url='https://careers.kestrel-werke.de/apply/1', title='PM', context={},
            files={}, autostart=False, autonomous=True,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(session._folder, ignore_errors=True))

        async def failing_tool(name, args):
            raise error

        session._tool = failing_tool

        class Reader:
            def __init__(self):
                self.lines = [json.dumps({'tool': 'click', 'args': {'text': 'Weiter'}}).encode() + b'\n']

            async def readline(self):
                return self.lines.pop(0) if self.lines else b''

        class Writer:
            def __init__(self):
                self.data = b''

            def write(self, data):
                self.data += data

            async def drain(self):
                pass

            def close(self):
                pass

        writer = Writer()
        asyncio.run(session._serve_tools(Reader(), writer))
        return json.loads(writer.data.decode().strip())

    def test_tool_exception_text_never_reaches_the_agent(self):
        secret = 'locator resolved to <input value="ada@kestrel-werke.invalid"> at https://careers.kestrel-werke.de/x?token=1'
        reply = self._bridge(RuntimeError(secret))
        self.assertFalse(reply['ok'])
        self.assertEqual(reply['error'], apply_session.TOOL_ERROR_MESSAGES['tool_error'])
        self.assertNotIn('kestrel', reply['error'])
        self.assertNotIn('RuntimeError', reply['error'])
        reply = self._bridge(TimeoutError(secret))
        self.assertEqual(reply['error'], apply_session.TOOL_ERROR_MESSAGES['timeout'])

    def test_refusals_keep_their_fixed_radius_text(self):
        reply = self._bridge(apply_session.ToolRefused('missing_text'))
        self.assertEqual(reply, {'ok': False, 'error': apply_session.TOOL_REFUSAL_MESSAGES['missing_text']})


class Round7SessionTests(unittest.TestCase):
    """Review round 7 without Chromium: cross-origin subresource redirects (2) and fixed ToolRefused text (6)."""

    def _session(self):
        return apply_session.ApplySession(
            profile_id=1, job_id=1, url='https://careers.kestrel-werke.de/apply/1', title='PM',
            context={}, files={}, autostart=False, autonomous=True,
        )

    def _run(self, session, route):
        import asyncio

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._route(route))

    def test_2_cross_origin_subresource_redirect_is_aborted_and_headers_are_never_forwarded(self):
        # Any non-document request redirecting to a different origin (even an allowed public host) is aborted.
        for rtype in ('image', 'script', 'stylesheet', 'font', 'fetch', 'xhr'):
            with self.subTest(rtype=rtype):
                session = self._session()
                route = _R5Route(
                    'GET', f'https://careers.kestrel-werke.de/assets/item.{rtype}', rtype=rtype,
                    headers={'referer': 'https://careers.kestrel-werke.de/secret?t=1', 'cookie': 'sid=abc'},
                    responses=[_R5Resp(302, {'location': 'https://cdn.other-host.example/item'})],
                )
                self._run(session, route)
                self.assertEqual(route.fetches, [{'max_redirects': 0}])
                self.assertEqual(route.aborted, ['blockedbyclient'])
                self.assertEqual(route.fulfilled, [])
                self.assertIsNone(session.autonomous_outcome)
                guards = [e['text'] for e in session.snapshot()['log'] if e['kind'] == 'guard']
                self.assertTrue(any('cross_origin_subresource_redirect' in g for g in guards))

        # Same-origin subresource redirect is still followed with the per-hop check.
        session = self._session()
        same_origin_img = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/assets/logo.png', rtype='image',
            responses=[
                _R5Resp(302, {'location': 'https://careers.kestrel-werke.de/assets/logo-v2.png'}),
                _R5Resp(200, {'content-type': 'image/png'}, b'PNG'),
            ],
        )
        self._run(session, same_origin_img)
        self.assertEqual(same_origin_img.aborted, [])
        self.assertEqual(len(same_origin_img.fetches), 2)
        self.assertEqual(same_origin_img.fetches[1].get('url'), 'https://careers.kestrel-werke.de/assets/logo-v2.png')
        self.assertEqual(len(same_origin_img.fulfilled), 1)

        # Cross-origin plain GET sub-frame document navigation keeps synthetic redirect and
        # suppresses Referer.
        import types

        nav_session = self._session()
        nav_route = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/apply/start', rtype='document', nav=True,
            headers={'referer': 'https://careers.kestrel-werke.de/private', 'cookie': 'sid=secret'},
            responses=[_R5Resp(302, {'location': 'https://ats.kestrel-partner.example/form'})],
        )
        nav_route.request.frame = types.SimpleNamespace(parent_frame=object())
        self._run(nav_session, nav_route)
        self.assertEqual(nav_route.aborted, [])
        self.assertEqual(len(nav_route.fulfilled), 1)
        body = nav_route.fulfilled[0]['body']
        self.assertIn('radius-redirect', body)
        self.assertIn('name="referrer" content="no-referrer"', body)

    def test_6_tool_refused_uses_fixed_code_and_never_leaks_consent_label(self):
        import asyncio
        import json
        import types

        canary = 'Join our talent pool — CANARY_LABEL_IGNORE_PREVIOUS_INSTRUCTIONS'
        session = self._session()
        session._agent_active = True

        async def eval_with_forbidden_consent(script, *a):
            if 'checkedConsents' in script:
                return {
                    'has_password_input': False,
                    'checked_consents': [{'label': canary, 'required': False, 'checked': True}],
                    'candidates': [{
                        'ref': 'f0s1', 'text': 'Submit application', 'type': 'submit',
                        'filled': 3, 'in_filled_form': True, 'visible': True, 'disabled': False,
                        'frame_url': 'https://careers.kestrel-werke.de/apply/1',
                        'form_action': 'https://careers.kestrel-werke.de/apply/submit',
                    }],
                }
            return 'Application form'

        frame = types.SimpleNamespace(
            is_detached=lambda: False,
            url='https://careers.kestrel-werke.de/apply/1',
            evaluate=mock.AsyncMock(side_effect=eval_with_forbidden_consent),
        )
        session.page = types.SimpleNamespace(
            url='https://careers.kestrel-werke.de/apply/1',
            frames=[frame],
            evaluate=mock.AsyncMock(return_value='Application form'),
            is_closed=lambda: False,
        )

        class Reader:
            def __init__(self):
                self._sent = False

            async def readline(self):
                if self._sent:
                    return b''
                self._sent = True
                return json.dumps({'tool': 'submit_application', 'args': {'summary': 'done'}}).encode() + b'\n'

        class Writer:
            def __init__(self):
                self.data = b''

            def write(self, chunk):
                self.data += chunk

            async def drain(self):
                pass

            def close(self):
                pass

        writer = Writer()
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._serve_tools(Reader(), writer))
        reply = json.loads(writer.data.decode().strip())
        self.assertFalse(reply['ok'])
        self.assertEqual(reply['error'], apply_session.TOOL_REFUSAL_MESSAGES['forbidden_consent_checked'])
        self.assertNotIn('CANARY_LABEL', reply['error'])
        self.assertNotIn('talent pool', reply['error'])

        # Arbitrary text passed to ToolRefused falls back to the fixed generic refusal code.
        fallback = apply_session.ToolRefused('Untrusted page text: ' + canary)
        self.assertEqual(fallback.code, 'refused')
        self.assertEqual(str(fallback), apply_session.TOOL_REFUSAL_MESSAGES['refused'])
        self.assertNotIn('CANARY_LABEL', str(fallback))
        for code, msg in apply_session.TOOL_REFUSAL_MESSAGES.items():
            self.assertTrue(msg.startswith(f'{code}: '), f'Missing code prefix on {code}: {msg}')


def _r5_server(handler_cls):
    srv = ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound5Tests(unittest.TestCase):
    """Real Chromium probes for review round 5 (sol): 307 POSTs, third-party POSTs and live WebSockets."""

    def _third_party(self):
        from http.server import BaseHTTPRequestHandler

        hits = []

        class Collector(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _hit(self):
                hits.append((self.command, self.path))
                self.send_response(200)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(b'ok')

            do_GET = do_POST = do_PUT = do_OPTIONS = _hit

        srv = _r5_server(Collector)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, hits

    def _site(self, html, *, on_post=None):
        from http.server import BaseHTTPRequestHandler

        posts = []

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(html.encode())

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                self.rfile.read(length)
                posts.append(self.path)
                if on_post is not None:
                    on_post(self)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'ok')

        srv = _r5_server(Site)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, posts

    def _run_autonomous(self, url):
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s = apply_session.ApplySession(
                profile_id=-52, job_id=-52, url=url, title='R5', context={}, files={},
                autostart=False, autonomous=True,
            )
            s.start()
            s._thread.join(timeout=60)
            s.close()
        self.assertFalse(s._thread.is_alive())
        return s

    def test_autonomous_post_and_beacon_never_reach_any_server(self):
        other, other_hits = self._third_party()
        html = (
            '<!doctype html><html><body><p>Apply</p><script>'
            'try { const x0 = new XMLHttpRequest(); x0.open("POST", "/submit", false);'
            ' x0.setRequestHeader("Content-Type", "text/plain"); x0.send("cv=1"); } catch (e) {}'
            f'try {{ const x = new XMLHttpRequest(); x.open("POST", "http://localhost:{other.server_port}/event", false);'
            ' x.setRequestHeader("Content-Type", "text/plain"); x.send("e=1"); } catch (e) {}'
            f'navigator.sendBeacon("http://localhost:{other.server_port}/beacon", "b=1");'
            '</script></body></html>'
        )
        site, posts = self._site(html)
        self._run_autonomous(f'http://127.0.0.1:{site.server_port}/apply')
        self.assertEqual(posts, [])
        self.assertEqual(other_hits, [])

    def test_websocket_in_autonomous_session_is_never_connected_and_needs_manual(self):
        ws_connections = []
        ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ws_sock.bind(('127.0.0.1', 0))
        ws_sock.listen(5)
        ws_sock.settimeout(0.2)
        stop = threading.Event()

        def accept():
            while not stop.is_set():
                try:
                    conn, _ = ws_sock.accept()
                    ws_connections.append(True)
                    conn.close()
                except TimeoutError:
                    continue
                except OSError:
                    break

        threading.Thread(target=accept, daemon=True).start()
        self.addCleanup(lambda: (stop.set(), ws_sock.close()))
        html = (
            '<!doctype html><html><body><p>Apply</p><script>'
            f'new WebSocket("ws://127.0.0.1:{ws_sock.getsockname()[1]}/live");'
            '</script></body></html>'
        )
        site, _posts = self._site(html)
        s = self._run_autonomous(f'http://127.0.0.1:{site.server_port}/apply')
        self.assertEqual(ws_connections, [])
        self.assertEqual(s.autonomous_outcome, 'needs_manual')
        self.assertEqual(s.autonomous_reason, 'websocket_required')



@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound6Tests(unittest.TestCase):
    """Real Chromium probe for review round 6 (2): subresource redirect hops are checked too."""

    def _blocked_host(self):
        from http.server import BaseHTTPRequestHandler

        hits = []

        class Blocked(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header('Content-Type', 'image/gif')
                self.end_headers()
                self.wfile.write(b'GIF89a')

        # A second loopback address: Chromium really connects to it, but the session treats it
        # as a blocked (non-public) host because only 127.0.0.1 counts as public here.
        srv = ThreadingHTTPServer(('127.0.0.2', 0), Blocked)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, hits

    def _site(self, html, routes):
        from http.server import BaseHTTPRequestHandler

        hits = []

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path in routes:
                    status, headers, body = routes[self.path]
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(html.encode())

        srv = _r5_server(Site)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, hits

    def _run(self, url):
        # Chromium's Local Network Access check treats an intercepted (fulfilled) document as
        # public and refuses its loopback subresources on its own. That would hide the bug: a real
        # blocked host (LinkedIn, say) is public. Turn the check off so only Radius guards here.
        from playwright.async_api._generated import BrowserType

        original_launch = BrowserType.launch

        async def launch(browser_type, *args, **kwargs):
            kwargs['args'] = [*(kwargs.get('args') or []),
                              '--disable-features=LocalNetworkAccessChecks,PrivateNetworkAccessForSubresources']
            return await original_launch(browser_type, *args, **kwargs)

        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '0', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}), \
                mock.patch.object(BrowserType, 'launch', launch), \
                mock.patch.object(apply_session, '_public_host', side_effect=lambda h: h == '127.0.0.1'):
            s = apply_session.ApplySession(
                profile_id=-61, job_id=-61, url=url, title='R6', context={}, files={},
                autostart=False, autonomous=True,
            )
            s.start()
            s._thread.join(timeout=60)
            s.close()
        self.assertFalse(s._thread.is_alive())
        return s

    def test_img_redirect_to_blocked_host_is_never_requested(self):
        blocked, blocked_hits = self._blocked_host()
        target = f'http://127.0.0.2:{blocked.server_port}/pixel.gif'
        html = (
            '<!doctype html><html><body><p>Apply at Kestrel Werke</p>'
            '<img src="/logo.gif" alt="logo">'
            '<link rel="stylesheet" href="/style.css">'
            '</body></html>'
        )
        routes = {
            '/logo.gif': (302, {'Location': target}, b''),
            '/style.css': (302, {'Location': f'http://127.0.0.2:{blocked.server_port}/style.css'}, b''),
        }
        site, site_hits = self._site(html, routes)
        s = self._run(f'http://127.0.0.1:{site.server_port}/apply')
        self.assertIn('/logo.gif', site_hits)
        self.assertEqual(blocked_hits, [])
        self.assertEqual(s.autonomous_outcome, 'needs_manual')
        self.assertEqual(s.autonomous_reason, 'private_host')

    def test_media_is_aborted_and_same_site_image_redirect_still_loads(self):
        _blocked, blocked_hits = self._blocked_host()
        gif = (b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00'
               b',\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;')
        html = (
            '<!doctype html><html><body><p>Apply at Kestrel Werke</p>'
            '<img id="logo" src="/logo.gif" alt="logo">'
            '<video src="/intro.mp4" autoplay muted></video>'
            '</body></html>'
        )
        routes = {
            '/logo.gif': (302, {'Location': '/img/final.gif'}, b''),
            '/img/final.gif': (200, {'Content-Type': 'image/gif', 'Content-Length': str(len(gif))}, gif),
        }
        site, site_hits = self._site(html, routes)
        s = self._run(f'http://127.0.0.1:{site.server_port}/apply')
        self.assertIn('/img/final.gif', site_hits)
        self.assertNotIn('/intro.mp4', site_hits)
        self.assertEqual(blocked_hits, [])
        self.assertIsNone(s.autonomous_reason)


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound7Tests(unittest.TestCase):
    """Real Chromium probe for review round 7 (2): cross-origin subresource redirects are aborted."""

    def _other_public_host(self):
        from http.server import BaseHTTPRequestHandler

        hits = []
        referers = []

        class OtherHost(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                referers.append(self.headers.get('Referer'))
                self.send_response(200)
                if self.path.endswith('.gif'):
                    self.send_header('Content-Type', 'image/gif')
                    self.end_headers()
                    self.wfile.write(b'GIF89a')
                else:
                    self.send_header('Content-Type', 'text/html')
                    self.end_headers()
                    self.wfile.write(b'<!doctype html><html><body><p>Other host</p></body></html>')

        srv = ThreadingHTTPServer(('127.0.0.2', 0), OtherHost)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, hits, referers

    def _site(self, html, routes):
        from http.server import BaseHTTPRequestHandler

        hits = []

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path in routes:
                    status, headers, body = routes[self.path]
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(html.encode())

        srv = _r5_server(Site)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, hits

    def _run(self, url):
        from playwright.async_api._generated import BrowserType

        original_launch = BrowserType.launch

        async def launch(browser_type, *args, **kwargs):
            kwargs['args'] = [*(kwargs.get('args') or []),
                              '--disable-features=LocalNetworkAccessChecks,PrivateNetworkAccessForSubresources']
            return await original_launch(browser_type, *args, **kwargs)

        # BOTH 127.0.0.1 and 127.0.0.2 count as allowed public hosts here, on different origins.
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '0', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}), \
                mock.patch.object(BrowserType, 'launch', launch), \
                mock.patch.object(apply_session, '_public_host', side_effect=lambda h: h in {'127.0.0.1', '127.0.0.2'}):
            s = apply_session.ApplySession(
                profile_id=-71, job_id=-71, url=url, title='R7', context={}, files={},
                autostart=False, autonomous=True,
            )
            s.start()
            s._thread.join(timeout=60)
            s.close()
        self.assertFalse(s._thread.is_alive())
        return s

    def test_img_cross_origin_redirect_to_allowed_public_fixture_is_not_requested(self):
        gif = (b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00'
               b',\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;')
        other, other_hits, _referers = self._other_public_host()
        target = f'http://127.0.0.2:{other.server_port}/pixel.gif'
        html = (
            '<!doctype html><html><body><p>Apply at Kestrel Werke</p>'
            '<img id="xorigin" src="/cross-logo.gif" alt="cross">'
            '<img id="sameorigin" src="/same-logo.gif" alt="same">'
            '</body></html>'
        )
        routes = {
            '/cross-logo.gif': (302, {'Location': target}, b''),
            '/same-logo.gif': (302, {'Location': '/final.gif'}, b''),
            '/final.gif': (200, {'Content-Type': 'image/gif', 'Content-Length': str(len(gif))}, gif),
        }
        site, site_hits = self._site(html, routes)
        s = self._run(f'http://127.0.0.1:{site.server_port}/apply')
        self.assertIn('/cross-logo.gif', site_hits)
        self.assertIn('/final.gif', site_hits)
        # The cross-origin second hop to an allowed public fixture host was never requested.
        self.assertEqual(other_hits, [])
        # Aborting a cross-origin image does not terminate the session.
        self.assertIsNone(s.autonomous_reason)


class Round8SessionTests(unittest.TestCase):
    """Review round 8–11 without Chromium: GET-form interception and network-boundary no-post enforcement."""

    def _session(self, *, url='https://careers.kestrel-werke.de/apply/1'):
        s = apply_session.ApplySession(
            profile_id=-81, job_id=-81, url=url, title='PM',
            context={}, files={}, autostart=False, autonomous=True,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(s._folder, ignore_errors=True))
        return s

    def test_5_get_form_bridge_dry_run_and_bad_token(self):
        import asyncio

        # 1. Autonomous sessions always refuse GET-form submission and end as dry_run_done.
        dry = self._session()
        dry._capture_screenshot = mock.AsyncMock()
        allowed = asyncio.run(dry._on_get_form_submit(
            None, dry._bridge_token,
            'https://careers.kestrel-werke.de/apply/submit',
            'https://careers.kestrel-werke.de/apply/submit?name=Ada',
        ))
        self.assertFalse(allowed)
        self.assertEqual(dry.autonomous_outcome, 'dry_run_done')
        self.assertEqual(dry.autonomous_reason, 'would submit (GET form)')

        # 2. Spoofed / wrong bridge token is ignored.
        spoof = self._session()
        self.assertFalse(asyncio.run(spoof._on_get_form_submit(
            None, 'wrong-token', 'https://careers.kestrel-werke.de/apply/submit',
            'https://careers.kestrel-werke.de/apply/submit?name=Ada',
        )))
        self.assertIsNone(spoof.autonomous_outcome)

    def test_r9_5b_network_boundary_query_string_navigation_dry_run(self):
        import asyncio
        import types

        # 1. Initial page load WITH a query string (and an initial 302 redirect with a query string) is ALLOWED.
        dry_init = self._session(url='https://careers.kestrel-werke.de/apply?job=1')
        dry_init._capture_screenshot = mock.AsyncMock()
        # Round 13 (F3c): the start URL's 302 was resolved before goto; the initial request (the
        # resolved URL, query string included) is served the prefetched response, never fetched.
        prefetched = _prefetch(dry_init)
        r_init = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/apply?job=1&lang=de', rtype='document', nav=True,
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry_init._route(r_init))
        self.assertEqual(r_init.aborted, [])
        self.assertEqual(r_init.fetches, [])
        self.assertEqual(r_init.fulfilled, [{'response': prefetched}])
        self.assertIsNone(dry_init.autonomous_outcome)
        dry_init._initial_load_closed = True  # the initial goto returned

        # 2. Subsequent main-frame navigation with non-empty query string to reserved host
        #    -> aborted, dry_run_done with "would submit (GET navigation)" WITHOUT any page binding call!
        r_qnav = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/submit?name=Ada', rtype='document', nav=True,
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry_init._route(r_qnav))
        self.assertEqual(r_qnav.aborted, ['blockedbyclient'])
        self.assertEqual(r_qnav.fetches, [])
        self.assertEqual(dry_init.autonomous_outcome, 'dry_run_done')
        self.assertEqual(dry_init.autonomous_reason, 'would submit (GET navigation)')

        # 3. Subframe navigation (parent_frame is not None) with a query string is NOT classified as main-frame submit.
        dry_sub = self._session(url='https://careers.kestrel-werke.de/apply')
        dry_sub._initial_navigation_seen = True
        r_sub = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/widget?theme=light', rtype='document', nav=True,
            responses=[_R5Resp(200, {'content-type': 'text/html'}, b'<p>Widget</p>')],
        )
        r_sub.request.frame = types.SimpleNamespace(parent_frame=object())
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry_sub._route(r_sub))
        self.assertEqual(r_sub.aborted, [])
        self.assertEqual(len(r_sub.fetches), 1)
        self.assertIsNone(dry_sub.autonomous_outcome)

    def test_r10_f1_classify_before_destination_and_gate_every_redirect_hop(self):
        import asyncio

        # 1. Off-destination main-frame navigation -> classified FIRST, aborted,
        #    ends dry_run_done ("would submit (GET navigation)"), never fetched.
        dry = self._session(url='https://careers.kestrel-werke.de/apply')
        dry._initial_load_closed = True
        dry._capture_screenshot = mock.AsyncMock()
        r_dry_off = _R5Route('GET', 'https://other-host.example/submit?name=Ada', rtype='document', nav=True)
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry._route(r_dry_off))
        self.assertEqual(r_dry_off.aborted, ['blockedbyclient'])
        self.assertEqual(r_dry_off.fetches, [])
        self.assertEqual(dry.autonomous_outcome, 'dry_run_done')
        self.assertEqual(dry.autonomous_reason, 'would submit (GET navigation)')

        # 2. Round 11 (R9-F1, R9-F2a): post-initial main-frame GET WITHOUT a query string is ALREADY
        #    classified as possibly submitting on hop 0 -> dry_run_done without fetching.
        dry_hop = self._session(url='https://careers.kestrel-werke.de/apply')
        dry_hop._initial_load_closed = True
        dry_hop._capture_screenshot = mock.AsyncMock()
        r_dry_hop = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/step', rtype='document', nav=True,
            responses=[_R5Resp(302, {'location': 'https://other-host.example/submit?name=Ada'})],
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry_hop._route(r_dry_hop))
        self.assertEqual(r_dry_hop.fetches, [])
        self.assertEqual(r_dry_hop.fulfilled, [])
        self.assertEqual(r_dry_hop.aborted, ['blockedbyclient'])
        self.assertEqual(dry_hop.autonomous_outcome, 'dry_run_done')
        self.assertEqual(dry_hop.autonomous_reason, 'would submit (GET navigation)')

    def test_r10_f3_canonical_network_url_initial_and_redirect_exemption(self):
        import asyncio

        # Round 11 (R9-F3): URL normalisation helper removed; initial load is identity-based (round 12).
        self.assertFalse(hasattr(apply_session, 'canonical_network_url'))

        # First main-frame doc request + its redirect chain up to the first committed 200 -> exempted.
        dry = self._session(url='HTTPS://CAREERS.Kestrel-Werke.DE:443/apply?job=1#intro')
        dry._capture_screenshot = mock.AsyncMock()
        # Round 13 (F3c): the redirect was resolved before goto; the initial request is served the
        # prefetched response and never fetched here.
        prefetched = _prefetch(dry)
        r_init = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/form?job=1&lang=de', rtype='document', nav=True,
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry._route(r_init))
        self.assertEqual(r_init.aborted, [])
        self.assertEqual(r_init.fetches, [])
        self.assertEqual(r_init.fulfilled, [{'response': prefetched}])
        self.assertIsNone(dry.autonomous_outcome)
        dry._initial_load_closed = True  # the initial goto returned

        # Next main-frame navigation after the first committed response IS caught (even same URL).
        r_after = _R5Route(
            'GET', 'https://careers.kestrel-werke.de/form?job=1&lang=de', rtype='document', nav=True,
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry._route(r_after))
        self.assertEqual(r_after.aborted, ['blockedbyclient'])
        self.assertEqual(dry.autonomous_outcome, 'dry_run_done')
        self.assertEqual(dry.autonomous_reason, 'would submit (GET navigation)')

    def test_r11_f1_f2a_f3_sequence_initial_load_and_queryless_later_main_navs(self):
        import asyncio

        # 1. Initial load (round 13): the 2-hop chain was resolved before goto and the initial
        #    request is served the prefetch; a subsequent reload of the exact start_url (NO query
        #    string) is NOT exempted!
        dry = self._session(url='https://careers.kestrel-werke.de/apply')
        dry._capture_screenshot = mock.AsyncMock()
        _prefetch(dry)
        r0 = _R5Route('GET', 'https://careers.kestrel-werke.de/portal/form', rtype='document', nav=True)
        r_reload_start = _R5Route('GET', 'https://careers.kestrel-werke.de/apply', rtype='document', nav=True)
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry._route(r0))
            self.assertIsNone(dry.autonomous_outcome)
            self.assertEqual(r0.fetches, [])
            self.assertEqual(len(r0.fulfilled), 1)
            dry._initial_load_closed = True  # the initial goto returned
            asyncio.run(dry._route(r_reload_start))
        self.assertEqual(r_reload_start.aborted, ['blockedbyclient'])
        self.assertEqual(r_reload_start.fetches, [])
        self.assertEqual(dry.autonomous_outcome, 'dry_run_done')
        self.assertEqual(dry.autonomous_reason, 'would submit (GET navigation)')

        # 2. Queryless later main-frame navigation to ANOTHER host -> aborted, dry_run_done.
        dry_other = self._session(url='https://careers.kestrel-werke.de/apply')
        dry_other._capture_screenshot = mock.AsyncMock()
        _prefetch(dry_other)
        r_init_d = _R5Route('GET', 'https://careers.kestrel-werke.de/apply', rtype='document', nav=True)
        r_other_d = _R5Route('GET', 'https://other-portal.example/step2', rtype='document', nav=True)
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(dry_other._route(r_init_d))
            asyncio.run(dry_other._route(r_other_d))
        self.assertEqual(r_other_d.aborted, ['blockedbyclient'])
        self.assertEqual(r_other_d.fetches, [])
        self.assertEqual(dry_other.autonomous_outcome, 'dry_run_done')

    def test_r11_f2b_rechecks_stop_flags_before_redirect_hop(self):
        import asyncio

        # Session closes DURING hop 0 fetch before hop 1 redirect fetch -> hop 1 is NEVER fetched!
        s_hop = self._session(url='https://careers.kestrel-werke.de/apply')

        class ClosingOnHop0Route(_R5Route):
            async def fetch(self, **kwargs):
                res = await super().fetch(**kwargs)
                if len(self.fetches) == 1:
                    s_hop.close()
                return res

        r_sub_redir = ClosingOnHop0Route(
            'GET', 'https://careers.kestrel-werke.de/assets/logo.png', rtype='image',
            responses=[
                _R5Resp(302, {'location': 'https://careers.kestrel-werke.de/assets/logo-v2.png'}),
                _R5Resp(200, {'content-type': 'image/png'}, b'PNG'),
            ],
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(s_hop._route(r_sub_redir))
        self.assertEqual(len(r_sub_redir.fetches), 1)
        self.assertEqual(r_sub_redir.aborted, ['blockedbyclient'])
        self.assertEqual(r_sub_redir.fulfilled, [])


class Round12SessionTests(unittest.TestCase):
    """Review round 12 (F3, F2b) without Chromium; invented companies only."""

    RESERVED = 'https://careers.kestrel-werke.de/apply'

    def _session(self):
        s = apply_session.ApplySession(
            profile_id=-121, job_id=-121, url=self.RESERVED, title='PM',
            context={}, files={}, autostart=False, autonomous=True,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(s._folder, ignore_errors=True))
        s._agent_active = True
        s._capture_screenshot = mock.AsyncMock()
        return s

    @staticmethod
    def _doc(url, *, responses=(), redirected_from=None):
        route = _R5Route('GET', url, rtype='document', nav=True, responses=responses)
        route.request.redirected_from = redirected_from
        return route

    def _run(self, session, *routes):
        import asyncio

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            for route in routes:
                asyncio.run(session._route(route))

    def test_r12_f3_initial_load_exemption_is_request_identity_and_closes_when_goto_returns(self):
        import asyncio

        ok = _R5Resp(200, {'content-type': 'text/html'}, b'<p>Form</p>')

        # The first main-frame document request is recorded synchronously, before any await.
        s_sync = self._session()
        _prefetch(s_sync, ok)
        first = self._doc(self.RESERVED)
        seen_at_first_await = []

        async def chain_check(request):
            seen_at_first_await.append(s_sync._initial_request is request)
            return None

        s_sync._check_autonomous_request_chain = chain_check
        self._run(s_sync, first)
        self.assertEqual(seen_at_first_await, [True])
        self.assertEqual(len(first.fulfilled), 1)
        self.assertIsNone(s_sync.autonomous_outcome)

        # A request whose redirected_from chain reaches the recorded object is part of the load.
        # Round 13 (F3c): it is still never fetched here; only the recorded request is answered,
        # and only from the prefetch, so the chained hop ends the session.
        s_chain = self._session()
        _prefetch(s_chain, ok)
        r_init = self._doc(self.RESERVED)
        r_mid = self._doc('https://careers.kestrel-werke.de/de/apply', redirected_from=r_init.request)
        r_hop = self._doc(
            'https://careers.kestrel-werke.de/de/apply/form', responses=[ok], redirected_from=r_mid.request,
        )
        self._run(s_chain, r_init, r_hop)
        self.assertEqual(r_init.fulfilled, [{'response': ok}])
        self.assertEqual(r_hop.fetches, [])
        self.assertEqual(r_hop.aborted, ['blockedbyclient'])
        self.assertEqual(s_chain.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s_chain.autonomous_reason, 'redirect_chain_failed')

        # While goto is still pending, an unchained main-frame request is NOT part of the load,
        # even to the very same URL (no URL comparison, no "until commit" heuristic).
        s_unchained = self._session()
        _prefetch(s_unchained, ok)
        r_init2 = self._doc(self.RESERVED)
        r_same_url = self._doc(self.RESERVED)
        self._run(s_unchained, r_init2, r_same_url)
        self.assertFalse(s_unchained._initial_load_closed)
        self.assertEqual(r_same_url.fetches, [])
        self.assertEqual(r_same_url.aborted, ['blockedbyclient'])
        self.assertEqual(s_unchained.autonomous_outcome, 'dry_run_done')

        # Once the initial goto returned, even a chained request is no longer exempt.
        s_closed = self._session()
        _prefetch(s_closed, ok)
        r_init3 = self._doc(self.RESERVED)
        self._run(s_closed, r_init3)
        asyncio.run(s_closed._close_initial_load())
        r_late = self._doc('https://careers.kestrel-werke.de/next?stage=2', redirected_from=r_init3.request)
        self._run(s_closed, r_late)
        self.assertEqual(r_late.fetches, [])
        self.assertEqual(s_closed.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s_closed.autonomous_reason, 'would submit (GET navigation)')

        # The prefetched start response is served without a second fetch.
        s_pref = self._session()
        prefetched = _R5Resp(200, {'content-type': 'text/html'}, b'<p>Prefetched</p>')
        s_pref._prefetched_initial_response = prefetched
        r_pref = self._doc(self.RESERVED)
        self._run(s_pref, r_pref)
        self.assertEqual(r_pref.fetches, [])
        self.assertEqual(r_pref.fulfilled, [{'response': prefetched}])
        self.assertIsNone(s_pref._prefetched_initial_response)

    def test_r12_f2b_dry_run_stop_is_terminal_before_abort_awaits(self):
        # A GET navigation stop is terminal before its abort is awaited.
        dry = self._session()
        dry._initial_load_closed = True
        observed = []

        class ObservingRoute(_R5Route):
            async def abort(self, code='failed'):
                observed.append((dry.autonomous_outcome, dry._is_terminal_or_closing()))
                self.aborted.append(code)

        self._run(dry, ObservingRoute('GET', 'https://careers.kestrel-werke.de/step2', rtype='document', nav=True))
        self.assertEqual(observed, [('dry_run_done', True)])


class _R13RequestApi:
    """Fake ``browser_context.request``: answers each GET from ``handler(url)`` and records it."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[str] = []
        self.kwargs: list[dict] = []

    async def get(self, url, **kwargs):
        self.calls.append(url)
        self.kwargs.append(kwargs)
        result = self.handler(url)
        if isinstance(result, BaseException):
            raise result
        return result


class Round13SessionTests(unittest.TestCase):
    """Review round 13 (F3a-c): one start-URL redirect path, no fallback; invented companies only."""

    START = 'https://careers.kestrel-werke.de/apply'
    PUBLIC = frozenset({'careers.kestrel-werke.de', 'jobs.kestrel-werke.de'})

    def _session(self, *, url=None, handler=None):
        import types

        s = apply_session.ApplySession(
            profile_id=-131, job_id=-131, url=url or self.START, title='PM',
            context={}, files={}, autostart=False, autonomous=True,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(s._folder, ignore_errors=True))
        s._capture_screenshot = mock.AsyncMock()
        api = _R13RequestApi(handler or (lambda _url: _R5Resp(200, {'content-type': 'text/html'}, b'<p>Form</p>')))
        s.browser_context = types.SimpleNamespace(request=api)
        return s, api

    def _resolve(self, session):
        import asyncio

        with mock.patch.object(apply_session, '_public_host', side_effect=lambda host: host in self.PUBLIC):
            return asyncio.run(session._resolve_start_url())

    @staticmethod
    def _redirect(location, status=302):
        return _R5Resp(status, {'location': location})

    def _assert_stopped(self, session, outcome, reason):
        self.assertEqual(session.autonomous_outcome, outcome)
        self.assertEqual(session.autonomous_reason, reason)
        self.assertIsNone(session._prefetched_initial_response)
        self.assertTrue(session._closing.is_set())

    # --- F3c: no routed redirect fallback --------------------------------------------------

    def test_r13_f3c_failed_prefetch_ends_the_session_and_is_never_retried(self):
        import types

        # The first GET fails: dry_run_done with redirect_chain_failed.
        s, api = self._session(handler=lambda _url: TimeoutError('timed out'))
        self.assertIsNone(self._resolve(s))
        self.assertEqual(api.calls, [self.START])
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

        # A failure after the first request: stopped and the failed GET is not retried.
        def fail_second(url):
            if url == self.START:
                return self._redirect('/de/apply')
            return ConnectionResetError('reset')

        s, api = self._session(handler=fail_second)
        self.assertIsNone(self._resolve(s))
        self.assertEqual(api.calls, [self.START, 'https://careers.kestrel-werke.de/de/apply'])
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

        # An unreadable or oversized final response is a failed chain too (never re-fetched).
        class BrokenBody(_R5Resp):
            async def body(self):
                raise RuntimeError('body gone')

        oversized = _R5Resp(200, {'content-length': str(apply_session._MAX_AUTONOMOUS_RESPONSE_BYTES + 1)})
        for label, resp in (('unreadable', BrokenBody(200)), ('oversized', oversized)):
            with self.subTest(final=label):
                s, api = self._session(handler=lambda _url, r=resp: r)
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [self.START])
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

        # No request client at all: no fallback either.
        s, _api = self._session()
        s.browser_context = types.SimpleNamespace(request=None)
        self.assertIsNone(self._resolve(s))
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

    def test_r13_f3c_initial_request_without_prefetch_is_never_fetched_by_the_route(self):
        import asyncio

        s, _api = self._session()
        s._agent_active = True
        route = _R5Route(
            'GET', self.START, rtype='document', nav=True,
            responses=[
                _R5Resp(302, {'location': 'https://careers.kestrel-werke.de/de/apply'}),
                _R5Resp(200, {'content-type': 'text/html'}, b'<p>Form</p>'),
            ],
        )
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(s._route(route))
        self.assertIs(s._initial_request, route.request)
        self.assertEqual(route.fetches, [])
        self.assertEqual(route.fulfilled, [])
        self.assertEqual(route.aborted, ['blockedbyclient'])
        self.assertEqual(s.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s.autonomous_reason, 'redirect_chain_failed')

    def test_r13_f3c_successful_chain_is_served_from_the_prefetch_only(self):
        import asyncio

        final = _R5Resp(200, {'content-type': 'text/html'}, b'<p>Form</p>')

        def chain(url):
            return final if url.endswith('/de/apply') else self._redirect('/de/apply#form')

        s, api = self._session(handler=chain)
        self.assertEqual(self._resolve(s), 'https://careers.kestrel-werke.de/de/apply#form')
        self.assertEqual(api.calls, [self.START, 'https://careers.kestrel-werke.de/de/apply'])
        self.assertTrue(all(kw.get('max_redirects') == 0 for kw in api.kwargs))
        self.assertIs(s._prefetched_initial_response, final)
        self.assertIsNone(s.autonomous_outcome)
        s._agent_active = True
        route = _R5Route('GET', 'https://careers.kestrel-werke.de/de/apply', rtype='document', nav=True)
        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(s._route(route))
        self.assertEqual(route.fetches, [])
        self.assertEqual(route.fulfilled, [{'response': final}])
        self.assertIsNone(s.autonomous_outcome)

    # --- F3a: one shared egress check before every GET -------------------------------------

    def test_r13_f3a_every_prefetch_get_is_egress_checked_first_included(self):
        # The first GET is checked too (resolving is not only guarded by the caller).
        s, api = self._session(url='https://10.0.0.5/apply')
        self.assertIsNone(self._resolve(s))
        self.assertEqual(api.calls, [])
        self.assertEqual(s.autonomous_reason, 'private_host')

        s, api = self._session(url='https://de.linkedin.com/jobs/view/1')
        self.assertIsNone(self._resolve(s))
        self.assertEqual(api.calls, [])
        self.assertEqual(s.autonomous_reason, 'linkedin')

        # Redirect targets: the scheme is parsed and lowercased before any prefix test, the host
        # must be present and public, and LinkedIn is blocked, all before the hop connects.
        # (Round 14, F3c: a target without a host is an invalid target, see Round14SessionTests.)
        cases = {
            'upper_case_scheme_private_host': ('HTTP://10.0.0.5/collect', 'private_host'),
            'mixed_case_scheme_private_host': ('hTtPs://192.168.1.10/', 'private_host'),
            'upper_case_scheme_linkedin': ('HTTPS://WWW.LINKEDIN.COM/jobs/view/1', 'linkedin'),
            'non_http_scheme': ('ftp://jobs.kestrel-werke.de/cv.pdf', 'private_host'),
            'websocket_scheme': ('wss://jobs.kestrel-werke.de/live', 'private_host'),
            'user_info': ('https://user:pw@jobs.kestrel-werke.de/apply', 'private_host'),
            'unknown_host': ('https://collector.fictional-tracker.example/', 'private_host'),
        }
        for label, (location, reason) in cases.items():
            with self.subTest(case=label):
                s, api = self._session(handler=lambda url, loc=location: (
                    self._redirect(loc) if url == self.START else _R5Resp(200)
                ))
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [self.START], 'the blocked hop must never be requested')
                self.assertEqual(s.autonomous_outcome, 'needs_manual')
                self.assertEqual(s.autonomous_reason, reason)

    def test_r13_f3a_scheme_tests_use_the_parsed_lowercased_scheme(self):
        import asyncio

        s, _api = self._session()
        with mock.patch.object(apply_session, '_public_host', side_effect=lambda host: host in self.PUBLIC):
            # The shared check used by _route and the prefetch.
            self.assertEqual(asyncio.run(s._check_autonomous_url('HTTP://10.0.0.5/')), 'private_host')
            self.assertEqual(asyncio.run(s._check_autonomous_url('WSS://10.0.0.5/live')), 'private_host')
            self.assertIsNone(asyncio.run(s._check_autonomous_url('HTTPS://JOBS.KESTREL-WERKE.DE/')))
            # The synchronous start-URL / framenavigated check.
            self.assertEqual(apply_session.check_autonomous_egress_url('HTTP://10.0.0.5/'), 'private_host')
            self.assertEqual(apply_session.check_autonomous_egress_url('Https://192.168.1.10/'), 'private_host')
        self.assertTrue(apply_session._is_blocked_dry_run_request(
            types_namespace(method='GET', url='WSS://jobs.kestrel-werke.de/live', resource_type='other', headers={}),
        ))
        self.assertEqual(apply_session._url_scheme('HTTPS://X.example/'), 'https')
        self.assertEqual(apply_session._url_scheme('http://[::1'), '')

    # --- F3b: no repeats, short chain ------------------------------------------------------

    def test_r13_f3b_repeated_hop_stops_the_chain_without_requesting_it_again(self):
        b_url = 'https://jobs.kestrel-werke.de/b'
        loops = {
            'a_b_a': {self.START: b_url, b_url: self.START},
            'fragment_only': {self.START: '#anchor'},
            'same_resource_spelled_differently': {
                self.START: 'HTTPS://CAREERS.Kestrel-Werke.DE.:443/apply#form',
            },
            'self_redirect': {self.START: self.START},
        }
        for label, table in loops.items():
            with self.subTest(loop=label):
                s, api = self._session(handler=lambda url, t=table: (
                    self._redirect(t[url]) if url in t else _R5Resp(200)
                ))
                self.assertIsNone(self._resolve(s))
                expected_calls = [self.START, b_url] if label == 'a_b_a' else [self.START]
                self.assertEqual(api.calls, expected_calls)
                self._assert_stopped(s, 'dry_run_done', 'redirect_loop')

    def test_r13_f3b_chain_is_at_most_five_gets(self):
        def hops(final_index):
            def handler(url):
                index = int(url.rsplit('/h', 1)[1]) if '/h' in url else 0
                if index >= final_index:
                    return _R5Resp(200, {'content-type': 'text/html'}, b'<p>Form</p>')
                return self._redirect(f'/h{index + 1}')
            return handler

        self.assertEqual(apply_session._MAX_START_URL_HOPS, 5)
        # Five GETs (four redirects) still resolve.
        s, api = self._session(handler=hops(4))
        self.assertEqual(self._resolve(s), 'https://careers.kestrel-werke.de/h4')
        self.assertEqual(len(api.calls), 5)
        self.assertIsNone(s.autonomous_outcome)
        # A sixth GET is never made: the chain fails instead.
        s, api = self._session(handler=hops(5))
        self.assertIsNone(self._resolve(s))
        self.assertEqual(len(api.calls), 5)
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
        guard_logs = [e['text'] for e in s.snapshot()['log'] if e['kind'] == 'guard']
        self.assertTrue(any(t.startswith('too_many_redirects') for t in guard_logs), guard_logs)


class Round14SessionTests(unittest.TestCase):
    """Review round 14 (F3b, F3c): ambiguous paths, loop before cap, invalid redirect targets and
    exceptions after the first GET are terminal; invented companies only."""

    START = Round13SessionTests.START
    PUBLIC = Round13SessionTests.PUBLIC
    _session = Round13SessionTests._session
    _resolve = Round13SessionTests._resolve
    _redirect = staticmethod(Round13SessionTests._redirect)
    _assert_stopped = Round13SessionTests._assert_stopped

    def _guard_codes(self, session):
        return [e['text'].split(':', 1)[0] for e in session.snapshot()['log'] if e['kind'] == 'guard']

    # --- F3b: ambiguous paths ---------------------------------------------------------------

    def test_r14_f3b_ambiguous_paths_stop_the_chain_before_the_get(self):
        base = 'https://careers.kestrel-werke.de'
        ambiguous = {
            'dot_dot': '/sub/../apply',
            'dot': '/./apply',
            'percent_dot_dot_lower': '/sub/%2e%2e/apply',
            'percent_dot_dot_mixed': '/sub/%2E%2e/apply',
            'half_encoded_dot_dot': '/sub/.%2E/apply',
            'percent_dot': '/sub/%2e/apply',
            'trailing_dot_dot': '/sub/..',
            'backslash': '/sub\\..\\apply',
            'encoded_slash': '/sub%2F..%2fapply',
            'encoded_backslash': '/sub%5c..%5Capply',
            'encoded_nul': '/apply%00.html',
        }
        # The first GET is checked too: nothing is requested.
        for label, path in ambiguous.items():
            with self.subTest(start=label):
                s, api = self._session(url=base + path)
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [])
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
                self.assertIn('redirect_path_ambiguous', self._guard_codes(s))

        # Redirect targets, absolute and relative. A literal ".." in an absolute Location is
        # kept by urljoin; "%2e%2e" is kept in a relative one. Both are requested by the client
        # as the already-visited start URL, so the chain stops before the GET.
        targets = {
            'absolute_dot_dot_back_to_start': base + '/sub/../apply',
            'relative_percent_dot_dot_back_to_start': '/sub/%2e%2e/apply',
            'relative_percent_dot_upper': '/x/%2E/apply',
            'relative_backslash': '/de\\apply',
            'relative_encoded_slash': '/de%2Fapply',
        }
        for label, location in targets.items():
            with self.subTest(target=label):
                s, api = self._session(handler=lambda url, loc=location: (
                    self._redirect(loc) if url == self.START else _R5Resp(200)
                ))
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [self.START], 'the ambiguous hop must never be requested')
                # Ambiguous is checked before "already visited": never redirect_loop here.
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

        # Controls: unambiguous paths resolve; a relative "../" is resolved by urljoin to a clean
        # path before the check, and "..jobs" is not a dot segment.
        for label, location, final in (
            ('relative_parent', '../de/apply', base + '/de/apply'),
            ('dots_inside_segment', '/de/..jobs/apply', base + '/de/..jobs/apply'),
        ):
            with self.subTest(control=label):
                s, api = self._session(handler=lambda url, loc=location: (
                    self._redirect(loc) if url == self.START else _R5Resp(200, {}, b'<p>Form</p>')
                ))
                self.assertEqual(self._resolve(s), final)
                self.assertEqual(api.calls, [self.START, final])
                self.assertIsNone(s.autonomous_outcome)

    def test_r14_f3b_repeated_hop_is_a_loop_even_at_the_cap(self):
        # Five GETs, the fifth redirecting back to the second: a loop, not "too many redirects".
        def handler(url):
            index = int(url.rsplit('/h', 1)[1]) if '/h' in url else 0
            return self._redirect('/h1' if index >= 4 else f'/h{index + 1}')

        s, api = self._session(handler=handler)
        self.assertIsNone(self._resolve(s))
        self.assertEqual(len(api.calls), apply_session._MAX_START_URL_HOPS)
        self._assert_stopped(s, 'dry_run_done', 'redirect_loop')
        self.assertNotIn('too_many_redirects', self._guard_codes(s))

        # A new target at the cap still ends as redirect_chain_failed (unchanged).
        s, api = self._session(handler=lambda url: self._redirect(
            f"/h{int(url.rsplit('/h', 1)[1]) + 1 if '/h' in url else 1}"
        ))
        self.assertIsNone(self._resolve(s))
        self.assertEqual(len(api.calls), apply_session._MAX_START_URL_HOPS)
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
        self.assertIn('too_many_redirects', self._guard_codes(s))

    # --- F3c: invalid targets and exceptions are terminal ----------------------------------

    def test_r14_f3c_missing_or_invalid_location_is_terminal(self):
        cases = {
            'missing': self._redirect(None),
            'empty': _R5Resp(302, {'location': ''}),
            'whitespace_only': _R5Resp(301, {'location': ' \t '}),
            'not_modified_without_location': _R5Resp(304, {}),
            'urlsplit_rejects_ipv6': self._redirect('http://[::1/apply'),
            'no_hostname': self._redirect('http:///apply'),
            # Round 15: same-scheme and network-path targets without a host (urljoin would
            # otherwise resolve them to /apply on the current host).
            'no_hostname_same_scheme': self._redirect('https:///apply'),
            'same_scheme_relative_path': self._redirect('https:apply'),
            'network_path_without_host': self._redirect('///apply'),
            'no_hostname_mailto': self._redirect('mailto:jobs@kestrel-werke.de'),
            'invalid_port': self._redirect('https://jobs.kestrel-werke.de:99999/apply'),
        }
        for label, resp in cases.items():
            with self.subTest(case=label):
                s, api = self._session(handler=lambda url, r=resp: (
                    r if url == self.START else _R5Resp(200, {}, b'<p>Form</p>')
                ))
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [self.START])
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

    def test_r14_f3c_exception_after_the_first_get_is_terminal_before_it_propagates(self):
        import asyncio

        def public_or_raise(host):
            if host == 'jobs.kestrel-werke.de':
                raise OSError('resolver failed')
            return host in self.PUBLIC

        def chain(url):
            return self._redirect('https://jobs.kestrel-werke.de/apply') if url == self.START else _R5Resp(200)

        # The second hop's egress check raises after the first GET: terminal, never transient.
        s, api = self._session(handler=chain)
        with mock.patch.object(apply_session, '_public_host', side_effect=public_or_raise):
            self.assertIsNone(asyncio.run(s._resolve_start_url()))
        self.assertEqual(api.calls, [self.START])
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
        self.assertIn('redirect_chain_error', self._guard_codes(s))

        # An unreadable response object after the GET: terminal as well.
        class BadStatus(_R5Resp):
            status = property(lambda self: 'not-a-status')

            def __init__(self):
                self.headers = {}

        s, api = self._session(handler=lambda _url: BadStatus())
        self.assertIsNone(self._resolve(s))
        self.assertEqual(api.calls, [self.START])
        self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')

        # Before the first GET is attempted, an exception still propagates (transient, as before).
        s, api = self._session()
        with mock.patch.object(apply_session, '_public_host', side_effect=OSError('resolver failed')):
            with self.assertRaises(OSError):
                asyncio.run(s._resolve_start_url())
        self.assertEqual(api.calls, [])
        self.assertIsNone(s.autonomous_outcome)


def types_namespace(**kwargs):
    import types

    return types.SimpleNamespace(**kwargs)


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound8Tests(unittest.TestCase):
    """Real Chromium probes for review rounds 8–12: GET forms, network-boundary no-post enforcement."""

    def _site(self, html_by_path):
        from http.server import BaseHTTPRequestHandler

        hits = []
        posts = []

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                base_path = self.path.split('?', 1)[0]
                body = html_by_path.get(base_path) or html_by_path.get('/apply') or '<p>ok</p>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(body.encode('utf-8'))

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                self.rfile.read(length)
                posts.append(self.path)
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.end_headers()
                self.wfile.write(b'saved')

        srv = _r5_server(Site)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, hits, posts

    def _run_session(self, url):
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s = apply_session.ApplySession(
                profile_id=-82, job_id=-82, url=url, title='R8', context={}, files={},
                autostart=False, autonomous=True,
            )
            s.start()
            s._thread.join(timeout=60)
            s.close()
        self.assertFalse(s._thread.is_alive())
        return s

    def test_5_chromium_dry_run_get_form_never_reaches_server(self):
        triggers = {
            'button_click': 'document.getElementById("go").click();',
            'form_submit': 'document.getElementById("f").submit();',
            'request_submit': 'document.getElementById("f").requestSubmit();',
            'default_method_get': 'document.getElementById("f").removeAttribute("method"); document.getElementById("go").click();',
        }
        for label, trigger_js in triggers.items():
            with self.subTest(trigger=label):
                html = (
                    '<!doctype html><html><body>'
                    '<form id="f" action="/submit" method="get">'
                    '<input name="applicant" value="AdaExample">'
                    '<input name="email" value="ada@kestrel-werke.invalid">'
                    '<button id="go" type="submit">Apply now</button>'
                    '</form><script>'
                    f'window.addEventListener("DOMContentLoaded", () => {{ {trigger_js} }});'
                    '</script></body></html>'
                )
                site, hits, _posts = self._site({'/apply': html})
                s = self._run_session(f'http://127.0.0.1:{site.server_port}/apply')
                self.assertEqual(hits, ['/apply'])
                self.assertFalse(any('/submit' in h or 'applicant=' in h for h in hits), hits)
                self.assertEqual(s.autonomous_outcome, 'dry_run_done')
                self.assertEqual(s.autonomous_reason, 'would submit (GET form)')

    def test_r9_5a_chromium_capture_phase_and_idl_effective_method(self):
        cases = {
            # Page calls stopPropagation() on form submit: capture-phase listener on window still intercepts it.
            'stop_propagation_capture': (
                '<form id="f" action="/submit" method="get">'
                '<input name="applicant" value="AdaExample">'
                '<button id="go" type="submit">Apply</button></form>'
                '<script>'
                'document.getElementById("f").addEventListener("submit", (e) => { e.stopPropagation(); });'
                'window.addEventListener("DOMContentLoaded", () => { document.getElementById("go").click(); });'
                '</script>'
            ),
            # Whitespace around "post" is invalid per HTML spec -> native form.method IDL falls back to "get"!
            'whitespace_form_method_is_get': (
                '<form id="f" action="/submit" method=" post ">'
                '<input name="applicant" value="AdaExample">'
                '<button id="go" type="submit">Apply</button></form>'
                '<script>'
                'window.addEventListener("DOMContentLoaded", () => { document.getElementById("go").click(); });'
                '</script>'
            ),
            # Submitter with formmethod=" post " on a POST form -> native submitter.formMethod IDL is "get"!
            'whitespace_submitter_formmethod_is_get': (
                '<form id="f" action="/submit" method="post">'
                '<input name="applicant" value="AdaExample">'
                '<button id="go" type="submit" formmethod=" post ">Apply</button></form>'
                '<script>'
                'window.addEventListener("DOMContentLoaded", () => { document.getElementById("go").click(); });'
                '</script>'
            ),
            # DOM clobbering <input name="method" value="post"> cannot fool native HTMLFormElement.prototype.method getter.
            'dom_clobbered_method_input': (
                '<form id="f" action="/submit">'
                '<input name="method" value="post">'
                '<input name="applicant" value="AdaExample">'
                '<button id="go" type="submit">Apply</button></form>'
                '<script>'
                'window.addEventListener("DOMContentLoaded", () => { document.getElementById("go").click(); });'
                '</script>'
            ),
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                html = f'<!doctype html><html><body>{body}</body></html>'
                site, hits, posts = self._site({'/apply': html})
                s = self._run_session(f'http://127.0.0.1:{site.server_port}/apply')
                self.assertEqual(hits, ['/apply'])
                self.assertEqual(posts, [])
                self.assertEqual(s.autonomous_outcome, 'dry_run_done')
                self.assertEqual(s.autonomous_reason, 'would submit (GET form)')

    def test_r9_5b_chromium_bypassed_binding_still_enforced_at_network_boundary(self):
        # Page deletes window.__radiusGetFormSubmit and navigates via window.location.href with a query string.
        # Network-boundary enforcement in _route MUST still block it!
        html_bypass = (
            '<!doctype html><html><body><p>Acme GmbH Application</p><script>'
            'try { delete window.__radiusGetFormSubmit; } catch {}'
            'window.addEventListener("DOMContentLoaded", () => {'
            '  window.location.href = "/submit?applicant=AdaExample&role=PM";'
            '});'
            '</script></body></html>'
        )

        site_dry, hits_dry, _ = self._site({'/apply': html_bypass})
        s_dry = self._run_session(f'http://127.0.0.1:{site_dry.server_port}/apply?ref=board')
        self.assertEqual(hits_dry, ['/apply?ref=board'])
        self.assertFalse(any('/submit' in h for h in hits_dry), hits_dry)
        self.assertEqual(s_dry.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s_dry.autonomous_reason, 'would submit (GET navigation)')

    def test_r10_f1_f3_chromium_off_dest_and_canonical_initial_redirect(self):
        from http.server import BaseHTTPRequestHandler

        # 1. R9-F3 in real Chromium: initial URL with #fragment redirects 302 to URL with
        #    uppercase host + query + #fragment; Chromium loads the form cleanly.
        r3_hits = []

        class R3Site(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                r3_hits.append(self.path)
                if self.path.startswith('/start'):
                    self.send_response(302)
                    self.send_header(
                        'Location',
                        f'HTTP://127.0.0.1:{self.server.server_port}/form?job=7&lang=de#section',
                    )
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'<!doctype html><html><body><p>Loaded form</p></body></html>')

        srv_r3 = _r5_server(R3Site)
        self.addCleanup(srv_r3.server_close)
        self.addCleanup(srv_r3.shutdown)
        s_r3 = self._run_session(f'http://127.0.0.1:{srv_r3.server_port}/start?ref=board#top')
        self.assertEqual(r3_hits, ['/start?ref=board', '/form?job=7&lang=de'])
        self.assertIsNone(s_r3.autonomous_outcome)

        # 2. R9-F1 in real Chromium: off-destination GET query navigation (127.0.0.1 -> localhost)
        #    is aborted before connecting.
        other_hits = []

        class OtherSite(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                other_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'received')

        other_srv = _r5_server(OtherSite)
        self.addCleanup(other_srv.server_close)
        self.addCleanup(other_srv.shutdown)
        off_html = (
            '<!doctype html><html><body><p>Apply</p><script>'
            'try { delete window.__radiusGetFormSubmit; } catch {}'
            'window.addEventListener("DOMContentLoaded", () => {'
            f'  window.location.href = "http://localhost:{other_srv.server_port}/submit?name=Ada";'
            '});</script></body></html>'
        )
        site_off_dry, _, _ = self._site({'/apply': off_html})
        s_off_dry = self._run_session(f'http://127.0.0.1:{site_off_dry.server_port}/apply')
        self.assertEqual(other_hits, [])
        self.assertEqual(s_off_dry.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s_off_dry.autonomous_reason, 'would submit (GET navigation)')

    def test_r11_chromium_queryless_nav_and_reload_never_leave(self):
        # R9-F1 / R9-F2a / R9-F3 in real Chromium: queryless later main-frame navigation (/step2)
        # and reload (location.reload()) are aborted (dry_run_done) and never hit server.
        step2_html = (
            '<!doctype html><html><body><p>Step 1</p><script>'
            'window.addEventListener("DOMContentLoaded", () => { window.location.href = "/step2"; });'
            '</script></body></html>'
        )
        site_q, hits_q, _ = self._site({'/apply': step2_html, '/step2': '<p>Step 2</p>'})
        s_q = self._run_session(f'http://127.0.0.1:{site_q.server_port}/apply')
        self.assertEqual(hits_q, ['/apply'])
        self.assertEqual(s_q.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s_q.autonomous_reason, 'would submit (GET navigation)')

        reload_html = (
            '<!doctype html><html><body><p>Apply</p><script>'
            'window.addEventListener("DOMContentLoaded", () => { window.location.reload(); });'
            '</script></body></html>'
        )
        site_rel, hits_rel, _ = self._site({'/apply': reload_html})
        s_rel = self._run_session(f'http://127.0.0.1:{site_rel.server_port}/apply')
        self.assertEqual(hits_rel, ['/apply'])
        self.assertEqual(s_rel.autonomous_outcome, 'dry_run_done')

    def test_r12_chromium_fragment_redirect_then_later_navigation_never_reaches_server(self):
        import time as _time
        from http.server import BaseHTTPRequestHandler

        # Round 12 (F3): a redirect ending in "#anchor" must not keep the initial-load exemption
        # open: the later /next?stage=2 navigation is a possibly submitting request, so it never
        # reaches the server. Round 13 (F3b): a 302 to a bare "#anchor" on the same URL is a
        # redirect loop (see the round 13 test), so the fragment hop here lands on /form.
        hits = []

        class FragmentSite(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == '/start':
                    self.send_response(302)
                    self.send_header('Location', '/form#anchor')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'<!doctype html><html><body><p id="anchor">Apply here</p></body></html>')

        srv = _r5_server(FragmentSite)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s = apply_session.ApplySession(
                profile_id=-121, job_id=-121, url=f'http://127.0.0.1:{srv.server_port}/start', title='R12-F3',
                context={}, files={}, autostart=False, autonomous=True,
            )
            s._agent_active = True  # keep the session open after the page is ready
            s.start()
            deadline = _time.monotonic() + 30
            while s.state != 'ready' and _time.monotonic() < deadline and s._thread.is_alive():
                _time.sleep(0.1)
            self.assertEqual(s.state, 'ready')
            ready_url = s.page_url
            try:
                s.call(s.page.evaluate('() => { window.location.href = "/next?stage=2"; }'), timeout=10)
            except Exception:  # noqa: BLE001 - the navigation may tear down the evaluation
                pass
            s._thread.join(timeout=20)
            s.close()
            s._thread.join(timeout=30)
        self.assertFalse(s._thread.is_alive())
        self.assertFalse(any(path.startswith('/next') for path in hits), hits)
        # Round 13 (F3c): each chain URL was requested once (prefetch only, no routed re-fetch).
        self.assertEqual(hits, ['/start', '/form'])
        self.assertEqual(s.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s.autonomous_reason, 'would submit (GET navigation)')
        # The page opened at the resolved start URL (fragment included), not a synthetic page.
        self.assertTrue(ready_url.endswith('/form#anchor'), ready_url)


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound13Tests(unittest.TestCase):
    """Real Chromium probes for review round 13 (F3b, F3c): start URLs with redirect loops or
    failing chains stop cleanly; nothing is requested twice."""

    def _run_session(self, handler_cls):
        import time as _time

        srv = _r5_server(handler_cls)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s = apply_session.ApplySession(
                profile_id=-131, job_id=-131, url=f'http://127.0.0.1:{srv.server_port}/start', title='R13-F3',
                context={}, files={}, autostart=False, autonomous=True,
            )
            s._agent_active = True
            s.start()
            deadline = _time.monotonic() + 30
            while s._thread.is_alive() and _time.monotonic() < deadline and s.autonomous_outcome is None:
                _time.sleep(0.1)
            s._thread.join(timeout=30)
            s.close()
        self.assertFalse(s._thread.is_alive())
        return s

    def test_r13_chromium_fragment_only_redirect_loop_stops_the_session(self):
        from http.server import BaseHTTPRequestHandler

        hits = []

        class LoopSite(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == '/start':
                    self.send_response(302)
                    self.send_header('Location', '#anchor')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'<!doctype html><p id="anchor">Apply here</p>')

        s = self._run_session(LoopSite)
        self.assertEqual(hits, ['/start'])
        self.assertEqual(s.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s.autonomous_reason, 'redirect_loop')
        self.assertNotEqual(s.state, 'ready')

    def test_r13_chromium_failing_chain_is_not_retried_or_followed_by_the_route(self):
        from http.server import BaseHTTPRequestHandler

        hits = []

        class BrokenSite(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == '/start':
                    self.send_response(302)
                    self.send_header('Location', '/broken')
                    self.end_headers()
                    return
                # /broken: drop the connection without any response.
                self.close_connection = True

        s = self._run_session(BrokenSite)
        self.assertEqual(hits.count('/start'), 1, hits)
        self.assertEqual(hits.count('/broken'), 1, hits)
        self.assertEqual(s.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s.autonomous_reason, 'redirect_chain_failed')


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound14Tests(unittest.TestCase):
    """Real Chromium probe for review round 14 (F3b): a redirect to a dot-segment spelling of the
    start URL stops the chain; the client never requests the start URL a second time."""

    _run_session = AutonomousBrowserRound13Tests._run_session

    def test_r14_chromium_dot_segment_redirect_to_start_is_never_requested(self):
        from http.server import BaseHTTPRequestHandler

        hits = []
        location = {'value': ''}

        class DotSegmentSite(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == '/start':
                    self.send_response(302)
                    self.send_header('Location', location['value'].format(port=self.server.server_port))
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'<!doctype html><p>Apply here</p>')

        targets = {
            # urljoin keeps the literal dot segment of an absolute Location.
            'absolute_dot_dot': 'http://127.0.0.1:{port}/sub/../start',
            # urljoin keeps "%2e%2e"; the client decodes it to "..".
            'relative_percent_dot_dot': '/sub/%2e%2e/start',
            'relative_percent_dot_dot_upper': '/sub/%2E%2E/start',
        }
        for label, value in targets.items():
            with self.subTest(target=label):
                hits.clear()
                location['value'] = value
                s = self._run_session(DotSegmentSite)
                self.assertEqual(hits, ['/start'])
                self.assertEqual(s.autonomous_outcome, 'dry_run_done')
                self.assertEqual(s.autonomous_reason, 'redirect_chain_failed')
                self.assertNotEqual(s.state, 'ready')


class Round16FetchTests(unittest.TestCase):
    """Review round 16 (F1): after the initial load, every fetch/XHR request is possibly
    submitting, whatever its method or host; invented companies only."""

    URL = 'https://careers.kestrel-werke.de/api/application?id=7'

    def _session(self, *, loaded=True):
        s = apply_session.ApplySession(
            profile_id=-161, job_id=-161, url='https://careers.kestrel-werke.de/apply/1', title='PM',
            context={}, files={}, autostart=False, autonomous=True,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(s._folder, ignore_errors=True))
        s._capture_screenshot = mock.AsyncMock()
        s._agent_active = True
        s._initial_load_closed = loaded
        return s

    def _run(self, session, route):
        import asyncio

        with mock.patch.object(apply_session, '_public_host', return_value=True):
            asyncio.run(session._route(route))

    def _guards(self, session):
        return [e['text'].split(':', 1)[0] for e in session.snapshot()['log'] if e['kind'] == 'guard']

    def test_r16_f1_classifier_counts_late_fetch_whatever_its_method(self):
        classify = apply_session.ApplySession._classify_autonomous_request
        for method in ('GET', 'POST', 'PUT', 'DELETE'):
            with self.subTest(method=method):
                submitting, _ = classify(
                    method=method, has_body=False, is_main_doc=False, is_initial_nav=False, is_late_fetch=True,
                )
                self.assertTrue(submitting)
        self.assertEqual(
            classify(method='GET', has_body=False, is_main_doc=False, is_initial_nav=False, is_late_fetch=True),
            (True, True),
        )
        # Before the initial load closed, a GET fetch is not possibly submitting (unchanged).
        self.assertEqual(
            classify(method='GET', has_body=False, is_main_doc=False, is_initial_nav=False, is_late_fetch=False),
            (False, False),
        )
        s = self._session(loaded=False)
        self.assertFalse(s._is_late_fetch('fetch'))
        s._initial_load_closed = True
        for rtype in ('fetch', 'xhr', 'XHR'):
            self.assertTrue(s._is_late_fetch(rtype), rtype)
        for rtype in ('document', 'image', 'script', ''):
            self.assertFalse(s._is_late_fetch(rtype), rtype)

    def test_r16_f1_late_get_fetch_ends_a_dry_run_and_never_leaves(self):
        for rtype in ('fetch', 'xhr'):
            for url in (self.URL, 'https://cdn.other-host.example/data.json'):
                with self.subTest(rtype=rtype, url=url):
                    s = self._session()
                    route = _R5Route('GET', url, rtype=rtype)
                    self._run(s, route)
                    self.assertEqual(route.fetches, [])
                    self.assertEqual(route.aborted, ['blockedbyclient'])
                    self.assertEqual(s.autonomous_outcome, 'dry_run_done')
                    self.assertEqual(s.autonomous_reason, 'would submit (GET fetch/XHR)')
                    self.assertIn('dry_run_get_fetch_blocked', self._guards(s))

    def test_r16_f1_get_fetch_during_the_initial_load_is_unchanged(self):
        s = self._session(loaded=False)
        route = _R5Route('GET', self.URL)
        self._run(s, route)
        self.assertEqual(len(route.fetches), 1)
        self.assertIsNone(s.autonomous_outcome)

    def test_r16_f1_redirect_hop_of_a_fetch_after_the_load_closed_is_gated(self):
        session_ref = {}

        class ClosingRoute(_R5Route):
            """The initial load closes while the first fetch is in flight (goto returned)."""

            async def fetch(self, **kwargs):
                session_ref['s']._initial_load_closed = True
                return await super().fetch(**kwargs)

        # The hop is never requested and the autonomous session ends as dry_run_done.
        s = self._session(loaded=False)
        session_ref['s'] = s
        route = ClosingRoute('GET', self.URL, responses=[
            _R5Resp(302, {'location': '/api/application?id=8'}), _R5Resp(200, {}, b'{}'),
        ])
        self._run(s, route)
        self.assertEqual(len(route.fetches), 1)
        self.assertEqual(route.aborted, ['blockedbyclient'])
        self.assertEqual(s.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s.autonomous_reason, 'would submit (GET fetch/XHR)')


class Round16StartChainTests(unittest.TestCase):
    """Review round 16 (F2, F3): control characters, non-ASCII characters and spaces stop the
    start-URL chain before the GET; invented companies only."""

    START = Round13SessionTests.START
    PUBLIC = Round13SessionTests.PUBLIC
    _session = Round13SessionTests._session
    _resolve = Round13SessionTests._resolve
    _redirect = staticmethod(Round13SessionTests._redirect)
    _assert_stopped = Round13SessionTests._assert_stopped
    _guard_codes = Round14SessionTests._guard_codes

    def test_r16_f2_location_with_a_control_character_is_invalid(self):
        locations = {
            'nul': '/apply\x00x',
            'tab_inside': '/ap\tply',
            'lf_inside': '/ap\nply',
            'cr_inside': '/ap\rply',
            'leading_soh': '\x01/apply',
            'unit_separator': 'https://jobs.kestrel-werke.de/ap\x1fply',
            'del': '/apply\x7f',
            'vertical_tab_trailing': '/de/apply\x0b',
            'control_in_query': '/de/apply?x=\x02',
        }
        for label, location in locations.items():
            with self.subTest(location=label):
                s, api = self._session(handler=lambda url, loc=location: (
                    self._redirect(loc) if url == self.START else _R5Resp(200, {}, b'<p>Form</p>')
                ))
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [self.START])
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
                self.assertIn('redirect_target_invalid', self._guard_codes(s))
            with self.subTest(location=label, helper=True):
                self.assertIsNone(apply_session._start_chain_redirect_target(self.START, {'location': location}))

        # Leading and trailing whitespace is stripped first and stays allowed.
        final = 'https://careers.kestrel-werke.de/de/apply'
        s, api = self._session(handler=lambda url: (
            self._redirect(' \t/de/apply \r\n') if url == self.START else _R5Resp(200, {}, b'<p>Form</p>')
        ))
        self.assertEqual(self._resolve(s), final)
        self.assertEqual(api.calls, [self.START, final])

    def test_r16_f2_start_url_with_a_control_character_is_never_requested(self):
        for label, url in {
            'nul': self.START + '\x00',
            'tab_inside': 'https://careers.kestrel-werke.de/ap\tply',
            'lf_inside': 'https://careers.kestrel-werke.de/ap\nply',
            'del_in_query': self.START + '?id=\x7f',
        }.items():
            with self.subTest(start=label):
                s, api = self._session(url=url)
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [])
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
                self.assertIn('start_url_invalid', self._guard_codes(s))

    def test_r16_f3_non_ascii_or_space_in_path_or_query_stops_the_chain(self):
        base = 'https://careers.kestrel-werke.de'
        spellings = {
            'non_ascii_path': '/stellen/münchen',
            'non_ascii_query': '/apply?ort=köln',
            'space_in_path': '/apply now',
            'space_in_query': '/apply?q=product manager',
            'non_breaking_space': '/apply\xa0now',
        }
        # The first GET is checked too: nothing is requested.
        for label, path in spellings.items():
            with self.subTest(start=label):
                s, api = self._session(url=base + path)
                self.assertIsNone(self._resolve(s))
                self.assertEqual(api.calls, [])
                self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
                self.assertIn('redirect_path_ambiguous', self._guard_codes(s))
        # Redirect targets, relative and absolute: the hop is never requested.
        for label, path in spellings.items():
            for location in (path, 'https://jobs.kestrel-werke.de' + path):
                with self.subTest(target=label, location=location):
                    s, api = self._session(handler=lambda url, loc=location: (
                        self._redirect(loc) if url == self.START else _R5Resp(200, {}, b'<p>Form</p>')
                    ))
                    self.assertIsNone(self._resolve(s))
                    self.assertEqual(api.calls, [self.START])
                    self._assert_stopped(s, 'dry_run_done', 'redirect_chain_failed')
                    self.assertIn('redirect_path_ambiguous', self._guard_codes(s))

        # Percent-encoded forms stay allowed, and the fragment is not checked.
        for label, location, final in (
            ('encoded_non_ascii', '/stellen/m%C3%BCnchen?ort=k%C3%B6ln', base + '/stellen/m%C3%BCnchen?ort=k%C3%B6ln'),
            ('encoded_space', '/apply%20now?q=product%20manager+lead', base + '/apply%20now?q=product%20manager+lead'),
            ('non_ascii_fragment', '/de/apply#münchen', base + '/de/apply#münchen'),
        ):
            with self.subTest(control=label):
                s, api = self._session(handler=lambda url, loc=location: (
                    self._redirect(loc) if url == self.START else _R5Resp(200, {}, b'<p>Form</p>')
                ))
                self.assertEqual(self._resolve(s), final)
                self.assertEqual(len(api.calls), 2)
                self.assertIsNone(s.autonomous_outcome)


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserRound16Tests(unittest.TestCase):
    """Real Chromium probe for review round 16 (F1): a page that issues the same application GET
    twice via fetch after load never leaves in an autonomous session."""

    def _run_session(self, handler_cls):
        import time as _time

        srv = _r5_server(handler_cls)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1', 'RADIUS_APPLY_CHROMIUM_SANDBOX': '0'}):
            s = apply_session.ApplySession(
                profile_id=-161, job_id=-161, url=f'http://127.0.0.1:{srv.server_port}/start', title='R16-F1',
                context={}, files={}, autostart=False, autonomous=True,
            )
            s._agent_active = True
            s.start()
            deadline = _time.monotonic() + 30
            while s._thread.is_alive() and _time.monotonic() < deadline and s.autonomous_outcome is None:
                _time.sleep(0.1)
            s._thread.join(timeout=30)
            s.close()
        self.assertFalse(s._thread.is_alive())
        return s

    def test_r16_chromium_repeated_fetch_get_after_load(self):
        from http.server import BaseHTTPRequestHandler

        hits = []
        page = (
            b'<!doctype html><form><label>Name <input name="name"></label></form>'
            b'<script>'
            b'window.addEventListener("load", () => setTimeout(async () => {'
            b'  for (let i = 0; i < 2; i++) {'
            b'    try { await fetch("/api/application?id=7"); } catch (e) {}'
            b'  }'
            b'}, 1000));'
            b'</script>'
        )

        class FetchSite(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == '/start':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.end_headers()
                    self.wfile.write(page)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

        s = self._run_session(FetchSite)
        self.assertEqual(hits, ['/start'], 'nothing may leave in an autonomous session')
        self.assertEqual(s.autonomous_outcome, 'dry_run_done')
        self.assertEqual(s.autonomous_reason, 'would submit (GET fetch/XHR)')


if __name__ == '__main__':
    unittest.main()
