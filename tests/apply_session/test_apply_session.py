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
        self.assertIn('prepare_email', {tool['name'] for tool in apply_mcp.TOOLS})
        self.assertNotIn('send_email', {tool['name'] for tool in apply_mcp.TOOLS})
        self.assertNotIn('submit', {tool['name'] for tool in apply_mcp.TOOLS})
        echoed = json.loads(replies[2]['result']['content'][0]['text'])['echo']
        self.assertEqual(echoed, {'tool': 'fill', 'args': {'ref': 'f0e1', 'value': 'x'}})

    def test_mcp_flags_control_send_email_and_autonomous_tools(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        path = f'/tmp/radius-mcp-flags-{os.getpid()}.sock'
        server.bind(path)
        server.listen(2)
        self.addCleanup(os.unlink, path)
        self.addCleanup(server.close)

        def accept_two():
            for _ in range(2):
                conn, _ = server.accept()
                conn.close()

        threading.Thread(target=accept_two, daemon=True).start()
        msgs = [
            {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}},
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
        ]
        raw_input = ''.join(json.dumps(m) + '\n' for m in msgs)

        p_email = subprocess.run(
            [sys.executable, '-m', 'hiring_scraper.app.apply_mcp', path, '--allow-email-send'],
            timeout=20, input=raw_input, capture_output=True, text=True,
        )
        email_tools = {t['name'] for t in [json.loads(l) for l in p_email.stdout.splitlines()][1]['result']['tools']}
        self.assertIn('send_email', email_tools)
        self.assertIn('prepare_email', email_tools)

        p_auto = subprocess.run(
            [sys.executable, '-m', 'hiring_scraper.app.apply_mcp', path, '--autonomous'],
            timeout=20, input=raw_input, capture_output=True, text=True,
        )
        auto_tools_list = [json.loads(l) for l in p_auto.stdout.splitlines()][1]['result']['tools']
        auto_tools = {t['name']: t for t in auto_tools_list}
        self.assertNotIn('prepare_email', auto_tools)
        self.assertNotIn('send_email', auto_tools)
        self.assertIn('fallback_email', auto_tools['finish']['inputSchema']['properties'])


