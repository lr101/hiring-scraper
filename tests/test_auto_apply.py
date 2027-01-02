from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import email
import re
from email import policy
import os
import smtplib
from typing import Any
import unittest
from unittest.mock import Mock, patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    api,
    application_documents_v2 as documents,
    apply_mcp,
    auto_apply,
    auto_apply_worker,
    auto_preparation,
    database,
    job_search,
    profiles,
    sheet_matching,
    source_changes,
)
from hiring_scraper.app.match_compute import current_score_version
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationDocumentRender,
    ApplicationEmail,
    ApplicationMomentumEvent,
    ApplicationRenderTask,
    AutoApplication,
    AutoApplyNotification,
    AutoApplyNotifiedJob,
    AutoApplySendReceipt,
    AutoApplySettings,
    Company,
    DiscoveryRun,
    ExternalApplication,
    Job,
    JobApplication,
    JobFeed,
    ProfileCV,
    ProfileJobMatch,
    ScanRun,
    UserProfile,
    utcnow,
)
from hiring_scraper.auto_apply_sheet import (
    company_keys,
    is_linkedin_url,
    map_sheet_status,
    normalize_title,
    normalize_url,
    parse_sheet_csv,
    parse_sheet_date,
    sheet_csv_url,
)
from tests import pg

SHEET_URL = 'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/edit#gid=0'
SAMPLE_CSV = """Puesto,Empresa,Location,Estatus,Último movimiento,Link,Notes / Salary
IoT Programme Lead,Nordlicht,Rheinstadt,No,2/oct/26,https://www.nordlicht.example.org/careers/jobs/J-1001,
Research Coordinator,Volta,Neckarau,Ya no disponible,,not-a-link,
Client Success Lead (f/m/d),Walder,Waldhausen,,,https://jobs.walder.example.org/job/12345,
Product Owner,AuWerk r.e.,"Talheim,
Hybrid",TBD,5/oct/26,https://jobs.auwerk.example.org/job/99,INVENTED_SECRET_PASSWORD_999
Platform Lead,Acme GmbH,Berlin,Entrevista,15/ene/26,https://acme.example.org/jobs/1,INVENTED_SALARY_NOTE_888
"""
APPLY_FROM = 'applicant@fictional-mailbox.invalid'
SMTP_ENV = {
    'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mailbox.invalid',
    'RADIUS_APPLY_SMTP_USER': '',
    'RADIUS_APPLY_SMTP_PASSWORD': '',
    'RADIUS_APPLY_SMTP_PASSWORD_FILE': '',
    'RADIUS_APPLY_FROM': APPLY_FROM,
    'RADIUS_APPLY_ADDRESS_ALIASES': '',
    'RADIUS_AUTO_APPLY_NOTIFY_TO': '',
    'RADIUS_APPLY_IMAP_HOST': '',
    'RADIUS_APPLY_IMAP_SENT_FOLDER': '',
    'RADIUS_APPLY_SAVE_SENT': '',
}
LIVE_ENV = {**SMTP_ENV, 'RADIUS_AUTO_APPLY_LIVE': '1'}
GATE_OFF_ENV = {**SMTP_ENV, 'RADIUS_AUTO_APPLY_LIVE': ''}


def _cv_doc(language: str = 'de') -> dict:
    return {
        'format': 'radius-cv-v2', 'language': language, 'template': 'classic-serif-v1', 'page': 'a4',
        'header': {'name': 'Ada Example', 'contacts': [{'kind': 'email', 'text': 'ada@fictional-mailbox.invalid'}]},
        'headline': {'id': 'headline', 'text': 'Product Manager'}, 'sections': [],
    }


def _letter_doc(language: str = 'de') -> dict:
    return {
        'format': 'radius-letter-v2', 'language': language, 'template': 'classic-serif-v1', 'page': 'a4',
        'sender': {'name': 'Ada Example', 'lines': ['Berlin']}, 'recipient_lines': ['Kestrel Werke'],
        'place_date': 'Berlin, 2026-10-10', 'subject': {'id': 'subject', 'text': 'Bewerbung'},
        'salutation': {'id': 'salutation', 'text': 'Sehr geehrte Damen und Herren,'},
        'paragraphs': [{'id': 'p1', 'text': 'Mit großem Interesse bewerbe ich mich auf die Stelle.'}],
        'closing': {'id': 'closing', 'text': 'Mit freundlichen Grüßen'}, 'signature': 'Ada Example',
    }


POSTING_BODY = {
    'de': ('Du planst neue Funktionen gemeinsam mit Entwicklung und Design, sprichst regelmäßig mit unseren Kundinnen und '
           'Kunden und entscheidest, was als Nächstes gebaut wird. Du hast mehrere Jahre Erfahrung in der Arbeit an '
           'digitalen Produkten, schreibst klare Anforderungen und wertest Daten sicher aus. Wir arbeiten in kleinen '
           'Gruppen, legen Wert auf ruhige Planung und bieten flexible Arbeitszeiten, dreißig Tage Urlaub und ein '
           'eigenes Budget für Weiterbildung.'),
    'en': ('You plan new features together with engineering and design, talk to our customers every week and decide what '
           'gets built next. You have several years of experience with digital products, write clear specifications '
           'and are comfortable working with data. We work in small groups, value calm planning and offer flexible '
           'working hours, thirty days of holiday and a personal budget for training and conferences every year.'),
}


def _full_posting(description: str) -> str:
    language, _detail = auto_preparation.posting_language_with_detail(Job(title='', description=description))
    body = POSTING_BODY.get(language)
    return f'{description}\n{body}' if body else description


def _job(description: str, *, url: str = 'https://kestrel-werke.de/jobs/1', meta: dict | None = None) -> Job:
    return Job(description=description, raw_metadata=meta or {}, title='PM', url=url)


class FakeSmtp:
    def __init__(self, *, fail: dict[str, BaseException] | None = None, hooks: dict[str, Any] | None = None,
                 data_reply: tuple[int, bytes] = (250, b'ok')):
        self.fail = fail or {}
        self.hooks = hooks or {}
        self.data_reply = data_reply
        self.calls: list[str] = []
        self.messages: list[bytes] = []
        self.recipients: list[str] = []

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if name in self.hooks:
            self.hooks[name]()
        if name in self.fail:
            raise self.fail[name]

    def __call__(self, _cfg):
        self._step('connect')
        return self

    def mail(self, _sender):
        self._step('mail')
        return 250, b'ok'

    def rcpt(self, recipient):
        self._step('rcpt')
        self.recipients.append(recipient)
        return 250, b'ok'

    def data(self, raw):
        self._step('data')
        self.messages.append(raw)
        return self.data_reply

    def rset(self):
        self.calls.append('rset')

    def quit(self):
        self.calls.append('quit')

    def close(self):
        self.calls.append('close')


class SheetParsingTests(unittest.TestCase):
    def test_sheet_url_must_be_a_public_google_sheet(self):
        self.assertEqual(
            sheet_csv_url('https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/edit#gid=12345'),
            'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/export?format=csv&gid=12345',
        )
        for bad in ('https://evil.example.com/spreadsheets/d/1AbC/edit', 'http://127.0.0.1/spreadsheets/d/1AbC/edit',
                    'https://user:pass@docs.google.com/spreadsheets/d/1AbC/edit',
                    'https://docs.google.com/document/d/1AbC/edit'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sheet_csv_url(bad)

    def test_notes_column_is_dropped_at_parse_time(self):
        rows = parse_sheet_csv(SAMPLE_CSV)
        self.assertEqual(len(rows), 5)
        self.assertNotIn('INVENTED_SECRET_PASSWORD_999', repr(rows))
        self.assertNotIn('INVENTED_SALARY_NOTE_888', repr(rows))
        by_company = {row.company: row for row in rows}
        self.assertEqual(by_company['AuWerk r.e.'].location, 'Talheim, Hybrid')
        self.assertEqual(by_company['AuWerk r.e.'].status, 'applied')
        self.assertIsNone(by_company['Volta'].link)
        self.assertEqual(by_company['Acme GmbH'].status, 'interview')

    def test_dates_statuses_and_keys(self):
        self.assertEqual(parse_sheet_date('2/oct/26'), date(2026, 10, 2))
        self.assertEqual(parse_sheet_date('15/ene/26'), date(2026, 1, 15))
        self.assertEqual(parse_sheet_date('05.10.2026'), date(2026, 10, 5))
        self.assertIsNone(parse_sheet_date('not-a-date'))
        self.assertEqual(map_sheet_status('', None), 'planned')
        self.assertEqual(map_sheet_status('', date(2026, 10, 5)), 'applied')
        self.assertEqual(map_sheet_status('Absage', None), 'rejected')
        self.assertEqual(map_sheet_status('Ya no disponible', None), 'closed')
        self.assertEqual(map_sheet_status('Oferta', None), 'accepted')
        self.assertEqual(company_keys('nordsol / AuWerk r.e.'), ['auwerk re', 'nordsol'])
        self.assertEqual(company_keys('Muster GmbH & Co. KG'), ['muster'])
        self.assertEqual(company_keys('Holding GmbH'), [])
        self.assertEqual(normalize_url('HTTPS://Example.COM/jobs/42/?utm_source=x&id=9'), 'https://example.com/jobs/42?id=9')
        self.assertEqual(normalize_title('Product Manager, Cloud (F/M/D)'), normalize_title('Product Manager Cloud'))
        self.assertTrue(is_linkedin_url('https://de.linkedin.com/jobs/view/123'))
        self.assertTrue(is_linkedin_url('https://lnkd.in/abc'))
        self.assertFalse(is_linkedin_url('https://jobs.walder.example.org/job/123'))


class ChannelTests(unittest.TestCase):
    def _email(self, description: str, meta: dict | None = None) -> list[str]:
        return auto_apply.application_emails(_job(description, meta=meta))

    def _channel(self, description: str, *, smtp: bool = True, url: str = 'https://kestrel-werke.de/jobs/1'):
        settings = AutoApplySettings(channels=['email', 'form'])
        return auto_apply.resolve_channel(_job(description, url=url), settings, smtp_configured=smtp)

    def test_only_addresses_with_application_intent_count(self):
        self.assertEqual(self._email('Bitte senden Sie Ihre Bewerbung an jobs@kestrel-werke.de.'), ['jobs@kestrel-werke.de'])
        self.assertEqual(self._email('Send your application to jobs+berlin@kestrel-werke.de.'),
                         ['jobs+berlin@kestrel-werke.de'])
        self.assertEqual(self._email('Questions? Contact hr@kestrel-werke.de.'), [])
        self.assertEqual(self._email('Send your application to jobs@mail.kestrel-werke.co.uk'),
                         ['jobs@mail.kestrel-werke.co.uk'])

    def test_negated_ambiguous_and_placeholder_addresses_never_count(self):
        for description in (
            'Do not send your application to jobs@kestrel-werke.de. Please apply online.',
            'Bitte senden Sie Ihre Bewerbung nicht an jobs@kestrel-werke.de.',
            'Keine Bewerbungen an presse@kestrel-werke.de.',
            'No envíes tu candidatura a rrhh@kestrel-werke.es.',
            'Applications to jobs@kestrel-werke.de are not accepted.',
            'Send your application to jobs@kestrel-werke.de.Send your CV as a PDF.',
            'Send your application to jobs@kestrel-werke.de.Info below.',
            'Send your application to müller@kestrel-werke.de.',
            'Send your application to jobs@co.uk',
            'Send your application to noreply@kestrel-werke.de.',
            'Send your application to jobs@example.com.',
        ):
            with self.subTest(description=description):
                self.assertEqual(self._email(description), [])
        self.assertEqual(self._email('Apply online.', meta={'application_email': 'jobs@kestrel-werke.de'}), [])

    def test_resolve_channel(self):
        email_text = 'Bitte senden Sie Ihre Bewerbung an jobs@kestrel-werke.de.'
        self.assertEqual(self._channel(email_text), ('email', 'jobs@kestrel-werke.de', None))
        self.assertEqual(self._channel(email_text, smtp=False).channel, 'form')
        self.assertEqual(self._channel('Apply online.').channel, 'form')
        self.assertEqual(self._channel('Apply online.', url='https://www.linkedin.com/jobs/view/1').reason,
                         'linkedin_excluded')
        two = 'Bewerbungen an jobs@kestrel-werke.de. Send your application to cv@kestrel-werke.de.'
        self.assertEqual(self._channel(two).reason, 'ambiguous_channel')
        settings = AutoApplySettings(channels=['email'])
        self.assertEqual(auto_apply.resolve_channel(_job(email_text), settings, smtp_configured=False).reason,
                         'smtp_not_configured')

    def test_email_is_only_used_when_no_website_form_is_known(self):
        email_text = 'Bitte senden Sie Ihre Bewerbung an jobs@kestrel-werke.de.'
        page = 'https://kestrel-werke.de/jobs/1'
        form = 'https://kestrel.recruitee.com/o/pm/c/new'
        greenhouse = 'https://boards.greenhouse.io/kestrel/jobs/1'
        board = 'https://www.arbeitsagentur.de/jobsuche/jobdetail/1'
        for name, url, meta, channels, automation, expected in (
            ('automation checks the site first', page, None, ['email', 'form'], True, ('form', page)),
            ('separate form', page, {'apply_url': form}, ['email', 'form'], False, ('form', form)),
            ('applicant tracking system', greenhouse, None, ['email', 'form'], False, ('form', greenhouse)),
            ('job board', board, None, ['email', 'form'], False, ('email', 'jobs@kestrel-werke.de')),
            ('no known form', page, None, ['email', 'form'], False, ('email', 'jobs@kestrel-werke.de')),
            ('website channel off', page, {'apply_url': form}, ['email'], True, ('email', 'jobs@kestrel-werke.de')),
        ):
            with self.subTest(name):
                resolved = auto_apply.resolve_channel(
                    _job(email_text, url=url, meta=meta),
                    AutoApplySettings(channels=channels, form_automation=automation), smtp_configured=True)
                self.assertEqual((resolved.channel, resolved.target), expected)

    def test_dedicated_vacancy_url_ignores_generic_hubs_and_normalizes_tracking(self):
        self.assertIsNone(auto_apply._dedicated_vacancy_url('https://kestrel-werke.de/apply'))
        self.assertIsNone(auto_apply._dedicated_vacancy_url('https://kestrel-werke.de/careers'))
        self.assertIsNone(auto_apply._dedicated_vacancy_url('jobs@kestrel-werke.de'))
        self.assertEqual(
            auto_apply._dedicated_vacancy_url('https://www.fraunhofer.de/job/Aachen-Thesis/12345/?utm_source=x'),
            auto_apply._dedicated_vacancy_url('http://fraunhofer.de/job/Aachen-Thesis/12345'),
        )
        self.assertNotEqual(
            auto_apply._dedicated_vacancy_url('https://example.org/jobs/123?ref=one'),
            auto_apply._dedicated_vacancy_url('https://example.org/jobs/123?ref=two'),
        )

    def test_live_gate_needs_the_env_switch(self):
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': ''}):
            self.assertFalse(auto_apply.live_mode_allowed())
            self.assertEqual(auto_apply.effective_mode('live'), 'dry_run')
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': 'true'}):
            self.assertEqual(auto_apply.effective_mode('live'), 'dry_run')
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}):
            self.assertEqual(auto_apply.effective_mode('live'), 'live')
            self.assertEqual(auto_apply.effective_mode('dry_run'), 'dry_run')

    def test_notify_recipient_must_be_an_own_address(self):
        env = {**SMTP_ENV, 'RADIUS_APPLY_ADDRESS_ALIASES': 'alias@fictional-mailbox.invalid'}
        for recipient, expected in ((APPLY_FROM, APPLY_FROM), ('ALIAS@fictional-mailbox.invalid', 'ALIAS@fictional-mailbox.invalid'),
                                    ('stranger@kestrel-werke.de', None), ('not an address', None), ('', None)):
            with self.subTest(recipient=recipient), patch.dict(os.environ, {**env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': recipient}):
                self.assertEqual(auto_apply.notify_to_address(), expected)

    def test_application_email_has_no_header_injection_and_attaches_both_pdfs(self):
        message = auto_apply.build_application_email(
            from_address=APPLY_FROM, to_address='jobs@kestrel-werke.de', job_title='PM\r\nBcc: x@kestrel-werke.de',
            language='de', letter_body=_letter_doc(), applicant_name='Ada Example',
            files={'cv': ('Lebenslauf.pdf', b'%PDF-1'), 'cover_letter': ('Anschreiben.pdf', b'%PDF-2')},
            message_id='<m1@fictional-mailbox.invalid>',
        )
        parsed = email.message_from_bytes(message.as_bytes(policy=policy.SMTP), policy=policy.default)
        self.assertIsNone(parsed['Bcc'])
        self.assertIsNotNone(parsed['Date'])
        self.assertEqual(parsed['Subject'], 'Bewerbung als PM Bcc: x@kestrel-werke.de – Ada Example')
        self.assertEqual([part.get_filename() for part in parsed.iter_attachments()],
                         ['Lebenslauf.pdf', 'Anschreiben.pdf'])
        self.assertIn('Sehr geehrte Damen und Herren,', parsed.get_body(('plain',)).get_content())

    def test_smtp_errors_keep_only_a_category_and_code(self):
        self.assertEqual(auto_apply.format_smtp_error(smtplib.SMTPAuthenticationError(535, b'secret text')),
                         'smtp:auth_failed (535)')
        self.assertEqual(auto_apply.format_smtp_error(smtplib.SMTPRecipientsRefused({'a@b.de': (550, b'x')})),
                         'smtp:recipient_refused (550)')
        self.assertEqual(auto_apply.format_smtp_error(TimeoutError()), 'smtp:timeout')
        self.assertEqual(auto_apply.format_smtp_error(ConnectionRefusedError()), 'smtp:connect_failed')

    def test_reminder_digest_lists_public_links_only(self):
        message = auto_apply.build_form_ready_notification_email(
            from_address=APPLY_FROM, to_address=APPLY_FROM, message_id='<n1@fictional-mailbox.invalid>',
            items=[{'title': 'PM', 'company': 'Kestrel', 'score': 70, 'apply_url': 'https://kestrel-werke.de/apply'},
                   {'title': 'Ops', 'company': 'Volta', 'score': None, 'apply_url': 'javascript:alert(1)'}],
        )
        body = message.get_body(('plain',)).get_content()
        self.assertEqual(message['Auto-Submitted'], 'auto-generated')
        self.assertIn('https://kestrel-werke.de/apply', body)
        self.assertNotIn('javascript:', message.as_string())

    def test_interactive_apply_tools_keep_the_manual_submission_boundary(self):
        self.assertNotIn('submit_application', [tool['name'] for tool in apply_mcp.TOOLS])

    def test_sent_copy_status_and_best_effort_helper(self):
        base = {
            **SMTP_ENV,
            'RADIUS_APPLY_SMTP_USER': APPLY_FROM,
            'RADIUS_APPLY_SMTP_PASSWORD': 'not-a-real-password',
        }
        with patch.dict(os.environ, base):
            self.assertEqual(auto_apply.sent_copy_status(), {'configured': False, 'folder': None})
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net'}):
            self.assertEqual(auto_apply.sent_copy_status(), {'configured': True, 'folder': None})
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net',
                                     'RADIUS_APPLY_IMAP_SENT_FOLDER': 'Gesendet'}):
            self.assertEqual(auto_apply.sent_copy_status(), {'configured': True, 'folder': 'Gesendet'})
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net', 'RADIUS_APPLY_SAVE_SENT': '0'}):
            self.assertEqual(auto_apply.sent_copy_status(), {'configured': False, 'folder': None})

        class FakeRow:
            log: list[dict[str, Any]] = []

        class FakeSession:
            def __init__(self, row):
                self._row = row

            def scalar(self, _stmt):
                return self._row

        class FakeCtx:
            def __init__(self, row):
                self._row = row

            def __enter__(self):
                return FakeSession(self._row)

            def __exit__(self, *exc):
                return False

        class FakeFactory:
            def __init__(self, row):
                self._row = row

            def begin(self):
                return FakeCtx(self._row)

        class FakeGmxImap:
            def __init__(self, *, fail_login: bool = False):
                self.fail_login = fail_login
                self.appended: list[tuple[str, str, str, bytes]] = []

            def login(self, _user, _password):
                if self.fail_login:
                    raise TimeoutError('secret host timeout')
                return 'OK', [b'ok']

            def list(self, _directory='', _pattern='*'):
                return 'OK', [b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren \\Sent) "/" Gesendet']

            def append(self, mailbox, flags, date_time, raw):
                self.appended.append((mailbox, flags, date_time, raw))
                return 'OK', [b'APPEND completed']

            def logout(self):
                return 'BYE', [b'bye']

        row = FakeRow()
        row.log = []
        imap_ok = FakeGmxImap()
        raw = b'From: applicant@fictional-mailbox.invalid\r\nTo: jobs@kestrel-werke.de\r\n\r\nHi\r\n'
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net'}):
            folder = auto_apply._save_sent_email_copy(
                FakeFactory(row), 42, raw, sent_at=utcnow(), imap_connect=lambda _cfg: imap_ok,
            )
        self.assertEqual(folder, 'Gesendet')
        self.assertEqual(len(imap_ok.appended), 1)
        self.assertEqual((imap_ok.appended[0][0], imap_ok.appended[0][1], imap_ok.appended[0][3]),
                         ('"Gesendet"', '(\\Seen)', raw))
        self.assertTrue(any('Saved a copy to Sent folder (Gesendet).' in entry['text'] for entry in row.log))

        row_fail = FakeRow()
        row_fail.log = []
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net'}):
            folder = auto_apply._save_sent_email_copy(
                FakeFactory(row_fail), 43, raw, sent_at=utcnow(),
                imap_connect=lambda _cfg: FakeGmxImap(fail_login=True),
            )
        self.assertIsNone(folder)
        self.assertTrue(any('imap:timeout' in entry['text'] for entry in row_fail.log))
        self.assertFalse(any('secret host timeout' in entry['text'] for entry in row_fail.log))

    def test_email_preview_helpers_match_sent_email_and_sanitize_headers(self):
        from hiring_scraper.app.document_filenames import content_disposition, document_filename

        en_letter = {
            **_letter_doc('en'),
            'salutation': {'id': 'salutation', 'text': 'Dear Hiring Team,'},
            'paragraphs': [{'id': 'p1', 'text': 'Kestrel Werke builds industrial systems for decades.'}],
            'email_body': (
                'I saw your opening for the Data Engineer role and would love to apply, '
                'as building reliable data pipelines is the part of engineering I enjoy most.\n\n'
                'I have attached my CV and cover letter and would be glad to connect.'
            ),
        }
        subject, body = auto_apply.compose_application_email_content(
            job_title='Data Engineer', language='en', letter_body=en_letter,
            applicant_name='Ada Müller',
        )
        self.assertEqual(subject, 'Application: Data Engineer – Ada Müller')
        self.assertIn('Dear Hiring Team,', body)
        self.assertIn('Data Engineer role', body)
        self.assertIn('I have attached my CV and cover letter', body)
        self.assertNotIn('Kestrel Werke builds industrial systems', body)
        self.assertNotIn('Please find my CV and cover letter attached.', body)
        self.assertTrue(body.endswith('Kind regards,\nAda Müller\n'))

        fallback_letter = {**_letter_doc('de'), 'paragraphs': [{'id': 'p1', 'text': 'Firma XYZ baut seit zehn Jahren Shops.'}]}
        de_subject, de_body = auto_apply.compose_application_email_content(
            job_title='(Junior) Projektmanagerin (m/w/d)', language='de', letter_body=fallback_letter,
            applicant_name='Ada Müller',
        )
        self.assertEqual(de_subject, 'Bewerbung als Junior Projektmanagerin – Ada Müller')
        self.assertIn('für die Stelle als Junior Projektmanagerin', de_body)
        self.assertNotIn('(m/w/d)', de_body)
        self.assertIn('im Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen', de_body)
        self.assertNotIn('Firma XYZ baut seit zehn Jahren Shops.', de_body)
        self.assertTrue(de_body.endswith('Mit freundlichen Grüßen\nAda Müller\n'))

        area_subject, area_body = auto_apply.compose_application_email_content(
            job_title='Produktmanagement', language='de', letter_body=fallback_letter,
            applicant_name='Ada Müller',
        )
        self.assertEqual(area_subject, 'Bewerbung im Bereich Produktmanagement – Ada Müller')
        self.assertIn('für den Bereich Produktmanagement', area_body)

        en_fallback_subject, en_fallback_body = auto_apply.compose_application_email_content(
            job_title='Product Manager - Platform & Creative Products (all genders)', language='en',
            letter_body=_letter_doc('en'), applicant_name='Ada Müller',
        )
        self.assertEqual(
            en_fallback_subject,
            'Application: Product Manager, Platform & Creative Products – Ada Müller',
        )
        self.assertIn('Product Manager, Platform & Creative Products role', en_fallback_body)
        self.assertNotIn('(all genders)', en_fallback_body)
        self.assertIn('My CV and cover letter are attached.', en_fallback_body)
        self.assertTrue(en_fallback_body.endswith('Kind regards,\nAda Müller\n'))

        long_subject, _ = auto_apply.compose_application_email_content(
            job_title='Senior ' + ('Platform ' * 30) + 'Engineer', language='en',
            letter_body=_letter_doc('en'), applicant_name='Ada Müller',
            job_description='Please quote Reference number 2026-ENG-99 in your application.',
        )
        self.assertLessEqual(len(long_subject), 200)
        self.assertTrue(long_subject.endswith('(Ref. 2026-ENG-99) – Ada Müller'))

        cv_name = document_filename('cv', 'de', 'Ada', 'Kestrel Möbelwerke GmbH')
        letter_name = document_filename('letter', 'en', 'Ada', 'Kestrel Möbelwerke GmbH')
        self.assertEqual(cv_name, 'Lebenslauf_Kestrel_Möbelwerke_Ada.pdf')
        self.assertEqual(letter_name, 'Cover_Letter_Kestrel_Möbelwerke_Ada.pdf')

        inline_cd = content_disposition(cv_name, download=False)
        self.assertTrue(inline_cd.startswith('inline; filename="Lebenslauf_Kestrel_M_belwerke_Ada.pdf"; filename*=UTF-8\'\''))
        self.assertIn('M%C3%B6belwerke_Ada.pdf', inline_cd)
        attach_cd = content_disposition('CV - "Bad"\r\nName', download=True)
        self.assertNotIn('\r', attach_cd)
        self.assertNotIn('\n', attach_cd)
        self.assertTrue(attach_cd.startswith('attachment; filename="'))

        msg = auto_apply.build_application_email(
            from_address=APPLY_FROM, to_address='jobs@kestrel-werke.de', job_title='Data Engineer',
            language='en', letter_body=en_letter, applicant_name='Ada Müller',
            files={'cv': (cv_name, b'%PDF-1'), 'cover_letter': (letter_name, b'%PDF-2')},
            message_id='<m2@fictional-mailbox.invalid>',
        )
        snap = auto_apply._email_snapshot(msg, {'cv': cv_name, 'letter': letter_name})
        self.assertEqual(snap['subject'], subject)
        self.assertEqual(snap['body'], body)
        self.assertEqual(snap['attachments'], {'cv': cv_name, 'letter': letter_name})
        self.assertNotIn(APPLY_FROM, str(snap))


