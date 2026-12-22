from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from hiring_scraper.app import agent_browser, apply_session, auto_apply_browser


class AgentBrowserConfigAndParsingTests(unittest.TestCase):
    def test_backend_selection_modes_and_strict_missing_binary(self):
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_BROWSER_BACKEND': 'playwright'}):
            self.assertEqual(agent_browser.selected_backend(), 'playwright')

        with mock.patch.dict(os.environ, {'RADIUS_APPLY_BROWSER_BACKEND': 'auto'}), \
                mock.patch.object(agent_browser, 'resolve_binary', return_value='/opt/ab'):
            self.assertEqual(agent_browser.selected_backend(), 'agent-browser')

        with mock.patch.dict(os.environ, {'RADIUS_APPLY_BROWSER_BACKEND': 'auto'}), \
                mock.patch.object(agent_browser, 'resolve_binary', return_value=None):
            self.assertEqual(agent_browser.selected_backend(), 'playwright')

        with mock.patch.dict(os.environ, {'RADIUS_APPLY_BROWSER_BACKEND': 'agent-browser'}), \
                mock.patch.object(agent_browser, 'resolve_binary', return_value=None):
            with self.assertRaises(agent_browser.AgentBrowserUnavailable):
                agent_browser.selected_backend()

    def test_max_output_bounds_are_enforced(self):
        with mock.patch.dict(os.environ, {'RADIUS_AGENT_BROWSER_MAX_OUTPUT': '100'}, clear=False):
            self.assertEqual(agent_browser.max_output_chars(), agent_browser.MIN_MAX_OUTPUT)
        with mock.patch.dict(os.environ, {'RADIUS_AGENT_BROWSER_MAX_OUTPUT': '999999'}, clear=False):
            self.assertEqual(agent_browser.max_output_chars(), agent_browser.MAX_MAX_OUTPUT)
        with mock.patch.dict(os.environ, {'RADIUS_AGENT_BROWSER_MAX_OUTPUT': '12000'}, clear=False):
            self.assertEqual(agent_browser.max_output_chars(), 12000)

    def test_snapshot_parser_preserves_form_context_iframes_dates_and_overlays(self):
        tree = "\n".join([
            '- main',
            '  - heading "Do you require visa sponsorship?" [level=3]',
            '  - button "Yes" [ref=e1]',
            '  - button "No" [ref=e2]',
            '  - group "Lebenslauf (erforderlich)"',
            '    - button "Datei hinzufügen" [ref=e3]',
            '  - group "Andere(Optional)"',
            '    - button "Datei hinzufügen" [ref=e4]',
            '  - Date "Start date"',
            '    - spinbutton "Month" [ref=e5]: 0',
            '    - spinbutton "Day" [ref=e6]: 0',
            '    - spinbutton "Year" [ref=e7]: 0',
            '  - Iframe [ref=e8]',
            '    - textbox "Iframe Email" [ref=e9]',
            '  - combobox "Country" [ref=e10]',
            '    - MenuListPopup',
            '      - option "Germany" [ref=e11]',
        ])
        raw_refs = {
            'e1': {'role': 'button', 'name': 'Yes'},
            'e2': {'role': 'button', 'name': 'No'},
            'e3': {'role': 'button', 'name': 'Datei hinzufügen'},
            'e4': {'role': 'button', 'name': 'Datei hinzufügen'},
            'e5': {'role': 'spinbutton', 'name': 'Month'},
            'e6': {'role': 'spinbutton', 'name': 'Day'},
            'e7': {'role': 'spinbutton', 'name': 'Year'},
            'e8': {'role': 'Iframe', 'name': ''},
            'e9': {'role': 'textbox', 'name': 'Iframe Email'},
            'e10': {'role': 'combobox', 'name': 'Country'},
            'e11': {'role': 'option', 'name': 'Germany'},
        }
        parsed = agent_browser.parse_snapshot_tree(tree, raw_refs, max_chars=200)
        self.assertTrue(parsed.truncated)
        self.assertIn('[snapshot truncated]', parsed.text)
        self.assertFalse(parsed.overlay_open)
        self.assertIn('visa sponsorship', parsed.refs['e1'].context)
        self.assertIn('Lebenslauf (erforderlich)', parsed.refs['e3'].context)
        self.assertIn('Andere(Optional)', parsed.refs['e4'].context)
        self.assertEqual(parsed.refs['e5'].date_label, 'Start date')
        self.assertEqual(parsed.refs['e9'].iframe_ref, 'e8')
        self.assertFalse(parsed.refs['e11'].in_overlay)

        radix_tree = '- listbox\n  - option "Berlin" [ref=e1]\n  - option "Hamburg" [ref=e2]'
        radix_parsed = agent_browser.parse_snapshot_tree(
            radix_tree, {'e1': {'role': 'option', 'name': 'Berlin'}, 'e2': {'role': 'option', 'name': 'Hamburg'}},
        )
        self.assertTrue(radix_parsed.overlay_open)
        self.assertTrue(radix_parsed.refs['e1'].in_overlay)

    def test_parse_iso_date_formats_and_non_full_components(self):
        self.assertEqual(agent_browser.parse_iso_date('2027-03-01'), '2027-03-01')
        self.assertEqual(agent_browser.parse_iso_date('01.03.2027'), '2027-03-01')
        self.assertEqual(agent_browser.parse_iso_date('15/04/2027'), '2027-04-15')
        self.assertEqual(agent_browser.parse_iso_date('04/15/2027'), '2027-04-15')
        self.assertEqual(agent_browser.parse_iso_date('2027/3/9'), '2027-03-09')
        self.assertIsNone(agent_browser.parse_iso_date('03'))
        self.assertIsNone(agent_browser.parse_iso_date('2027'))
        self.assertIsNone(agent_browser.parse_iso_date('2027-99-99'))

    def test_captcha_classification_covers_major_providers_and_allows_normal_controls(self):
        for text, url in (
            ('Verify you are human', ''),
            ('I am not a robot', ''),
            ('Cloudflare Turnstile challenge', ''),
            ('Altcha proof of work', ''),
            ('DataDome verification', ''),
            ('', 'https://challenges.cloudflare.com/cdn-cgi/challenge-platform/'),
            ('', 'https://www.google.com/recaptcha/api2/anchor'),
            ('', 'https://js.hcaptcha.com/1/api.js'),
            ('', 'https://geo.captcha-delivery.com/datadome'),
        ):
            self.assertTrue(apply_session.is_captcha_text(text, frame_url=url), (text, url))

        for text, url in (
            ('Next step', 'https://jobs.example.com/apply'),
            ('Phone number', 'https://boards.greenhouse.io/company/jobs/1'),
            ('Upload CV', 'https://company.jobs.personio.de/job/123'),
        ):
            self.assertFalse(apply_session.is_captcha_text(text, frame_url=url), (text, url))