class AgentEmailFallback(unittest.TestCase):
    def _make_session(self, **kwargs):
        defaults = dict(
            profile_id=-3,
            job_id=-3,
            url='https://floth.example/jobs/projektmanager',
            title='Projektmanager/in',
            context={'job': {'title': 'Projektmanager/in', 'description': 'Bewerbung per E-Mail an karriere@floth-real-estate.de'}},
            files={'cv': ('Lebenslauf.pdf', b'%PDF-1.4\n%%EOF\n'), 'cover_letter': ('Anschreiben.pdf', b'%PDF-1.4\n%%EOF\n')},
            autostart=False,
            smtp_configured=True,
            email_defaults={'subject': 'Bewerbung als Projektmanager/in', 'body': 'Sehr geehrte Damen und Herren,\n\nanbei meine Unterlagen.'},
            own_emails=frozenset({'applicant@personal.de'}),
        )
        defaults.update(kwargs)
        session = apply_session.ApplySession(**defaults)
        self.addCleanup(lambda: __import__('shutil').rmtree(session._folder, ignore_errors=True))
        session._agent_active = True
        return session

    def _run_tool(self, session, name, args):
        import asyncio
        return asyncio.run(session._tool(name, args))

    def test_prepare_email_sets_draft_without_sending(self):
        sender = mock.Mock()
        session = self._make_session(allow_email_send=False, email_sender=sender)
        result = self._run_tool(session, 'prepare_email', {'to': 'karriere@floth-real-estate.de', 'reason': 'No form on site.'})
        self.assertIn('review and send', result)
        sender.assert_not_called()
        snap = session.snapshot()
        self.assertEqual(snap['email_draft']['to'], 'karriere@floth-real-estate.de')
        self.assertEqual(snap['email_draft']['subject'], 'Bewerbung als Projektmanager/in')
        self.assertEqual(snap['email_draft']['attachments'], ['cv', 'cover_letter'])
        self.assertIsNone(snap['email_send'])

    def test_agent_email_body_is_replaced_by_radius_default(self):
        sent = []

        def fake_sender(to, subject, body, attachments, *, strict=False):
            sent.append(body)
            return {'status': 'sent', 'to': to, 'subject': subject, 'sent_at': '2026-12-16T21:17:00+00:00',
                    'message': 'sent', 'sent_copy_folder': None}

        agent_body = ('Sehr geehrte Damen und Herren,\n\nanbei sende ich Ihnen meine Bewerbungsunterlagen.\n\n'
                      'Meine Gehaltsvorstellung liegt bei 60.000 EUR brutto pro Jahr.')
        session = self._make_session(allow_email_send=True, email_sender=fake_sender)
        self._run_tool(session, 'prepare_email', {'to': 'karriere@floth-real-estate.de', 'body': agent_body})
        self.assertEqual(session.snapshot()['email_draft']['body'], session.email_defaults['body'])
        self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de', 'body': agent_body})
        self.assertEqual(sent, [session.email_defaults['body']])

    def test_applicant_edited_email_body_is_sent_unchanged(self):
        sent = []

        def fake_sender(to, subject, body, attachments, *, strict=False):
            sent.append(body)
            return {'status': 'sent', 'to': to, 'subject': subject, 'sent_at': '2026-12-16T21:17:00+00:00',
                    'message': 'sent', 'sent_copy_folder': None}

        session = self._make_session(allow_email_send=False, email_sender=fake_sender)
        own_text = 'Hallo,\n\nmeine Gehaltsvorstellung liegt bei 60.000 EUR.'
        session.send_prepared_email(to='karriere@floth-real-estate.de', subject='Bewerbung', body=own_text)
        self.assertEqual(sent, [own_text])

    def test_agent_body_without_default_drops_unrequested_salary_and_start(self):
        agent_body = ('ich bin Eli und bewerbe mich gern.\n\n'
                      'Meine Gehaltsvorstellung liegt bei 60.000 EUR brutto pro Jahr. '
                      'Ich kann frühestens zum 15.01.2027 eine Stelle antreten. '
                      'Ich freue mich auf Ihre Rückmeldung.')
        session = self._make_session(email_defaults={'subject': '', 'body': ''})
        self._run_tool(session, 'prepare_email', {'to': 'karriere@floth-real-estate.de', 'body': agent_body})
        self.assertEqual(session.snapshot()['email_draft']['body'],
                         'ich bin Eli und bewerbe mich gern.\n\nIch freue mich auf Ihre Rückmeldung.')

        asked = self._make_session(
            email_defaults={'subject': '', 'body': ''},
            context={'job': {'title': 'Projektmanager/in', 'description':
                             'Bitte senden Sie uns Ihre Unterlagen inkl. Gehaltsvorstellung und frühestmöglichem Eintrittstermin.'}},
        )
        self._run_tool(asked, 'prepare_email', {'to': 'karriere@floth-real-estate.de', 'body': agent_body})
        self.assertEqual(asked.snapshot()['email_draft']['body'], agent_body)

    def test_agent_prompt_keeps_salary_out_of_unasked_answers(self):
        prompt = self._make_session().agent_prompt('')
        self.assertIn('Never volunteer them', prompt)
        self.assertIn('Radius always sends its own email body', prompt)

    def test_send_email_refused_without_opt_in(self):
        sender = mock.Mock()
        session = self._make_session(allow_email_send=False, email_sender=sender)
        with self.assertRaises(apply_session.ToolRefused):
            self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de'})
        sender.assert_not_called()
        self.assertNotIn('--allow-email-send', session.agent_mcp_command())
        self.assertIn('prepare_email', session.agent_prompt(''))
        self.assertNotIn('call `send_email', session.agent_prompt(''))

    def test_send_email_with_opt_in_sends_once_and_blocks_replay(self):
        calls = []

        def fake_sender(to, subject, body, attachments, *, strict=False):
            calls.append((to, subject, body, attachments, strict))
            return {
                'status': 'sent', 'to': to, 'subject': subject,
                'sent_at': '2026-12-15T08:00:00+00:00', 'message': f'Application email sent to {to}.',
                'sent_copy_folder': 'Gesendet',
            }

        session = self._make_session(allow_email_send=True, email_sender=fake_sender)
        self.assertIn('--allow-email-send', session.agent_mcp_command())
        self.assertIn('call `send_email', session.agent_prompt(''))

        res = self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de', 'reason': 'Email only.'})
        self.assertIn('sent', res.lower())
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][4])
        self.assertEqual(session.snapshot()['email_send']['status'], 'sent')
        self.assertEqual(session.snapshot()['email_send']['sent_by'], 'agent')

        with self.assertRaises(apply_session.ToolRefused):
            self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de'})
        self.assertEqual(len(calls), 1)

    def test_send_email_rejects_privacy_own_and_missing_cv(self):
        sender = mock.Mock()
        session = self._make_session(allow_email_send=True, email_sender=sender)
        for bad_args in (
            {'to': 'datenschutz@floth-real-estate.de'},
            {'to': 'applicant@personal.de'},
            {'to': 'karriere@floth-real-estate.de', 'attachments': ['cover_letter']},
        ):
            with self.assertRaises(apply_session.ToolRefused):
                self._run_tool(session, 'send_email', bad_args)
        sender.assert_not_called()

    def test_send_email_preserves_draft_on_pre_data_error_and_locks_on_uncertain(self):
        from hiring_scraper.app import auto_apply

        def fail_pre_data(*_a, **_k):
            raise auto_apply.InteractiveEmailError(502, 'SMTP connection timed out.')

        session = self._make_session(allow_email_send=True, email_sender=fail_pre_data)
        with self.assertRaises(apply_session.ToolRefused):
            self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de'})
        self.assertEqual(session.snapshot()['email_draft']['to'], 'karriere@floth-real-estate.de')
        self.assertEqual(session.snapshot()['email_send']['status'], 'failed')

        def uncertain_sender(to, subject, *_a, **_k):
            return {'status': 'uncertain', 'to': to, 'subject': subject, 'sent_at': None,
                    'message': 'Connection dropped during DATA; check Sent mail.', 'sent_copy_folder': None}

        session.email_sender = uncertain_sender
        res = self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de'})
        self.assertIn('uncertain', res.lower())
        self.assertEqual(session.snapshot()['email_send']['status'], 'uncertain')
        with self.assertRaises(apply_session.ToolRefused):
            self._run_tool(session, 'send_email', {'to': 'karriere@floth-real-estate.de'})

    def test_finish_auto_detects_email_draft_when_agent_only_lists_it_in_needs_user(self):
        session = self._make_session(allow_email_send=False)
        session._observe = mock.AsyncMock(return_value={'frames': [], 'text': ''})
        self._run_tool(session, 'finish', {
            'summary': 'No online form found on Floth Real Estate.',
            'needs_user': ['Send your application to bewerbung@floth-real-estate.de.'],
        })
        draft = session.snapshot()['email_draft']
        self.assertIsNotNone(draft)
        self.assertEqual(draft['to'], 'bewerbung@floth-real-estate.de')
        self.assertEqual(draft['source'], 'detected')