class PreparationRenderRetryTests(unittest.TestCase):
    def setUp(self):
        self.profile = UserProfile(id=1, cv=ProfileCV(variants={'de': {'document': _cv_doc()}}))
        self.job = Job(id=2, description='Wir suchen dich für unser Team.')
        self.row = AutoApplication(state='preparing', channel='email', attempts=0, log=[])
        self.docs = {
            kind: ApplicationDocument(kind=kind, version=1, revision=f'rev-{kind}', language='de',
                                      body=body, origin='ai', stale_inputs=False, input_digest='current')
            for kind, body in (('cv', _cv_doc()), ('letter', _letter_doc()))
        }
        self.stored = {}
        self.session = Mock()
        self.session.get.side_effect = lambda model, key, **_kw: self.stored.get((model, key))
        latest = patch.object(documents, 'latest', side_effect=lambda _s, _p, _j, kind: self.docs[kind])
        latest.start()
        self.addCleanup(latest.stop)
        digest = patch.object(auto_apply, '_documents_fresh_digest', return_value='current')
        digest.start()
        self.addCleanup(digest.stop)
        self.keys = {
            kind: (1, 2, kind, 1, documents.render_key(self.session, 1, kind, doc.body))
            for kind, doc in self.docs.items()
        }
        self.task = ApplicationRenderTask(state='failed', attempts=3, error_code='timeout')
        self.stored[ApplicationRenderTask, self.keys['cv']] = self.task
        self._cache_pdf('letter')

    def _cache_pdf(self, kind):
        self.stored[ApplicationDocumentRender, self.keys[kind]] = ApplicationDocumentRender(
            version=1, template=self.keys[kind][-1], checks=[
                {'code': code, 'status': 'passed'} for code in (
                    'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')])

    def test_completed_pdf_retry_is_checked_without_email_backoff(self):
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertEqual((self.row.state, self.row.attempts, self.task.state), ('preparing', 1, 'queued'))
        self.assertIsNotNone(self.row.next_attempt_at)
        self.assertGreater(self.row.next_attempt_at, utcnow())
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertEqual(self.row.attempts, 1)
        self._cache_pdf('cv')
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertEqual(self.row.state, 'ready')
        self.assertIsNone(self.row.reason)
        self.assertEqual(self.row.documents['cv']['version'], 1)

    def test_failed_pdf_retry_keeps_backoff_before_consuming_another_attempt(self):
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        retry_at = self.row.next_attempt_at
        self.task.state = 'failed'
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertEqual((self.row.attempts, self.task.state), (1, 'failed'))
        self.assertEqual(self.row.next_attempt_at, retry_at)

    def test_pdf_failure_keeps_the_renderer_error_code(self):
        self.task.error_code = 'render_verification_failed'
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertIn('render_verification_failed', self.row.reason)
        self.assertIn('readability', self.row.reason)
        self.assertIn('render_verification_failed', self.row.log[-1]['text'])

    def test_exhausted_pdf_retries_still_stop_before_sending(self):
        self.row.attempts = 2
        auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertEqual((self.row.state, self.row.attempts, self.task.state), ('failed', 3, 'failed'))
        self.assertIsNone(self.row.next_attempt_at)
        self.assertFalse(self.row.documents)


class ApplicationQualityGateTests(unittest.TestCase):
    def setUp(self):
        self.profile = UserProfile(id=1, cv=ProfileCV(variants={'de': {'document': _cv_doc('de')},
                                                                'en': {'document': _cv_doc('en')}}))
        self.job = Job(id=2, title='Produktmanager', description='Wir suchen dich für unser Team.')
        self.row = AutoApplication(state='preparing', channel='email', attempts=0, log=[])
        self.docs = {
            kind: ApplicationDocument(kind=kind, version=1, revision=f'rev-{kind}', language='de',
                                      body=body, findings=[], origin='ai', stale_inputs=False, input_digest='current')
            for kind, body in (('cv', _cv_doc('de')), ('letter', _letter_doc('de')))
        }
        self.stored: dict[tuple[Any, Any], Any] = {}
        self.session = Mock()
        self.session.get.side_effect = lambda model, key, **_kw: self.stored.get((model, key))
        latest = patch.object(documents, 'latest', side_effect=lambda _s, _p, _j, kind: self.docs[kind])
        latest.start()
        self.addCleanup(latest.stop)
        digest = patch.object(auto_apply, '_documents_fresh_digest', return_value='current')
        digest.start()
        self.addCleanup(digest.stop)
        self.keys = {
            kind: (1, 2, kind, 1, documents.render_key(self.session, 1, kind, doc.body))
            for kind, doc in self.docs.items()
        }
        self._cache_pdf('cv')
        self._cache_pdf('letter')

    def _cache_pdf(self, kind: str, *, pages: int = 1, extra_checks: list[dict] | None = None):
        checks = [{'code': code, 'status': 'passed'} for code in (
            'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')]
        if extra_checks:
            checks.extend(extra_checks)
        self.stored[ApplicationDocumentRender, self.keys[kind]] = ApplicationDocumentRender(
            version=1, pages=pages, template=self.keys[kind][-1], checks=checks)

    def _set_prepare_task(self, record: dict):
        from hiring_scraper.app.models import ApplicationPreparationTask
        self.stored[ApplicationPreparationTask, (1, 2)] = ApplicationPreparationTask(
            profile_id=1, job_id=2, state=record['state'], record=record)

    def test_active_prepare_task_waits_for_review_instead_of_sending_v1(self):
        self._set_prepare_task({
            'id': 'task-review', 'kind': 'prepare', 'state': 'running', 'stage': 'review',
            'request': {'job_id': 2, 'language': 'de', 'mode': 'full'},
        })
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'preparing')

    def test_partial_prepare_task_blocks_sending_v1_and_retries_prepare(self):
        self._set_prepare_task({
            'id': 'task-partial', 'kind': 'prepare', 'state': 'partial', 'stage': 'failed',
            'request': {'job_id': 2, 'language': 'de', 'mode': 'full'},
        })
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'preparing')
        self.assertEqual(self.row.attempts, 1)
        self.assertIn('review failed', self.row.reason or '')
        with patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.codex_runtime.subscription_usage', return_value={'allowed': True}):
            spec = auto_apply.advance_documents(self.session, self.profile, self.job, self.row)
        self.assertIsNotNone(spec)
        self.assertEqual(spec['language'], 'de')
        self.assertEqual(self.row.state, 'preparing')

    def test_fallback_prepare_task_routes_to_needs_manual(self):
        self._set_prepare_task({
            'id': 'task-fallback', 'kind': 'prepare', 'state': 'completed', 'stage': 'completed',
            'request': {'job_id': 2, 'language': 'de', 'mode': 'full'},
            'result': {'input_digest': 'current', 'stage_states': {'cv': 'fallback', 'letter': 'completed', 'review': 'completed'}},
        })
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'needs_manual')
        self.assertIn('fell back to an unverified draft', self.row.reason or '')

    def test_high_severity_findings_and_strict_pdf_checks_route_to_needs_manual(self):
        from hiring_scraper.app import application_pdf

        self.docs['letter'].findings = [{'id': 'f1', 'severity': 'high', 'code': 'unsupported_term', 'message': 'Unverified'}]
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'needs_manual')
        self.assertIn('high-severity', self.row.reason or '')

        self.docs['letter'].findings = []
        self.row.state, self.row.reason = 'preparing', None
        self._cache_pdf('cv', pages=3, extra_checks=[{'code': 'page_count', 'status': 'warning', 'detail': '3 page(s); limit 2.'}])
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'needs_manual')
        self.assertIn('3 pages (limit 2)', self.row.reason or '')

        self.row.state, self.row.reason = 'preparing', None
        self._cache_pdf('cv', pages=2, extra_checks=[{'code': 'entry_pagination', 'status': 'failed', 'detail': '1 entry split.'}])
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'needs_manual')
        self.assertIn('entry_pagination', self.row.reason or '')

        advisory_checks = [
            *[{'code': code, 'status': 'passed'} for code in (
                'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present',
                'page_count', 'reading_order', 'entry_pagination', 'pdfium_control_chars')],
            {'code': 'pdfium_word_boundaries', 'status': 'failed', 'detail': '1 merged token.'},
        ]
        self.assertTrue(application_pdf.auto_apply_verified('cv', 2, advisory_checks))

    def test_missing_base_cv_language_routes_to_needs_manual_instead_of_falling_back(self):
        english_only_profile = UserProfile(id=1, cv=ProfileCV(variants={'en': {'document': _cv_doc('en')}}))
        german_job = Job(id=3, title='Produktmanager',
                         description='Wir suchen Verstärkung. Bitte senden Sie Ihre Bewerbung auf Deutsch.')
        row = AutoApplication(state='preparing', channel='email', attempts=0, log=[])
        self.assertEqual(auto_apply._language(english_only_profile, german_job), 'de')
        self.assertIsNone(auto_apply.advance_documents(self.session, english_only_profile, german_job, row))
        self.assertEqual(row.state, 'needs_manual')
        self.assertIn('No confirmed base CV in DE', row.reason or '')

    def test_single_pdf_email_instruction_routes_to_needs_manual(self):
        self.job.description = 'Wir suchen dich. Bitte senden Sie Ihre Bewerbungsunterlagen in einer PDF-Datei an jobs@kestrel-werke.de.'
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'needs_manual')
        self.assertIn('single combined PDF', self.row.reason or '')

    def test_email_composition_includes_reference_code_closing_and_display_name(self):
        letter = {
            **_letter_doc('de'),
            'email_body': (
                'Ihre Ausschreibung für die Rolle als Produktmanager spricht mich sehr an.\n\n'
                'Meinen Lebenslauf und mein Anschreiben finden Sie im Anhang; '
                'über ein persönliches Gespräch freue ich mich sehr.'
            ),
        }
        desc = 'Bitte senden Sie Ihre Bewerbung unter Angabe der Kennziffer 2026-PM-42 an jobs@kestrel-werke.de.'
        subject, body = auto_apply.compose_application_email_content(
            job_title='Produktmanager', language='de', letter_body=letter,
            applicant_name='Ada Example', job_description=desc,
        )
        self.assertEqual(subject, 'Bewerbung als Produktmanager (Kennziffer 2026-PM-42) – Ada Example')
        self.assertIn('Rolle als Produktmanager spricht mich sehr an.', body)
        self.assertIn('über ein persönliches Gespräch freue ich mich sehr.', body)
        self.assertTrue(body.endswith('Mit freundlichen Grüßen\nAda Example\n'))
        msg = auto_apply.build_application_email(
            from_address=APPLY_FROM, to_address='jobs@kestrel-werke.de', job_title='Produktmanager',
            language='de', letter_body=letter, applicant_name='Ada Example',
            files={'cv': ('Lebenslauf.pdf', b'%PDF-1'), 'cover_letter': ('Anschreiben.pdf', b'%PDF-2')},
            message_id='<m-ref@fictional-mailbox.invalid>', job_description=desc,
        )
        self.assertIn('Ada Example', msg['From'])
        self.assertIn(APPLY_FROM, msg['From'])
        self.assertIsNone(auto_apply._extract_posting_reference('Bitte unter Angabe der Kennziffer bewerben.'))

    def test_form_context_includes_job_description_tailored_cv_and_clean_letter_body(self):
        from hiring_scraper.app import apply_sessions

        letter_text = apply_sessions._letter_text(_letter_doc('de'))
        self.assertIn('Mit großem Interesse bewerbe ich mich auf die Stelle.', letter_text)
        self.assertNotIn('Sehr geehrte Damen und Herren,', letter_text)
        self.assertNotIn('Mit freundlichen Grüßen', letter_text)

        cv_text = apply_sessions._cv_text(_cv_doc('de'))
        self.assertIn('Product Manager', cv_text)

        self.profile.preferences = {'application_details': {'first_name': 'Ada', 'email': 'ada@fictional-mailbox.invalid'}}
        ctx = apply_sessions._context(self.profile, self.job, letter_text, cv_text=cv_text, language='de')
        self.assertEqual(ctx['job']['description'], self.job.description)
        self.assertIn('Product Manager', ctx['tailored_cv_text'])
        self.assertEqual(ctx['cover_letter_text'], letter_text)

    def test_autonomous_prompt_preserves_answer_quality_rules_and_audit_summary(self):
        from hiring_scraper.app import auto_apply_browser

        self.assertIn('tailored_cv_text', auto_apply_browser.AUTONOMOUS_PROMPT)
        self.assertIn('2–3 focused sentences', auto_apply_browser.AUTONOMOUS_PROMPT)
        self.assertIn('Do not use semicolons', auto_apply_browser.AUTONOMOUS_PROMPT)
        self.assertIn('never paste address blocks, salutations', auto_apply_browser.AUTONOMOUS_PROMPT)

        session = auto_apply_browser.AutonomousApplySession(
            authorise=lambda: None, profile_id=1, job_id=2, url='https://example.org/apply', title='PM',
            context={}, files={'cv': ('Lebenslauf.pdf', b'%PDF-1')}, autostart=False,
        )
        fixture_val = f'fixture-acct-value-{101}'
        session._passwords.add(fixture_val)
        session._uploaded_documents.add('cv')
        session.confirmation = 'Bewerbung eingegangen'
        session.log('fill', f'Motivation: Excited about PM role; token {fixture_val}')
        audit = session.audit_summary()
        self.assertEqual(audit['uploaded_documents'], ['cv'])
        self.assertEqual(audit['confirmation'], 'Bewerbung eingegangen')
        self.assertEqual(len(audit['actions']), 1)
        self.assertNotIn(fixture_val, str(audit))
        self.assertIn('[password]', audit['actions'][0]['text'])

    def test_match_requires_verification_helper(self):
        self.assertFalse(auto_apply._match_requires_verification({}))
        self.assertTrue(auto_apply._match_requires_verification({'language_review': True}))
        self.assertTrue(auto_apply._match_requires_verification({
            'prerequisite_conditions': [{'gate': 'eligibility', 'status': 'unknown'}],
        }))
        self.assertFalse(auto_apply._match_requires_verification({
            'prerequisite_conditions': [{'gate': 'qualification', 'status': 'unknown'}],
        }))

    def test_failed_revise_task_does_not_delay_prepared_documents(self):
        self._set_prepare_task({
            'id': 'task-revise-failed', 'kind': 'revise', 'state': 'failed', 'stage': 'failed',
            'request': {'job_id': 2, 'document': 'cv', 'unit_id': 'u1'},
        })
        self.assertIsNotNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'ready')
        self.assertEqual(self.row.attempts, 0)

    def test_resumed_letter_checkpoint_preserves_fallback_provenance(self):
        self._set_prepare_task({
            'id': 'task-resumed-fb', 'kind': 'prepare', 'state': 'completed', 'stage': 'completed',
            'request': {'job_id': 2, 'language': 'de', 'mode': 'full'},
            'result': {'input_digest': 'current', 'stage_states': {'cv': 'resumed', 'letter': 'resumed', 'review': 'completed'}},
            'checkpoints': {'letter:current': {'fallback': True, 'attempts': 3, 'seconds': 12.0}},
        })
        self.assertIsNone(auto_apply.verified_documents(self.session, self.profile, self.job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, self.row))
        self.assertEqual(self.row.state, 'needs_manual')
        self.assertIn('fell back to an unverified draft', self.row.reason or '')

    def test_ambiguous_reference_codes_and_unknown_language_are_not_guessed(self):
        self.assertIsNone(auto_apply._extract_posting_reference(
            'Kennziffer 2026-A1 oder alternativ Kennziffer 2026-B2 angeben.'
        ))
        self.assertEqual(
            auto_apply._extract_posting_reference('Kennziffer 2026-A1 (Ref.-Nr. 2026-A1)'),
            '2026-A1',
        )
        sparse_job = Job(id=9, title='PM', description='Python SQL Docker Kubernetes')
        row = AutoApplication(state='preparing', channel='email', attempts=0, log=[])
        self.assertIsNone(auto_apply._language(self.profile, sparse_job))
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, sparse_job, row))
        self.assertEqual(row.state, 'needs_manual')
        self.assertIn('posting language', row.reason or '')

    def test_pinned_document_meta_ignores_extra_snapshot_and_audit_keys(self):
        base_meta = auto_apply.verified_documents(self.session, self.profile, self.job)
        self.assertIsNotNone(base_meta)
        enriched = {
            **base_meta,
            'email_snapshot': {'subject': 'S', 'body': 'B', 'attachments': {}},
            'form_audit': {'uploaded_documents': ['cv'], 'confirmation': 'ok', 'actions': []},
            'approval': {'approved_at': '2026-10-10T10:00:00Z', 'documents': base_meta},
        }
        self.assertEqual(auto_apply._pinned_document_meta(enriched), base_meta)

    def test_require_approval_holds_live_rows_and_allows_user_edits_only_in_approval_mode(self):
        settings = AutoApplySettings(id=1, enabled=True, mode='live', require_approval=True, form_automation=True)
        self.stored[AutoApplySettings, 1] = settings
        live_row = AutoApplication(state='preparing', channel='email', mode='live', attempts=0, log=[])
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, live_row))
        self.assertEqual(live_row.state, 'awaiting_approval')

        self.docs['letter'].origin = 'user'
        live_row2 = AutoApplication(state='preparing', channel='email', mode='live', attempts=0, log=[])
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, live_row2))
        self.assertEqual(live_row2.state, 'awaiting_approval')

        settings.require_approval = False
        live_row3 = AutoApplication(state='preparing', channel='email', mode='live', attempts=0, log=[])
        self.assertIsNone(auto_apply.advance_documents(self.session, self.profile, self.job, live_row3))
        self.assertEqual(live_row3.state, 'needs_manual')
        self.assertIn('edited by hand', live_row3.reason or '')

    def test_browser_upload_field_classification_and_sensitive_audit_redaction(self):
        from hiring_scraper.app import auto_apply_browser

        self.assertFalse(auto_apply_browser._field_requires_cv_upload(
            {'type': 'file', 'label': 'Optional photo', 'required': False}
        ))
        self.assertFalse(auto_apply_browser._field_requires_cv_upload(
            {'type': 'file', 'label': 'Portfolio upload', 'required': False}
        ))
        self.assertTrue(auto_apply_browser._field_requires_cv_upload(
            {'type': 'file', 'label': 'Lebenslauf (PDF)', 'required': False}
        ))
        self.assertTrue(auto_apply_browser._field_requires_cv_upload(
            {'type': 'file', 'label': 'Upload attachment', 'required': True}
        ))

        session = auto_apply_browser.AutonomousApplySession(
            authorise=lambda: None, profile_id=1, job_id=2, url='https://example.org/apply', title='PM',
            context={}, files={}, autostart=False,
        )
        session.log('fill', 'Salary expectation: 85000 EUR')
        session.log('fill', 'Phone number: +49 170 9999999')
        session.log('upload', 'CV: Lebenslauf - Ada.pdf')
        audit = session.audit_summary()
        texts = [item['text'] for item in audit['actions']]
        self.assertIn('Salary expectation: [redacted]', texts)
        self.assertIn('Phone number: [redacted]', texts)
        self.assertIn('CV: Lebenslauf - Ada.pdf', texts)
        self.assertNotIn('85000', str(audit))
        self.assertNotIn('9999999', str(audit))

    def test_sender_lane_runs_async_without_blocking_coordinator(self):
        import threading

        started = threading.Event()
        release = threading.Event()

        def fake_send(**_kwargs):
            started.set()
            release.wait(2.0)
            return 'sent'

        lane = auto_apply_worker._SenderLane(send_pause_seconds=60)
        with patch.object(auto_apply, 'send_next_ready_once', side_effect=fake_send):
            self.assertTrue(lane.maybe_start())
            self.assertTrue(started.wait(2.0))
            self.assertTrue(lane.is_running())
            self.assertFalse(lane.maybe_start())
            release.set()
            lane.join(timeout=2.0)
        self.assertFalse(lane.is_running())
        self.assertGreater(lane.next_send_at, 0.0)

    def test_analysis_gate_feedback_query_excludes_untouched_automated_application(self):
        from hiring_scraper.app import analysis_gate

        captured = []

        class CaptureSession:
            def execute(self, stmt):
                compiled = stmt.compile()
                captured.append((str(compiled), dict(compiled.params)))
                return []

        analysis_gate.load_feedback_centroids(CaptureSession(), profile_ids=[1])
        self.assertEqual(len(captured), 1)
        sql, params = captured[0]
        self.assertIn('auto_created IS true', sql)
        self.assertIn('automated_application', params.values())
        self.assertLess(sql.index('auto_created IS true'), sql.index('anon_1.rank <='))


