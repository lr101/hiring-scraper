import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

from playwright.async_api import Locator, TimeoutError as PlaywrightTimeout

from hiring_scraper.app import apply_mcp, apply_session, auto_apply_browser
from tests.apply_session.smoke import Handler, SUBMISSIONS


class ClosedPostingStatementTests(unittest.TestCase):
    def test_explicit_closing_statements_are_found(self):
        for text in (
            'This vacancy has now expired.', 'This position has been filled.', 'Position closed',
            "The job you're looking for is no longer available.", 'Error 404 - Not found', 'Seite nicht gefunden',
            'We are no longer accepting applications for this role.',
            'Diese Stelle ist leider nicht mehr verfügbar.', 'Die Stelle wurde bereits besetzt.',
            'Die Stellenanzeige ist abgelaufen.', 'Welcome to our team.\nThis job is no longer open.',
        ):
            with self.subTest(text=text):
                self.assertIn(auto_apply_browser.closed_posting_statement(text), text)
                self.assertTrue(auto_apply_browser.closed_posting_statement(text))

    def test_open_postings_that_mention_closing_words_stay_open(self):
        for text in (
            'We accept applications until the position is filled.', 'If this job is no longer available, check back soon.',
            'This role is filled with interesting problems.', 'Experience with SOX 404 controls.',
            'We are no longer accepting applications by e-mail.', 'Is your current job no longer active enough?',
            'Die Stelle ist bereits zum 1. März zu besetzen.', 'Sobald die Stelle besetzt ist, melden wir uns.',
            'Ist dein Lebenslauf nicht mehr aktuell?', 'Apply now for Product Manager',
        ):
            with self.subTest(text=text):
                self.assertEqual(auto_apply_browser.closed_posting_statement(text), '')


class FinishOutcomeSchemaTests(unittest.TestCase):
    def test_only_autonomous_finish_offers_a_typed_outcome_and_it_stays_optional(self):
        autonomous = next(tool for tool in apply_mcp.AUTONOMOUS_TOOLS if tool['name'] == 'finish')['inputSchema']
        interactive = next(tool for tool in apply_mcp.TOOLS if tool['name'] == 'finish')['inputSchema']
        self.assertEqual(autonomous['properties']['outcome']['enum'], [
            'captcha', 'form_unavailable', 'account_or_otp', 'missing_fact',
            'posting_gone', 'posting_unclear', 'not_eligible', 'completed',
        ])
        self.assertNotIn('outcome', autonomous['required'])
        self.assertNotIn('outcome', interactive['properties'])