class _FixtureHandler(BaseHTTPRequestHandler):
    submissions: list[str] = []

    def do_GET(self):  # noqa: N802
        port = self.server.server_port
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        if self.path == '/frame':
            self.wfile.write(b"""<!doctype html><html><body>
            <form id="iframe-form" method="post" action="/submit">
              <label>Iframe Candidate <input id="if-name" name="if_name" type="text"></label>
              <div class="if-slot">
                <span>Iframe Resume</span>
                <input id="if-cv" type="file" name="if_cv" style="display:none">
                <button id="if-up-btn" type="button">Upload Resume</button>
              </div>
              <button type="submit">Submit iframe application</button>
            </form></body></html>""")
        elif self.path == '/cross-origin':
            self.wfile.write(f"""<!doctype html><html><body>
            <h1>Main Portal</h1>
            <iframe src="http://localhost:{port}/frame" width="600" height="320"></iframe>
            </body></html>""".encode('utf-8'))
        else:
            self.wfile.write(b'<!doctype html><html><body><h1>Ready</h1></body></html>')

    def do_POST(self):  # noqa: N802
        _FixtureHandler.submissions.append(self.path)
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(b'<h1>Your application has been submitted successfully</h1>')

    def log_message(self, *args):
        pass


def _can_run_agent_browser_tests() -> bool:
    return (
        os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1'
        and agent_browser.resolve_binary() is not None
        and agent_browser.resolve_chromium_executable() is not None
    )