class CompanyCooldownUnitTests(unittest.TestCase):
    def test_journey_company_cooldown_15_day_boundaries(self):
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        other_job = Job(id=50, title='Backend Engineer')

        waiting_recent = JobApplication(
            profile_id=1, job_id=50, status='waiting_for_reply',
            created_at=now - timedelta(days=14, hours=23, minutes=59),
            updated_at=now - timedelta(days=14, hours=23, minutes=59),
            job=other_job,
        )
        block = auto_apply._journey_app_company_block(waiting_recent, None, now)
        self.assertIsNotNone(block)
        self.assertEqual(block.reason, 'company_active_radius')
        formatted = auto_apply._format_company_block(block, 'Orbit Werke', now)
        self.assertEqual(formatted['days_remaining'], 1)
        self.assertIn('15-day company limit', formatted['message'])

        waiting_old = JobApplication(
            profile_id=1, job_id=50, status='waiting_for_reply',
            created_at=now - timedelta(days=15),
            updated_at=now - timedelta(days=15),
            job=other_job,
        )
        self.assertIsNone(auto_apply._journey_app_company_block(waiting_old, None, now))

        rejected_recent = JobApplication(
            profile_id=1, job_id=50, status='rejected',
            created_at=now - timedelta(days=5),
            updated_at=now - timedelta(days=2),
            job=other_job,
        )
        block_rej = auto_apply._journey_app_company_block(rejected_recent, now - timedelta(days=5), now)
        self.assertIsNotNone(block_rej)
        self.assertEqual(block_rej.reason, 'company_cooldown')
        self.assertEqual(auto_apply._format_company_block(block_rej, 'Orbit Werke', now)['days_remaining'], 10)

        self.assertIsNone(auto_apply._journey_app_company_block(rejected_recent, now - timedelta(days=15), now))

        closed_unapplied = JobApplication(
            profile_id=1, job_id=50, status='closed', previous_status='open',
            created_at=now - timedelta(days=2), updated_at=now - timedelta(days=2), job=other_job,
        )
        self.assertIsNone(auto_apply._journey_app_company_block(closed_unapplied, None, now))
        closed_applied = JobApplication(
            profile_id=1, job_id=50, status='closed', previous_status='waiting_for_reply',
            created_at=now - timedelta(days=3), updated_at=now - timedelta(days=1), job=other_job,
        )
        self.assertEqual(
            auto_apply._journey_app_company_block(closed_applied, now - timedelta(days=3), now).reason,
            'company_cooldown',
        )

        interview_old = JobApplication(
            profile_id=1, job_id=50, status='interview',
            created_at=now - timedelta(days=30), updated_at=now - timedelta(days=30), job=other_job,
        )
        self.assertEqual(auto_apply._journey_app_company_block(interview_old, None, now).reason, 'company_active_radius')

        draft_app = JobApplication(
            profile_id=1, job_id=50, status='open',
            created_at=now - timedelta(days=1), updated_at=now - timedelta(days=1), job=other_job,
        )
        self.assertEqual(
            auto_apply._journey_app_company_block(draft_app, None, now, include_drafts=True).reason,
            'company_active_radius',
        )
        self.assertIsNone(auto_apply._journey_app_company_block(draft_app, None, now, include_drafts=False))

    def test_sheet_and_ledger_company_cooldown_boundaries(self):
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        today = now.date()

        sheet_recent = ExternalApplication(
            row_key='s1', title='Ops', company='Orbit Werke', company_keys=['orbit werke'],
            status='applied', event_date=today - timedelta(days=14), first_seen_at=now,
        )
        self.assertEqual(auto_apply._sheet_row_company_block(sheet_recent, now).reason, 'company_active_sheet')
        sheet_old = ExternalApplication(
            row_key='s2', title='Ops', company='Orbit Werke', company_keys=['orbit werke'],
            status='applied', event_date=today - timedelta(days=15), first_seen_at=now,
        )
        self.assertIsNone(auto_apply._sheet_row_company_block(sheet_old, now))

        sheet_rej_recent = ExternalApplication(
            row_key='s3', title='Ops', company='Orbit Werke', company_keys=['orbit werke'],
            status='rejected', event_date=today - timedelta(days=6), first_seen_at=now,
        )
        self.assertEqual(auto_apply._sheet_row_company_block(sheet_rej_recent, now).reason, 'company_cooldown')
        sheet_rej_old = ExternalApplication(
            row_key='s4', title='Ops', company='Orbit Werke', company_keys=['orbit werke'],
            status='rejected', event_date=today - timedelta(days=15), first_seen_at=now,
        )
        self.assertIsNone(auto_apply._sheet_row_company_block(sheet_rej_old, now))
        sheet_rej_nodate = ExternalApplication(
            row_key='s5', title='Ops', company='Orbit Werke', company_keys=['orbit werke'],
            status='rejected', event_date=None, first_seen_at=now,
        )
        self.assertIsNone(auto_apply._sheet_row_company_block(sheet_rej_nodate, now))

        sent_recent = AutoApplication(
            profile_id=1, job_id=60, vacancy_key='job:60', company_keys=['orbit werke'],
            channel='email', target='jobs@orbit-werke.de', mode='live', state='sent',
            send_attempted=True, sent_at=now - timedelta(days=14),
        )
        self.assertEqual(auto_apply._ledger_row_company_block(sent_recent, 'live', now).reason, 'company_cooldown')
        sent_old = AutoApplication(
            profile_id=1, job_id=60, vacancy_key='job:60', company_keys=['orbit werke'],
            channel='email', target='jobs@orbit-werke.de', mode='live', state='sent',
            send_attempted=True, sent_at=now - timedelta(days=15),
        )
        self.assertIsNone(auto_apply._ledger_row_company_block(sent_old, 'live', now))
        uncertain = AutoApplication(
            profile_id=1, job_id=60, vacancy_key='job:60', company_keys=['orbit werke'],
            channel='email', target='jobs@orbit-werke.de', mode='live', state='uncertain',
            send_attempted=True, sent_at=now - timedelta(days=30),
        )
        self.assertEqual(auto_apply._ledger_row_company_block(uncertain, 'live', now).reason, 'company_active_ledger')

        early = auto_apply._CompanyBlock('company_cooldown', 'journey', allow_after=now + timedelta(days=3))
        late = auto_apply._CompanyBlock('company_cooldown', 'sheet', allow_after=now + timedelta(days=12))
        active = auto_apply._CompanyBlock('company_active_radius', 'journey', allow_after=None)
        self.assertEqual(auto_apply._pick_stronger_block(early, late), late)
        self.assertEqual(auto_apply._pick_stronger_block(late, active), active)

    def test_interactive_apply_session_enforces_company_limit(self):
        from fastapi import HTTPException
        from hiring_scraper.app import apply_sessions

        fake_job = Job(id=42, title='Product Owner', url='https://orbit-werke.de/jobs/42')
        fake_limit = {
            'blocked': True, 'reason': 'company_cooldown', 'same_job': False,
            'company_name': 'Orbit Werke', 'source': 'journey', 'recent_job_id': 10,
            'recent_job_title': 'Data Analyst', 'applied_at': '2026-12-10T10:00:00+00:00',
            'allow_after': '2026-12-25T10:00:00+00:00', 'cooldown_days': 15, 'days_remaining': 9,
            'message': 'You already applied to Orbit Werke (Data Analyst) on 2026-12-10.',
        }
        with (
            patch('hiring_scraper.app.apply_sessions.require_profile', return_value=UserProfile(id=1, name='Ada')),
            patch('hiring_scraper.app.apply_session.find', return_value=None),
            patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}),
            patch.object(auto_apply, '_load_job', return_value=fake_job),
            patch.object(auto_apply, 'company_application_limit', return_value=fake_limit),
        ):
            with self.assertRaises(HTTPException) as ctx:
                apply_sessions.start_session(1, apply_sessions.StartRequest(job_id=42), session=object())
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn('Orbit Werke', str(ctx.exception.detail))

            payload = apply_sessions.current_session(1, 42, session=object())
            self.assertIsNone(payload['session'])
            self.assertEqual(payload['company_limit'], fake_limit)

    def test_fallback_application_email_selection_and_guards(self):
        posting_url = 'https://karriere.orbit-werke.de/jobs/1'
        contact_job = _job('Fragen zur Stelle? Kontakt: m.wagner@orbit-werke.de', url=posting_url)
        self.assertIsNone(auto_apply.fallback_application_email(contact_job))
        self.assertEqual(auto_apply.suggest_application_email(contact_job), 'm.wagner@orbit-werke.de')

        multi_job = _job('Presse: presse@orbit-werke.de. Karriere: karriere@orbit-werke.de.', url=posting_url)
        self.assertEqual(auto_apply.fallback_application_email(multi_job), 'karriere@orbit-werke.de')

        ambig_job = _job('Kontakt A: alice@orbit-werke.de. Kontakt B: bob@orbit-werke.de.')
        self.assertIsNone(auto_apply.fallback_application_email(ambig_job))
        self.assertIsNone(auto_apply.suggest_application_email(ambig_job))

        no_desc_email = _job('Bitte nutzen Sie unser Karriereportal.', url=posting_url)
        self.assertEqual(
            auto_apply.fallback_application_email(
                no_desc_email,
                browser_texts=['bewerbung@orbit-werke.de'],
            ),
            'bewerbung@orbit-werke.de',
        )

        forbidden = _job('Bitte senden Sie keine Bewerbungen per E-Mail. Kontakt: hr@orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(forbidden))

        own_job = _job('Kontakt: ada@fictional-mailbox.invalid')
        self.assertIsNone(auto_apply.fallback_application_email(
            own_job, own=frozenset({'ada@fictional-mailbox.invalid'}),
        ))
        self.assertIsNone(auto_apply.suggest_application_email(
            own_job, own=frozenset({'ada@fictional-mailbox.invalid'}),
        ))
        privacy_job = _job('Datenschutz: datenschutz@orbit-werke.de, noreply@orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(privacy_job))
        self.assertIsNone(auto_apply.suggest_application_email(privacy_job))


class SendWindowUnitTests(unittest.TestCase):
    def test_berlin_window_boundaries_and_dst_transitions(self):
        env = {'RADIUS_AUTO_APPLY_TIMEZONE': '', 'TZ': ''}
        with patch.dict(os.environ, env):
            self.assertEqual(auto_apply.send_window_timezone()[0], 'Europe/Berlin')

            before_open_cet = datetime(2026, 12, 15, 5, 59, 59, tzinfo=timezone.utc)
            at_open_cet = datetime(2026, 12, 15, 6, 0, 0, tzinfo=timezone.utc)
            before_close_cet = datetime(2026, 12, 15, 20, 59, 59, tzinfo=timezone.utc)
            at_close_cet = datetime(2026, 12, 15, 21, 0, 0, tzinfo=timezone.utc)
            after_midnight_cet = datetime(2026, 12, 15, 23, 30, 0, tzinfo=timezone.utc)

            self.assertFalse(auto_apply.within_send_window(before_open_cet))
            self.assertEqual(auto_apply.next_send_window_start(before_open_cet), at_open_cet)
            self.assertTrue(auto_apply.within_send_window(at_open_cet))
            self.assertTrue(auto_apply.within_send_window(before_close_cet))
            self.assertFalse(auto_apply.within_send_window(at_close_cet))
            self.assertEqual(
                auto_apply.next_send_window_start(at_close_cet),
                datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc),
            )
            self.assertFalse(auto_apply.within_send_window(after_midnight_cet))
            self.assertEqual(
                auto_apply.next_send_window_start(after_midnight_cet),
                datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc),
            )

            before_open_cest = datetime(2026, 7, 15, 4, 59, 59, tzinfo=timezone.utc)
            at_open_cest = datetime(2026, 7, 15, 5, 0, 0, tzinfo=timezone.utc)
            before_close_cest = datetime(2026, 7, 15, 19, 59, 59, tzinfo=timezone.utc)
            at_close_cest = datetime(2026, 7, 15, 20, 0, 0, tzinfo=timezone.utc)

            self.assertFalse(auto_apply.within_send_window(before_open_cest))
            self.assertEqual(auto_apply.next_send_window_start(before_open_cest), at_open_cest)
            self.assertTrue(auto_apply.within_send_window(at_open_cest))
            self.assertTrue(auto_apply.within_send_window(before_close_cest))
            self.assertFalse(auto_apply.within_send_window(at_close_cest))
            self.assertEqual(
                auto_apply.next_send_window_start(at_close_cest),
                datetime(2026, 7, 16, 5, 0, 0, tzinfo=timezone.utc),
            )

            spring_eve = datetime(2026, 3, 28, 21, 0, 0, tzinfo=timezone.utc)
            self.assertEqual(
                auto_apply.next_send_window_start(spring_eve),
                datetime(2026, 3, 29, 5, 0, 0, tzinfo=timezone.utc),
            )
            fall_eve = datetime(2026, 10, 24, 20, 0, 0, tzinfo=timezone.utc)
            self.assertEqual(
                auto_apply.next_send_window_start(fall_eve),
                datetime(2026, 10, 25, 6, 0, 0, tzinfo=timezone.utc),
            )

    def test_timezone_precedence_and_invalid_fallback(self):
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_TIMEZONE': 'UTC', 'TZ': 'Europe/Berlin'}):
            self.assertEqual(auto_apply.send_window_timezone()[0], 'UTC')
            self.assertTrue(auto_apply.within_send_window(datetime(2026, 12, 15, 21, 30, tzinfo=timezone.utc)))
            self.assertFalse(auto_apply.within_send_window(datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc)))
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_TIMEZONE': '', 'TZ': ':UTC'}):
            self.assertEqual(auto_apply.send_window_timezone()[0], 'UTC')
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_TIMEZONE': 'Not/A_Zone', 'TZ': ''}):
            self.assertEqual(auto_apply.send_window_timezone()[0], 'Europe/Berlin')

    def test_send_window_status_json(self):
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_TIMEZONE': 'Europe/Berlin', 'TZ': ''}):
            open_status = auto_apply.send_window_status_json(datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc))
            self.assertEqual(open_status, {
                'start_hour': 7, 'end_hour': 22, 'timezone': 'Europe/Berlin', 'open': True, 'next_open_at': None,
            })
            closed_status = auto_apply.send_window_status_json(datetime(2026, 12, 15, 21, 15, tzinfo=timezone.utc))
            self.assertEqual(closed_status, {
                'start_hour': 7, 'end_hour': 22, 'timezone': 'Europe/Berlin', 'open': False,
                'next_open_at': '2026-12-16T06:00:00+00:00',
            })

    def test_live_send_gates_defer_outside_window_and_allow_dry_run(self):
        late_night = datetime(2026, 12, 15, 21, 5, 0, tzinfo=timezone.utc)
        next_open = datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc)
        settings = AutoApplySettings(enabled=True, mode='live', form_automation=True)

        class FakeSession:
            def __init__(self, row=None):
                self.row = row
                self.executed = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def connection(self, **_kwargs):
                return None

            def execute(self, stmt, *_args, **_kwargs):
                self.executed.append(stmt)
                return None

            def get(self, model, _pk):
                if model is AutoApplySettings:
                    return settings
                return None

            def scalar(self, _stmt):
                return self.row

            def rollback(self):
                return None

        class FakeFactory:
            def __init__(self, session):
                self.session = session

            def __call__(self):
                return self.session

            def begin(self):
                return self.session

        env = {**LIVE_ENV, 'RADIUS_AUTO_APPLY_TIMEZONE': 'Europe/Berlin', 'TZ': ''}
        with patch.dict(os.environ, env), patch.object(auto_apply, 'utcnow', return_value=late_night):
            email_row = AutoApplication(
                id=1, profile_id=1, job_id=1, vacancy_key='job:1', company_keys=[], channel='email',
                target='jobs@example.de', mode='live', state='ready', send_attempted=False, log=[],
            )
            outcome, profile, job = auto_apply._recheck_ready_row(FakeSession(), email_row, settings, late_night)
            self.assertEqual((outcome, profile, job), ('deferred', None, None))
            self.assertEqual((email_row.reason, email_row.next_attempt_at), ('outside_send_window', next_open))

            form_row = AutoApplication(
                id=2, profile_id=1, job_id=2, vacancy_key='job:2', company_keys=[], channel='form',
                target='https://example.de/apply', mode='live', state='ready', send_attempted=False, log=[],
            )
            outcome, profile, job = auto_apply._recheck_ready_row(FakeSession(), form_row, settings, late_night)
            self.assertEqual((outcome, profile, job), ('deferred', None, None))
            self.assertEqual((form_row.reason, form_row.next_attempt_at), ('outside_send_window', next_open))

            self.assertEqual(auto_apply._blocked_before_data(FakeFactory(FakeSession()), 1, 'tok'),
                             'outside_send_window')

            abort_row = AutoApplication(
                id=3, profile_id=1, job_id=3, vacancy_key='job:3', company_keys=[], channel='email',
                target='jobs@example.de', mode='live', state='sending', send_attempted=True,
                claim_token='tok', log=[],
            )
            abort_session = FakeSession(row=abort_row)
            self.assertEqual(
                auto_apply._send_failed_before_data(
                    FakeFactory(abort_session), 3, 'tok', auto_apply._AbortBeforeData('outside_send_window'),
                ),
                'deferred',
            )
            self.assertEqual(
                (abort_row.state, abort_row.send_attempted, abort_row.claim_token,
                 abort_row.reason, abort_row.next_attempt_at),
                ('ready', False, None, 'outside_send_window', next_open),
            )

            live_session = FakeSession(row=email_row)
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=FakeFactory(live_session)))

            settings.mode = 'dry_run'
            dry_row = AutoApplication(
                id=4, profile_id=1, job_id=4, vacancy_key='job:4', company_keys=[], channel='email',
                target='jobs@example.de', mode='dry_run', state='ready', send_attempted=False, log=[],
            )
            dry_session = FakeSession(row=dry_row)
            with patch.object(auto_apply, 'execute_email_application', return_value='dry_run_done') as exec_email:
                self.assertEqual(auto_apply.send_next_ready_once(session_factory=FakeFactory(dry_session)),
                                 'dry_run_done')
                exec_email.assert_called_once()


class AutoApplyPostgresTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        self.profile_id = self._make_profile()
        codex = patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': False})
        codex.start()
        self.addCleanup(codex.stop)
        self._send_window_patch = patch('hiring_scraper.app.auto_apply.within_send_window', return_value=True)
        self._send_window_patch.start()
        self.addCleanup(self._send_window_patch.stop)

    def _make_profile(self) -> int:
        with self.factory.begin() as session:
            profile = UserProfile(name='Ada Example', preferences={'application_details': {
                'first_name': 'Ada', 'last_name': 'Example', 'email': 'ada@fictional-mailbox.invalid',
                'phone': '+49 000 0000000'}})
            session.add(profile)
            session.flush()
            session.add(ProfileCV(
                profile_id=profile.id, filename='cv.tex', content_type='text/plain', size_bytes=2, data=b'cv',
                variants={'de': {'document': _cv_doc('de')}, 'en': {'document': _cv_doc('en')}},
                extracted_text='Product Manager',
            ))
            session.flush()
            profile.match_index_version = job_search._profile_index_version(profile)
            return profile.id

    def _add_job(self, slug: str, *, company: str | None = None, score: int | None = 75, email_to: str | None = None,
                 url: str | None = None, title: str = 'Produktmanager', profile_id: int | None = None,
                 description: str | None = None, full_posting: bool = True) -> int:
        if description is None:
            description = 'Wir suchen dich für unser Team.'
            if email_to:
                description += f' Bitte senden Sie Ihre Bewerbung an {email_to}.'
        if full_posting:
            description = _full_posting(description)
        with self.factory.begin() as session:
            company_row = Company(source='test', source_id=slug, name=company or f'{slug.title()} Werke')
            session.add(company_row)
            session.flush()
            feed = JobFeed(company_id=company_row.id, provider='html_jobs', status='parsed', enabled=True,
                           feed_url=f'https://careers.kestrel-werke.de/{slug}')
            session.add(feed)
            session.flush()
            job = Job(feed_id=feed.id, employer_company_id=company_row.id, external_id=slug, title=title,
                      url=url or f'https://careers.kestrel-werke.de/{slug}', description=description,
                      raw_metadata={}, is_active=True)
            session.add(job)
            session.flush()
            sheet_matching.refresh_jobs(session, [job])
            if score is not None:
                session.add(ProfileJobMatch(profile_id=profile_id or self.profile_id, job_id=job.id, match_score=score,
                                            match_tier='possible', match_uncertain=False,
                                            score_version=current_score_version()))
            return job.id

    def _add_ready_docs(self, job_id: int, language: str = 'de') -> None:
        with self.factory.begin() as session:
            digest = auto_apply._documents_fresh_digest(session, self.profile_id, job_id, language)
            for kind, body in (('cv', _cv_doc(language)), ('letter', _letter_doc(language))):
                session.add(ApplicationDocument(
                    profile_id=self.profile_id, job_id=job_id, kind=kind, version=1, revision=f'rev-{kind}-{job_id}',
                    language=language, body=body, findings=[], origin='ai', stale_inputs=False, input_digest=digest))
                session.flush()
                session.add(ApplicationDocumentRender(
                    profile_id=self.profile_id, job_id=job_id, kind=kind, version=1, pages=1, pdf=b'%PDF-1.4 fake',
                    template=documents.render_key(session, self.profile_id, kind, body),
                    checks=[{'code': code, 'status': 'passed'} for code in (
                        'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')]))

    def _settings(self, **values) -> None:
        with self.factory.begin() as session:
            row = auto_apply.get_or_create_settings(session)
            for key, value in values.items():
                setattr(row, key, value)

    def _check(self, job_id: int, mode: str = 'live') -> auto_apply.Eligibility:
        with self.factory() as session:
            return auto_apply.check_eligibility(
                session, session.get(UserProfile, self.profile_id), auto_apply._load_job(session, job_id),
                auto_apply.get_or_create_settings(session), mode=mode)

    def _row(self, ledger_id: int) -> AutoApplication:
        with self.factory() as session:
            return session.get(AutoApplication, ledger_id)

    def _rows(self, job_id: int | None = None) -> list[AutoApplication]:
        with self.factory() as session:
            stmt = select(AutoApplication).order_by(AutoApplication.id)
            if job_id is not None:
                stmt = stmt.where(AutoApplication.job_id == job_id)
            return list(session.scalars(stmt).all())

    def _receipts(self) -> list[AutoApplySendReceipt]:
        with self.factory() as session:
            return list(session.scalars(select(AutoApplySendReceipt)).all())

    def _plan_and_prepare(self) -> None:
        auto_apply.plan_candidates_once(session_factory=self.factory)
        auto_apply.advance_preparing_once(session_factory=self.factory)

    def _ready_live_row(self, slug: str = 'kestrel', email_to: str = 'jobs@kestrel-werke.de') -> tuple[int, int]:
        job_id = self._add_job(slug, email_to=email_to)
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live')
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
        (row,) = self._rows(job_id)
        self.assertEqual((row.state, row.channel, row.mode), ('ready', 'email', 'live'), row.log)
        return row.id, job_id

    def _send(self, ledger_id: int, smtp: FakeSmtp, env: dict | None = None, *, imap_connect=None) -> str:
        with patch.dict(os.environ, env or LIVE_ENV):
            return auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, smtp_connect=smtp, imap_connect=imap_connect,
            )

    def _client(self) -> TestClient:
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        return TestClient(api.app)