class SubmitClickAccountingTests(unittest.TestCase):
    def _click(self, error=None):
        session = auto_apply_browser.AutonomousApplySession(
            profile_id=1, job_id=1, url='https://example.com/jobs/1', title='Role', context={}, files={},
            autostart=False, authorise=lambda: None)
        self.addCleanup(shutil.rmtree, session._folder, ignore_errors=True)
        session._agent_active = True
        session._ab_click_with_covered_fallback = AsyncMock(side_effect=error)
        try:
            message = asyncio.run(session._click_submit_once(None, {'ref': '@e1'}))
        except apply_session.ToolRefused as refused:
            message = str(refused)
        return session, message

    def test_click_that_never_reached_the_page_frees_the_submission(self):
        session, message = self._click(apply_session.ClickNotDelivered('Ref is no longer valid.'))
        self.assertEqual((session.submission_attempted, session.submit_clicked), (False, False))
        self.assertIn('no longer valid', message)

    def test_click_error_that_may_have_been_delivered_stays_reserved_as_uncertain(self):
        session, message = self._click(apply_session.ToolRefused('Could not click: operation timed out'))
        self.assertEqual((session.submission_attempted, session.submit_clicked), (True, 'uncertain'))
        self.assertIn('never submit again', message)

    def test_clean_click_is_recorded_as_clicked(self):
        session, _message = self._click()
        self.assertEqual((session.submission_attempted, session.submit_clicked), (True, True))


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class AutonomousBrowserTests(unittest.TestCase):
    def setUp(self):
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
        self.addCleanup(self.close_browser)
        self.open_session('/apply.html')

    def url(self, path):
        return f'http://127.0.0.1:{self.server.server_port}{path}'

    def session_args(self, path):
        return {'profile_id': 1, 'job_id': 1, 'url': self.url(path), 'title': 'Fixture',
                'context': {'applicant': {'contact': {'email': 'ada@example.org'}}}, 'files': {},
                'authorise': lambda: self.blocked}

    def open_session(self, path):
        self.session = auto_apply_browser.AutonomousApplySession(autostart=False, **self.session_args(path))
        self.session.start()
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
        self.assertEqual(len(first), 16)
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

    def _documents(self):
        self.session.files = {'cv': ('CV - Ada.pdf', b'%PDF-1.4 cv'), 'cover_letter': ('Letter - Ada.pdf', b'%PDF-1.4 letter')}

    def _submit_ref(self, page):
        return next(button['ref'] for button in page['buttons'] if button['text'] == 'Submit application')

    def test_submit_refused_when_the_form_never_offered_a_cv_upload(self):
        self._documents()
        page = self.content('''<form method=post action=/submit>
            <input name=first value=Ada><button type=submit>Submit application</button></form>''')
        with self.assertRaisesRegex(apply_session.ToolRefused, 'No CV was uploaded'):
            self.tool('submit_application', ref=self._submit_ref(page))
        self.assertEqual(SUBMISSIONS, [])

    def test_cv_uploaded_on_an_earlier_step_allows_submit(self):
        self._documents()
        first = self.content('<label>Datei <input type=file name=upload1></label>')
        self.tool('upload_file', ref=first['fields'][0]['ref'], document='cv')
        last = self.content('''<form method=post action=/submit>
            <input name=first value=Ada><button type=submit>Submit application</button></form>''')
        self.tool('submit_application', ref=self._submit_ref(last))
        self.assertEqual(SUBMISSIONS, ['/submit'])

    def test_empty_cover_letter_upload_refuses_submit_until_filled(self):
        self._documents()
        page = self.content('''<form method=post action=/submit>
            <p><label>Lebenslauf <input type=file name=file_a></label></p>
            <p><label>Anschreiben <input type=file name=file_b></label></p>
            <button type=submit>Submit application</button></form>''')
        refs = {field['name']: field['ref'] for field in page['fields']}
        self.tool('upload_file', ref=refs['file_a'], document='cv')
        with self.assertRaisesRegex(apply_session.ToolRefused, 'cover letter field "Anschreiben"'):
            self.tool('submit_application', ref=self._submit_ref(page))
        self.assertEqual(SUBMISSIONS, [])
        self.tool('upload_file', ref=refs['file_b'], document='cover_letter')
        self.tool('submit_application', ref=self._submit_ref(page))
        self.assertEqual(SUBMISSIONS, ['/submit'])

    def test_empty_read_only_required_date_refuses_submit(self):
        form = '''<form method=post action=/submit><label>Eintrittsdatum <input name=start required readonly value="{}"></label>
            <button type=submit>Submit application</button></form>'''
        page = self.content(form.format(''))
        with self.assertRaisesRegex(apply_session.ToolRefused, 'Eintrittsdatum'):
            self.tool('submit_application', ref=self._submit_ref(page))
        self.assertEqual(SUBMISSIONS, [])
        page = self.content(form.format('01.03.2027'))
        self.tool('submit_application', ref=self._submit_ref(page))
        self.assertEqual(SUBMISSIONS, ['/submit'])

    def test_filled_custom_required_upload_is_not_reported_as_missing(self):
        self._documents()
        page = self.content('<label>Lebenslauf <input type=file name=cv aria-required=true></label>')
        self.assertIn('error', page['fields'][0])
        self.tool('upload_file', ref=page['fields'][0]['ref'], document='cv')
        self.assertNotIn('error', self.tool('observe')['frames'][0]['fields'][0])

    def test_audit_lists_filled_answers(self):
        page = self.content('<label>Gehaltsvorstellung <input name=salary></label>')
        self.tool('fill', ref=page['fields'][0]['ref'], value='52000')
        self.assertEqual(self.session.audit_summary()['filled_fields'], [{'label': 'Gehaltsvorstellung', 'value': '52000'}])

    def test_page_lines_with_addresses_are_quoted_as_evidence(self):
        self.content('<p>Bitte   senden Sie Ihre Bewerbung an jobs@orbit-werke.de</p><p>Impressum</p>')
        self.assertEqual(
            self.session.call(self.session.page.evaluate(auto_apply_browser._PAGE_EMAIL_LINES_JS)),
            ['Bitte senden Sie Ihre Bewerbung an jobs@orbit-werke.de'],
        )

    def _attached(self, selector):
        return self.session.call(self.session.page.locator(selector).evaluate('el => [...el.files].map(f => f.name)'))

    def test_multi_file_input_keeps_earlier_documents(self):
        self._documents()
        ref = self.content('<label>Unterlagen <input type=file name=docs multiple></label>')['fields'][0]['ref']
        self.tool('upload_file', ref=ref, document='cv')
        result = self.tool('upload_file', ref=ref, document='cover_letter')
        self.assertEqual(self._attached('input'), ['CV - Ada.pdf', 'Letter - Ada.pdf'])
        self.assertEqual(result['files'], ['CV - Ada.pdf', 'Letter - Ada.pdf'])
        self.tool('upload_file', ref=ref, document='cv')
        self.assertCountEqual(self._attached('input'), ['CV - Ada.pdf', 'Letter - Ada.pdf'])

    def test_single_file_input_still_takes_only_the_latest_document(self):
        self._documents()
        page = self.content('<label>Datei <input type=file name=one></label><label>Mehr <input type=file name=many multiple></label>')
        one, many = [field['ref'] for field in page['fields']]
        self.tool('upload_file', ref=one, document='cv')
        self.tool('upload_file', ref=one, document='cover_letter')
        self.assertEqual(self._attached('input[name=one]'), ['Letter - Ada.pdf'])
        self.tool('upload_file', ref=many, document='cover_letter')
        self.assertEqual(self._attached('input[name=many]'), ['Letter - Ada.pdf'], 'other inputs are not merged in')

    SCRIPTED_FORM = '''<form onsubmit="event.preventDefault(); fetch('/submit', {{method: 'POST'}})">
        <input name=first value=Ada><button type=submit>Submit application</button></form>{}'''

    def test_click_error_after_delivery_never_submits_twice(self):
        ref = self._submit_ref(self.content(self.SCRIPTED_FORM.format('')))
        real_click = Locator.click

        async def deliver_then_time_out(locator, **options):
            await real_click(locator, **options)
            if not options.get('trial'):
                raise PlaywrightTimeout('Timeout 10000ms exceeded')

        with patch.object(Locator, 'click', deliver_then_time_out):
            message = self.tool('submit_application', ref=ref)
        self.assertEqual(SUBMISSIONS, ['/submit'])
        self.assertIn('may have reached the employer', message)
        self.assertTrue(self.session.submission_attempted)
        self.assertEqual(self.session.form_outcome()['submit_clicked'], 'uncertain')
        with self.assertRaisesRegex(apply_session.ToolRefused, 'never retry'):
            self.tool('submit_application', ref=ref)
        self.assertEqual(SUBMISSIONS, ['/submit'])

    def test_covered_submit_is_refused_untouched_and_works_once_uncovered(self):
        ref = self._submit_ref(self.content(self.SCRIPTED_FORM.format(
            '<div id=overlay style="position:fixed;inset:0;background:white">Cookies</div>')))
        with self.assertRaisesRegex(apply_session.ToolRefused, 'Nothing was submitted'):
            self.tool('submit_application', ref=ref)
        self.assertEqual((SUBMISSIONS, self.session.form_outcome()['submit_clicked']), ([], False))
        self.session.call(self.session.page.evaluate('document.getElementById("overlay").remove()'))
        self.tool('submit_application', ref=self._submit_ref(self.tool('observe')['frames'][0]))
        self.assertEqual((SUBMISSIONS, self.session.form_outcome()['submit_clicked']), (['/submit'], True))

    def test_sealed_session_cannot_submit_any_more(self):
        ref = self._submit_ref(self.content(self.SCRIPTED_FORM.format('')))
        self.session.seal()
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('submit_application', ref=ref)
        self.assertEqual((SUBMISSIONS, self.session.submit_clicked), ([], False))

    def _finish(self, **args):
        self.tool('finish', **{'summary': 'Stopped', 'needs_user': ['Please check'], **args})
        return self.session.form_outcome()

    def test_target_404_is_remembered_after_navigating_away(self):
        self.close_browser()
        self.open_session('/gone.html')
        self.tool('navigate', url=self.url('/posting.html'))
        outcome = self._finish(outcome='posting_gone', posting_unavailable=True)
        self.assertEqual((outcome['kind'], outcome['evidence'], outcome['submit_clicked']), ('posting_gone', 'HTTP 404', False))
        self.assertTrue(self.session.posting_unavailable)
        self.assertEqual(self._finish(outcome='captcha')['kind'], 'posting_unclear', 'a blocker elsewhere is not this job')

    def test_target_closing_text_is_remembered_after_navigating_away(self):
        self.content('<h1>This vacancy has now expired.</h1>')
        self.tool('navigate', url=self.url('/posting.html'))
        outcome = self._finish(outcome='posting_gone', unavailable_evidence='This vacancy has now expired.')
        self.assertEqual((outcome['kind'], outcome['evidence']), ('posting_gone', 'This vacancy has now expired.'))

    def test_a_404_on_a_guessed_address_does_not_prove_the_posting_is_gone(self):
        self.tool('navigate', url=self.url('/guessed.html'))
        self.tool('navigate', url=self.url('/apply.html'))
        outcome = self._finish(outcome='posting_gone', posting_unavailable=True, unavailable_evidence='HTTP 404')
        self.assertEqual(outcome['kind'], 'posting_unclear')
        self.assertFalse(self.session.posting_unavailable)
        self.assertEqual(self._finish(outcome='captcha')['kind'], 'captcha')

    def test_outcome_kinds_are_kept_and_unknown_values_are_dropped(self):
        self.content('<h1>Application form</h1>')
        for reported, kind, clicked in (
            ('form_unavailable', 'form_unavailable', False), ('not_eligible', 'not_eligible', False),
            ('posting_unclear', 'posting_unclear', False), ('gave_up', None, False), ('completed', 'completed', 'uncertain'),
        ):
            with self.subTest(reported=reported):
                outcome = self._finish(outcome=reported)
                self.assertEqual((outcome['kind'], outcome['submit_clicked']), (kind, clicked))
                self.assertEqual(outcome['evidence'], 'Please check')

    def _run_with_agent(self, path, script):
        def agent(_prompt, *, mcp_command, **_kwargs):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(mcp_command[mcp_command.index('hiring_scraper.app.apply_mcp') + 1])
                with connection.makefile('rwb') as stream:
                    def tool(name, **args):
                        stream.write(json.dumps({'tool': name, 'args': args}).encode() + b'\n')
                        stream.flush()
                        return json.loads(stream.readline())
                    script(tool)

        with patch('hiring_scraper.app.codex_runtime.run_tool_agent', side_effect=agent), \
                patch('hiring_scraper.app.codex_runtime.selected_provider', return_value='codex'), \
                patch('hiring_scraper.app.codex_runtime.selected_model', return_value=''):
            return auto_apply_browser.run_application(**self.session_args(path))

    def test_run_reports_the_typed_outcome_to_the_caller(self):
        def gone(tool):
            tool('observe')
            tool('navigate', url=self.url('/posting.html'))
            tool('finish', summary='Closed', needs_user=[], outcome='posting_gone', posting_unavailable=True)

        def blocked(tool):
            tool('observe')
            tool('finish', summary='Blocked', needs_user=['CAPTCHA blocks the form'], outcome='captcha')

        result = self._run_with_agent('/gone.html', gone)
        self.assertEqual((result['posting_unavailable'], result['form_outcome']['kind']), (True, 'posting_gone'))
        result = self._run_with_agent('/apply.html', blocked)
        self.assertEqual((result['posting_unavailable'], result['attempted']), (False, False))
        outcome = result['form_outcome']
        self.assertEqual((outcome['kind'], outcome['submit_clicked'], outcome['url']),
                         ('captcha', False, self.url('/apply.html')))
        self.assertTrue(outcome['evidence'].startswith('CAPTCHA blocks the form'))