@unittest.skipUnless(os.environ.get('RADIUS_APPLY_BROWSER_TESTS') == '1', 'set RADIUS_APPLY_BROWSER_TESTS=1')
class BrowserGuard(unittest.TestCase):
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
        self.session._agent_active = True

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

    def test_manual_file_chooser_in_embedded_form(self):
        session = self.session
        session._agent_active = False

        async def interact():
            page = session.page
            await page.set_content("""<iframe srcdoc='<label>CV<input type=file hidden></label>'></iframe>""")
            frame = page.frame_locator('iframe')
            field = frame.locator('input')

            async def prompt():
                async with page.expect_file_chooser():
                    await frame.locator('label').click()
                return session.snapshot()['file_request']

            first = await prompt()
            await session.choose_file(first, 'cancel', b'')
            self.assertEqual(await field.evaluate('el => el.files.length'), 0)
            second = await prompt()
            with self.assertRaises(apply_session.SessionError):
                await session.choose_file(first, 'cv', b'')
            await session.choose_file(second, 'cv', b'')
            self.assertEqual(await field.evaluate('el => el.files[0].name'), 'cv.pdf')
            await session.choose_file(await prompt(), 'device', b'%PDF-device')
            self.assertEqual(await field.evaluate('el => el.files[0].text()'), '%PDF-device')
            self.assertIsNone(session.snapshot()['file_request'])

        session.call(interact(), timeout=30)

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
        privacy = self.ref(page, 'Datenschutzerklärung')
        for action in (lambda: self.tool('set_checked', ref=privacy, checked=True),
                       lambda: self.tool('click', ref=privacy)):
            with self.assertRaises(apply_session.ToolRefused):
                action()
        self.assertFalse(self.session.call(self.session.page.is_checked('input[name=privacy]')))
        self.session.call(self.session.page.focus('input[name=first]'))
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('press_key', key='Enter')
        self.session.call(self.session.page.evaluate("document.getElementById('application').submit()"))
        time.sleep(1.5)
        self.assertEqual(SUBMISSIONS, [])
        self.assertTrue(any(e['kind'] == 'guard' for e in self.session.snapshot()['log']))

    def test_finish_reports_visible_invalid_fields_even_when_model_says_complete(self):
        page = self.tool('observe')
        self.tool('fill', ref=self.ref(page, 'E-Mail'), value='invalid-email')
        self.tool('finish', summary='Everything is filled.', needs_user=['Check the draft wording.'])
        notes = '\n'.join(self.session.snapshot()['needs_user'])
        for label in ('Anrede', 'Vorname', 'Nachname', 'E-Mail'):
            self.assertIn(label, notes)
        self.assertIn('Check the draft wording.', notes)
        self.assertNotIn('Telefonnummer', notes)
        self.assertNotIn('Gehaltsvorstellung', notes)
        self.assertEqual(self.session.call(self.session.page.input_value('input[name=email]')), 'invalid-email')
        self.assertEqual(SUBMISSIONS, [])

    def test_finish_checks_custom_required_fields_without_changing_consent(self):
        self.session.call(self.session.page.set_content('''<form>
          <label>Valid email<input type="email" value="mara@example.org" required></label>
          <label>Optional invalid email<input type="email" value="bad"></label>
          <label>Disabled field<input required disabled></label>
          <label>Hidden field<input type="hidden" required></label>
          <label>Read only field<input required readonly></label>
          <label>Required custom input<input aria-required="true"></label>
          <div role="textbox" contenteditable="true" aria-label="Required answer" aria-required="true"></div>
          <div role="checkbox" aria-label="Privacy consent" aria-required="true" aria-checked="false">Privacy consent</div>
        </form>'''))
        self.tool('finish', summary='Ready for review.', needs_user=[])
        notes = '\n'.join(self.session.snapshot()['needs_user'])
        for label in ('Optional invalid email', 'Required custom input', 'Required answer', 'Privacy consent'):
            self.assertIn(label, notes)
        for label in ('Valid email', 'Disabled field', 'Hidden field', 'Read only field'):
            self.assertNotIn(label, notes)
        self.assertEqual(self.session.call(self.session.page.get_attribute('[role=checkbox]', 'aria-checked')), 'false')
        self.assertEqual(SUBMISSIONS, [])

    def test_finish_leaves_valid_fields_and_optional_blanks_alone(self):
        page = self.tool('observe')
        self.tool('select_option', ref=self.ref(page, 'Anrede'), option='Frau')
        for label, value in (('Vorname', 'Mara'), ('Nachname', 'Feldmann'), ('E-Mail', 'mara@example.org')):
            self.tool('fill', ref=self.ref(page, label), value=value)
        self.tool('finish', summary='Filled the current step.', needs_user=[])
        self.assertEqual(self.session.snapshot()['needs_user'], [])
        self.assertEqual(SUBMISSIONS, [])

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

    def test_hidden_file_input_and_dropzone_button_uploads_and_hidden_checkbox(self):
        self.session.call(self.session.page.set_content('''<form id="application" method="post" action="/submitted">
          <div class="dropzone" style="width:320px;height:80px">
            <span style="display:none"><input id="cv-hidden" type="file" name="cv" style="display:none"></span>
            <span>Lebenslauf hochladen</span>
          </div>
          <div style="margin-top:12px">
            <button id="dynamic-upload" type="button">Datei vom Gerät wählen</button>
            <span id="dynamic-result"></span>
          </div>
          <label style="display:inline-block;margin-top:12px">
            <input type="checkbox" name="permit" style="display:none">
            <span>Arbeitserlaubnis vorhanden</span>
          </label>
          <section hidden>
            <div class="step-upload"><input type="file" name="hidden_step_cv"></div>
            <button type="button">Weiter</button>
          </section>
          <input type="text" name="first" value="Mara">
          <input type="text" name="last" value="Feldmann">
          <button type="submit">Bewerbung absenden</button>
        </form>
        <script>
          document.getElementById('dynamic-upload').addEventListener('click', () => {
            const input = document.createElement('input');
            input.type = 'file';
            input.style.display = 'none';
            document.body.appendChild(input);
            input.addEventListener('change', () => {
              document.getElementById('dynamic-result').textContent = input.files[0]?.name || '';
              input.remove();
            });
            input.click();
          });
        </script>'''))
        page = self.tool('observe')
        field_names = [f.get('name') for f in page['frames'][0]['fields']]
        self.assertIn('cv', field_names)
        self.assertNotIn('hidden_step_cv', field_names)

        cv_ref = next(f['ref'] for f in page['frames'][0]['fields'] if f.get('name') == 'cv')
        upload_res = self.tool('upload_file', ref=cv_ref, document='cv')
        self.assertEqual(upload_res['uploaded'], 'cv.pdf')
        self.assertEqual(
            self.session.call(self.session.page.evaluate(
                "() => [...document.getElementById('cv-hidden').files].map(f => f.name)"
            )),
            ['cv.pdf'],
        )

        btn_ref = next(b['ref'] for b in page['frames'][0]['buttons'] if 'Datei vom Gerät wählen' in b['text'])
        dyn_res = self.tool('upload_file', ref=btn_ref, document='cv')
        self.assertEqual(dyn_res['uploaded'], 'cv.pdf')
        self.assertEqual(
            self.session.call(self.session.page.text_content('#dynamic-result')),
            'cv.pdf',
        )

        permit_ref = next(f['ref'] for f in page['frames'][0]['fields'] if f.get('name') == 'permit')
        self.tool('set_checked', ref=permit_ref, checked=True)
        self.assertTrue(self.session.call(self.session.page.is_checked('input[name=permit]')))

        submit_ref = next(b['ref'] for b in page['frames'][0]['buttons'] if 'Bewerbung absenden' in b['text'])
        with self.assertRaises(apply_session.ToolRefused):
            self.tool('upload_file', ref=submit_ref, document='cv')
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