class EligibilityTests(AutoApplyPostgresTestCase):
    def test_language_boost_cannot_lift_a_weak_fit_into_the_auto_apply_band(self):
        self._settings(enabled=True, min_score=60, manual_score=85)
        weak, fitting = (self._add_job(slug, score=82, email_to=f'jobs@{slug}.de') for slug in ('weak', 'fitting'))
        with self.factory.begin() as session:
            for job_id, fit in ((weak, 10), (fitting, 70)):
                session.get(ProfileJobMatch, (self.profile_id, job_id)).explanation = {'score': 82, 'fit_score': fit}
        self.assertEqual(self._check(weak).reason, 'score_below_min')
        self.assertNotEqual(self._check(fitting).reason, 'score_below_min')

    def test_score_band_leaves_very_fitting_roles_to_the_applicant(self):
        jobs = {score: self._add_job(f'band{score}', email_to=f'jobs@band{score}-werke.de', score=score)
                for score in (59, 60, 84, 85, 97)}
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(jobs[59]).reason, 'score_below_min')
            self.assertTrue(self._check(jobs[60]).eligible)
            self.assertTrue(self._check(jobs[84]).eligible)
            self.assertEqual(self._check(jobs[85]).reason, 'very_fitting_manual')
            self.assertEqual(self._check(jobs[97]).reason, 'very_fitting_manual')
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(sorted(row.job_id for row in self._rows()), [jobs[60], jobs[84]])

    def test_unlikely_and_hard_gate_failed_matches_are_excluded(self):
        unlikely_job = self._add_job('unlikely', score=75, email_to='jobs@unlikely-werke.de')
        ineligible_job = self._add_job('ineligible', score=75, email_to='jobs@ineligible-werke.de')
        verify_job = self._add_job('verify', score=75, email_to='jobs@verify-werke.de')
        with self.factory.begin() as session:
            session.get(ProfileJobMatch, (self.profile_id, unlikely_job)).match_tier = 'unlikely'
            session.get(ProfileJobMatch, (self.profile_id, ineligible_job)).explanation = {'eligible': False}
            session.get(ProfileJobMatch, (self.profile_id, verify_job)).explanation = {'language_review': True}
        self._settings(enabled=True, mode='live', min_score=60, manual_score=85)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(unlikely_job).reason, 'match_ineligible')
            self.assertEqual(self._check(ineligible_job).reason, 'match_ineligible')
            self.assertEqual(self._check(verify_job).reason, 'match_requires_verification')
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)

    def test_journey_and_sheet_roles_are_never_auto_applied(self):
        tracked = self._add_job('tracked', email_to='jobs@tracked-werke.de')
        by_url = self._add_job('sheeturl', email_to='jobs@sheeturl-werke.de')
        by_title = self._add_job('sheettitle', company='Lumen Werke', title='Data Lead', email_to='jobs@lumen-werke.de')
        with self.factory.begin() as session:
            session.add(JobApplication(profile_id=self.profile_id, job_id=tracked, status='rejected', auto_created=False))
            job = session.get(Job, by_url)
            session.add_all([
                ExternalApplication(row_key='r1', title='Other', company='Other', company_keys=['other'], status='rejected',
                                    url_key=normalize_url(job.url)),
                ExternalApplication(row_key='r2', title='Data Lead', title_key=normalize_title('Data Lead'),
                                    company='Lumen Werke', company_keys=company_keys('Lumen Werke'), status='closed'),
            ])
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(tracked).reason, 'already_tracked')
            self.assertEqual(self._check(by_url).reason, 'in_sheet')
            self.assertEqual(self._check(by_title).reason, 'in_sheet')

    def test_active_company_blocks(self):
        target = self._add_job('target', company='Orbit Werke', email_to='jobs@orbit-werke.de')
        other = self._add_job('other', company='Orbit Werke GmbH', score=None, title='Werkstudent')
        orbit = company_keys('Orbit Werke')
        self.assertEqual(orbit, company_keys('Orbit Werke GmbH'))
        with self.factory.begin() as session:
            app = JobApplication(profile_id=self.profile_id, job_id=other, status='waiting_for_reply', auto_created=False)
            session.add(app)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(target).reason, 'company_active_radius')
            with self.factory.begin() as session:
                row = session.scalar(select(JobApplication).where(JobApplication.job_id == other))
                row.status = 'rejected'
            self.assertEqual(self._check(target).reason, 'company_cooldown')
            with self.factory.begin() as session:
                row = session.scalar(select(JobApplication).where(JobApplication.job_id == other))
                row.created_at = utcnow() - timedelta(days=15)
                row.updated_at = utcnow() - timedelta(days=15)
            self.assertTrue(self._check(target).eligible)
            with self.factory.begin() as session:
                row = session.scalar(select(JobApplication).where(JobApplication.job_id == other))
                row.status = 'waiting_for_reply'
            self.assertTrue(self._check(target).eligible)
            with self.factory.begin() as session:
                row = session.scalar(select(JobApplication).where(JobApplication.job_id == other))
                row.status = 'interview'
            self.assertEqual(self._check(target).reason, 'company_active_radius')
            with self.factory.begin() as session:
                row = session.scalar(select(JobApplication).where(JobApplication.job_id == other))
                row.status = 'rejected'

            with self.factory.begin() as session:
                session.add(ExternalApplication(row_key='orbit', title='Ops', company='Orbit Werke', company_keys=orbit,
                                                status='applied', event_date=utcnow().date() - timedelta(days=10)))
            self.assertEqual(self._check(target).reason, 'company_active_sheet')
            with self.factory.begin() as session:
                sheet_row = session.scalar(select(ExternalApplication).where(ExternalApplication.row_key == 'orbit'))
                sheet_row.event_date = utcnow().date() - timedelta(days=15)
            self.assertTrue(self._check(target).eligible)
            with self.factory.begin() as session:
                session.execute(ExternalApplication.__table__.delete())
                session.add(AutoApplication(profile_id=self.profile_id, job_id=other, vacancy_key=f'job:{other}',
                                            company_keys=orbit, channel='email', target='jobs@orbit-werke.de',
                                            mode='live', state='sent', send_attempted=True,
                                            sent_at=utcnow() - timedelta(days=5)))
            self.assertEqual(self._check(target).reason, 'company_cooldown')
            with self.factory.begin() as session:
                ledger_row = session.scalar(select(AutoApplication).where(AutoApplication.job_id == other))
                ledger_row.sent_at = utcnow() - timedelta(days=15)
                ledger_row.updated_at = utcnow() - timedelta(days=15)
            self.assertTrue(self._check(target).eligible)
            with self.factory.begin() as session:
                ledger_row = session.scalar(select(AutoApplication).where(AutoApplication.job_id == other))
                ledger_row.state = 'uncertain'
            self.assertEqual(self._check(target).reason, 'company_active_ledger')
            with self.factory.begin() as session:
                session.execute(AutoApplication.__table__.delete())
                session.add(AutoApplySendReceipt(job_id=other, created_at=utcnow() - timedelta(days=7)))
            self.assertEqual(self._check(target).reason, 'company_cooldown')
            with self.factory.begin() as session:
                receipt = session.get(AutoApplySendReceipt, other)
                receipt.created_at = utcnow() - timedelta(days=15)
            self.assertTrue(self._check(target).eligible)

            with self.factory.begin() as session:
                session.add(JobApplication(profile_id=self.profile_id, job_id=target, status='open', auto_created=False))
                self.assertIsNone(auto_apply.company_application_limit(session, self.profile_id, auto_apply._load_job(session, target)))
                same_limit = auto_apply.company_application_limit(session, self.profile_id, auto_apply._load_job(session, other))
                self.assertIsNotNone(same_limit)
                self.assertTrue(same_limit['same_job'])
                row = session.scalar(select(JobApplication).where(JobApplication.job_id == other))
                row.updated_at = utcnow() - timedelta(days=3)
                diff_limit = auto_apply.company_application_limit(session, self.profile_id, auto_apply._load_job(session, target))
                self.assertIsNotNone(diff_limit)
                self.assertFalse(diff_limit['same_job'])
                self.assertEqual(diff_limit['cooldown_days'], 15)

    def test_linkedin_inactive_and_stale_matches_are_excluded(self):
        linkedin = self._add_job('linked', url='https://www.linkedin.com/jobs/view/42')
        inactive = self._add_job('inactive', email_to='jobs@inactive-werke.de')
        stale = self._add_job('stale', email_to='jobs@stale-werke.de')
        with self.factory.begin() as session:
            session.get(Job, inactive).is_active = False
            session.get(ProfileJobMatch, (self.profile_id, stale)).score_version = 'old'
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(linkedin).reason, 'linkedin_excluded')
            self.assertEqual(self._check(inactive).reason, 'job_inactive')
            self.assertEqual(self._check(stale).reason, 'match_stale_version')

    def test_live_email_waits_for_daily_limit_and_a_fresh_sheet(self):
        job_id = self._add_job('limit', email_to='jobs@limit-werke.de')
        sent_job = self._add_job('sent', email_to='jobs@sent-werke.de')
        self._settings(daily_limit=1)
        with self.factory.begin() as session:
            session.add(AutoApplication(profile_id=self.profile_id, job_id=sent_job, vacancy_key=f'job:{sent_job}',
                                        company_keys=['sent'], channel='email', target='jobs@sent-werke.de',
                                        mode='live', state='sent', send_attempted=True, sent_at=utcnow()))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(job_id).reason, 'daily_limit_reached')
            self.assertTrue(self._check(job_id, mode='dry_run').eligible)
            self._settings(daily_limit=5, sheet_url=SHEET_URL)
            self.assertEqual(self._check(job_id).reason, 'sheet_stale')
            imported_at = utcnow()
            self._settings(sheet_imported_url=SHEET_URL, sheet_last_import_at=imported_at, sheet_last_attempt_at=imported_at)
            self.assertTrue(self._check(job_id).eligible)
            old = utcnow() - timedelta(hours=7)
            self._settings(sheet_last_import_at=old, sheet_last_attempt_at=old)
            self.assertEqual(self._check(job_id).reason, 'sheet_stale')

    def test_planner_never_plans_the_same_live_vacancy_twice(self):
        job_id = self._add_job('once', email_to='jobs@once-werke.de')
        self._settings(enabled=True, mode='live')
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        self.assertEqual(len(self._rows(job_id)), 1)
        with self.factory.begin() as session, self.assertRaises(Exception):
            with session.begin_nested():
                session.add(AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=self._rows()[0].vacancy_key,
                                            channel='email', target='x@once-werke.de', mode='live', state='queued'))

    def test_user_skipped_blocks_same_vacancy_group_and_live_mode(self):
        title = 'Thesis: AI-based local quality prediction for laser powder bed fusion'
        first = self._add_job(
            'fr-1', company='Fraunhofer-Gesellschaft', title=title,
            url='https://jobs.fraunhofer.de/job/Aachen-Thesis-AI/12345/?utm_source=a',
        )
        second = self._add_job(
            'fr-2', company='Fraunhofer-Gesellschaft', title=title,
            url='https://jobs.fraunhofer.de/job/Aachen-Thesis-AI/12345/?utm_source=b',
        )
        other_role = self._add_job(
            'fr-other', company='Fraunhofer-Gesellschaft', title='Senior Python Engineer (m/w/d)',
            url='https://jobs.fraunhofer.de/job/Aachen-Python/99999/',
        )
        self._settings(enabled=True, mode='dry_run')
        with self.factory.begin() as session:
            session.get(Job, other_role).is_active = False
        with patch.dict(os.environ, GATE_OFF_ENV):
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
        (row,) = self._rows()
        with self.factory.begin() as session:
            db_row = session.get(AutoApplication, row.id)
            db_row.state, db_row.reason = 'needs_manual', auto_apply.FORM_READY
        with self.factory.begin() as session:
            auto_apply.resolve_auto_application(session, row.id, resolution='skipped')
        with patch.dict(os.environ, GATE_OFF_ENV):
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        self.assertEqual(len(self._rows()), 1)
        with self.factory() as session:
            journey = session.scalars(select(JobApplication).where(
                JobApplication.profile_id == self.profile_id)).all()
            self.assertEqual([(app.status, app.auto_created) for app in journey], [('not_interested', False)])
        with self.factory.begin() as session:
            session.execute(JobApplication.__table__.delete())
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(first, mode='dry_run').reason, 'already_in_ledger')
            self.assertEqual(self._check(second, mode='dry_run').reason, 'already_in_ledger')
            self.assertEqual(self._check(first, mode='live').reason, 'already_in_ledger')
            self.assertEqual(self._check(second, mode='live').reason, 'already_in_ledger')
            with self.factory.begin() as session:
                session.get(Job, other_role).is_active = True
            self.assertTrue(self._check(other_role, mode='dry_run').eligible)
            self.assertTrue(self._check(other_role, mode='live').eligible)
            with self.factory.begin() as session:
                db_row = session.get(AutoApplication, row.id)
                db_row.state, db_row.reason, db_row.send_attempted = 'skipped', 'rearmed', False
            self.assertTrue(self._check(first, mode='dry_run').eligible)
            self.assertTrue(self._check(second, mode='dry_run').eligible)

    def test_dry_run_done_blocks_duplicate_dry_run_but_allows_live(self):
        first = self._add_job(
            'acme-1', company='Acme Robotics GmbH', title='Robotics Engineer',
            url='https://acme.example/jobs/900?utm_source=x',
        )
        second = self._add_job(
            'acme-2', company='Acme Robotics GmbH', title='Robotics Engineer',
            url='https://acme.example/jobs/900?utm_source=y',
        )
        self._settings(enabled=True, mode='dry_run')
        with patch.dict(os.environ, GATE_OFF_ENV):
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
            (row,) = self._rows()
            with self.factory.begin() as session:
                session.get(AutoApplication, row.id).state = 'dry_run_done'
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        self.assertEqual(len(self._rows()), 1)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(first, mode='dry_run').reason, 'already_in_ledger')
            self.assertEqual(self._check(second, mode='dry_run').reason, 'already_in_ledger')
            self.assertTrue(self._check(first, mode='live').eligible)
            self.assertTrue(self._check(second, mode='live').eligible)

    def test_cross_source_duplicate_blocked_by_company_title_and_dedicated_url(self):
        title = 'Thesis: AI-based local quality prediction for laser powder bed fusion'
        direct = self._add_job(
            'fr-direct', company='Fraunhofer-Gesellschaft', title=title,
            url='https://jobs.fraunhofer.de/job/Aachen-Thesis-AI/12345/',
        )
        board = self._add_job(
            'fr-board', company='Fraunhofer-Gesellschaft e.V.', title=f'{title} (m/w/d)',
            url='https://www.arbeitsagentur.de/jobsuche/jobdetail/99999',
        )
        by_apply_url = self._add_job(
            'fr-ipt', company='Fraunhofer IPT', title='Masterarbeit Laser Powder Bed Fusion',
            url='https://www.jobwoche.de/stelle/888',
        )
        with self.factory.begin() as session:
            session.get(Job, by_apply_url).raw_metadata = {
                'apply_url': 'https://jobs.fraunhofer.de/job/Aachen-Thesis-AI/12345/',
            }
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=direct, vacancy_key=f'job:{direct}',
                company_keys=auto_apply.job_company_keys(auto_apply._load_job(session, direct)),
                channel='form', target='https://jobs.fraunhofer.de/job/Aachen-Thesis-AI/12345/',
                mode='dry_run', state='skipped', reason=auto_apply.USER_SKIPPED,
            ))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(board, mode='dry_run').reason, 'already_in_ledger')
            self.assertEqual(self._check(board, mode='live').reason, 'already_in_ledger')
            self.assertEqual(self._check(by_apply_url, mode='dry_run').reason, 'already_in_ledger')
            self.assertEqual(self._check(by_apply_url, mode='live').reason, 'already_in_ledger')

        tracked_a = self._add_job('beta-a', company='Beta Corp GmbH', title='Data Scientist (m/w/d)',
                                  url='https://beta.example/jobs/1')
        tracked_b = self._add_job('beta-b', company='Beta Corp', title='Data Scientist (f/m/d)',
                                  url='https://board.example/jobs/99')
        tracked_other = self._add_job('beta-c', company='Beta Corp', title='Frontend Engineer',
                                      url='https://beta.example/jobs/2')
        with self.factory.begin() as session:
            session.add(JobApplication(profile_id=self.profile_id, job_id=tracked_a, status='rejected', auto_created=False))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(tracked_b, mode='live').reason, 'already_tracked')
            self.assertEqual(self._check(tracked_other, mode='live').reason, 'company_cooldown')
        with self.factory.begin() as session:
            row = session.scalar(select(JobApplication).where(JobApplication.job_id == tracked_a))
            row.created_at = utcnow() - timedelta(days=15)
            row.updated_at = utcnow() - timedelta(days=15)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(tracked_b, mode='live').reason, 'already_tracked')
            self.assertTrue(self._check(tracked_other, mode='live').eligible)

        receipt_a = self._add_job('gamma-a', company='Gamma Labs', title='ML Engineer',
                                  url='https://gamma.example/jobs/1')
        receipt_b = self._add_job('gamma-b', company='Gamma Labs GmbH', title='ML Engineer (w/m/d)',
                                  url='https://board.example/jobs/77')
        receipt_other = self._add_job('gamma-c', company='Gamma Labs', title='DevOps Engineer',
                                      url='https://gamma.example/jobs/2')
        with self.factory.begin() as session:
            session.add(AutoApplySendReceipt(job_id=receipt_a, claim_token=None, auto_application_id=None, created_at=utcnow()))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(receipt_b, mode='live').reason, 'already_sent')
            self.assertEqual(self._check(receipt_other, mode='live').reason, 'company_cooldown')
        with self.factory.begin() as session:
            session.get(AutoApplySendReceipt, receipt_a).created_at = utcnow() - timedelta(days=15)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(receipt_b, mode='live').reason, 'already_sent')
            self.assertTrue(self._check(receipt_other, mode='live').eligible)