@unittest.skipUnless(_can_run_agent_browser_tests(), 'set RADIUS_APPLY_BROWSER_TESTS=1 with agent-browser + Chromium')
class AgentBrowserEdgeCasesAndGuardsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.env = patch_env = mock.patch.dict(os.environ, {
            'RADIUS_APPLY_ALLOW_PRIVATE': '1',
            'RADIUS_APPLY_BROWSER_BACKEND': 'agent-browser',
            'RADIUS_AUTO_APPLY_ACCOUNTS_DIR': self.folder.name,
        })
        patch_env.start()
        self.addCleanup(patch_env.stop)
        _FixtureHandler.submissions = []
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _FixtureHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.blocked = None
        self.session = auto_apply_browser.AutonomousApplySession(
            profile_id=10,
            job_id=10,
            url=f'http://127.0.0.1:{self.server.server_port}/',
            title='Platform Engineer',
            context={'applicant': {'contact': {'email': 'ada@example.org'}}},
            files={
                'cv': ('Lebenslauf_Ada.pdf', b'%PDF-1.4\ncv\n%%EOF\n'),
                'cover_letter': ('Anschreiben_Ada.pdf', b'%PDF-1.4\nletter\n%%EOF\n'),
            },
            autostart=False,
            authorise=lambda: self.blocked,
        )
        self.session.start()
        self.addCleanup(self._close_session)
        deadline = time.monotonic() + 30
        while self.session.state == 'starting' and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.session.state, 'ready')
        self.assertEqual(self.session.backend, 'agent-browser')
        self.session._agent_active = True

    def _close_session(self):
        self.session.close()
        self.session._thread.join(15)
        shutil.rmtree(self.session._folder, ignore_errors=True)

    def tool(self, name: str, **args):
        return self.session.call(self.session._tool(name, args), timeout=30)

    def set_html(self, html: str) -> dict:
        self.session.call(self.session.page.set_content(html))
        return self.tool('observe')

    def find_ab_ref(self, *, role: str | None = None, name_contains: str | None = None, context_contains: str | None = None) -> str:
        for ref_id, info in self.session._ab_refs.items():
            if role and info.role.lower() != role.lower():
                continue
            if name_contains and name_contains.lower() not in info.name.lower():
                continue
            if context_contains and context_contains.lower() not in info.context.lower():
                continue
            return '@' + ref_id
        raise AssertionError(f'No @ref matching role={role!r} name={name_contains!r} context={context_contains!r}; refs={self.session._ab_refs}')

    def test_snapshot_preserves_ashby_context_toggle_state_and_personio_upload_slots(self):
        obs = self.set_html("""<main>
          <section>
            <h3>Do you require visa sponsorship?</h3>
            <button id="yes-btn" type="button" aria-pressed="false"
              onclick="this.setAttribute('aria-pressed', 'true')">Yes</button>
            <button id="no-btn" type="button" aria-pressed="false">No</button>
          </section>
          <div class="slot" id="slot-cv">
            <span>Lebenslauf (erforderlich)</span>
            <input id="cv-file" type="file" style="display:none">
            <button id="cv-btn" type="button">Datei hinzufügen</button>
          </div>
          <div class="slot" id="slot-other">
            <span>Andere(Optional)</span>
            <input id="other-file" type="file" style="display:none">
            <button id="other-btn" type="button">Datei hinzufügen</button>
          </div>
        </main>""")
        self.assertIn('Do you require visa sponsorship?', obs['snapshot'])
        self.assertIn('Lebenslauf (erforderlich)', obs['snapshot'])
        self.assertIn('Andere(Optional)', obs['snapshot'])

        yes_ref = self.find_ab_ref(role='button', name_contains='Yes', context_contains='visa sponsorship')
        click_state = self.tool('click', ref=yes_ref)
        self.assertTrue(click_state.get('pressed'))
        self.assertEqual(self.session.call(self.session.page.get_attribute('#yes-btn', 'aria-pressed')), 'true')

        cv_btn_ref = self.find_ab_ref(role='button', name_contains='Datei hinzufügen', context_contains='Lebenslauf')
        up_res = self.tool('upload_file', ref=cv_btn_ref, document='cv')
        self.assertEqual(up_res['uploaded'], 'Lebenslauf_Ada.pdf')
        self.assertEqual(
            self.session.call(self.session.page.evaluate("() => [...document.getElementById('cv-file').files].map(f => f.name)")),
            ['Lebenslauf_Ada.pdf'],
        )
        self.assertEqual(
            self.session.call(self.session.page.evaluate("() => document.getElementById('other-file').files.length")),
            0,
        )

    def test_cross_origin_iframe_and_shadow_dom_with_ab_refs(self):
        # Cross-origin iframe (http://localhost:<port>/frame inside http://127.0.0.1:<port>/cross-origin).
        self.tool('navigate', url=f'http://127.0.0.1:{self.server.server_port}/cross-origin')
        obs = self.tool('observe')
        self.assertIn('Iframe Candidate', obs['snapshot'])
        name_ref = self.find_ab_ref(role='textbox', name_contains='Iframe Candidate')
        self.tool('fill', ref=name_ref, value='Ada Lovelace')
        up_ref = self.find_ab_ref(role='button', name_contains='Upload Resume')
        up_res = self.tool('upload_file', ref=up_ref, document='cv')
        self.assertEqual(up_res['uploaded'], 'Lebenslauf_Ada.pdf')

        # Ordinary click on iframe submit button must be refused; explicit submit_application works once.
        submit_ref = self.find_ab_ref(role='button', name_contains='Submit iframe application')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=submit_ref)
        self.assertEqual(_FixtureHandler.submissions, [])

        # Shadow DOM piercing (SmartRecruiters pattern).
        obs2 = self.set_html("""<main><div id="sr-host"></div><script>
          const root = document.getElementById('sr-host').attachShadow({mode: 'open'});
          root.innerHTML = '<label>Shadow Phone <input id="sphone" type="tel"></label>';
        </script></main>""")
        self.assertIn('Shadow Phone', obs2['snapshot'])
        phone_ref = self.find_ab_ref(role='textbox', name_contains='Shadow Phone')
        self.tool('fill', ref=phone_ref, value='+49 170 5550100')
        self.assertEqual(
            self.session.call(self.session.page.evaluate(
                "() => document.getElementById('sr-host').shadowRoot.getElementById('sphone').value"
            )),
            '+49 170 5550100',
        )

    def test_radix_modal_dropdown_ref_invalidation_and_recovery(self):
        obs = self.set_html("""
        <main id="app-root">
          <label>First name <input id="fname" type="text"></label>
          <button id="radix-trigger" type="button" aria-haspopup="listbox">Select work mode</button>
          <span id="chosen-mode"></span>
        </main>
        <div id="portal" hidden>
          <div role="listbox">
            <div role="option" id="opt-remote">Remote</div>
            <div role="option" id="opt-hybrid">Hybrid</div>
          </div>
        </div>
        <script>
          document.getElementById('radix-trigger').addEventListener('click', () => {
            document.getElementById('app-root').setAttribute('aria-hidden', 'true');
            document.getElementById('portal').hidden = false;
          });
          for (const opt of document.querySelectorAll('[role=option]')) {
            opt.addEventListener('click', () => {
              document.getElementById('chosen-mode').textContent = opt.textContent;
              document.getElementById('portal').hidden = true;
              document.getElementById('app-root').removeAttribute('aria-hidden');
            });
          }
        </script>""")
        self.assertFalse(obs['overlay_open'])
        fname_ref = self.find_ab_ref(role='textbox', name_contains='First name')
        trigger_ref = self.find_ab_ref(role='button', name_contains='Select work mode')
        self.tool('click', ref=trigger_ref)

        open_obs = self.tool('observe')
        self.assertTrue(open_obs['overlay_open'])
        self.assertIn('overlay_note', open_obs)

        # Background ref from before modal opened is cleanly refused when no longer active.
        if agent_browser.bare_ab_ref(fname_ref) not in self.session._ab_refs:
            with self.assertRaises(apply_session.ToolRefused):
                self.tool('fill', ref=fname_ref, value='Ada')

        remote_ref = self.find_ab_ref(role='option', name_contains='Remote')
        pick_res = self.tool('click', ref=remote_ref)
        self.assertIn('observe', str(pick_res.get('note') or '').lower())
        self.assertEqual(self.session.call(self.session.page.text_content('#chosen-mode')), 'Remote')

        after_obs = self.tool('observe')
        self.assertFalse(after_obs['overlay_open'])
        new_fname_ref = self.find_ab_ref(role='textbox', name_contains='First name')
        self.tool('fill', ref=new_fname_ref, value='Ada')
        self.assertEqual(self.session.call(self.session.page.input_value('#fname')), 'Ada')

    def test_covered_select_and_lever_autocomplete_and_html5_date(self):
        self.set_html("""<form>
          <div style="position:relative;display:inline-block">
            <label>Language <select id="cov-sel"><option value="">Choose</option><option value="de">Deutsch</option></select></label>
            <div style="position:absolute;inset:0;background:rgba(0,0,0,0.01)"></div>
          </div>
          <div>
            <label>Current location <input id="loc" type="text" role="combobox" aria-autocomplete="list"></label>
            <ul id="loc-list" role="listbox" hidden>
              <li role="option" id="loc-opt">Berlin, Germany</li>
            </ul>
          </div>
          <div>
            <label>Start date <input id="start-date" type="date"></label>
          </div>
          <div>
            <label>Plain field <input id="plain" type="text"></label>
          </div>
        </form>
        <script>
          const loc = document.getElementById('loc');
          let sawKey = false;
          loc.addEventListener('keydown', () => { sawKey = true; });
          loc.addEventListener('input', () => {
            if (!sawKey) { loc.value = ''; return; }
            if (loc.value.toLowerCase().includes('ber')) {
              document.getElementById('loc-list').hidden = false;
            }
          });
          document.getElementById('loc-opt').addEventListener('click', () => {
            loc.value = 'Berlin, Germany';
            document.getElementById('loc-list').hidden = true;
          });
        </script>""")

        # 1. Covered <select> succeeds via select_option on @ref.
        sel_ref = self.find_ab_ref(role='combobox', name_contains='Language')
        self.tool('select_option', ref=sel_ref, option='Deutsch')
        self.assertEqual(self.session.call(self.session.page.locator('#cov-sel').input_value()), 'de')

        # 2. Lever-style autocomplete: fill falls back to keystroke typing and opens suggestions.
        loc_ref = self.find_ab_ref(role='combobox', name_contains='Current location')
        fill_res = self.tool('fill', ref=loc_ref, value='Berlin')
        self.assertTrue(fill_res.get('autocomplete_typed'))
        self.tool('observe')
        opt_ref = self.find_ab_ref(role='option', name_contains='Berlin, Germany')
        self.tool('click', ref=opt_ref)
        self.assertEqual(self.session.call(self.session.page.input_value('#loc')), 'Berlin, Germany')

        # 3. Nearby plain input fills directly without autocomplete fallback.
        plain_ref = self.find_ab_ref(role='textbox', name_contains='Plain field')
        plain_res = self.tool('fill', ref=plain_ref, value='Direct value')
        self.assertFalse(plain_res.get('autocomplete_typed', False))
        self.assertEqual(self.session.call(self.session.page.input_value('#plain')), 'Direct value')

        # 4. HTML5 <input type="date"> decomposed into spinbuttons accepts full date via fill.
        self.tool('observe')
        spin_ref = self.find_ab_ref(role='spinbutton', name_contains='Month')
        date_res = self.tool('fill', ref=spin_ref, value='01.03.2027')
        self.assertEqual(date_res['value'], '2027-03-01')
        self.assertEqual(self.session.call(self.session.page.input_value('#start-date')), '2027-03-01')

    def test_ab_refs_enforce_submit_password_consent_captcha_and_ssrf_guards(self):
        self.set_html("""<form method="post" action="/submit">
          <label>Name <input name="name" value="Ada"></label>
          <label>Password <input id="pw" type="password"></label>
          <label><input id="terms" type="checkbox" required> I agree to the Terms and Privacy Policy</label>
          <label><input id="mkt" type="checkbox"> Subscribe to our marketing newsletter</label>
          <div class="cf-turnstile">
            <button id="cap" type="button">Verify you are human</button>
          </div>
          <label><input id="permit" type="checkbox"> Authorized to work in Germany</label>
          <input id="cv-in" type="file" name="cv">
          <button id="sub" type="submit">Submit application</button>
        </form>""")

        # Private password: direct fill refused, account_password fills via stdin without leaking.
        pw_ref = self.find_ab_ref(role='textbox', name_contains='Password')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('fill', ref=pw_ref, value='manual-guess')
        pw_res = self.tool('account_password', ref=pw_ref)
        self.assertEqual(pw_res, {'value': '(set)'})
        secret_pw = self.session.call(self.session.page.input_value('#pw'))
        self.assertGreaterEqual(len(secret_pw), 20)
        self.assertNotIn(secret_pw, str(self.session.snapshot()))

        # Consent: required terms allowed, optional newsletter refused, normal checkbox allowed.
        terms_ref = self.find_ab_ref(role='checkbox', name_contains='Terms')
        mkt_ref = self.find_ab_ref(role='checkbox', name_contains='newsletter')
        permit_ref = self.find_ab_ref(role='checkbox', name_contains='Authorized')
        self.assertTrue(self.tool('set_checked', ref=terms_ref, checked=True)['checked'])
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('set_checked', ref=mkt_ref, checked=True)
        self.assertFalse(self.session.call(self.session.page.is_checked('#mkt')))
        self.assertTrue(self.tool('set_checked', ref=permit_ref, checked=True)['checked'])

        # CAPTCHA refused.
        cap_ref = self.find_ab_ref(role='button', name_contains='Verify you are human')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=cap_ref)

        # Single-shot submit + confirmation.
        sub_ref = self.find_ab_ref(role='button', name_contains='Submit application')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=sub_ref)
        # Missing CV blocks submit_application.
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('submit_application', ref=sub_ref)
        self.assertEqual(_FixtureHandler.submissions, [])

        # Upload CV, then submit once and confirm receipt.
        obs = self.tool('observe')
        cv_dom_ref = next(f['ref'] for f in obs['frames'][0]['fields'] if f.get('kind') == 'file')
        self.tool('upload_file', ref=cv_dom_ref, document='cv')
        sub_ref = self.find_ab_ref(role='button', name_contains='Submit application')
        self.tool('submit_application', ref=sub_ref)
        self.assertEqual(_FixtureHandler.submissions, ['/submit'])
        self.tool('confirm_submission', evidence='Your application has been submitted successfully')
        self.assertTrue(self.session.submitted)
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('submit_application', ref=sub_ref)
        self.assertEqual(_FixtureHandler.submissions, ['/submit'])

    def test_ssrf_live_screencast_user_input_and_clean_daemon_teardown(self):
        # Verify screencast frames are actively arriving under agent-browser backend.
        self.set_html('<h1>Interactive test</h1><input id="manual-in" type="text">')
        deadline = time.monotonic() + 5
        while self.session.frame_seq == 0 and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertGreater(self.session.frame_seq, 0)
        self.assertIsNotNone(self.session.frame)

        # Verify SSRF route guard blocks private loopback host when RADIUS_APPLY_ALLOW_PRIVATE=0.
        with mock.patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '0'}):
            apply_session._HOST_CACHE.clear()
            self.tool('navigate', url=f'http://127.0.0.1:{self.server.server_port}/')
            self.assertTrue(any(e['kind'] == 'guard' and '127.0.0.1' in e['text']
                                for e in self.session.snapshot()['log']))

        # Verify user takeover + manual user_input works cleanly.
        self.session.take_over()
        self.session._agent_active = False
        self.session.call(self.session.page.set_content('<input id="u" type="text" style="width:200px;height:40px">'))
        box = self.session.call(self.session.page.locator('#u').bounding_box())
        self.session.call(self.session.user_input({'type': 'click', 'x': box['x'] + 20, 'y': box['y'] + 15}))
        self.session.call(self.session.user_input({'type': 'text', 'text': 'Manual entry'}))
        self.assertEqual(self.session.call(self.session.page.input_value('#u')), 'Manual entry')

        # Verify daemon process terminates cleanly on close (no orphaned daemon).
        daemon_pid = self.session._ab.daemon_pid if self.session._ab else None
        self.assertIsNotNone(daemon_pid)
        self.assertTrue(agent_browser._pid_alive(daemon_pid))
        session_folder = self.session._folder
        self.session.close()
        self.session._thread.join(15)
        self.assertFalse(agent_browser._pid_alive(daemon_pid))
        self.assertFalse(session_folder.exists())

    def test_large_page_snapshot_is_bounded_and_interactive_session_refuses_all_consent(self):
        # Verify live snapshot truncation respects configured max_output bound.
        items = ''.join(f'<article><h2>Listing {i}</h2><p>Role details for position {i} in Berlin.</p></article>' for i in range(120))
        self.session._ab.max_output = 2000
        obs = self.set_html(f'<main>{items}</main>')
        self.assertTrue(obs['snapshot_truncated'])
        self.assertLessEqual(len(obs['snapshot']), 2050)

        # Interactive ApplySession refuses even required terms consent (unlike AutonomousApplySession).
        interactive = apply_session.ApplySession(
            profile_id=11,
            job_id=11,
            url=f'http://127.0.0.1:{self.server.server_port}/',
            title='Interactive Check',
            context={},
            files={},
            autostart=False,
            backend='agent-browser',
        )
        interactive.start()
        try:
            deadline = time.monotonic() + 30
            while interactive.state == 'starting' and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(interactive.state, 'ready')
            interactive._agent_active = True
            interactive.call(interactive.page.set_content(
                '<form><label><input id="t" type="checkbox" required> I agree to the Terms and Privacy Policy</label>'
                '<label><input id="ok" type="checkbox"> Relocation possible</label></form>'
            ))
            interactive.call(interactive._tool('observe', {}), timeout=20)
            terms_ref = '@' + next(k for k, v in interactive._ab_refs.items() if 'Terms' in v.name)
            ok_ref = '@' + next(k for k, v in interactive._ab_refs.items() if 'Relocation' in v.name)
            with self.assertRaises(apply_session.ToolRefused):
                interactive.call(interactive._tool('set_checked', {'ref': terms_ref, 'checked': True}), timeout=20)
            self.assertFalse(interactive.call(interactive.page.is_checked('#t')))
            self.assertTrue(interactive.call(interactive._tool('set_checked', {'ref': ok_ref, 'checked': True}), timeout=20)['checked'])
        finally:
            daemon_pid = interactive._ab.daemon_pid if interactive._ab else None
            interactive.close()
            interactive._thread.join(15)
            shutil.rmtree(interactive._folder, ignore_errors=True)
            if daemon_pid is not None:
                self.assertFalse(agent_browser._pid_alive(daemon_pid))


if __name__ == '__main__':
    unittest.main()
