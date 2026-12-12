"""Exercise autonomous actions against a fictional website, without contacting employers."""
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from hiring_scraper.app import apply_session
from tests.apply_session.smoke import Handler, SUBMISSIONS


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserTests(unittest.TestCase):
    def setUp(self):
        from hiring_scraper.app import auto_apply_browser
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.env = patch.dict(os.environ, {'RADIUS_APPLY_ALLOW_PRIVATE': '1',
                                         'RADIUS_AUTO_APPLY_ACCOUNTS_DIR': self.folder.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        SUBMISSIONS.clear()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.blocked = None
        self.session = auto_apply_browser.AutonomousApplySession(
            profile_id=1, job_id=1, url=f'http://127.0.0.1:{self.server.server_port}/apply.html', title='Fixture',
            context={'applicant': {'contact': {'email': 'ada@example.org'}}}, files={}, autostart=False,
            authorise=lambda: self.blocked)
        self.session.start()
        self.addCleanup(self.close_browser)
        deadline = time.monotonic() + 30
        while self.session.state == 'starting' and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertEqual(self.session.state, 'ready')
        self.session._agent_active = True

    def close_browser(self):
        self.session.close()
        self.session._thread.join(10)
        shutil.rmtree(self.session._folder, ignore_errors=True)

    def tool(self, name, **args):
        return self.session.call(self.session._tool(name, args), timeout=30)

    def content(self, html):
        self.session.call(self.session.page.set_content(html))
        return self.tool('observe')['frames'][0]

    def test_required_terms_allowed_optional_marketing_refused(self):
        page = self.content('''<label><input type=checkbox required> I agree to the Terms</label>
            <label><input type=checkbox> Send me the newsletter</label>''')
        terms, marketing = [f['ref'] for f in page['fields']]
        self.assertTrue(self.tool('set_checked', ref=terms, checked=True)['checked'])
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('set_checked', ref=marketing, checked=True)
        self.assertFalse(self.session.call(self.session.page.locator('input').nth(1).is_checked()))

    def test_submission_requires_explicit_tool_and_confirmation_then_cannot_repeat(self):
        page = self.content('''<form method=post action=/submit>
            <input name=first value=Ada><input name=last value=Example>
            <button type=submit>Submit application</button></form>''')
        ref = page['buttons'][0]['ref']
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=ref)
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('confirm_submission', evidence='Bewerbung eingegangen')
        self.tool('submit_application', ref=ref)
        self.assertEqual(SUBMISSIONS, ['/submit'])
        self.tool('confirm_submission', evidence='Bewerbung eingegangen')
        self.assertTrue(self.session.submitted)
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('submit_application', ref=ref)
        self.assertEqual(SUBMISSIONS, ['/submit'])

    def test_revoked_authorisation_blocks_mutations(self):
        page = self.content('<label>Name<input></label>')
        self.blocked = 'gate_closed'
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('fill', ref=page['fields'][0]['ref'], value='Ada')
        self.assertEqual(self.session.call(self.session.page.locator('input').input_value()), '')

    def test_account_password_is_reused_and_never_appears_in_log(self):
        page = self.content('<label>Password<input type=password></label>')
        ref = page['fields'][0]['ref']
        self.tool('account_password', ref=ref)
        first = self.session.call(self.session.page.locator('input').input_value())
        self.assertGreaterEqual(len(first), 20)
        self.tool('account_password', ref=ref)
        self.assertEqual(self.session.call(self.session.page.locator('input').input_value()), first)
        self.assertNotIn(first, str(self.session.snapshot()))
        for path in Path(self.folder.name).glob('*.json'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_finish_without_confirmation_is_blocked_not_sent(self):
        self.content('<h1>Application form</h1>')
        self.tool('finish', summary='Filled', needs_user=['Email verification required'])
        self.assertFalse(self.session.submitted)
        self.assertFalse(self.session.submission_attempted)
        self.assertIn('Email verification required', self.session.needs_user)

    def test_account_creation_confirmation_is_not_application_receipt(self):
        self.content('<h1>Your application account was successfully created</h1>')
        self.session.submission_attempted = True
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('confirm_submission', evidence='Your application account was successfully created')

    def test_password_only_application_cannot_submit_via_ordinary_click(self):
        page = self.content('''<form method=post action=/submit>
            <input name=email value=ada@example.org><button type=submit>Submit application</button></form>''')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=page['buttons'][0]['ref'])
        self.assertEqual(SUBMISSIONS, [])

    def test_enter_on_a_single_field_cannot_implicitly_submit(self):
        self.content('<form action=/submit method=post><input name=email value=ada@example.org></form>')
        self.session.call(self.session.page.locator('input').focus())
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('press_key', key='Enter')
        self.assertEqual(SUBMISSIONS, [])

    def test_custom_submit_without_html_form_cannot_bypass_explicit_tool(self):
        page = self.content('''<button type=button onclick="fetch('/submit', {method:'POST'})">Send application</button>''')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=page['buttons'][0]['ref'])
        self.assertEqual(SUBMISSIONS, [])

    def test_captcha_and_antibot_controls_are_refused(self):
        page = self.content('''<div class="recaptcha-box">
            <label><input type=checkbox> I am not a robot</label>
            <label>Enter CAPTCHA code <input name=captcha_answer></label>
            <button type=button>Verify you are human</button>
        </div>''')
        checkbox_ref, input_ref = [f['ref'] for f in page['fields']]
        button_ref = page['buttons'][0]['ref']
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('set_checked', ref=checkbox_ref, checked=True)
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('fill', ref=input_ref, value='ABCD')
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('click', ref=button_ref)
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('press_key', key='Space')
        self.assertFalse(self.session.call(self.session.page.locator('input[type=checkbox]').is_checked()))
        self.assertEqual(self.session.call(self.session.page.locator('input[name=captcha_answer]').input_value()), '')

    def test_submit_refused_when_file_input_exists_and_cv_not_uploaded(self):
        self.session.files = {'cv': ('CV - Ada.pdf', b'%PDF-1.4 fake')}
        page = self.content('''<form method=post action=/submit>
            <input name=first value=Ada><input type=file name=resume>
            <button type=submit>Submit application</button></form>''')
        submit_ref = page['buttons'][0]['ref']
        file_ref = [f['ref'] for f in page['fields'] if f.get('kind') == 'file'][0]
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('submit_application', ref=submit_ref)
        self.assertEqual(SUBMISSIONS, [])
        self.tool('upload_file', ref=file_ref, document='cv')
        self.tool('submit_application', ref=submit_ref)
        self.assertEqual(SUBMISSIONS, ['/submit'])
        self.assertIn('cv', self.session.audit_summary()['uploaded_documents'])