class ManualRecoveryTests(AutoApplyPostgresTestCase):
    def _manual(self, slug, reason='Prepared documents need manual review: CV PDF has 3 pages.', **values):
        job_id = self._add_job(slug, email_to=f'jobs@{slug}-werke.de')
        with self.factory.begin() as session:
            job = auto_apply._load_job(session, job_id)
            row = AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                                  company_keys=list(auto_apply.job_company_keys(job)), state='needs_manual',
                                  reason=reason, channel='email', target=f'jobs@{slug}-werke.de',
                                  mode=values.pop('mode', 'dry_run'), **values)
            session.add(row)
            session.flush()
            return row.id

    def test_manual_breakdown_is_mode_scoped_and_independent_of_page(self):
        self._manual('first')
        self._manual('second', 'ambiguous_channel')
        self._manual('third', 'bounced', mode='live', send_attempted=True)
        client = self._client()
        params = dict(state='needs_manual', mode='dry_run', limit=1, blocker='channel')
        data = client.get('/api/v1/auto-apply/applications', params=params).json()
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['items'][0]['reason'], 'ambiguous_channel')
        self.assertEqual(data['blockers'], {'documents': 1, 'channel': 1})
        self.assertEqual(data['manual_counts'], {'dry_run': 2, 'live': 1})
        counts = client.get('/api/v1/auto-apply').json()['counts']
        self.assertEqual((counts['manual_dry_run'], counts['manual_live']), (2, 1))
        self.assertEqual(client.get('/api/v1/auto-apply/applications',
                                    params={**params, 'blocker': 'unknown'}).status_code, 422)

    def test_recheck_resumes_in_batches_and_never_resets_attempts_or_receipts(self):
        self._settings(enabled=True)
        attempted = self._manual('attempted', send_attempted=True)
        reserved = self._manual('reserved')
        other = self._manual('other', mode='live')
        blocked = self._manual('blocked', 'CAPTCHA required')
        with self.factory.begin() as session:
            row = session.get(AutoApplication, reserved)
            session.add(AutoApplySendReceipt(job_id=row.job_id, auto_application_id=row.id))
        eligible = [self._manual(f'valid{i}') for i in range(auto_apply.MAX_IN_FLIGHT + 1)]
        client = self._client()
        url = '/api/v1/auto-apply/recheck-manual'
        self.assertEqual(client.post(url, json={'mode': 'live'}).status_code, 409)
        result = client.post(url, json={'mode': 'dry_run'})
        self.assertEqual(result.status_code, 200)
        late = self._manual('later')
        with patch.object(auto_apply, '_planner_candidates', return_value=[]):
            with patch.object(auto_apply, 'append_log', side_effect=RuntimeError('interrupt')):
                with self.assertRaises(RuntimeError):
                    auto_apply.plan_candidates_once(session_factory=self.factory)
            self.assertTrue(all(self._row(key).state == 'needs_manual' for key in eligible))
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), auto_apply.MAX_IN_FLIGHT)
            self.assertEqual(client.post(url, json={'mode': 'dry_run'}).json()['queued'], auto_apply.MAX_IN_FLIGHT)
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
            with self.factory.begin() as session:
                session.get(AutoApplication, eligible[0]).state = 'dry_run_done'
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
        self.assertTrue(all(self._row(key).state == 'needs_manual'
                            for key in [reserved, attempted, late, other, blocked]))
        self.assertTrue(self._row(attempted).send_attempted)
        self.assertEqual([r.auto_application_id for r in self._receipts()], [reserved])
        self.assertEqual(self._row(eligible[-1]).state, 'queued')

    def _ledger(self, prefix, state, count):
        ids = [self._add_job(f'{prefix}{index}', company=f'{prefix.title()} {index} Werke') for index in range(count)]
        with self.factory.begin() as session:
            session.add_all([AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                                             company_keys=[f'{prefix} {job_id}'], state=state, channel='form',
                                             target=f'https://careers.kestrel-werke.de/{prefix}/{job_id}', mode='dry_run')
                             for job_id in ids])

    def test_unreviewed_applications_do_not_stop_planning(self):
        self._settings(enabled=True, daily_limit=5)
        self._ledger('waiting', 'awaiting_approval', auto_apply.MAX_IN_FLIGHT)
        for index in range(auto_apply.MAX_IN_FLIGHT + 2):
            self._add_job(f'fresh{index}', company=f'Fresh {index} Betrieb')
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), auto_apply.MAX_IN_FLIGHT)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)

    def test_waiting_applications_have_their_own_limit(self):
        self._settings(enabled=True, daily_limit=5)
        self._ledger('waiting', 'awaiting_approval', auto_apply.MIN_WAITING_LIMIT - 3)
        self._ledger('ready', 'ready', 1)
        for index in range(4):
            self._add_job(f'fresh{index}', company=f'Fresh {index} Betrieb')
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 2)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        self._settings(daily_limit=auto_apply.MIN_WAITING_LIMIT + 1)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)

    def test_expired_fallback_history_and_changed_destinations_are_not_released(self):
        self._settings(enabled=True)
        fallback = self._manual('fallback', 'Prepared documents need manual review: '
                                'Document preparation fell back to an unverified draft.')
        changed = self._manual('changed')
        resolved = self._manual('resolved', 'ambiguous_channel')
        for key in (fallback, changed, resolved):
            self._add_ready_docs(self._row(key).job_id)
        with self.factory.begin() as session:
            session.get(AutoApplication, changed).target = 'old@changed-werke.de'
            session.get(AutoApplication, resolved).target = 'https://careers.kestrel-werke.de/resolved'
        client = self._client()
        client.post('/api/v1/auto-apply/recheck-manual', json={'mode': 'dry_run'})
        self._plan_and_prepare()
        self.assertEqual(self._row(fallback).state, 'needs_manual')
        self.assertEqual(self._row(changed).state, 'needs_manual')
        self.assertEqual(self._row(resolved).state, 'ready')
        self.assertEqual(self._row(resolved).target, 'jobs@resolved-werke.de')
        self.assertFalse(self._receipts())

    def test_recheck_respects_live_gates_and_cancels_pending_scan_on_mode_change(self):
        client = self._client()
        url = '/api/v1/auto-apply/recheck-manual'
        row_id = self._manual('locked', mode='live')
        self._settings(enabled=True, mode='live')
        with patch.dict(os.environ, GATE_OFF_ENV):
            self.assertEqual(client.post(url, json={'mode': 'live'}).status_code, 409)
        with patch.dict(os.environ, LIVE_ENV):
            self._settings(paused_at=utcnow())
            self.assertEqual(client.post(url, json={'mode': 'live'}).status_code, 409)
            self._settings(paused_at=None)
            self.assertEqual(client.post(url, json={'mode': 'live'}).status_code, 200)
            self.assertEqual(client.put('/api/v1/auto-apply', json={'mode': 'dry_run'}).status_code, 200)
            self._settings(mode='live')
            self._plan_and_prepare()
            self.assertEqual(self._row(row_id).state, 'needs_manual')
            self.assertFalse(self._receipts())

    def test_recovered_form_goes_to_approval_with_no_submission(self):
        job_id = self._add_job('approvalform')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', require_approval=True)
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
            row = self._rows(job_id)[0]
            self.assertEqual(row.reason, 'form_ready')
            self._settings(form_automation=True)
            result = self._client().post('/api/v1/auto-apply/recheck-manual', json={'mode': 'live'})
            self.assertEqual(result.status_code, 200)
            self._plan_and_prepare()
            self.assertEqual(self._row(row.id).state, 'awaiting_approval')
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory))
            self.assertFalse(self._receipts())

    def test_layout_repair_checkpoints_attempts_and_publishes_only_verified_letter(self):
        from hiring_scraper.app import application_pdf, application_pipeline as pipeline
        from hiring_scraper.app import application_preparation_queue as queue
        job_id = self._add_job('shorten', email_to='jobs@shorten-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with self.factory.begin() as session:
            letter = documents.latest(session, self.profile_id, job_id, 'letter')
            letter.body = {**letter.body, 'paragraphs': [
                {'id': 'p1', 'origin': 'ai', 'sources': ['job'],
                 'text': 'Ich möchte mich hiermit für die ausgeschriebene Stelle als Produktmanager bewerben.'}]}
            letter.findings = [{'code': 'extra_page', 'severity': 'medium'}]
            session.scalar(select(ApplicationDocumentRender).where(
                ApplicationDocumentRender.kind == 'letter')).pages = 2
        checks = [{'code': c, 'status': 'passed'} for c in (
            'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')]
        rendered = application_pdf.RenderResult(b'fake', 1, '', checks, False)
        generate = Mock(side_effect=[
            pipeline.GenerationError('timeout', retryable=True),
            {'findings': [], 'patches': [{'kind': 'shorten', 'document': 'letter', 'unit_id': 'p1',
                                          'text': 'ich bewerbe mich als Produktmanager.'}]},
        ])
        with patch.object(auto_apply.codex_runtime, 'status', return_value={'enabled': True}), \
                patch.object(auto_apply.codex_runtime, 'subscription_usage', return_value={'allowed': True}), \
                patch.object(queue, 'SessionLocal', self.factory), patch.object(documents, 'SessionLocal', self.factory), \
                patch.object(application_pdf, 'available', return_value=True), \
                patch.object(application_pdf, 'render_document', return_value=rendered), \
                patch.object(pipeline, 'codex_generate', return_value=generate):
            self._plan_and_prepare()
            self.assertTrue(queue.process_once(documents.run_prepare))
            with self.factory.begin() as session:
                task = session.get(queue.Task, (self.profile_id, job_id))
                self.assertEqual(task.record['checkpoints']['layout_attempts'], {'used': 1})
                task.next_attempt_at = None
            key, token, record = queue._claim()
            progress = queue.Progress(key, token, record['checkpoints'], task_id=record['id'], record=record)
            result = documents.run_prepare(self.profile_id, record['request'], progress)
            self.assertTrue(result['repaired'])
            with self.factory.begin() as session:
                task = session.get(queue.Task, (self.profile_id, job_id))
                task.lease_until = utcnow() - timedelta(seconds=1)
            self.assertTrue(queue.process_once(documents.run_prepare))
            self.assertEqual(generate.call_count, 2)
            with self.factory() as session:
                letter = documents.latest(session, self.profile_id, job_id, 'letter')
                self.assertEqual(letter.version, 2)
                self.assertEqual(letter.findings, [])
                self.assertEqual(documents.latest(session, self.profile_id, job_id, 'cv').version, 1)
            auto_apply.advance_preparing_once(session_factory=self.factory)
            self.assertTrue(queue.process_render_once(lambda *_: rendered))
            auto_apply.advance_preparing_once(session_factory=self.factory)
            self.assertEqual(self._rows(job_id)[0].state, 'ready')

    def test_batch_limit_and_replay_with_unresolved_blockers(self):
        self._settings(enabled=True)
        with self.factory.begin() as session:
            for index in range(auto_apply.PLAN_BATCH_LIMIT + 1):
                session.add(AutoApplication(profile_id=self.profile_id, vacancy_key=f'old:{index}',
                                            state='needs_manual', reason='unknown', channel='form',
                                            target='', mode='dry_run'))
        client = self._client()
        client.post('/api/v1/auto-apply/recheck-manual', json={'mode': 'dry_run'})
        for checked, running in [(auto_apply.PLAN_BATCH_LIMIT, True), (auto_apply.PLAN_BATCH_LIMIT + 1, False)]:
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
            data = client.get('/api/v1/auto-apply/applications', params={'state': 'needs_manual'}).json()
            self.assertEqual(data['recheck']['checked'], checked)
            self.assertEqual(data['recheck']['running'], running)
            self.assertEqual(data['total'], auto_apply.PLAN_BATCH_LIMIT + 1)

    def test_layout_repair_cannot_replace_manual_edits_saved_during_generation(self):
        from hiring_scraper.app import application_pdf, application_pipeline as pipeline
        from hiring_scraper.app import application_preparation_queue as queue
        job_id = self._add_job('concurrent', email_to='jobs@concurrent-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with self.factory.begin() as session:
            session.scalar(select(ApplicationDocumentRender).where(
                ApplicationDocumentRender.kind == 'letter')).pages = 2

        def concurrent_edit(*_):
            with self.factory.begin() as session:
                documents.save_version(session, self.profile_id, job_id, 'letter', _letter_doc(),
                                       expected_version=1, origin='user')
            return {'letter': _letter_doc()}

        with patch.object(auto_apply.codex_runtime, 'status', return_value={'enabled': True}), \
                patch.object(auto_apply.codex_runtime, 'subscription_usage', return_value={'allowed': True}), \
                patch.object(queue, 'SessionLocal', self.factory), patch.object(documents, 'SessionLocal', self.factory), \
                patch.object(application_pdf, 'available', return_value=True), \
                patch.object(pipeline, 'repair_layout', side_effect=concurrent_edit):
            self._plan_and_prepare()
            self.assertTrue(queue.process_once(documents.run_prepare))
            auto_apply.advance_preparing_once(session_factory=self.factory)
            self.assertEqual(self._rows(job_id)[0].state, 'needs_manual')
            with self.factory() as session:
                letter = documents.latest(session, self.profile_id, job_id, 'letter')
                self.assertEqual((letter.version, letter.origin), (2, 'user'))
                self.assertEqual(queue.status(session, self.profile_id, job_id)['error_code'], 'documents_changed')

    def test_layout_repair_is_queued_once_and_exhaustion_returns_to_review(self):
        from hiring_scraper.app import application_preparation_queue as queue
        job_id = self._add_job('layout', email_to='jobs@layout-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with self.factory.begin() as session:
            session.scalar(select(ApplicationDocumentRender).where(
                ApplicationDocumentRender.kind == 'letter')).pages = 2
        with patch.object(auto_apply.codex_runtime, 'status', return_value={'enabled': True}), \
                patch.object(auto_apply.codex_runtime, 'subscription_usage', return_value={'allowed': True}), \
                patch.object(queue, 'SessionLocal', self.factory):
            self._plan_and_prepare()
            row = self._rows(job_id)[0]
            self.assertEqual(row.state, 'preparing')
            auto_apply.advance_preparing_once(session_factory=self.factory)
            with self.factory() as session:
                task = queue.status(session, self.profile_id, job_id)
                self.assertEqual(list(task['request']['layout_repair']), ['letter'])
            from hiring_scraper.app import application_pdf, application_pipeline as pipeline
            generate = Mock(return_value={'findings': [], 'patches': []})
            with patch.object(documents, 'SessionLocal', self.factory), \
                    patch.object(application_pdf, 'available', return_value=True), \
                    patch.object(pipeline, 'codex_generate', return_value=generate):
                self.assertTrue(queue.process_once(documents.run_prepare))
            self.assertEqual(generate.call_count, 2)
            auto_apply.advance_preparing_once(session_factory=self.factory)
            self.assertEqual(self._row(row.id).state, 'needs_manual')
            self._client().post('/api/v1/auto-apply/recheck-manual', json={'mode': 'dry_run'})
            self._plan_and_prepare()
            self.assertEqual(self._row(row.id).state, 'needs_manual')
            with self.factory() as session:
                self.assertEqual(queue.status(session, self.profile_id, job_id)['id'], task['id'])


class PreparationTests(AutoApplyPostgresTestCase):
    def test_pdf_backoff_checks_do_not_starve_due_preparations(self):
        job_ids = [self._add_job(f'pdf-wait-{index}') for index in range(6)]
        self._settings(enabled=True)
        old = utcnow() - timedelta(days=1)
        with self.factory.begin() as session:
            for index, job_id in enumerate(job_ids):
                session.add(AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'backoff-test:{job_id}',
                    mode='live', channel='form', target='https://kestrel-werke.de/apply',
                    state='preparing' if index < 5 else 'queued',
                    reason='PDF render failed for cv' if index < 5 else None,
                    attempts=1 if index < 5 else 0,
                    next_attempt_at=utcnow() + timedelta(hours=1) if index < 5 else None,
                    created_at=old + timedelta(seconds=index), updated_at=old))
        seen = []

        def visit(_session, _profile, job, row):
            seen.append(job.id)
            row.updated_at = utcnow()

        with patch.dict(os.environ, LIVE_ENV), \
                patch.object(auto_apply, 'check_eligibility', return_value=auto_apply.Eligibility(
                    True, None, channel='form', target='https://kestrel-werke.de/apply')), \
                patch.object(auto_apply, 'advance_documents', side_effect=visit):
            auto_apply.advance_preparing_once(session_factory=self.factory)
            self.assertEqual(seen[0], job_ids[-1])
            self.assertNotIn(job_ids[4], seen)
            seen.clear()
            auto_apply.advance_preparing_once(session_factory=self.factory)
        self.assertEqual(seen[0], job_ids[-1])
        self.assertIn(job_ids[4], seen)

    def test_pdf_failure_backoff_does_not_hide_recovered_documents(self):
        job_id = self._add_job('pdf-recovered', email_to='jobs@kestrel-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            auto_apply.plan_candidates_once(session_factory=self.factory)
            (row,) = self._rows(job_id)
            with self.factory.begin() as session:
                waiting = session.get(AutoApplication, row.id)
                waiting.state, waiting.reason = 'preparing', 'PDF render failed for cv'
                waiting.attempts = 1
                waiting.next_attempt_at = utcnow() + timedelta(hours=1)
            auto_apply.advance_preparing_once(session_factory=self.factory)
        recovered = self._row(row.id)
        self.assertEqual(recovered.state, 'ready')
        self.assertIsNone(recovered.reason)
        self.assertIsNone(recovered.next_attempt_at)
        self.assertEqual(recovered.attempts, 1)

    def test_email_job_becomes_ready_and_form_job_needs_the_applicant(self):
        email_job = self._add_job('mailjob', email_to='jobs@mailjob-werke.de')
        form_job = self._add_job('formjob')
        for job_id in (email_job, form_job):
            self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            self._plan_and_prepare()
        (email_row,), (form_row,) = self._rows(email_job), self._rows(form_job)
        self.assertEqual((email_row.state, email_row.mode), ('ready', 'dry_run'))
        self.assertEqual((form_row.state, form_row.reason, form_row.channel), ('needs_manual', 'form_ready', 'form'))
        self.assertEqual(email_row.documents['cv']['version'], 1)

    def test_missing_documents_wait_without_failing_when_chatgpt_is_off(self):
        job_id = self._add_job('nodocs', email_to='jobs@nodocs-werke.de')
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            self._plan_and_prepare()
        (row,) = self._rows(job_id)
        self.assertEqual((row.state, row.attempts), ('preparing', 0))
        self.assertIsNotNone(row.next_attempt_at)

    def test_hand_edited_documents_are_left_to_the_applicant(self):
        job_id = self._add_job('edited', email_to='jobs@edited-werke.de')
        self._add_ready_docs(job_id)
        with self.factory.begin() as session:
            for doc in session.scalars(select(ApplicationDocument).where(ApplicationDocument.job_id == job_id)):
                doc.origin = 'user'
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            self._plan_and_prepare()
        self.assertEqual(self._rows(job_id)[0].state, 'needs_manual')

    def test_nothing_runs_while_disabled(self):
        job_id = self._add_job('off', email_to='jobs@off-werke.de')
        self._add_ready_docs(job_id)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=FakeSmtp()))
        self.assertEqual(self._rows(), [])


class LiveGateTests(AutoApplyPostgresTestCase):
    def test_dry_run_builds_the_email_without_contacting_smtp(self):
        job_id = self._add_job('dry', email_to='jobs@dry-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='dry_run')
        smtp = FakeSmtp()
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp),
                             'dry_run_done')
        self.assertEqual(smtp.calls, [])
        self.assertEqual(self._receipts(), [])
        self.assertIn('jobs@dry-werke.de', self._rows(job_id)[0].reason)

    def test_live_rows_stay_untouched_without_the_env_switch(self):
        ledger_id, _job_id = self._ready_live_row()
        smtp = FakeSmtp()
        with patch.dict(os.environ, GATE_OFF_ENV):
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp))
            self.assertEqual(self._send(ledger_id, smtp, GATE_OFF_ENV), 'noop')
        self.assertEqual(smtp.calls, [])
        self.assertEqual(self._row(ledger_id).state, 'ready')

    def test_disabled_or_dry_run_settings_defer_a_ready_live_row(self):
        ledger_id, _job_id = self._ready_live_row()
        for values in ({'enabled': False}, {'enabled': True, 'mode': 'dry_run'}):
            with self.subTest(values=values):
                self._settings(**values)
                smtp = FakeSmtp()
                self.assertEqual(self._send(ledger_id, smtp), 'deferred')
                self.assertEqual(smtp.calls, [])
                self.assertEqual(self._row(ledger_id).state, 'ready')

    def test_api_refuses_live_mode_without_the_env_switch(self):
        client = self._client()
        with patch.dict(os.environ, GATE_OFF_ENV):
            response = client.put('/api/v1/auto-apply', json={'mode': 'live'})
            self.assertEqual(response.status_code, 409)
        with patch.dict(os.environ, LIVE_ENV):
            response = client.put('/api/v1/auto-apply', json={'mode': 'live', 'enabled': True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['settings']['mode'], 'live')
            self.assertEqual(client.put('/api/v1/auto-apply', json={'min_score': 90}).status_code, 422)


class SendWindowTests(AutoApplyPostgresTestCase):
    def setUp(self):
        super().setUp()
        self._send_window_patch.stop()

    def _with_clock(self, current_utc: datetime, tz_name: str = 'Europe/Berlin'):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.dict(os.environ, {**LIVE_ENV, 'RADIUS_AUTO_APPLY_TIMEZONE': tz_name, 'TZ': ''}))
        stack.enter_context(patch.object(auto_apply, 'utcnow', return_value=current_utc))
        return stack

    def test_outside_window_blocks_live_email_and_form_but_allows_prep_dry_run_and_resumes_at_7am(self):
        email_job = self._add_job('nightemail', email_to='jobs@night-werke.de')
        form_job = self._add_job('nightform', company='NightForm GmbH')
        self._add_ready_docs(email_job)
        self._add_ready_docs(form_job)
        self._settings(enabled=True, mode='live', form_automation=True)

        late_night = datetime(2026, 12, 15, 21, 5, 0, tzinfo=timezone.utc)
        next_open = datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc)
        smtp = FakeSmtp()

        with self._with_clock(late_night), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', side_effect=AssertionError('browser opened')):
            self._plan_and_prepare()
            with self.factory.begin() as session:
                fallback = session.scalar(select(AutoApplication).where(AutoApplication.job_id == email_job))
                fallback.documents = {**fallback.documents, 'email_fallback': {
                    'target': 'jobs@night-werke.de', 'from_target': fallback.target}}
                fallback.channel, fallback.target = 'email', 'jobs@night-werke.de'
            email_row = self._rows(email_job)[0]
            form_row = self._rows(form_job)[0]
            self.assertEqual((email_row.state, form_row.state), ('ready', 'ready'))
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp))
            self.assertEqual(
                auto_apply.execute_email_application(email_row.id, session_factory=self.factory, smtp_connect=smtp),
                'deferred',
            )
            self.assertEqual(
                auto_apply.execute_form_application(form_row.id, session_factory=self.factory, smtp_connect=smtp),
                'deferred',
            )

        self.assertEqual(smtp.calls, [])
        self.assertEqual(self._receipts(), [])
        email_row = self._rows(email_job)[0]
        form_row = self._rows(form_job)[0]
        self.assertEqual((email_row.state, email_row.reason, email_row.next_attempt_at),
                         ('ready', 'outside_send_window', next_open))
        self.assertEqual((form_row.state, form_row.reason, form_row.next_attempt_at),
                         ('ready', 'outside_send_window', next_open))

        with self._with_clock(late_night):
            status = self._client().get('/api/v1/auto-apply').json()
        self.assertEqual(status['send_window'], {
            'start_hour': 7, 'end_hour': 22, 'timezone': 'Europe/Berlin',
            'open': False, 'next_open_at': next_open.isoformat(),
        })

        with self._with_clock(next_open), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': True, 'attempted': True, 'reason': 'Application received',
                }):
            first = auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)
            second = auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)
        self.assertEqual((first, second), ('sent', 'sent'))
        self.assertEqual(len(smtp.messages), 1)
        self.assertEqual((self._rows(email_job)[0].state, self._rows(form_job)[0].state), ('sent', 'sent'))

    def test_dry_run_still_completes_outside_send_window(self):
        email_job = self._add_job('drynightmail', email_to='jobs@drynight-werke.de')
        form_job = self._add_job('drynightform', company='DryNight GmbH')
        self._add_ready_docs(email_job)
        self._add_ready_docs(form_job)
        self._settings(enabled=True, mode='dry_run', form_automation=True)

        late_night = datetime(2026, 12, 15, 22, 30, 0, tzinfo=timezone.utc)
        smtp = FakeSmtp()
        with self._with_clock(late_night), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', side_effect=AssertionError('browser opened')):
            self._plan_and_prepare()
            first = auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)
            second = auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)
        self.assertEqual((first, second), ('dry_run_done', 'dry_run_done'))
        self.assertEqual(smtp.calls, [])

    def test_crossing_close_hour_before_smtp_data_aborts_and_releases_receipts(self):
        ledger_id, _job_id = self._ready_live_row('closingbell', 'jobs@closingbell-werke.de')
        before_close = datetime(2026, 12, 15, 20, 59, 59, tzinfo=timezone.utc)
        at_close = datetime(2026, 12, 15, 21, 0, 0, tzinfo=timezone.utc)
        next_open = datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc)
        clock = {'now': before_close}
        original_blocked = auto_apply._blocked_before_data

        def cross_window_at_pre_data(factory, row_id, token):
            clock['now'] = at_close
            return original_blocked(factory, row_id, token)

        smtp = FakeSmtp()
        with patch.dict(os.environ, {**LIVE_ENV, 'RADIUS_AUTO_APPLY_TIMEZONE': 'Europe/Berlin', 'TZ': ''}), \
                patch.object(auto_apply, 'utcnow', side_effect=lambda: clock['now']), \
                patch.object(auto_apply, '_blocked_before_data', side_effect=cross_window_at_pre_data):
            outcome = auto_apply.execute_email_application(ledger_id, session_factory=self.factory, smtp_connect=smtp)
        self.assertEqual(outcome, 'deferred')
        self.assertNotIn('data', smtp.calls)
        self.assertIn('rset', smtp.calls)
        self.assertEqual(self._receipts(), [])
        row = self._row(ledger_id)
        self.assertEqual((row.state, row.send_attempted, row.reason, row.next_attempt_at),
                         ('ready', False, 'outside_send_window', next_open))

    def test_crossing_close_hour_blocks_browser_authorise_check(self):
        job_id = self._add_job('closingform', company='ClosingForm GmbH')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', form_automation=True)
        before_close = datetime(2026, 12, 15, 20, 59, 59, tzinfo=timezone.utc)
        at_close = datetime(2026, 12, 15, 21, 0, 0, tzinfo=timezone.utc)
        clock = {'now': before_close}
        seen = {}

        def browser(**kwargs):
            seen['before'] = kwargs['authorise']()
            clock['now'] = at_close
            seen['after'] = kwargs['authorise']()
            return {'submitted': False, 'attempted': False, 'reason': 'Automatic application paused: outside_send_window.'}

        with patch.dict(os.environ, {**LIVE_ENV, 'RADIUS_AUTO_APPLY_TIMEZONE': 'Europe/Berlin', 'TZ': ''}), \
                patch.object(auto_apply, 'utcnow', side_effect=lambda: clock['now']), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', side_effect=browser):
            self._plan_and_prepare()
            outcome = auto_apply.send_next_ready_once(session_factory=self.factory)
        self.assertEqual(seen, {'before': None, 'after': 'outside_send_window'})
        self.assertEqual(outcome, 'needs_manual')


class EmailSendTests(AutoApplyPostgresTestCase):
    def test_receipt_and_send_attempted_are_committed_before_data_without_holding_the_lock(self):
        ledger_id, job_id = self._ready_live_row()
        seen: dict[str, Any] = {}

        def at_data():
            with self.factory() as session:
                row = session.get(AutoApplication, ledger_id)
                seen['state'] = (row.state, row.send_attempted)
                seen['receipts'] = session.scalars(select(AutoApplySendReceipt.job_id)).all()
            with self.engine.begin() as connection:
                seen['lock_free'] = connection.scalar(text('SELECT pg_try_advisory_xact_lock(85793011, 12)'))

        smtp = FakeSmtp(hooks={'data': at_data})
        self.assertEqual(self._send(ledger_id, smtp), 'sent')
        self.assertEqual(seen, {'state': ('sending', True), 'receipts': [job_id], 'lock_free': True})
        self.assertEqual(smtp.calls[:4], ['connect', 'mail', 'rcpt', 'data'])
        self.assertEqual(smtp.recipients, ['jobs@kestrel-werke.de'])
        row = self._row(ledger_id)
        self.assertEqual((row.state, row.claim_token), ('sent', None))
        message = email.message_from_bytes(smtp.messages[0], policy=policy.default)
        self.assertEqual(message['Message-ID'], row.message_id)
        self.assertEqual(message['To'], 'jobs@kestrel-werke.de')
        with self.factory() as session:
            stage = session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id))
            momentum = session.scalar(select(func.count()).select_from(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.job_id == job_id, ApplicationMomentumEvent.event_type == 'applied'))
        self.assertEqual((stage, momentum), ('automated_application', 1))

    def test_sent_email_is_appended_to_gmx_sent_folder_after_smtp_data(self):
        ledger_id, _job_id = self._ready_live_row('gmxsend', email_to='jobs@gmxsend-werke.de')
        seen_cfg: list[Any] = []
        appended: list[tuple[str, str, bytes]] = []

        class FakeGmxImap:
            def login(self, _user, _password):
                return 'OK', [b'ok']

            def list(self, _directory='', _pattern='*'):
                return 'OK', [b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren \\Sent) "/" Gesendet']

            def append(self, mailbox, flags, _date_time, raw):
                appended.append((mailbox, flags, raw))
                return 'OK', [b'APPEND completed']

            def logout(self):
                return 'BYE', [b'bye']

        def imap_connect(cfg):
            seen_cfg.append(cfg)
            return FakeGmxImap()

        gmx_env = {
            **LIVE_ENV,
            'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net',
            'RADIUS_APPLY_SMTP_USER': APPLY_FROM,
            'RADIUS_APPLY_SMTP_PASSWORD': 'not-a-real-password',
        }
        smtp = FakeSmtp()
        self.assertEqual(self._send(ledger_id, smtp, gmx_env, imap_connect=imap_connect), 'sent')
        self.assertEqual(len(seen_cfg), 1)
        self.assertEqual((seen_cfg[0].host, seen_cfg[0].port, seen_cfg[0].user), ('imap.gmx.net', 993, APPLY_FROM))
        self.assertEqual(len(appended), 1)
        mailbox, flags, raw = appended[0]
        self.assertEqual((mailbox, flags), ('"Gesendet"', '(\\Seen)'))
        self.assertEqual(raw, smtp.messages[0])
        parsed = email.message_from_bytes(raw, policy=policy.default)
        self.assertIsNotNone(parsed['Date'])
        self.assertEqual(parsed['To'], 'jobs@gmxsend-werke.de')
        row = self._row(ledger_id)
        self.assertEqual(row.state, 'sent')
        self.assertTrue(any('Saved a copy to Sent folder (Gesendet).' in entry['text'] for entry in row.log))

    def test_imap_append_failure_never_reverts_a_sent_email(self):
        ledger_id, job_id = self._ready_live_row('gmxfail', email_to='jobs@gmxfail-werke.de')
        gmx_env = {
            **LIVE_ENV,
            'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net',
            'RADIUS_APPLY_SMTP_USER': APPLY_FROM,
            'RADIUS_APPLY_SMTP_PASSWORD': 'not-a-real-password',
        }

        def failing_imap(_cfg):
            raise TimeoutError('secret host timeout')

        self.assertEqual(self._send(ledger_id, FakeSmtp(), gmx_env, imap_connect=failing_imap), 'sent')
        row = self._row(ledger_id)
        self.assertEqual(row.state, 'sent')
        self.assertTrue(any('imap:timeout' in entry['text'] for entry in row.log))
        self.assertFalse(any('secret host timeout' in entry['text'] for entry in row.log))
        self.assertIn(job_id, [receipt.job_id for receipt in self._receipts()])

    def test_a_sent_job_is_never_sent_again(self):
        ledger_id, job_id = self._ready_live_row()
        self.assertEqual(self._send(ledger_id, FakeSmtp()), 'sent')
        smtp = FakeSmtp()
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._send(ledger_id, smtp), 'noop')
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp))
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
            with self.factory.begin() as session:
                session.execute(JobApplication.__table__.delete())
            self.assertEqual(self._check(job_id).reason, 'already_sent')
        self.assertEqual(smtp.calls, [])

    def test_the_receipt_survives_profile_deletion(self):
        ledger_id, job_id = self._ready_live_row()
        self.assertEqual(self._send(ledger_id, FakeSmtp()), 'sent')
        with self.factory() as session:
            profiles.delete_profile(self.profile_id, session)
        with self.factory() as session:
            settings = session.get(AutoApplySettings, 1)
            self.assertEqual((settings.enabled, settings.mode), (False, 'dry_run'))
            self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplication)), 0)
        self.profile_id = self._make_profile()
        with self.factory.begin() as session:
            session.add(ProfileJobMatch(profile_id=self.profile_id, job_id=job_id, match_score=75, match_tier='possible',
                                        match_uncertain=False, score_version=current_score_version()))
        self.assertEqual([receipt.job_id for receipt in self._receipts()], [job_id])
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(job_id).reason, 'already_sent')

    def test_retry_after_connection_loss_then_replay_delivers_once(self):
        ledger_id, job_id = self._ready_live_row()
        interrupted = FakeSmtp(fail={'connect': ConnectionRefusedError()})
        self.assertEqual(self._send(ledger_id, interrupted), 'ready')
        with self.factory.begin() as session:
            session.get(AutoApplication, ledger_id).next_attempt_at = utcnow() - timedelta(seconds=1)
        delivery, replay = FakeSmtp(), FakeSmtp()
        self.assertEqual(self._send(ledger_id, delivery), 'sent')
        self.assertEqual(self._send(ledger_id, replay), 'noop')
        self.assertEqual((interrupted.calls + delivery.calls + replay.calls).count('data'), 1)
        self.assertEqual(replay.calls, [])
        self.assertIn(job_id, [receipt.job_id for receipt in self._receipts()])

    def test_failure_before_data_deletes_the_receipt_and_retries_later(self):
        for step, error in (('connect', ConnectionRefusedError()),
                            ('rcpt', smtplib.SMTPRecipientsRefused({'jobs@kestrel-werke.de': (550, b'no')}))):
            with self.subTest(step=step):
                ledger_id, _job_id = self._ready_live_row(slug=f'fail{step}', email_to=f'jobs@fail{step}-werke.de')
                smtp = FakeSmtp(fail={step: error})
                self.assertEqual(self._send(ledger_id, smtp), 'ready')
                row = self._row(ledger_id)
                self.assertEqual((row.state, row.send_attempted, row.attempts), ('ready', False, 1))
                self.assertIsNotNone(row.next_attempt_at)
                self.assertNotIn('data', smtp.calls)
                self.assertEqual(self._receipts(), [])
                with self.factory.begin() as session:
                    session.get(AutoApplication, ledger_id).state = 'skipped'

    def test_change_seen_by_the_last_recheck_aborts_before_data(self):
        ledger_id, job_id = self._ready_live_row()
        original = auto_apply._blocked_before_data

        def applicant_tracks_the_job_meanwhile(factory, row_id, claim_token):
            self.assertEqual(len(self._receipts()), 1)
            with self.factory.begin() as session:
                session.add(JobApplication(profile_id=self.profile_id, job_id=job_id, status='open', auto_created=False))
            return original(factory, row_id, claim_token)

        smtp = FakeSmtp()
        with patch.object(auto_apply, '_blocked_before_data', applicant_tracks_the_job_meanwhile):
            self.assertEqual(self._send(ledger_id, smtp), 'deferred')
        self.assertNotIn('data', smtp.calls)
        self.assertIn('rset', smtp.calls)
        self.assertEqual(self._receipts(), [])
        row = self._row(ledger_id)
        self.assertEqual((row.state, row.send_attempted, row.claim_token), ('ready', False, None))
        with self.factory.begin() as session:
            session.get(AutoApplication, ledger_id).next_attempt_at = None
        self.assertEqual(self._send(ledger_id, FakeSmtp()), 'skipped')
        self.assertEqual(self._row(ledger_id).reason, 'already_tracked')

    def test_change_during_smtp_handshake_is_caught_under_the_lock(self):
        ledger_id, _job_id = self._ready_live_row()

        def switch_off():
            self._settings(enabled=False)

        smtp = FakeSmtp(hooks={'rcpt': switch_off})
        self.assertEqual(self._send(ledger_id, smtp), 'deferred')
        self.assertNotIn('data', smtp.calls)
        self.assertEqual(self._receipts(), [])
        self.assertEqual(self._row(ledger_id).send_attempted, False)

    def test_error_once_data_started_is_uncertain_and_never_retried(self):
        for name, smtp in (('disconnect', FakeSmtp(fail={'data': smtplib.SMTPServerDisconnected()})),
                           ('rejected', FakeSmtp(data_reply=(554, b'rejected')))):
            with self.subTest(name=name):
                ledger_id, job_id = self._ready_live_row(slug=f'unc{name}', email_to=f'jobs@unc{name}-werke.de')
                self.assertEqual(self._send(ledger_id, smtp), 'uncertain')
                row = self._row(ledger_id)
                self.assertEqual((row.state, row.send_attempted), ('uncertain', True))
                self.assertIn(job_id, [receipt.job_id for receipt in self._receipts()])
                retry = FakeSmtp()
                with patch.dict(os.environ, LIVE_ENV):
                    self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=retry))
                self.assertEqual(retry.calls, [])

    def test_stale_sending_rows_become_uncertain(self):
        ledger_id, _job_id = self._ready_live_row()
        with self.factory.begin() as session:
            row = session.get(AutoApplication, ledger_id)
            row.state, row.send_attempted = 'sending', True
            row.sending_started_at = utcnow() - timedelta(hours=1)
        self.assertEqual(auto_apply.reconcile_sending_once(session_factory=self.factory), 1)
        self.assertEqual(self._row(ledger_id).state, 'uncertain')

    def test_applicant_resolves_uncertain_rows(self):
        ledger_id, job_id = self._ready_live_row()
        self._send(ledger_id, FakeSmtp(fail={'data': TimeoutError()}))
        client = self._client()
        response = client.post(f'/api/v1/auto-apply/applications/{ledger_id}/resolve', json={'resolution': 'skipped'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['reason'], auto_apply.USER_SKIPPED)
        self.assertEqual(len(self._receipts()), 1, 'a plain skip keeps the receipt')
        self.assertEqual(client.post(f'/api/v1/auto-apply/applications/{ledger_id}/resolve',
                                     json={'resolution': 'sent'}).status_code, 409)

        other_id, other_job = self._ready_live_row(slug='orion', email_to='jobs@orion-werke.de')
        self._send(other_id, FakeSmtp(fail={'data': TimeoutError()}))
        response = client.post(f'/api/v1/auto-apply/applications/{other_id}/resolve',
                               json={'resolution': 'skipped', 'confirm_not_sent': True})
        self.assertEqual(response.json()['reason'], 'rearmed')
        self.assertEqual([receipt.job_id for receipt in self._receipts()], [job_id])

        with self.factory.begin() as session:
            row = session.get(AutoApplication, other_id)
            row.state, row.reason = 'needs_manual', auto_apply.FORM_READY
        response = client.post(f'/api/v1/auto-apply/applications/{other_id}/resolve', json={'resolution': 'sent'})
        self.assertEqual(response.json()['state'], 'sent')
        self.assertEqual(sorted(receipt.job_id for receipt in self._receipts()), sorted([job_id, other_job]))
        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == other_job)),
                'automated_application',
            )

    def test_auto_apply_places_sent_in_applied_and_manual_intervention_in_to_review(self):
        # Viewing a job creates a non-auto-created 'new' row; live send must still move it to Applied.
        ledger_id, job_id = self._ready_live_row(slug='viewed', email_to='jobs@viewed-werke.de')
        with self.factory.begin() as session:
            session.add(JobApplication(profile_id=self.profile_id, job_id=job_id, status='new', auto_created=False))
        self.assertEqual(self._send(ledger_id, FakeSmtp()), 'sent')
        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                'automated_application',
            )

        # An uncertain send ensures a missing Journey row is placed in To review ('new'),
        # while a nearby job already moved to Interview is not overwritten.
        uncertain_id, uncertain_job = self._ready_live_row(slug='uncertain-j', email_to='jobs@uncertain-j.de')
        self.assertEqual(self._send(uncertain_id, FakeSmtp(fail={'data': TimeoutError()})), 'uncertain')
        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == uncertain_job)),
                'new',
            )

        interview_job = self._add_job('interviewed', email_to='jobs@interviewed-werke.de')
        with self.factory.begin() as session:
            session.add(JobApplication(profile_id=self.profile_id, job_id=interview_job, status='interview',
                                       auto_created=False))
        with self.factory.begin() as session:
            auto_apply.ensure_job_in_review(session, self.profile_id, interview_job, utcnow())
            auto_apply.mark_job_applied_on_sent(session, self.profile_id, interview_job, utcnow())
        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == interview_job)),
                'interview',
            )