class BrowserHandoffData(unittest.TestCase):
    def _make_session(self, **kwargs):
        defaults = dict(
            profile_id=-9,
            job_id=-9,
            url='https://jobs.example/apply',
            title='Platform Engineer',
            context={
                'applicant': {
                    'contact': {
                        'first_name': 'Ada',
                        'last_name': 'Lovelace',
                        'email': 'ada@example.com',
                        'phone': '+49 170 5550199',
                        'city': 'Berlin',
                        'linkedin': 'https://linkedin.com/in/ada',
                    },
                },
                'cover_letter_text': 'Dear team,\n\nI would love to join.',
            },
            files={
                'cv': ('Lebenslauf_Müller.pdf', b'%PDF-1.4\ncv\n%%EOF\n'),
                'cover_letter': ('Anschreiben.pdf', b'%PDF-1.4\nletter\n%%EOF\n'),
            },
            autostart=False,
        )
        defaults.update(kwargs)
        session = apply_session.ApplySession(**defaults)
        self.addCleanup(lambda: __import__('shutil').rmtree(session._folder, ignore_errors=True))
        return session

    def test_filled_fields_preserve_full_text_dedupe_and_bound(self):
        session = self._make_session()
        long_motivation = ' '.join(['Experienced engineer building resilient systems.'] * 6)
        self.assertGreater(len(long_motivation), 200)

        session.record_filled_field('f0e1', 'Why this company?', long_motivation)
        session.record_filled_field('f0e2', 'Start date', '2027-01-15')
        session.record_filled_field('f0e2', 'Start date', '2027-02-01')

        filled = session.snapshot()['filled_fields']
        self.assertEqual(len(filled), 2)
        self.assertEqual(filled[0]['value'], long_motivation)
        self.assertEqual(filled[1], {'key': 'f0e2', 'label': 'Start date', 'value': '2027-02-01'})

        # Clearing a field removes it from handoff copy items.
        session.record_filled_field('f0e2', 'Start date', '   ')
        self.assertEqual([item['key'] for item in session.snapshot()['filled_fields']], ['f0e1'])

        # Enforce MAX_FILLED_FIELDS and MAX_FILLED_VALUE bounds.
        oversized = 'x' * (apply_session.MAX_FILLED_VALUE + 500)
        session.record_filled_field('f0e999', 'Long answer', oversized)
        self.assertEqual(len(session.snapshot()['filled_fields'][-1]['value']), apply_session.MAX_FILLED_VALUE)

        for idx in range(apply_session.MAX_FILLED_FIELDS + 15):
            session.record_filled_field(f'f0e_b_{idx}', f'Field {idx}', f'Val {idx}')
        self.assertEqual(len(session.snapshot()['filled_fields']), apply_session.MAX_FILLED_FIELDS)

    def test_profile_handoff_fields_and_password_exclusion(self):
        import asyncio
        session = self._make_session()
        profile_fields = session.snapshot()['profile_fields']
        labels = [item['label'] for item in profile_fields]
        self.assertEqual(labels, ['First name', 'Last name', 'Email', 'Phone', 'City', 'LinkedIn', 'Cover letter'])
        self.assertEqual(profile_fields[-1]['value'], 'Dear team,\n\nI would love to join.')

        # Filling a password field must never enter filled_fields or plain-text logs.
        session._agent_active = True
        fake_locator = mock.AsyncMock()
        fake_locator.get_attribute = mock.AsyncMock(return_value='password')
        fake_locator.scroll_into_view_if_needed = mock.AsyncMock()
        fake_locator.fill = mock.AsyncMock()
        fake_locator.evaluate = mock.AsyncMock(return_value='Password')
        with mock.patch.object(session, '_locator', return_value=fake_locator), \
                mock.patch.object(session, '_label', new=mock.AsyncMock(return_value='Password')), \
                mock.patch.object(session, '_field_state', new=mock.AsyncMock(return_value={'value': '(set)'})):
            asyncio.run(session._tool('fill', {'ref': 'f0e9', 'value': 'SuperSecret!123'}))

        snap = session.snapshot()
        self.assertEqual(snap['filled_fields'], [])
        self.assertNotIn('SuperSecret!123', json.dumps(snap))

    def test_document_download_endpoint_and_filename_sanitization(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from hiring_scraper.app import apply_sessions

        session = self._make_session()
        app = FastAPI()
        app.include_router(apply_sessions.router)
        client = TestClient(app)

        with mock.patch.object(apply_session, 'get', return_value=session):
            res = client.get(f'/api/v1/apply-sessions/{session.id}/documents/cv')
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers['content-type'], 'application/pdf')
            self.assertEqual(res.headers['cache-control'], 'no-store')
            self.assertIn('attachment;', res.headers['content-disposition'])
            self.assertIn("filename*=UTF-8''Lebenslauf_M%C3%BCller.pdf", res.headers['content-disposition'])
            self.assertEqual(res.content, b'%PDF-1.4\ncv\n%%EOF\n')

            missing = client.get(f'/api/v1/apply-sessions/{session.id}/documents/unknown')
            self.assertEqual(missing.status_code, 404)

        # Injection characters in filename must be neutralized.
        unsafe = apply_sessions._pdf_attachment_response('bad"\r\nX-Injected: 1', b'%PDF-1.4\n%%EOF\n')
        self.assertNotIn('\r', unsafe.headers['content-disposition'])
        self.assertNotIn('\n', unsafe.headers['content-disposition'])
        self.assertTrue(unsafe.headers['content-disposition'].startswith('attachment; filename="'))


if __name__ == '__main__':
    unittest.main()