class ReviewRetentionTests(AutoApplyPostgresTestCase):
    """Applications waiting for the applicant stay visible in Journey while their posting is open."""

    def _review(self, slug: str, state: str | None, **values) -> int:
        job_id = self._add_job(slug, email_to=f'jobs@{slug}-werke.de')
        with self.factory.begin() as session:
            if state is not None:
                session.add(AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}', channel='email',
                    target=f'jobs@{slug}-werke.de', state=state, **{'mode': 'dry_run', **values}))
            auto_apply.ensure_job_in_review(session, self.profile_id, job_id, utcnow())
        return job_id

    def _in_review(self) -> set[int]:
        with self.factory() as session:
            return set(session.scalars(select(JobApplication.job_id).where(JobApplication.status == 'new')))

    def _reevaluate(self, decision: str) -> None:
        from hiring_scraper.app import job_search
        with self.factory.begin() as session:
            profile = session.get(UserProfile, self.profile_id)
            profile.match_index_version = job_search._profile_index_version(profile)
        with (self.factory.begin() as session,
              patch.object(job_search, 'evaluate_stored_new_application', return_value=decision)):
            job_search.reevaluate_profile_new_applications(session, session.get(UserProfile, self.profile_id))

    def test_matcher_removes_only_entries_nobody_waits_for(self):
        kept = {self._review(state.replace('_', '-'), state)
                for state in ('needs_manual', 'awaiting_approval', 'uncertain', 'failed', 'sending')}
        for slug, state in (('plain', None), ('skipped', 'skipped'), ('done', 'dry_run_done')):
            self._review(slug, state)
        self._reevaluate('retract')
        self.assertEqual(self._in_review(), kept)

    def test_pending_score_keeps_the_entry(self):
        job_id = self._review('pending', None)
        self._reevaluate('pending')
        self.assertEqual(self._in_review(), {job_id})

    def test_rescoring_the_profile_keeps_entries_until_each_job_is_checked(self):
        from hiring_scraper.app import job_search
        job_id = self._review('rescored', None)
        with self.factory.begin() as session:
            job_search.clear_profile_match_scores(session, self.profile_id)
        self.assertEqual(self._in_review(), {job_id})
        with self.factory() as session:
            self.assertIsNone(session.get(ProfileJobMatch, (self.profile_id, job_id)))

    def test_incremental_rematch_keeps_pending_and_removes_ineligible(self):
        from hiring_scraper.app import job_search
        job_id = self._review('rematch', None)
        real = job_search.compute_match
        for change, expected in (({'pending': True, 'eligible': True, 'score': 0}, {job_id}),
                                 ({'pending': False, 'eligible': False}, set())):
            with (self.factory.begin() as session, patch.object(
                    job_search, 'compute_match', side_effect=lambda *a, **k: {**real(*a, **k), **change})):
                session.execute(delete(ProfileJobMatch))
                job_search._refresh_application_matches_for_jobs(session, [job_id])
            self.assertEqual(self._in_review(), expected)

    def test_sweep_restores_missing_entries_of_open_jobs_only(self):
        self._settings(enabled=True)
        restored = self._review('restore', 'needs_manual')
        closed = self._review('closed', 'failed')
        other_mode = self._review('other-mode', 'failed', mode='live')
        decided = self._review('decided', 'uncertain')
        with self.factory.begin() as session:
            session.execute(delete(JobApplication).where(JobApplication.job_id != decided))
            session.execute(update(JobApplication).values(status='interview'))
            session.get(Job, closed).is_active = False
        for _ in range(2):
            auto_apply.retire_superseded_once(session_factory=self.factory)
            self.assertEqual(self._in_review(), {restored}, (closed, other_mode))
        with self.factory() as session:
            self.assertEqual(session.scalar(select(JobApplication.status).where(
                JobApplication.job_id == decided)), 'interview')

    def test_digest_reports_open_jobs_only(self):
        self._settings(enabled=True)
        self._review('digest-open', 'needs_manual', reason='captcha')
        closed = self._review('digest-closed', 'needs_manual', reason='captcha')
        expired = self._review('digest-expired', 'failed', reason='captcha')
        with self.factory.begin() as session:
            session.get(Job, closed).is_active = False
            session.get(Job, expired).raw_metadata = {'validThrough': '2020-01-01'}
        env = {**LIVE_ENV, 'RADIUS_AUTO_APPLY_NOTIFY_TO': APPLY_FROM}
        with patch.dict(os.environ, env):
            result = auto_apply.send_update_digest_once(session_factory=self.factory, smtp_connect=FakeSmtp())
        self.assertEqual((result['needs_attention'], result['failed']), (1, 0))


class JourneyQueueSyncTests(AutoApplyPostgresTestCase):
    """The auto-apply queue only keeps roles that are still open and not handled in Journey."""

    def _queued(self, slug: str, state: str, *, mode: str = 'dry_run', **values) -> tuple[int, int]:
        job_id = self._add_job(slug, email_to=f'jobs@{slug}-werke.de')
        with self.factory.begin() as session:
            row = AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                                  channel='email', target=f'jobs@{slug}-werke.de', mode=mode, state=state,
                                  **values)
            session.add(row)
            session.flush()
            return row.id, job_id

    def _journey(self, job_id: int) -> str | None:
        with self.factory() as session:
            return session.scalar(select(JobApplication.status).where(
                JobApplication.profile_id == self.profile_id, JobApplication.job_id == job_id))

    def test_sweep_retires_closed_removed_and_journey_handled_rows_only(self):
        closed, closed_job = self._queued('closed', 'awaiting_approval')
        removed, removed_job = self._queued('removed', 'needs_manual', reason=auto_apply.FORM_READY)
        applied, applied_job = self._queued('applied', 'dry_run_done')
        dismissed, dismissed_job = self._queued('dismissed', 'queued')
        fresh, _fresh_job = self._queued('fresh', 'awaiting_approval')
        new_stage, new_stage_job = self._queued('newstage', 'ready')
        attempted, attempted_job = self._queued('attempted', 'needs_manual', mode='live', reason='bounced',
                                                send_attempted=True)
        uncertain, uncertain_job = self._queued('uncertain', 'uncertain', mode='live', send_attempted=True)
        with self.factory.begin() as session:
            for job_id in (closed_job, attempted_job, uncertain_job):
                session.get(Job, job_id).is_active = False
            session.delete(session.get(Job, removed_job))
            now = utcnow()
            for job_id, status in ((applied_job, 'waiting_for_reply'), (dismissed_job, 'not_interested'),
                                   (new_stage_job, 'new')):
                session.add(JobApplication(profile_id=self.profile_id, job_id=job_id, status=status,
                                           created_at=now, updated_at=now))

        self.assertEqual(auto_apply.retire_superseded_once(session_factory=self.factory), 4)

        states = {ledger_id: (self._row(ledger_id).state, self._row(ledger_id).reason)
                  for ledger_id in (closed, removed, applied, dismissed, fresh, new_stage, attempted, uncertain)}
        self.assertEqual(states[closed], ('skipped', 'job_inactive'))
        self.assertEqual(states[removed], ('skipped', 'job_or_profile_missing'))
        self.assertEqual(states[applied], ('skipped', 'already_tracked'))
        self.assertEqual(states[dismissed], ('skipped', 'already_tracked'), 'stays reversible from Journey')
        self.assertEqual(states[fresh][0], 'awaiting_approval')
        self.assertEqual(states[new_stage][0], 'ready')
        self.assertEqual(states[attempted], ('needs_manual', 'bounced'), 'possibly sent rows are never retired')
        self.assertEqual(states[uncertain][0], 'uncertain')
        self.assertEqual(auto_apply.retire_superseded_once(session_factory=self.factory), 0, 'sweep is idempotent')

    def _blocked_form(self, slug: str, submit_clicked, **values) -> tuple[int, int]:
        job_id = self._add_job(slug)
        with self.factory.begin() as session:
            now = utcnow()
            row = AutoApplication(**{
                'profile_id': self.profile_id, 'job_id': job_id, 'vacancy_key': f'job:{job_id}', 'channel': 'form',
                'target': f'https://careers.kestrel-werke.de/{slug}', 'mode': 'live', 'state': 'needs_manual',
                'reason': 'CAPTCHA required', 'send_attempted': True, 'sending_started_at': now,
                'documents': {} if submit_clicked is None else {
                    'form_outcome': {'kind': 'captcha', 'submit_clicked': submit_clicked, 'evidence': '', 'url': ''}},
                **values,
            })
            session.add(row)
            session.flush()
            session.add(AutoApplySendReceipt(job_id=job_id, auto_application_id=row.id, created_at=now))
            return row.id, job_id

    def _move_in_journey(self, job_id: int, status: str) -> None:
        response = self._client().put(f'/api/v1/profiles/{self.profile_id}/applications/{job_id}', json={'status': status})
        self.assertEqual(response.status_code, 200, response.text)

    def test_dismissing_a_form_that_was_never_submitted_clears_it_and_its_reservation(self):
        dismissed, dismissed_job = self._blocked_form('dismissed', False)
        waiting, waiting_job = self._blocked_form('waiting', False)
        self._move_in_journey(dismissed_job, 'not_interested')
        row = self._row(dismissed)
        self.assertEqual((row.state, row.reason, row.send_attempted), ('skipped', 'already_tracked', False))
        self.assertEqual(self._row(waiting).state, 'needs_manual')
        self.assertEqual({receipt.job_id for receipt in self._receipts()}, {waiting_job})
        with self.factory() as session:
            self.assertEqual(auto_apply.live_sends_today(session, self.profile_id), 0, 'nothing was sent')
        self.assertEqual(auto_apply.retire_superseded_once(session_factory=self.factory), 0, 'sweep is idempotent')

    def test_applied_or_rejected_blocked_forms_leave_the_queue_but_keep_their_receipt(self):
        for status in ('waiting_for_reply', 'rejected'):
            with self.subTest(status=status):
                ledger_id, job_id = self._blocked_form(status.replace('_', ''), False)
                self._move_in_journey(job_id, status)
                self.assertEqual((self._row(ledger_id).state, self._row(ledger_id).reason), ('skipped', 'already_tracked'))
                self.assertIn(job_id, {receipt.job_id for receipt in self._receipts()})

    def test_dismissal_never_releases_a_form_that_may_have_been_submitted(self):
        cases = {
            'clicked': self._blocked_form('clicked', True),
            'uncertain': self._blocked_form('uncertainclick', 'uncertain'),
            'legacy': self._blocked_form('legacyform', None),
            'crashed': self._blocked_form('crashedform', False, state='uncertain'),
            'running': self._blocked_form('runningform', False, claim_token=str(uuid.uuid4())),
            'bounced': self._blocked_form('bouncedmail', False, channel='email', reason='bounced'),
        }
        for name, (ledger_id, job_id) in cases.items():
            with self.subTest(name=name):
                before = self._row(ledger_id).state
                self._move_in_journey(job_id, 'not_interested')
                self.assertEqual((self._row(ledger_id).state, self._row(ledger_id).send_attempted), (before, True))
                self.assertIn(job_id, {receipt.job_id for receipt in self._receipts()})

    def test_blocked_form_stays_while_the_applicant_is_still_working_on_it(self):
        ledger_id, job_id = self._blocked_form('inprogress', False)
        self._move_in_journey(job_id, 'open')
        self.assertEqual(self._row(ledger_id).state, 'needs_manual')
        self._move_in_journey(job_id, 'not_interested')
        self.assertEqual(self._row(ledger_id).state, 'skipped')

    def test_moving_a_job_in_journey_removes_it_from_the_queue_at_once(self):
        moved, moved_job = self._queued('moved', 'awaiting_approval', mode='live')
        other, _other_job = self._queued('other', 'awaiting_approval', mode='live')
        client = self._client()
        response = client.put(f'/api/v1/profiles/{self.profile_id}/applications/{moved_job}',
                              json={'status': 'waiting_for_reply'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((self._row(moved).state, self._row(moved).reason), ('skipped', 'already_tracked'))
        self.assertEqual(self._row(other).state, 'awaiting_approval')

    def test_start_application_moves_untracked_job_to_in_progress_and_out_of_the_queue(self):
        started, started_job = self._queued('started', 'preparing', mode='live')
        client = self._client()
        response = client.post(f'/api/v1/profiles/{self.profile_id}/applications/{started_job}/start')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._journey(started_job), 'open')
        self.assertEqual((self._row(started).state, self._row(started).reason), ('skipped', 'already_tracked'))

        later_job = self._add_job('later', email_to='jobs@later-werke.de')
        with self.factory.begin() as session:
            now = utcnow()
            session.add(JobApplication(profile_id=self.profile_id, job_id=later_job, status='waiting_for_reply',
                                       created_at=now, updated_at=now))
        response = client.post(f'/api/v1/profiles/{self.profile_id}/applications/{later_job}/start')
        self.assertEqual(response.json()['status'], 'waiting_for_reply', 'never moves a job backwards')

        closed_job = self._add_job('closedstart', email_to='jobs@closedstart-werke.de')
        with self.factory.begin() as session:
            session.get(Job, closed_job).is_active = False
        response = client.post(f'/api/v1/profiles/{self.profile_id}/applications/{closed_job}/start')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self._journey(closed_job))

    def test_not_interested_in_auto_apply_is_mirrored_in_journey(self):
        client = self._client()
        for state in ('queued', 'awaiting_approval', 'dry_run_done'):
            ledger_id, job_id = self._queued(f'skip{state.replace("_", "")}', state)
            response = client.post(f'/api/v1/auto-apply/applications/{ledger_id}/resolve',
                                   json={'resolution': 'skipped'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['reason'], auto_apply.USER_SKIPPED)
            self.assertEqual(self._journey(job_id), 'not_interested')

        tracked, tracked_job = self._queued('tracked', 'awaiting_approval')
        with self.factory.begin() as session:
            now = utcnow()
            session.add(JobApplication(profile_id=self.profile_id, job_id=tracked_job, status='interview',
                                       created_at=now, updated_at=now))
        client.post(f'/api/v1/auto-apply/applications/{tracked}/resolve', json={'resolution': 'skipped'})
        self.assertEqual(self._journey(tracked_job), 'interview', 'a skip never overwrites a Journey stage')

        attempted, _ = self._queued('readyattempted', 'ready', mode='live', send_attempted=True)
        response = client.post(f'/api/v1/auto-apply/applications/{attempted}/resolve', json={'resolution': 'skipped'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self._row(attempted).state, 'ready')


class ReminderTests(AutoApplyPostgresTestCase):
    NOTIFY_ENV = {**SMTP_ENV, 'RADIUS_AUTO_APPLY_NOTIFY_TO': APPLY_FROM,
                  'RADIUS_PUBLIC_URL': 'https://radius.example.org/'}

    def _form_ready(self, slug: str) -> int:
        job_id = self._add_job(slug)
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            self._plan_and_prepare()
        (row,) = self._rows(job_id)
        self.assertEqual(row.reason, auto_apply.FORM_READY)
        return row.id

    def _notify(self, smtp: FakeSmtp, env: dict | None = None) -> int:
        with patch.dict(os.environ, env or self.NOTIFY_ENV):
            return auto_apply.send_form_ready_notifications_once(session_factory=self.factory, smtp_connect=smtp)

    def test_one_digest_to_the_own_address_and_one_reminder_per_job(self):
        first, second = self._form_ready('formone'), self._form_ready('formtwo')
        smtp = FakeSmtp()
        self.assertEqual(self._notify(smtp), 2)
        self.assertEqual(smtp.recipients, [APPLY_FROM])
        digest = email.message_from_bytes(smtp.messages[0], policy=policy.default)
        self.assertIn('2 need attention', digest['Subject'])
        with self.factory() as session:
            self.assertIsNotNone(session.get(AutoApplyNotification, digest['Message-ID']))
            self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyNotifiedJob)), 2)
        self.assertEqual(self._row(first).notified_at is not None, True)
        again = FakeSmtp()
        self.assertEqual(self._notify(again), 0)
        self.assertEqual(again.calls, [])
        job_id = self._row(second).job_id
        with self.factory.begin() as session:
            session.get(AutoApplication, second).state = 'skipped'
            session.add(AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=f'x:{job_id}',
                                        channel='form', target='https://careers.kestrel-werke.de/formtwo',
                                        mode='dry_run', state='needs_manual', reason=auto_apply.FORM_READY))
        self.assertEqual(self._notify(again), 0)
        self.assertEqual(again.calls, [])

    def test_reminders_need_enabled_and_an_owned_recipient(self):
        self._form_ready('formgate')
        smtp = FakeSmtp()
        self.assertEqual(self._notify(smtp, {**SMTP_ENV, 'RADIUS_AUTO_APPLY_NOTIFY_TO': 'boss@kestrel-werke.de'}), 0)
        self._settings(enabled=False)
        self.assertEqual(self._notify(smtp), 0)
        self.assertEqual(smtp.calls, [])

    def test_failed_digest_is_retried_with_backoff(self):
        ledger_id = self._form_ready('formfail')
        self.assertEqual(self._notify(FakeSmtp(fail={'data': smtplib.SMTPServerDisconnected()})), 0)
        row = self._row(ledger_id)
        self.assertEqual((row.notify_attempts, row.notified_at, row.notify_claimed_at), (1, None, None))
        self.assertGreater(row.notify_next_attempt_at, utcnow())
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyNotifiedJob)), 0)
        with self.factory.begin() as session:
            session.get(AutoApplication, ledger_id).notify_next_attempt_at = None
        self.assertEqual(self._notify(FakeSmtp()), 1)
        self.assertEqual(auto_apply.notification_status(self._row(ledger_id), True), 'sent')

    def _alert(self, smtp, env=None):
        with patch.dict(os.environ, env or self.NOTIFY_ENV):
            return auto_apply.send_top_match_alert_once(session_factory=self.factory, smtp_connect=smtp)

    def test_top_match_alert_waits_for_documents_and_is_sent_once(self):
        self._settings(enabled=True, manual_score=85, digest_last_sent_at=utcnow())
        ready = self._add_job('topready', title='Principal Engineer', score=92)
        self._add_job('topunready', title='Data Engineer', score=95)
        weaker = self._add_job('weaker', title='Platform Engineer', score=80)
        self._add_ready_docs(weaker)
        smtp = FakeSmtp()
        self.assertEqual(self._alert(smtp), 0)
        self.assertEqual(smtp.calls, [])
        self._add_ready_docs(ready)
        self.assertEqual(self._alert(smtp), 1)
        self.assertEqual(smtp.recipients, [APPLY_FROM])
        alert = email.message_from_bytes(smtp.messages[0], policy=policy.default)
        self.assertIn('1 top match ready to apply', alert['Subject'])
        text = alert.get_body(preferencelist=('plain',)).get_content()
        self.assertIn(f'https://radius.example.org/jobs/{ready}', text)
        self.assertNotIn('Data Engineer', text)
        again = FakeSmtp()
        self.assertEqual(self._alert(again), 0)
        self.assertEqual(again.calls, [])
        with self.factory() as session:
            self.assertEqual(session.scalars(select(AutoApplyNotifiedJob.job_id)).all(), [ready])

    def test_failed_top_match_alert_backs_off_and_is_sent_later(self):
        self._settings(enabled=True, manual_score=85)
        self._add_ready_docs(self._add_job('topfail', score=92))
        self.assertEqual(self._alert(FakeSmtp(fail={'data': smtplib.SMTPServerDisconnected()})), 0)
        waiting = FakeSmtp()
        self.assertEqual(self._alert(waiting), 0)
        self.assertEqual(waiting.calls, [])
        self._settings(digest_last_attempt_at=utcnow() - auto_apply.DIGEST_FAILURE_BACKOFF)
        self.assertEqual(self._alert(waiting), 1)

    def test_top_match_alert_needs_auto_apply_and_an_owned_recipient(self):
        self._settings(enabled=False, manual_score=85)
        self._add_ready_docs(self._add_job('topgate', score=92))
        smtp = FakeSmtp()
        self.assertEqual(self._alert(smtp), 0)
        self._settings(enabled=True)
        self.assertEqual(self._alert(smtp, {**self.NOTIFY_ENV, 'RADIUS_AUTO_APPLY_NOTIFY_TO': 'boss@kestrel-werke.de'}), 0)
        self.assertEqual(smtp.calls, [])
        self.assertEqual(self._alert(smtp), 1)

    def test_batched_digest_groups_applied_failed_attention_and_high_matches(self):
        self._settings(enabled=True, manual_score=85, digest_interval_hours=12)
        sent_job = self._add_job('appliedjob', company='Alpha GmbH', title='Backend Engineer', score=76)
        failed_job = self._add_job('failedjob', company='Beta GmbH', title='Platform Engineer', score=72)
        uncertain_job = self._add_job('uncertainjob', company='Gamma GmbH', title='Data Engineer', score=71)
        attention_job = self._add_job('attentionjob', company='Delta GmbH', title='Product Engineer', score=74)
        high_job = self._add_job('highjob', company='Epsilon GmbH', title='Principal Engineer', score=92)
        now = utcnow()
        with self.factory.begin() as session:
            sent_job_row = session.get(Job, sent_job)
            session.get(Job, failed_job).first_seen_at = now - timedelta(days=2)
            session.get(Job, high_job).location_text = 'Berlin & <Remote>'
            session.add_all([
                DiscoveryRun(company_id=sent_job_row.employer_company_id, started_at=now - timedelta(hours=2),
                             finished_at=now - timedelta(hours=1), status='completed', jobs_found=4),
                ScanRun(feed_id=sent_job_row.feed_id, started_at=now - timedelta(hours=2),
                        finished_at=now - timedelta(hours=1), status='completed', item_count=4),
                ApplicationEmail(account_id='acc1', folder='INBOX', uidvalidity=1, uid=101,
                                 from_address='hr@alpha.de', subject='Interview invite',
                                 received_at=now - timedelta(hours=3), kind='interview', state='suggested'),
                ApplicationEmail(account_id='acc1', folder='INBOX', uidvalidity=1, uid=102,
                                 from_address='hr@beta.de', subject='Application received',
                                 received_at=now - timedelta(hours=2), kind='acknowledgement', state='info'),
                AutoApplication(profile_id=self.profile_id, job_id=sent_job, vacancy_key=f'job:{sent_job}',
                                channel='email', target='jobs@alpha.de', mode='live', state='sent',
                                send_attempted=True, sent_at=now, planned_score=76),
                AutoApplication(profile_id=self.profile_id, job_id=failed_job, vacancy_key=f'job:{failed_job}',
                                channel='email', target='jobs@beta.de', mode='live', state='failed',
                                reason='SMTP rejected', planned_score=72),
                AutoApplication(profile_id=self.profile_id, job_id=uncertain_job, vacancy_key=f'job:{uncertain_job}',
                                channel='form', target='https://gamma.example.org/apply', mode='live', state='uncertain',
                                send_attempted=True, reason='Browser timed out', planned_score=71),
                AutoApplication(profile_id=self.profile_id, job_id=attention_job, vacancy_key=f'job:{attention_job}',
                                channel='form', target='https://delta.example.org/apply', mode='live',
                                state='needs_manual', send_attempted=True, reason='CAPTCHA required', planned_score=74),
            ])
        smtp = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            result = auto_apply.send_update_digest_once(session_factory=self.factory, smtp_connect=smtp,
                                                        respect_interval=False)
        self.assertEqual(result, {'sent': 5, 'applied': 1, 'failed': 2, 'needs_attention': 1, 'high_matches': 1})
        self.assertEqual(len(smtp.messages), 1, 'all updates must arrive in one batched email')
        digest = email.message_from_bytes(smtp.messages[0], policy=policy.default)
        self.assertIn('1 applied', digest['Subject'])
        self.assertIn('2 failed/check status', digest['Subject'])
        self.assertIn('1 needs attention', digest['Subject'])
        self.assertIn('1 high match', digest['Subject'])
        plain = digest.get_body(preferencelist=('plain',)).get_content()
        rich = digest.get_body(preferencelist=('html',)).get_content()
        self.assertIn('New postings (24h): 4 · 4 active · 4 ≥ 60 · 1 ≥ 85', plain)
        for label, value in (('New postings (24h)', '4 · 4 active · 4 ≥ 60 · 1 ≥ 85'),
                             ('Checked (24h)', '1 companies · 1 feeds'),
                             ('Auto-sent (24h)', '1 · 1 email · 0 website'),
                             ('Queue (dry run)', '1 needs manual · 1 uncertain · 1 failed'),
                             ('Inbox replies (24h)', '2 · 1 interview · 1 acknowledgement')):
            self.assertIn(f'{label}: {value}', plain)
            self.assertRegex(rich, rf'<th[^>]*>{re.escape(label)}</th><td[^>]*>{re.escape(value)}</td>')
        self.assertIn('Sent today (UTC): 1/25', plain)
        self.assertIn(now.strftime('sent %Y-%m-%d %H:%M UTC'), plain)
        self.assertIn('Berlin & <Remote>', plain)
        self.assertIn('Berlin &amp; &lt;Remote&gt;', rich)
        self.assertIn('<th style=', rich)
        self.assertEqual(rich.count('<tr><td'), 5, 'one table row per role')
        for status, job_id, title in (('Applied', sent_job, 'Backend Engineer'),
                                      ('Failed', failed_job, 'Platform Engineer'),
                                      ('Check status', uncertain_job, 'Data Engineer'),
                                      ('Needs attention', attention_job, 'Product Engineer'),
                                      ('High match', high_job, 'Principal Engineer')):
            link = f'https://radius.example.org/jobs/{job_id}?profile_id={self.profile_id}'
            self.assertRegex(plain, rf'{re.escape(status)}\s+\d+\s+{re.escape(title)} — ')
            self.assertIn(link, plain)
            self.assertRegex(rich, rf'<td[^>]*>{status}</td><td[^>]*><a href="{re.escape(link)}">{title}</a></td>')
        self.assertIn('CAPTCHA required', plain)
        self.assertNotIn('Applications submitted automatically', plain)
        for employer_link in ('gamma.example.org', 'delta.example.org', 'careers.kestrel-werke.de'):
            self.assertNotIn(employer_link, plain)
            self.assertNotIn(employer_link, rich)
        with self.factory() as session:
            self.assertIsNotNone(session.get(AutoApplyNotification, digest['Message-ID']))
            self.assertIsNotNone(session.get(AutoApplyNotifiedJob, high_job))
        again = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            self.assertEqual(auto_apply.send_update_digest_once(session_factory=self.factory, smtp_connect=again)['sent'], 0)
        self.assertEqual(again.calls, [])

    def test_batched_digest_respects_12h_interval_and_batches_instead_of_single_emails(self):
        self._settings(enabled=True, digest_interval_hours=12)
        first_job = self._add_job('batch1', company='One GmbH', score=74)
        second_job = self._add_job('batch2', company='Two GmbH', score=75)
        now = utcnow()
        with self.factory.begin() as session:
            session.add(AutoApplication(profile_id=self.profile_id, job_id=first_job, vacancy_key=f'job:{first_job}',
                                        channel='email', target='jobs@one.de', mode='live', state='sent',
                                        send_attempted=True, sent_at=now, updated_at=now, created_at=now))
        early = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            self.assertEqual(auto_apply.send_update_digest_once(
                session_factory=self.factory, smtp_connect=early, respect_interval=True)['sent'], 0)
        self.assertEqual(early.calls, [])

        with self.factory.begin() as session:
            first_row = self._rows(first_job)[0]
            row_in_db = session.get(AutoApplication, first_row.id)
            row_in_db.sent_at = row_in_db.updated_at = row_in_db.created_at = now - timedelta(hours=13)
            session.add(AutoApplication(profile_id=self.profile_id, job_id=second_job, vacancy_key=f'job:{second_job}',
                                        channel='email', target='jobs@two.de', mode='live', state='failed',
                                        reason='SMTP rejected', updated_at=now, created_at=now))
        batch = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            res = auto_apply.send_update_digest_once(session_factory=self.factory, smtp_connect=batch,
                                                     respect_interval=True)
        self.assertEqual(res['sent'], 2)
        self.assertEqual(len(batch.messages), 1)

        third_job = self._add_job('batch3', company='Three GmbH', score=93)
        too_soon = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            self.assertEqual(auto_apply.send_update_digest_once(
                session_factory=self.factory, smtp_connect=too_soon, respect_interval=True)['sent'], 0)
        self.assertEqual(too_soon.calls, [])

        with self.factory.begin() as session:
            settings = session.get(AutoApplySettings, 1)
            settings.digest_last_sent_at = now - timedelta(hours=12, minutes=1)
            settings.digest_last_attempt_at = now - timedelta(hours=12, minutes=1)
        next_batch = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            res2 = auto_apply.send_update_digest_once(session_factory=self.factory, smtp_connect=next_batch,
                                                      respect_interval=True)
        self.assertEqual(res2['high_matches'], 1)
        self.assertEqual(len(next_batch.messages), 1)
        with self.factory() as session:
            self.assertIsNotNone(session.get(AutoApplyNotifiedJob, third_job))

    def test_digest_deduplicates_cross_source_roles_across_sections(self):
        self._settings(enabled=True)
        ledger_job = self._add_job(
            'dig-ledger', company='Fraunhofer-Gesellschaft', title='AI Quality Prediction Thesis',
            url='https://jobs.fraunhofer.de/job/Aachen/12345/', score=75,
        )
        dup_high = self._add_job(
            'dig-high-dup', company='Fraunhofer-Gesellschaft e.V.', title='AI Quality Prediction Thesis (m/w/d)',
            url='https://www.arbeitsagentur.de/jobsuche/jobdetail/12345', score=92,
        )
        tracked_a = self._add_job(
            'dig-tr-a', company='Nova Labs GmbH', title='ML Engineer', url='https://nova.example/jobs/1', score=91,
        )
        tracked_b = self._add_job(
            'dig-tr-b', company='Nova Labs', title='ML Engineer (w/m/d)', url='https://board.example/jobs/9', score=91,
        )
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=ledger_job, vacancy_key=f'job:{ledger_job}',
                company_keys=['fraunhofer gesellschaft'], channel='form',
                target='https://jobs.fraunhofer.de/job/Aachen/12345/', mode='dry_run',
                state='needs_manual', reason=auto_apply.FORM_READY,
            ))
            session.add(JobApplication(profile_id=self.profile_id, job_id=tracked_a, status='waiting_for_reply',
                                       auto_created=False))
        smtp = FakeSmtp()
        with patch.dict(os.environ, self.NOTIFY_ENV):
            result = auto_apply.send_update_digest_once(
                session_factory=self.factory, smtp_connect=smtp, respect_interval=False,
            )
        self.assertEqual(result['needs_attention'], 1)
        self.assertEqual(result['high_matches'], 0, (result, dup_high, tracked_b))


class RadiusJobUrlTests(unittest.TestCase):
    def test_links_need_a_public_base_url(self):
        for base, expected in (('https://jobs.example.org/', 'https://jobs.example.org/jobs/7?profile_id=1'),
                               ('https://jobs.example.org/radius', 'https://jobs.example.org/radius/jobs/7?profile_id=1'),
                               ('', ''), ('javascript:alert(1)', ''), ('https://user:pw@jobs.example.org', ''),
                               ('https://jobs.example.org/?x=1', '')):
            with self.subTest(base=base), patch.dict(os.environ, {'RADIUS_PUBLIC_URL': base}):
                self.assertEqual(auto_apply.radius_job_url(7, 1), expected)
        with patch.dict(os.environ, {'RADIUS_PUBLIC_URL': 'https://jobs.example.org'}):
            self.assertEqual(auto_apply.radius_job_url(7), 'https://jobs.example.org/jobs/7')
            self.assertEqual(auto_apply.radius_job_url(None, 1), '')


class SheetImportTests(AutoApplyPostgresTestCase):
    def _import(self, payload: bytes | Exception):
        def fetch(_url):
            if isinstance(payload, Exception):
                raise payload
            return payload
        return auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=fetch)

    def test_matching_does_not_load_the_job_inventory(self):
        target = self._add_job('target', title='Product Owner')
        for i in range(12):
            self._add_job(f'unrelated{i}')
        rows = parse_sheet_csv('Puesto,Empresa\nProduct Owner,Target Werke\n')
        loaded_jobs = []

        def loaded(_session, instance):
            if isinstance(instance, Job):
                loaded_jobs.append(instance.id)

        event.listen(self.factory, 'loaded_as_persistent', loaded)
        try:
            result = auto_apply._match_sheet_rows(self.factory, rows, batch_size=2)
        finally:
            event.remove(self.factory, 'loaded_as_persistent', loaded)
        self.assertEqual(list(result.values()), [target])
        self.assertEqual(loaded_jobs, [], 'matching must return IDs without hydrating Job objects')

    def test_unrelated_inventory_does_not_increase_matching_work(self):
        target = self._add_job('target', title='Product Owner')
        rows = parse_sheet_csv('Puesto,Empresa\nProduct Owner,Target Werke\nMissing Role,Absent\n')
        measurements = []
        first = 1
        for last in (1000, 8000):
            with self.engine.begin() as connection:
                connection.execute(text("""
                    INSERT INTO jobs(feed_id, external_id, title, url, description, raw_metadata, enrichment,
                                     first_seen_at, last_seen_at, is_active, is_remote, missing_complete_scans)
                    SELECT (SELECT min(id) FROM job_feeds), 'bulk-' || g, 'Unrelated ' || g,
                           'https://example.org/jobs/' || g, repeat('Description. ', 100), '{}', '{}',
                           now(), now(), true, false, 0
                    FROM generate_series(CAST(:first AS integer), CAST(:last AS integer)) g
                """), {'first': first, 'last': last})
                sheet_matching.backfill_keys(connection)
                connection.execute(text('ANALYZE jobs'))
                connection.execute(text('ANALYZE job_sheet_match_keys'))
            first = last + 1
            statements = []

            def record(_connection, _cursor, statement, parameters, _context, many):
                if not many and statement.lstrip().upper().startswith('SELECT'):
                    statements.append((statement, parameters))

            event.listen(self.engine, 'before_cursor_execute', record)
            try:
                self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 100).values()), [target, None])
            finally:
                event.remove(self.engine, 'before_cursor_execute', record)
            buffers = 0
            with self.engine.connect() as connection:
                for statement, parameters in statements:
                    plan = connection.exec_driver_sql(
                        'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + statement, parameters).scalar_one()[0]['Plan']
                    buffers += plan.get('Shared Hit Blocks', 0) + plan.get('Shared Read Blocks', 0)
            measurements.append((len(statements), buffers))
        self.assertEqual(measurements[1][0], measurements[0][0], measurements)
        self.assertLessEqual(measurements[1][1], measurements[0][1] * 1.5 + 30, measurements)

    def test_indexed_matching_preserves_url_precedence_active_and_oldest(self):
        url = 'https://example.org/jobs/42'
        oldest = self._add_job('oldest', title='Unrelated', url=url + '/?utm_source=old')
        newer = self._add_job('newer', title='Unrelated', url=url)
        pair = self._add_job('pair', company='Acme GmbH', title='Product Owner (m/w/d)')
        rows = parse_sheet_csv(f'Puesto,Empresa,Link\nProduct Owner,Acme,{url}\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 1).values()), [oldest])
        with self.factory.begin() as session:
            session.get(Job, oldest).is_active = False
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 1).values()), [newer])
        with self.factory.begin() as session:
            session.get(Job, newer).is_active = False
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 1).values()), [oldest])
        rows = parse_sheet_csv('Puesto,Empresa\nProduct Owner,Acme\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 1).values()), [pair])

    def test_indexed_matching_uses_current_company_names_and_board_metadata(self):
        target = self._add_job('board', company='Board', title='Product Manager (f/m/d)')
        with self.factory.begin() as session:
            job = session.get(Job, target)
            job.employer_company_id = None
            job.feed.company.category = 'job_board_source'
            job.raw_metadata = {'company_name': '  AuWerk r.e.  ', 'apply_url': 'https://auwerk.example.org/apply/1'}
            source_changes.jobs_changed(session, [target])
        rows = parse_sheet_csv('Puesto,Empresa,Link\nProduct Manager,AuWerk r.e.,\nOther,Other,https://auwerk.example.org/apply/1\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 2).values()), [target, target])
        with self.factory.begin() as session:
            company = session.get(Job, target).feed.company
            company.name, company.category = 'Renamed Employer', None
            source_changes.companies_changed(session, [company.id])
        rows = parse_sheet_csv('Puesto,Empresa\nProduct Manager,Renamed Employer\nProduct Manager,AuWerk r.e.\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 2).values()), [target, None])

    def test_job_changes_replace_keys_atomically_and_backfill_uses_the_same_rules(self):
        from hiring_scraper.app.models import JobSheetMatchKey
        target = self._add_job('changed', company='Acme', title='Old Role', url='https://acme.example.org/old')
        old_rows = parse_sheet_csv('Puesto,Empresa,Link\nOld Role,Acme,https://acme.example.org/old\n')
        new_rows = parse_sheet_csv('Puesto,Empresa,Link\nNew Role,Acme,https://acme.example.org/new\n')
        with self.factory() as session:
            job = session.get(Job, target)
            job.title, job.url = 'New Role', 'https://acme.example.org/new'
            source_changes.jobs_changed(session, [target])
            session.rollback()
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, old_rows, 1).values()), [target])
        with self.factory.begin() as session:
            job = session.get(Job, target)
            job.title, job.url = 'New Role', 'https://acme.example.org/new'
            source_changes.jobs_changed(session, [target])
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, old_rows, 1).values()), [None])
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, new_rows, 1).values()), [target])
        with self.engine.begin() as connection:
            connection.execute(JobSheetMatchKey.__table__.delete())
            sheet_matching.backfill_keys(connection, batch_size=1)
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, new_rows, 1).values()), [target])
        with self.factory.begin() as session:
            session.delete(session.get(Job, target))
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(JobSheetMatchKey)), 0)

    def test_job_writes_from_an_older_worker_are_reconciled_before_matching(self):
        target = self._add_job('rolling', company='Acme', title='Old Role', url='https://acme.example.org/old')
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE jobs SET title = 'New Role', url = 'https://acme.example.org/new' "
                                    'WHERE id = :id'), {'id': target})
            inserted = connection.execute(text("""
                INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, enrichment,
                                  first_seen_at, last_seen_at, is_active, missing_complete_scans)
                SELECT feed_id, 'new-from-old-worker', 'Other Role', 'https://acme.example.org/other',
                       false, '{}', '{}', now(), now(), true, 0 FROM jobs WHERE id = :id RETURNING id
            """), {'id': target}).scalar_one()
        rows = parse_sheet_csv('Puesto,Empresa,Link\nNew Role,Acme,https://acme.example.org/new\n'
                               'Other Role,Acme,https://acme.example.org/other\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, rows, 1).values()), [target, inserted])
        old_rows = parse_sheet_csv('Puesto,Empresa,Link\nOld Role,Acme,https://acme.example.org/old\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, old_rows, 1).values()), [None])

    def test_running_import_does_not_replace_the_last_good_import_with_zero_rows(self):
        self._settings(sheet_url=SHEET_URL)
        self._import(SAMPLE_CSV.encode())
        with auto_apply._SHEET_IMPORT_INFLIGHT:
            result = self._import(b'Puesto,Empresa\n')
        self.assertTrue(result['coalesced'])
        with self.factory() as session:
            self.assertEqual(session.get(AutoApplySettings, 1).sheet_row_count, 5)
            self.assertEqual(session.scalar(select(func.count()).select_from(ExternalApplication)), 5)

    def test_an_old_worker_change_after_reconciliation_cannot_match_stale_keys(self):
        target = self._add_job('concurrent', company='Acme', title='Old Role', url='https://acme.example.org/old')
        reconcile = sheet_matching.refresh_pending

        def reconcile_then_change(*args):
            reconcile(*args)
            with self.engine.begin() as connection:
                connection.execute(text("UPDATE jobs SET title = 'New Role', url = 'https://acme.example.org/new' "
                                        'WHERE id = :id'), {'id': target})

        old_rows = parse_sheet_csv('Puesto,Empresa,Link\nOld Role,Acme,https://acme.example.org/old\n')
        with patch.object(sheet_matching, 'refresh_pending', reconcile_then_change):
            self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, old_rows, 1).values()), [None])
        new_rows = parse_sheet_csv('Puesto,Empresa,Link\nNew Role,Acme,https://acme.example.org/new\n')
        self.assertEqual(list(auto_apply._match_sheet_rows(self.factory, new_rows, 1).values()), [target])

    def test_import_matches_jobs_syncs_stages_and_never_stores_notes(self):
        auwerk = self._add_job('auwerk', url='https://jobs.auwerk.example.org/job/99')
        acme = self._add_job('acme', url='https://acme.example.org/jobs/1')
        with self.factory.begin() as session:
            session.add(JobApplication(profile_id=self.profile_id, job_id=acme, status='accepted', auto_created=False))
        self._settings(sheet_url=SHEET_URL)
        result = self._import(SAMPLE_CSV.encode())
        self.assertEqual((result['imported'], result['matched']), (5, 2))
        with self.factory() as session:
            stages = dict(session.execute(select(JobApplication.job_id, JobApplication.status)).all())
            stored = repr([row.__dict__ for row in session.scalars(select(ExternalApplication))])
            self.assertFalse(auto_apply.sheet_is_stale(session.get(AutoApplySettings, 1)))
        self.assertEqual(stages[auwerk], 'waiting_for_reply')
        self.assertEqual(stages[acme], 'accepted', 'an explicit decision is never overwritten')
        self.assertNotIn('INVENTED_SECRET_PASSWORD_999', stored)
        self.assertNotIn('INVENTED_SALARY_NOTE_888', stored)
        body = self._client().get('/api/v1/auto-apply').text
        self.assertNotIn('INVENTED', body)

    def test_failed_import_keeps_the_last_good_rows_and_defers_live_email(self):
        job_id = self._add_job('stalejob', email_to='jobs@stalejob-werke.de')
        self._settings(sheet_url=SHEET_URL)
        self._import(SAMPLE_CSV.encode())
        with self.assertRaises(RuntimeError):
            self._import(OSError('network down'))
        with self.assertRaises(RuntimeError):
            self._import(b'Puesto,Empresa\n')
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(ExternalApplication)), 5)
            settings = session.get(AutoApplySettings, 1)
            self.assertIn('ValueError', settings.sheet_last_error)
            self.assertTrue(auto_apply.sheet_is_stale(settings))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(job_id).reason, 'sheet_stale')
            self.assertTrue(self._check(job_id, mode='dry_run').eligible)

    def test_unmatched_dated_rows_count_toward_momentum_once(self):
        self._settings(sheet_url=SHEET_URL)
        self._import(SAMPLE_CSV.encode())
        self._import(SAMPLE_CSV.encode())
        with self.factory() as session:
            events = session.execute(select(ApplicationMomentumEvent.sheet_row_key, ApplicationMomentumEvent.event_type)
                                     .where(ApplicationMomentumEvent.source == 'sheet')).all()
        self.assertEqual(len(events), len(set(events)))
        self.assertEqual(sorted(kind for _key, kind in events), ['applied', 'applied', 'applied', 'interview'])


class ApiAndWorkerTests(AutoApplyPostgresTestCase):
    def test_form_attempts_share_the_email_daily_budget(self):
        candidate = self._add_job('budgetcandidate', email_to='jobs@kestrel-werke.de')
        other = self._add_job('browserattempt')
        self._settings(enabled=True, mode='live', daily_limit=1)
        with self.factory.begin() as session:
            session.add(AutoApplication(profile_id=self.profile_id, job_id=other, vacancy_key=f'job:{other}',
                                        company_keys=[], mode='live', channel='form', target='https://kestrel-werke.de',
                                        state='sending', send_attempted=True, sending_started_at=utcnow()))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._check(candidate).reason, 'daily_limit_reached')

    def _add_manual_row(self, job_id, *, mode='live', **values):
        with self.factory.begin() as session:
            row = AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                                  company_keys=[], mode=mode, channel='email', target='jobs@fixture-werke.de',
                                  state='needs_manual', reason='Documents need review', **values)
            session.add(row)
            session.flush()
            return row.id

    def _used_today(self) -> int:
        return self._client().get('/api/v1/auto-apply').json()['counts']['used_today']

    def test_only_sent_applications_use_the_daily_limit(self):
        candidate = self._add_job('limitcandidate', email_to='jobs@kestrel-werke.de')
        other = self._add_job('limitother', company='Fixture Werke GmbH')
        self._settings(enabled=True, mode='live', daily_limit=1)
        now, yesterday = utcnow(), utcnow() - timedelta(days=1)
        row_id = self._add_manual_row(other)
        cases = (
            ('needs review', dict(state='needs_manual'), 0),
            ('blocked website', dict(state='needs_manual', send_attempted=True, sending_started_at=now), 0),
            ('unclear outcome', dict(state='uncertain', send_attempted=True, sending_started_at=now), 0),
            ('completed by hand', dict(state='sent', sent_at=now), 0),
            ('sent yesterday', dict(state='sent', send_attempted=True, sending_started_at=yesterday, sent_at=yesterday), 0),
            ('dry run', dict(state='sent', mode='dry_run', send_attempted=True, sending_started_at=now, sent_at=now), 0),
            ('in flight', dict(state='sending', send_attempted=True, sending_started_at=now), 1),
            ('sent', dict(state='sent', send_attempted=True, sending_started_at=now, sent_at=now), 1),
            ('bounced', dict(state='needs_manual', reason='bounced', send_attempted=True,
                             sending_started_at=now, sent_at=now), 1),
        )
        with patch.dict(os.environ, LIVE_ENV):
            for name, values, used in cases:
                with self.subTest(name), self.factory.begin() as session:
                    row = session.get(AutoApplication, row_id)
                    defaults = dict(mode='live', reason=None, send_attempted=False, sending_started_at=None, sent_at=None)
                    for key, value in {**defaults, **values}.items():
                        setattr(row, key, value)
                with self.subTest(name):
                    self.assertEqual(self._used_today(), used)
                    self.assertEqual(self._check(candidate).reason, 'daily_limit_reached' if used else None)

    def test_jobs_that_need_the_applicant_ignore_the_limit(self):
        for name, company in (('batchone', 'Kestrel Werke GmbH'), ('batchtwo', 'Vesper Logistics GmbH')):
            job_id = self._add_job(name, company=company)
            self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', daily_limit=1)
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
        self.assertEqual([(row.state, row.reason) for row in self._rows()], [('needs_manual', 'form_ready')] * 2)
        self.assertEqual(self._used_today(), 0)

    def test_queued_email_moves_to_the_website_once_automation_is_on(self):
        ledger_id, job_id = self._ready_live_row()
        self._settings(form_automation=True)
        smtp = FakeSmtp()
        self.assertEqual(self._send(ledger_id, smtp), 'preparing')
        self.assertEqual(smtp.messages, [])
        with patch.dict(os.environ, LIVE_ENV):
            auto_apply.advance_preparing_once(session_factory=self.factory)
        row = self._row(ledger_id)
        self.assertEqual((row.state, row.channel, row.target),
                         ('ready', 'form', 'https://careers.kestrel-werke.de/kestrel'))
        self.assertEqual(self._receipts(), [])

    def test_approving_an_email_after_the_route_changed_prepares_the_website_instead(self):
        ledger_id, _ = self._ready_live_row()
        self._settings(form_automation=True, require_approval=True)
        with self.factory.begin() as session:
            session.get(AutoApplication, ledger_id).state = 'awaiting_approval'
        with patch.dict(os.environ, LIVE_ENV):
            response = self._client().post(f'/api/v1/auto-apply/applications/{ledger_id}/approve')
            self.assertEqual((response.status_code, response.json()['state']), (200, 'preparing'))
            auto_apply.advance_preparing_once(session_factory=self.factory)
        row = self._row(ledger_id)
        self.assertEqual((row.state, row.channel), ('awaiting_approval', 'form'))
        self.assertNotIn('approval', row.documents)

    def test_website_dry_run_never_opens_browser(self):
        job_id = self._add_job('drybrowser')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='dry_run', form_automation=True)
        self._plan_and_prepare()
        with patch('hiring_scraper.app.auto_apply_browser.run_application', side_effect=AssertionError('browser opened')):
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory), 'dry_run_done')
        self.assertFalse(self._rows(job_id)[0].send_attempted)
        self.assertEqual(self._receipts(), [])

    def test_live_form_records_receipts_before_browser_and_never_repeats(self):
        job_id = self._add_job('livebrowser')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', form_automation=True)
        def browser(**kwargs):
            self.assertEqual({receipt.job_id for receipt in self._receipts()}, {job_id})
            self.assertEqual(self._rows(job_id)[0].state, 'sending')
            self.assertIsNone(kwargs['authorise']())
            self.assertEqual(kwargs['context'].get('locale'), 'de-DE')
            self.assertIn('Wir suchen dich', kwargs['context']['job'].get('description', ''))
            self.assertIn('Product Manager', kwargs['context'].get('tailored_cv_text', ''))
            self.assertEqual(kwargs['files']['cv'][0], 'Lebenslauf_Livebrowser_Werke_Ada.pdf')
            self.assertEqual(kwargs['files']['cover_letter'][0], 'Anschreiben_Livebrowser_Werke_Ada.pdf')
            return {
                'submitted': True, 'attempted': True, 'reason': 'Bewerbung eingegangen',
                'audit': {
                    'uploaded_documents': ['cover_letter', 'cv'],
                    'confirmation': 'Bewerbung eingegangen',
                    'actions': [{'at': '2026-10-10T10:00:00Z', 'kind': 'upload', 'text': 'CV: Lebenslauf - Ada Example.pdf'}],
                },
            }
        with patch.dict(os.environ, LIVE_ENV), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', side_effect=browser):
            self._plan_and_prepare()
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory), 'sent')
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory))
        row = self._rows(job_id)[0]
        self.assertEqual(row.state, 'sent')
        detail = self._client().get(f'/api/v1/auto-apply/applications/{row.id}').json()
        self.assertEqual(detail['form_audit']['uploaded_documents'], ['cover_letter', 'cv'])
        self.assertEqual(detail['form_audit']['confirmation'], 'Bewerbung eingegangen')
        self.assertEqual(len(detail['form_audit']['actions']), 1)
        with self.factory() as session:
            self.assertEqual(session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                             'automated_application')

    def test_form_crash_retains_receipt_and_requires_resolution(self):
        job_id = self._add_job('crashedbrowser')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', form_automation=True)
        with patch.dict(os.environ, LIVE_ENV), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', side_effect=TimeoutError()):
            self._plan_and_prepare()
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory), 'uncertain')
        self.assertTrue(self._rows(job_id)[0].send_attempted)
        self.assertEqual(len(self._receipts()), 1)

    def test_blocked_browser_retains_durable_reservation_after_profile_deletion(self):
        job_id = self._add_job('blockedbrowser')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', form_automation=True)
        with patch.dict(os.environ, LIVE_ENV), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': False, 'attempted': False, 'reason': 'Email verification required'}):
            self._plan_and_prepare()
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory), 'needs_manual')
        self.assertTrue(self._rows(job_id)[0].send_attempted)
        with self.factory.begin() as session:
            session.delete(session.get(UserProfile, self.profile_id))
        self.assertEqual({receipt.job_id for receipt in self._receipts()}, {job_id})

    def test_incomplete_web_form_falls_back_to_email_when_employer_address_exists(self):
        job_id = self._add_job(
            'formfallback',
            company='Solstice GmbH',
            description='Wir suchen dich als Product Manager. Kontakt: recruiting@solstice-werke.de',
        )
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', form_automation=True)
        smtp = FakeSmtp()
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': False, 'attempted': False, 'reason': 'No form on the page',
                    'form_outcome': {'kind': 'form_unavailable', 'submit_clicked': False}}):
            self._plan_and_prepare()
            self.assertEqual(self._rows(job_id)[0].channel, 'form')
            outcome = auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)
            self.assertEqual(outcome, 'sent')
        row = self._rows(job_id)[0]
        self.assertEqual(row.state, 'sent')
        self.assertEqual(row.channel, 'email')
        self.assertEqual(row.target, 'recruiting@solstice-werke.de')
        self.assertEqual(len(smtp.messages), 1)
        self.assertEqual(smtp.recipients, ['recruiting@solstice-werke.de'])
        self.assertEqual({receipt.job_id for receipt in self._receipts()}, {job_id})

    def test_rerun_dry_run_in_live_queues_eligible_rows_and_is_idempotent(self):
        job_a = self._add_job('dry-a', company='Nova Werke', email_to='jobs@nova-werke.de')
        job_b = self._add_job('dry-b', company='Nova Werke GmbH', title='Backend Lead', email_to='jobs@nova-werke.de')
        job_c = self._add_job('dry-c', company='Helios GmbH', email_to='jobs@helios-werke.de')
        for jid in (job_a, job_b, job_c):
            self._add_ready_docs(jid)
        self._settings(enabled=True, mode='dry_run')
        now = utcnow()
        with self.factory.begin() as session:
            for jid, comp, target in (
                (job_a, ['nova werke'], 'jobs@nova-werke.de'),
                (job_b, ['nova werke'], 'jobs@nova-werke.de'),
                (job_c, ['helios'], 'jobs@helios-werke.de'),
            ):
                session.add(AutoApplication(
                    profile_id=self.profile_id, job_id=jid, vacancy_key=f'job:{jid}',
                    company_keys=comp, channel='email', target=target,
                    mode='dry_run', state='dry_run_done', created_at=now, updated_at=now,
                ))
        client = self._client()
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}):
            self.assertEqual(client.post('/api/v1/auto-apply/rerun-dry-run').status_code, 409)
            self._settings(enabled=True, mode='live')
            res = client.post('/api/v1/auto-apply/rerun-dry-run')
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertEqual(body['queued'], 2)
            self.assertEqual(body['skipped'], 1)
            self.assertEqual(body['reasons'].get('company_active_ledger'), 1)
            res2 = client.post('/api/v1/auto-apply/rerun-dry-run')
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(res2.json()['queued'], 0)
        self.assertEqual({r.mode for r in self._rows(job_a)}, {'dry_run', 'live'})
        self.assertEqual({r.mode for r in self._rows(job_c)}, {'dry_run', 'live'})
        self.assertEqual({r.mode for r in self._rows(job_b)}, {'dry_run'})

    def test_existing_form_ready_rows_are_automated_after_opt_in(self):
        job_id = self._add_job('legacybrowser')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live')
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
        self.assertEqual(self._rows(job_id)[0].reason, 'form_ready')
        self._settings(form_automation=True)
        with patch.dict(os.environ, LIVE_ENV), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': True, 'attempted': True, 'reason': 'Bewerbung eingegangen'}):
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory), 'sent')

    def test_25th_website_reservation_blocks_the_next_email(self):
        job_id = self._add_job('lastslot')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', form_automation=True, daily_limit=25)
        with self.factory.begin() as session:
            session.add_all(AutoApplication(profile_id=self.profile_id, vacancy_key=f'budget:{i}', company_keys=[],
                                            mode='live', channel='email' if i % 2 else 'form', target='fixture',
                                            state='sent', send_attempted=True, sending_started_at=utcnow(),
                                            sent_at=utcnow())
                            for i in range(24))
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': True, 'attempted': True, 'reason': 'Bewerbung eingegangen'}):
            self._plan_and_prepare()
            self.assertEqual(auto_apply.execute_form_application(self._rows(job_id)[0].id,
                                                                 session_factory=self.factory), 'sent')
            next_job = self._add_job('nextslot', company='Vesper Logistics GmbH', email_to='jobs@vesper-logistics.de')
            self.assertEqual(self._check(next_job).reason, 'daily_limit_reached')

    def test_autonomous_forms_are_opt_in_and_limit_is_editable_up_to_100(self):
        client = self._client()
        initial = client.get('/api/v1/auto-apply').json()['settings']
        self.assertFalse(initial.get('form_automation', True))
        self.assertEqual(initial['daily_limit'], 25)
        response = client.put('/api/v1/auto-apply', json={'form_automation': True, 'daily_limit': 25,
                                                          'digest_interval_hours': 12})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['settings']['form_automation'])
        self.assertEqual(response.json()['settings']['digest_interval_hours'], 12)
        raised = client.put('/api/v1/auto-apply', json={'daily_limit': 100})
        self.assertEqual(raised.json()['settings']['daily_limit'], 100)
        self.assertEqual(raised.json()['counts']['daily_limit'], 100)
        for invalid in (0, 101):
            self.assertEqual(client.put('/api/v1/auto-apply', json={'daily_limit': invalid}).status_code, 422)
        self.assertEqual(client.put('/api/v1/auto-apply', json={'digest_interval_hours': 0}).status_code, 422)
        self.assertEqual(client.put('/api/v1/auto-apply', json={'digest_interval_hours': 169}).status_code, 422)

    def test_status_returns_no_addresses_or_secrets(self):
        env = {**SMTP_ENV, 'RADIUS_APPLY_SMTP_USER': 'secret-user', 'RADIUS_APPLY_SMTP_PASSWORD': 'SECRET_PW_123',
               'RADIUS_AUTO_APPLY_NOTIFY_TO': APPLY_FROM}
        with patch.dict(os.environ, env):
            response = self._client().get('/api/v1/auto-apply')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        body = response.json()
        self.assertEqual(body['smtp'], {'configured': True})
        self.assertEqual(body['sent_copy'], {'configured': False, 'folder': None})
        self.assertEqual(body['notify'], {'configured': True, 'recipient_configured': True,
                                          'recipient_owned': True, 'last_sent_at': None})
        self.assertEqual(body['settings']['digest_interval_hours'], 12)
        for secret in (APPLY_FROM, 'secret-user', 'SECRET_PW_123', 'smtp.fictional-mailbox.invalid'):
            self.assertNotIn(secret, response.text)
        with patch.dict(os.environ, {**env, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net'}):
            gmx_response = self._client().get('/api/v1/auto-apply')
        self.assertEqual(gmx_response.json()['sent_copy'], {'configured': True, 'folder': None})
        for secret in (APPLY_FROM, 'secret-user', 'SECRET_PW_123', 'mail.gmx.net', 'imap.gmx.net'):
            self.assertNotIn(secret, gmx_response.text)
        self.assertEqual(body['settings']['mode'], 'dry_run')
        self.assertFalse(body['settings']['enabled'])

    def test_ledger_list_shows_form_links(self):
        job_id = self._add_job('listed')
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            self._plan_and_prepare()
        response = self._client().get('/api/v1/auto-apply/applications', params={'state': 'needs_manual'})
        (item,) = response.json()['items']
        self.assertEqual((item['reason'], item['target']),
                         (auto_apply.FORM_READY, 'https://careers.kestrel-werke.de/listed'))
        self.assertEqual(item['notification_status'], 'not_configured')

    def test_worker_cycle_degrades_gracefully(self):
        job_id = self._add_job('cycle', email_to='jobs@cycle-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True)
        with patch.dict(os.environ, GATE_OFF_ENV):
            state: dict = {}
            for _ in range(3):
                auto_apply_worker.run_cycle(state, session_factory=self.factory, smtp_connect=FakeSmtp(),
                                            send_pause_seconds=0)
        self.assertEqual(self._rows(job_id)[0].state, 'dry_run_done')
        with patch.object(auto_apply, 'plan_candidates_once', side_effect=RuntimeError('boom')), \
                patch.dict(os.environ, GATE_OFF_ENV):
            self.assertTrue(auto_apply_worker.run_cycle({}, session_factory=self.factory))


class SentApplicationPreviewTests(AutoApplyPostgresTestCase):
    def test_sent_email_preview_pdf_and_job_detail_integration(self):
        ledger_id, job_id = self._ready_live_row('preview-sent', email_to='jobs@kestrel-werke.de')
        smtp = FakeSmtp()
        self.assertEqual(self._send(ledger_id, smtp), 'sent')

        fixture_pw = f'test-fixture-value-{ledger_id}'
        env = {**LIVE_ENV, 'RADIUS_APPLY_SMTP_USER': 'fixture-user', 'RADIUS_APPLY_SMTP_PASSWORD': fixture_pw}
        client = self._client()
        with patch.dict(os.environ, env):
            detail_res = client.get(f'/api/v1/auto-apply/applications/{ledger_id}')
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(detail_res.headers['cache-control'], 'no-store')
        for secret in (APPLY_FROM, 'fixture-user', fixture_pw, 'smtp.fictional-mailbox.invalid'):
            self.assertNotIn(secret, detail_res.text)

        detail = detail_res.json()
        self.assertEqual(detail['state'], 'sent')
        self.assertTrue(detail['receipt_recorded'])
        self.assertTrue(detail['has_documents'])
        self.assertEqual(detail['language'], 'de')
        self.assertEqual(detail['email']['to'], 'jobs@kestrel-werke.de')
        self.assertEqual(detail['email']['source'], 'snapshot')
        self.assertEqual(detail['email']['subject'], 'Bewerbung als Produktmanager – Ada Example')
        self.assertIn('Sehr geehrte Damen und Herren,', detail['email']['body'])
        self.assertIn('Mit freundlichen Grüßen\nAda Example', detail['email']['body'])
        self.assertNotIn('+49 000 0000000', detail['email']['body'])
        self.assertTrue(detail['email']['message_id'])

        docs_by_kind = {doc['kind']: doc for doc in detail['documents']}
        self.assertEqual(set(docs_by_kind), {'cv', 'letter'})
        self.assertEqual(docs_by_kind['cv']['filename'], 'Lebenslauf_Preview-Sent_Werke_Ada.pdf')
        self.assertEqual(docs_by_kind['letter']['filename'], 'Anschreiben_Preview-Sent_Werke_Ada.pdf')
        for kind in ('cv', 'letter'):
            self.assertTrue(docs_by_kind[kind]['pdf_available'])
            self.assertTrue(docs_by_kind[kind]['pdf_verified'])
            self.assertEqual(docs_by_kind[kind]['pages'], 1)
            self.assertEqual(docs_by_kind[kind]['size_bytes'], len(b'%PDF-1.4 fake'))

        inline_pdf = client.get(docs_by_kind['cv']['pdf_url'])
        self.assertEqual(inline_pdf.status_code, 200)
        self.assertEqual(inline_pdf.headers['content-type'], 'application/pdf')
        self.assertEqual(inline_pdf.headers['cache-control'], 'no-store')
        self.assertEqual(inline_pdf.headers['x-content-type-options'], 'nosniff')
        self.assertTrue(inline_pdf.headers['content-disposition'].startswith('inline;'))
        self.assertEqual(inline_pdf.content, b'%PDF-1.4 fake')

        download_pdf = client.get(docs_by_kind['letter']['download_url'])
        self.assertEqual(download_pdf.status_code, 200)
        self.assertTrue(download_pdf.headers['content-disposition'].startswith('attachment;'))
        self.assertIn('Anschreiben_Preview-Sent_Werke_Ada.pdf', download_pdf.headers['content-disposition'])
        self.assertEqual(download_pdf.content, b'%PDF-1.4 fake')

        job_res = client.get(f'/api/v1/jobs/{job_id}', params={'profile_id': self.profile_id, 'include_analysis': False})
        self.assertEqual(job_res.status_code, 200)
        job_auto = job_res.json()['auto_application']
        self.assertIsNotNone(job_auto)
        self.assertEqual(job_auto['id'], ledger_id)
        self.assertEqual(job_auto['state'], 'sent')
        self.assertEqual(job_auto['channel'], 'email')
        self.assertEqual(job_auto['target'], 'jobs@kestrel-werke.de')

    def test_preview_reconstructs_existing_sent_email_without_snapshot(self):
        ledger_id, _job_id = self._ready_live_row('retro-sent', email_to='hr@retro-werke.de')
        self.assertEqual(self._send(ledger_id, FakeSmtp()), 'sent')

        with self.factory.begin() as session:
            row = session.get(AutoApplication, ledger_id)
            docs = dict(row.documents or {})
            docs.pop('email_snapshot', None)
            row.documents = docs

        client = self._client()
        detail = client.get(f'/api/v1/auto-apply/applications/{ledger_id}').json()
        self.assertEqual(detail['email']['source'], 'reconstructed')
        self.assertEqual(detail['email']['to'], 'hr@retro-werke.de')
        self.assertEqual(detail['email']['subject'], 'Bewerbung als Produktmanager – Ada Example')
        self.assertIn('Stelle als Produktmanager', detail['email']['body'])
        self.assertIn('im Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen', detail['email']['body'])
        self.assertNotIn('+49 000 0000000', detail['email']['body'])
        self.assertTrue(all(doc['pdf_available'] for doc in detail['documents']))

    def test_preview_includes_inbox_replies_and_handles_missing_pdf(self):
        ledger_id, job_id = self._ready_live_row('reply-sent', email_to='jobs@reply-werke.de')
        self.assertEqual(self._send(ledger_id, FakeSmtp()), 'sent')

        with self.factory.begin() as session:
            session.add(ApplicationEmail(
                account_id='acc-1',
                folder='INBOX',
                uidvalidity=1,
                uid=10,
                message_id='<reply-1@reply-werke.de>',
                from_address='jobs@reply-werke.de',
                subject='Re: Bewerbung als Produktmanager',
                received_at=utcnow(),
                snippet='Vielen Dank für Ihre Bewerbung. Wir melden uns in Kürze.',
                kind='acknowledgement',
                job_id=job_id,
                auto_application_id=ledger_id,
                state='info',
            ))
            session.query(ApplicationDocumentRender).filter(
                ApplicationDocumentRender.profile_id == self.profile_id,
                ApplicationDocumentRender.job_id == job_id,
                ApplicationDocumentRender.kind == 'cv',
            ).delete()

        client = self._client()
        detail = client.get(f'/api/v1/auto-apply/applications/{ledger_id}').json()
        self.assertEqual(len(detail['replies']), 1)
        self.assertEqual(detail['replies'][0]['kind'], 'acknowledgement')
        self.assertEqual(detail['replies'][0]['from_address'], 'jobs@reply-werke.de')
        self.assertIn('Vielen Dank', detail['replies'][0]['snippet'])
        docs_by_kind = {doc['kind']: doc for doc in detail['documents']}
        self.assertFalse(docs_by_kind['cv']['pdf_available'])
        self.assertIsNone(docs_by_kind['cv']['pdf_url'])
        self.assertTrue(docs_by_kind['letter']['pdf_available'])
        self.assertEqual(client.get(f'/api/v1/auto-apply/applications/{ledger_id}/documents/cv/pdf').status_code, 404)
        self.assertEqual(client.get(f'/api/v1/auto-apply/applications/{ledger_id}/documents/letter/pdf').status_code, 200)
        self.assertEqual(client.get('/api/v1/auto-apply/applications/999999').status_code, 404)

    def test_approval_queue_idempotent_invalidation_and_disable_behavior(self):
        job_id = self._add_job('approval-flow', email_to='jobs@approval-werke.de')
        self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', require_approval=True)
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
        (row,) = self._rows(job_id)
        self.assertEqual(row.state, 'awaiting_approval')

        self._settings(require_approval=False)
        with patch.dict(os.environ, LIVE_ENV):
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=FakeSmtp()))
        self.assertEqual(self._row(row.id).state, 'awaiting_approval')

        client = self._client()
        with patch.dict(os.environ, LIVE_ENV):
            first = client.post(f'/api/v1/auto-apply/applications/{row.id}/approve')
            second = client.post(f'/api/v1/auto-apply/applications/{row.id}/approve')
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(self._row(row.id).state, 'ready')

        with self.factory.begin() as session:
            digest = auto_apply._documents_fresh_digest(session, self.profile_id, job_id, 'de')
            body = {**_letter_doc('de'), 'signature': 'Ada Edited'}
            session.add(ApplicationDocument(
                profile_id=self.profile_id, job_id=job_id, kind='letter', version=2, revision='rev-letter-v2',
                language='de', body=body, findings=[], origin='user', stale_inputs=False, input_digest=digest))
            session.flush()
            session.add(ApplicationDocumentRender(
                profile_id=self.profile_id, job_id=job_id, kind='letter', version=2, pages=1, pdf=b'%PDF-1.4 v2',
                template=documents.render_key(session, self.profile_id, 'letter', body),
                checks=[{'code': code, 'status': 'passed'} for code in (
                    'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')]))
        with patch.dict(os.environ, LIVE_ENV):
            self.assertEqual(self._send(row.id, FakeSmtp()), 'awaiting_approval')
        self.assertEqual(self._row(row.id).state, 'awaiting_approval')

        with patch.dict(os.environ, LIVE_ENV):
            reapproved = client.post(f'/api/v1/auto-apply/applications/{row.id}/approve')
            self.assertEqual(reapproved.status_code, 200)
            self.assertEqual(self._send(row.id, FakeSmtp()), 'sent')
        self.assertEqual(self._row(row.id).state, 'sent')

    def test_circuit_breaker_pauses_on_consecutive_uncertain_and_scorecard_aggregates(self):
        self._settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            for idx in range(3):
                session.add(AutoApplication(
                    profile_id=self.profile_id, vacancy_key=f'cb:{idx}', company_keys=[],
                    mode='live', channel='email', target=f'jobs{idx}@cb-werke.de',
                    state='uncertain', send_attempted=True, reason='smtp:timeout',
                    updated_at=utcnow(),
                ))
        with self.factory.begin() as session:
            auto_apply.acquire_authorise_lock(session)
            reason = auto_apply.evaluate_circuit_breaker(session)
        self.assertIsNotNone(reason)
        self.assertIn('consecutive uncertain', reason)

        client = self._client()
        status = client.get('/api/v1/auto-apply').json()
        self.assertTrue(status['circuit_breaker']['paused'])

        resumed = client.post('/api/v1/auto-apply/resume')
        self.assertEqual(resumed.status_code, 200)
        self.assertFalse(resumed.json()['circuit_breaker']['paused'])

        scorecard = client.get('/api/v1/auto-apply/scorecard', params={'days': 30})
        self.assertEqual(scorecard.status_code, 200)
        data = scorecard.json()
        self.assertEqual(data['window_days'], 30)
        self.assertEqual(data['totals']['uncertain'], 3)


if __name__ == '__main__':
    unittest.main()
