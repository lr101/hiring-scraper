from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import imaplib
import os
import socket
import ssl
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    api,
    auto_apply,
    auto_apply_inbox,
    auto_apply_worker,
    cleanup,
    database,
    focus,
)
from hiring_scraper.app.models import (
    ApplicationEmail,
    ApplicationMomentumEvent,
    AutoApplication,
    AutoApplyInboxEffect,
    AutoApplyInboxState,
    AutoApplyNotification,
    Company,
    Job,
    JobApplication,
    JobFeed,
    UserProfile,
    utcnow,
)
from hiring_scraper.auto_apply_inbox import (
    ImapConfig,
    ImapMailbox,
    ImapPollError,
    append_sent_email,
    classify,
    classify_imap_error,
    imap_account_id,
    imap_config,
    parse_email,
    select_sent_folder,
    sent_imap_config,
    snippet,
    strip_quoted_history,
)
from tests import pg

APPLY_FROM = 'applicant@fictional-mailbox.invalid'
IMAP_ENV = {
    'RADIUS_APPLY_IMAP_HOST': 'imap.fictional-mailbox.invalid',
    'RADIUS_APPLY_IMAP_PORT': '993',
    'RADIUS_APPLY_IMAP_USER': APPLY_FROM,
    'RADIUS_APPLY_IMAP_PASSWORD': 'not-a-real-password',
    'RADIUS_APPLY_IMAP_PASSWORD_FILE': '',
    'RADIUS_APPLY_IMAP_FOLDER': 'INBOX',
    'RADIUS_APPLY_FROM': APPLY_FROM,
    'RADIUS_APPLY_ADDRESS_ALIASES': '',
}
REJECTION = 'Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.'
INTERVIEW = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'


def mail(*, body: str = REJECTION, subject: str = 'Ihre Bewerbung', from_addr: str = 'hr@lumen-werke.de',
         message_id: str | None = '<reply-1@lumen-werke.de>', in_reply_to: str | None = None,
         headers: list[tuple[str, str]] | None = None, html: str | None = None) -> bytes:
    msg = EmailMessage()
    msg['From'] = from_addr
    msg['To'] = APPLY_FROM
    msg['Subject'] = subject
    msg['Date'] = 'Tue, 08 Dec 2026 09:30:00 +0000'
    if message_id:
        msg['Message-ID'] = message_id
    if in_reply_to:
        msg['In-Reply-To'] = in_reply_to
        msg['References'] = in_reply_to
    for name, value in headers or []:
        msg[name] = value
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype='html')
    return msg.as_bytes()


def dsn(original_id: str, *, status: str = '5.1.1', action: str = 'failed',
        message_id: str = '<dsn-1@mx.fictional-mailbox.invalid>') -> bytes:
    boundary = 'DSN-BOUNDARY'
    return (
        'From: Mail Delivery System <MAILER-DAEMON@mx.fictional-mailbox.invalid>\r\n'
        f'To: {APPLY_FROM}\r\nSubject: Undelivered Mail Returned to Sender\r\nMessage-ID: {message_id}\r\n'
        'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\nAuto-Submitted: auto-replied\r\nMIME-Version: 1.0\r\n'
        f'Content-Type: multipart/report; report-type=delivery-status; boundary="{boundary}"\r\n\r\n'
        f'--{boundary}\r\nContent-Type: text/plain\r\n\r\nYour message could not be delivered.\r\n'
        f'--{boundary}\r\nContent-Type: message/delivery-status\r\n\r\n'
        'Reporting-MTA: dns; mx.fictional-mailbox.invalid\r\n\r\n'
        f'Final-Recipient: rfc822; jobs@lumen-werke.de\r\nAction: {action}\r\nStatus: {status}\r\n\r\n'
        f'--{boundary}\r\nContent-Type: text/rfc822-headers\r\n\r\n'
        f'From: {APPLY_FROM}\r\nTo: jobs@lumen-werke.de\r\nSubject: Bewerbung\r\nMessage-ID: {original_id}\r\n\r\n'
        f'--{boundary}--\r\n'
    ).encode()


class FakeImap:
    def __init__(self, messages: dict[int, bytes], *, uidvalidity: int = 7, old: set[int] = frozenset(),
                 fail_uids: set[int] = frozenset(), huge: set[int] = frozenset()):
        self.messages = dict(messages)
        self.uidvalidity = uidvalidity
        self.old = set(old)
        self.fail_uids = set(fail_uids)
        self.huge = set(huge)
        self.commands: list[tuple] = []

    def login(self, _user, _password):
        return 'OK', [b'ok']

    def select(self, _mailbox, readonly=False):
        if not readonly:
            raise AssertionError('the inbox must be opened read-only (EXAMINE)')
        return 'OK', [str(len(self.messages)).encode()]

    def response(self, code):
        return code, [str(self.uidvalidity).encode()]

    def uid(self, command, *args):
        command = command.upper()
        if command not in ('SEARCH', 'FETCH'):
            raise AssertionError(f'forbidden IMAP command {command}')
        self.commands.append((command, *args))
        uids = sorted(self.messages)
        if command == 'SEARCH':
            if args[1].startswith('UID '):
                start = int(args[1].split()[1].split(':')[0])
                found = [uid for uid in uids if uid >= start] or uids[-1:]
            elif args[1] == 'SINCE':
                found = [uid for uid in uids if uid not in self.old]
            else:
                found = uids
            return 'OK', [' '.join(map(str, found)).encode()]
        uid, spec = int(args[0]), args[1]
        if uid in self.fail_uids:
            raise imaplib.IMAP4.abort('connection reset')
        raw = self.messages[uid]
        if 'RFC822.SIZE' in spec:
            size = 6 * 1024 * 1024 if uid in self.huge else len(raw)
            return 'OK', [f'{uid} (UID {uid} RFC822.SIZE {size})'.encode()]
        if not spec.startswith('(BODY.PEEK['):
            raise AssertionError(f'FETCH must not set \\Seen: {spec}')
        if 'HEADER' in spec:
            raw = raw.split(b'\n\n', 1)[0] + b'\n\n'
        return 'OK', [(f'{uid} (UID {uid} BODY[] {{{len(raw)}}}'.encode(), raw), b')']

    def logout(self):
        self.commands.append(('LOGOUT',))
        return 'BYE', [b'bye']


def model(kind: str, *, confidence: float = 0.95, current: bool = True, matches_application: bool = True):
    calls: list[str] = []

    def fn(prompt, _schema):
        calls.append(prompt)
        return {
            'kind': kind,
            'decision_is_current': current,
            'matches_application': matches_application,
            'confidence': confidence,
        }

    fn.calls = calls
    return fn


class ParsingTests(unittest.TestCase):
    def test_message_id_and_thread_ids(self):
        parsed = parse_email(mail(in_reply_to='<sent-1@fictional-mailbox.invalid>'))
        self.assertEqual(parsed.message_id, '<reply-1@lumen-werke.de>')
        self.assertEqual(parsed.thread_ids, ['<sent-1@fictional-mailbox.invalid>'] * 2)
        self.assertEqual(parsed.from_domain, 'lumen-werke.de')
        self.assertIsNone(parse_email(mail(message_id=None)).message_id)
        twice = b'Message-ID: <other@lumen-werke.de>\n' + mail()
        self.assertIsNone(parse_email(twice).message_id, 'two Message-ID headers are not reliable')
        self.assertIsNone(parse_email(mail(message_id='not-an-id')).message_id)

    def test_body_text_drops_quoted_history_html_and_attachments(self):
        body = f'{REJECTION}\n\nAm 1. Dezember 2026 schrieb Ada Example <{APPLY_FROM}>:\n> Wir laden Sie ein.'
        self.assertEqual(strip_quoted_history(body), REJECTION)
        self.assertEqual(strip_quoted_history('Danke.\n-----Original Message-----\nFrom: x\nSent: y'), 'Danke.')
        msg = EmailMessage()
        msg['From'], msg['Subject'], msg['Message-ID'] = 'hr@lumen-werke.de', 'Hi', '<h@lumen-werke.de>'
        msg.set_content('<p>Hallo<br>Welt</p><blockquote>Zitat</blockquote><script>x()</script>', subtype='html')
        msg.add_attachment(b'SECRET ATTACHMENT TEXT', maintype='text', subtype='plain', filename='cv.txt')
        parsed = parse_email(msg.as_bytes())
        self.assertIn('Hallo', parsed.body)
        self.assertNotIn('Zitat', parsed.body)
        self.assertNotIn('SECRET', parsed.body)
        self.assertNotIn('x()', parsed.body)
        self.assertLessEqual(len(snippet(parse_email(mail(body='Wort ' * 500)))), 600)

        # Empty plain-text alternative falls back to HTML body and Reply-To is extracted.
        empty_plain = mail(
            body='   \n  ',
            html=f'<p>{REJECTION}</p>',
            from_addr='recruiting@m.personio.de',
            headers=[('Reply-To', 'HR Team <hr@lumen-werke.de>')],
        )
        parsed_fallback = parse_email(empty_plain)
        self.assertIn('nicht weiter', parsed_fallback.body)
        self.assertEqual(parsed_fallback.reply_to_address, 'hr@lumen-werke.de')
        self.assertEqual(parsed_fallback.reply_to_domain, 'lumen-werke.de')

    def test_headers_only_and_garbage_never_raise(self):
        parsed = parse_email(mail(), headers_only=True)
        self.assertEqual((parsed.body, parsed.subject), ('', 'Ihre Bewerbung'))
        garbage = parse_email(b'\x00\xff not an email')
        self.assertIsNone(garbage.message_id)
        self.assertEqual(classify(garbage).kind, 'other')

    def test_auto_reply_and_bulk_markers_in_any_occurrence(self):
        automated = (
            [('Auto-Submitted', 'auto-replied')],
            [('Auto-Submitted', 'no'), ('Auto-Submitted', 'auto-generated')],
            [('Precedence', 'bulk')],
            [('Precedence', 'auto_reply')],
            [('List-Unsubscribe', '<mailto:u@lumen-werke.de>')],
            [('List-Id', '<jobs.lumen-werke.de>')],
            [('X-Autoreply', 'yes')],
            [('X-Autorespond', 'on')],
        )
        for headers in automated:
            with self.subTest(headers=headers):
                self.assertTrue(parse_email(mail(headers=headers)).automated)
        self.assertTrue(parse_email(mail(subject='Out of office: Ihre Bewerbung')).automated)
        self.assertTrue(parse_email(mail(subject='Abwesenheitsnotiz')).automated)
        self.assertFalse(parse_email(mail(headers=[('Auto-Submitted', 'no')])).automated)
        self.assertFalse(parse_email(mail()).automated)

    def test_standard_dsn_is_parsed_with_the_standard_library(self):
        permanent = parse_email(dsn('<sent-1@fictional-mailbox.invalid>'))
        self.assertTrue(permanent.is_dsn)
        self.assertTrue(permanent.dsn_permanent)
        self.assertFalse(permanent.automated, 'a DSN is exempt from Auto-Submitted')
        self.assertEqual(permanent.dsn_original_id, '<sent-1@fictional-mailbox.invalid>')
        self.assertEqual(classify(permanent), auto_apply_inbox.Classification('bounce', True))
        delayed = parse_email(dsn('<sent-1@fictional-mailbox.invalid>', status='4.4.1', action='delayed'))
        self.assertEqual(classify(delayed).kind, 'other')
        no_id = parse_email(dsn('not-a-message-id'))
        self.assertIsNone(no_id.dsn_original_id)
        plain_bounce = mail(from_addr='MAILER-DAEMON@mx.fictional-mailbox.invalid', subject='Undelivered Mail',
                            body='Delivery to jobs@lumen-werke.de failed permanently.')
        self.assertFalse(parse_email(plain_bounce).is_dsn)
        self.assertNotEqual(classify(parse_email(plain_bounce)).kind, 'bounce')


class ClassificationTests(unittest.TestCase):
    def _classify(self, body: str, subject: str = 'Ihre Bewerbung'):
        return classify(parse_email(mail(body=body, subject=subject)))

    def test_clear_rejections_and_interviews_in_de_en_es(self):
        cases = {
            'rejection': (
                REJECTION,
                'Leider müssen wir Ihnen mitteilen, dass wir uns anderweitig entschieden haben.',
                'Leider können wir Ihnen derzeit keine Zusage geben.',
                'Leider können wir Ihre Bewerbung aktuell nicht berücksichtigen, aber falls sich eine passende Stelle ergibt, melden wir uns gerne.',
                'Unfortunately, we have decided not to move forward with your application.',
                'We will not be moving forward with your application at this time.',
                'Unfortunately, we cannot move forward with your application, though we will keep your CV in case another role opens up.',
                'We have decided to proceed with another candidate.',
                'We regret to inform you that the position has been filled.',
                'Lamentablemente, hemos decidido continuar con otros candidatos.',
            ),
            'interview': (
                INTERVIEW,
                'Gerne senden wir Ihnen Terminvorschläge für ein erstes Vorstellungsgespräch.',
                'We would like to invite you to an interview next week.',
                'We would love to set up an introductory call with you.',
                'Nos gustaría invitarte a una entrevista.',
            ),
        }
        for kind, bodies in cases.items():
            for body in bodies:
                with self.subTest(body=body):
                    self.assertEqual(self._classify(body), auto_apply_inbox.Classification(kind, True))

    def test_conditional_negated_or_mixed_wording_is_never_clear(self):
        for body in (
            'If you are selected, we would like to invite you to an interview.',
            'Sollte Ihr Profil passen, möchten wir Sie zu einem Gespräch einladen.',
            'We are not able to invite you to an interview at this time.',
            f'{REJECTION} {INTERVIEW}',
        ):
            with self.subTest(body=body):
                self.assertFalse(self._classify(body).clear)
        self.assertEqual(self._classify('Vielen Dank für Ihre Bewerbung. Wir melden uns.').kind, 'acknowledgement')
        self.assertEqual(self._classify('Our newsletter for December.').kind, 'other')


class ImapTests(unittest.TestCase):
    def test_config_defaults_to_smtp_credentials_and_hides_the_user(self):
        env = {'RADIUS_APPLY_IMAP_HOST': 'imap.fictional-mailbox.invalid', 'RADIUS_APPLY_IMAP_USER': '',
               'RADIUS_APPLY_IMAP_PASSWORD': '', 'RADIUS_APPLY_SMTP_USER': APPLY_FROM,
               'RADIUS_APPLY_SMTP_PASSWORD': 'pw', 'RADIUS_APPLY_IMAP_FOLDER': '', 'RADIUS_APPLY_IMAP_PORT': '',
               'RADIUS_APPLY_IMAP_PASSWORD_FILE': '', 'RADIUS_APPLY_SMTP_PASSWORD_FILE': ''}
        with patch.dict(os.environ, env):
            cfg = imap_config()
        self.assertEqual((cfg.user, cfg.password, cfg.port, cfg.folder), (APPLY_FROM, 'pw', 993, 'INBOX'))
        account = imap_account_id(cfg)
        self.assertEqual(len(account), 32)
        self.assertNotIn('applicant', account)
        self.assertEqual(account, imap_account_id(ImapConfig('IMAP.fictional-mailbox.invalid', 993, APPLY_FROM.upper(), 'x', 'Other')))
        with patch.dict(os.environ, {**env, 'RADIUS_APPLY_IMAP_HOST': ''}):
            self.assertIsNone(imap_config())

    def test_errors_are_fixed_categories(self):
        self.assertEqual(classify_imap_error(socket.timeout()), 'timeout')
        self.assertEqual(classify_imap_error(ssl.SSLError()), 'tls_failed')
        self.assertEqual(classify_imap_error(imaplib.IMAP4.error('bad password for user'), 'auth'), 'auth_failed')
        self.assertEqual(classify_imap_error(imaplib.IMAP4.error('no folder'), 'select'), 'folder_missing')
        self.assertEqual(classify_imap_error(ConnectionRefusedError()), 'connect_failed')
        self.assertEqual(str(ImapPollError('made-up text')), 'other')

    def test_mailbox_is_read_only_and_filters_the_n_star_quirk(self):
        imap = FakeImap({3: mail(), 9: mail()}, huge={9})
        cfg = ImapConfig('imap.fictional-mailbox.invalid', 993, APPLY_FROM, 'pw', 'INBOX')
        with ImapMailbox(cfg, lambda _cfg: imap) as box:
            self.assertEqual(box.uidvalidity, 7)
            self.assertEqual(box.uids_after(9), [])
            self.assertEqual(box.uids_after(3), [9])
            raw, headers_only = box.fetch(9)
            self.assertTrue(headers_only)
            self.assertIn(b'Subject: Ihre Bewerbung', raw)
            self.assertFalse(box.fetch(3)[1])
        self.assertEqual(imap.commands[-1], ('LOGOUT',))
        specs = {args[1] for cmd, *args in imap.commands if cmd == 'FETCH'}
        self.assertEqual(specs, {'(RFC822.SIZE)', '(BODY.PEEK[HEADER])', '(BODY.PEEK[])'})

    def test_sent_imap_config_infers_gmx_and_respects_overrides(self):
        base = {
            'RADIUS_APPLY_IMAP_HOST': '', 'RADIUS_APPLY_IMAP_PORT': '',
            'RADIUS_APPLY_IMAP_USER': '', 'RADIUS_APPLY_IMAP_PASSWORD': '',
            'RADIUS_APPLY_IMAP_PASSWORD_FILE': '', 'RADIUS_APPLY_IMAP_SENT_FOLDER': '',
            'RADIUS_APPLY_SAVE_SENT': '', 'RADIUS_APPLY_SMTP_USER': APPLY_FROM,
            'RADIUS_APPLY_SMTP_PASSWORD': 'pw', 'RADIUS_APPLY_SMTP_PASSWORD_FILE': '',
        }
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net'}):
            cfg = sent_imap_config()
            self.assertEqual((cfg.host, cfg.port, cfg.user, cfg.password, cfg.folder),
                             ('imap.gmx.net', 993, APPLY_FROM, 'pw', ''))
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.com'}):
            self.assertEqual(sent_imap_config().host, 'imap.gmx.com')
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net', 'RADIUS_APPLY_SAVE_SENT': '0'}):
            self.assertIsNone(sent_imap_config())
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mailbox.invalid'}):
            self.assertIsNone(sent_imap_config())
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'smtp.gmail.com',
                                     'RADIUS_APPLY_IMAP_HOST': 'imap.gmail.com'}):
            self.assertIsNone(sent_imap_config())
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'smtp.gmail.com',
                                     'RADIUS_APPLY_IMAP_HOST': 'imap.gmail.com', 'RADIUS_APPLY_SAVE_SENT': '1'}):
            self.assertEqual(sent_imap_config().host, 'imap.gmail.com')
        with patch.dict(os.environ, {**base, 'RADIUS_APPLY_SMTP_HOST': 'mail.gmx.net',
                                     'RADIUS_APPLY_IMAP_SENT_FOLDER': 'Gesendet'}):
            self.assertEqual(sent_imap_config().folder, 'Gesendet')

    def test_select_sent_folder_handles_special_use_and_gmx_names(self):
        gmx_de = [
            b'(\\HasNoChildren) "/" INBOX',
            b'(\\HasNoChildren \\Drafts) "/" Entw&APw-rfe',
            b'(\\HasNoChildren \\Sent) "/" Gesendet',
            b'(\\HasNoChildren \\Trash) "/" Gel&APY-scht',
        ]
        self.assertEqual(select_sent_folder(gmx_de), 'Gesendet')
        self.assertEqual(select_sent_folder([
            b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
            b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
        ]), '[Gmail]/Sent Mail')
        self.assertEqual(select_sent_folder([
            (b'(\\HasNoChildren \\Sent) "/" {8}', b'Gesendet'),
        ]), 'Gesendet')
        self.assertEqual(select_sent_folder([
            b'(\\HasNoChildren) "." "INBOX"',
            b'(\\HasNoChildren) "." "INBOX.Sent"',
        ]), 'INBOX.Sent')
        self.assertIsNone(select_sent_folder([
            b'(\\HasNoChildren) "/" INBOX',
            b'(\\Noselect \\Sent) "/" Ghost',
        ]))

    def test_append_sent_email_detects_gmx_sent_folder_and_appends_with_seen_flag(self):
        class FakeSentImap:
            def __init__(self, folders, *, append_result=('OK', [b'APPEND completed']), login_error=None):
                self.folders = folders
                self.append_result = append_result
                self.login_error = login_error
                self.calls = []

            def login(self, user, password):
                self.calls.append(('LOGIN', user))
                if self.login_error:
                    raise self.login_error
                return 'OK', [b'ok']

            def list(self, directory='', pattern='*'):
                self.calls.append(('LIST', directory, pattern))
                return 'OK', self.folders

            def append(self, mailbox, flags, date_time, message):
                self.calls.append(('APPEND', mailbox, flags, date_time, message))
                return self.append_result

            def logout(self):
                self.calls.append(('LOGOUT',))
                return 'BYE', [b'bye']

        raw = b'From: a@gmx.de\r\nTo: jobs@kestrel-werke.de\r\nSubject: Bewerbung\r\n\r\nHallo\r\n'
        sent_at = datetime(2026, 12, 11, 14, 30, 0, tzinfo=timezone.utc)
        imap = FakeSentImap([b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren \\Sent) "/" Gesendet'])
        cfg = ImapConfig('imap.gmx.net', 993, APPLY_FROM, 'pw', '')
        folder = append_sent_email(cfg, raw, sent_at=sent_at, connect=lambda _cfg: imap)
        self.assertEqual(folder, 'Gesendet')
        self.assertEqual([call[0] for call in imap.calls], ['LOGIN', 'LIST', 'APPEND', 'LOGOUT'])
        append_call = imap.calls[2]
        self.assertEqual((append_call[1], append_call[2], append_call[4]), ('"Gesendet"', '(\\Seen)', raw))
        self.assertEqual(append_call[3], '"11-Dec-2026 14:30:00 +0000"')

        # Explicit non-ASCII folder skips LIST and uses RFC 3501 modified UTF-7.
        imap_explicit = FakeSentImap([])
        explicit_cfg = ImapConfig('imap.gmx.net', 993, APPLY_FROM, 'pw', 'Envoyés')
        append_sent_email(explicit_cfg, raw, sent_at=sent_at, connect=lambda _cfg: imap_explicit)
        self.assertEqual([call[0] for call in imap_explicit.calls], ['LOGIN', 'APPEND', 'LOGOUT'])
        self.assertEqual(imap_explicit.calls[1][1], '"Envoy&AOk-s"')

        imap_missing = FakeSentImap([], append_result=('NO', [b'[TRYCREATE] secret server text']))
        with self.assertRaises(ImapPollError) as ctx:
            append_sent_email(ImapConfig('imap.gmx.net', 993, APPLY_FROM, 'pw', 'Nope'), raw,
                              connect=lambda _cfg: imap_missing)
        self.assertEqual(ctx.exception.category, 'folder_missing')

        imap_auth = FakeSentImap([], login_error=imaplib.IMAP4.error('secret auth text'))
        with self.assertRaises(ImapPollError) as ctx:
            append_sent_email(cfg, raw, connect=lambda _cfg: imap_auth)
        self.assertEqual(ctx.exception.category, 'auth_failed')


class InboxPostgresTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        env = patch.dict(os.environ, IMAP_ENV)
        env.start()
        self.addCleanup(env.stop)
        with self.factory.begin() as session:
            profile = UserProfile(name='Ada Example', preferences={})
            session.add(profile)
            session.flush()
            self.profile_id = profile.id
            auto_apply.get_or_create_settings(session).inbox_enabled = True
        self.account_id = imap_account_id(imap_config())

    def _job(self, slug: str, *, stage: str | None = 'automated_application', company: str = 'Lumen Werke') -> int:
        with self.factory.begin() as session:
            company_row = Company(source='test', source_id=slug, name=company)
            session.add(company_row)
            session.flush()
            feed = JobFeed(company_id=company_row.id, provider='html_jobs', status='parsed', enabled=True,
                           feed_url=f'https://lumen-werke.de/feeds/{slug}')
            session.add(feed)
            session.flush()
            job = Job(feed_id=feed.id, employer_company_id=company_row.id, external_id=slug, title='Data Lead',
                      url=f'https://lumen-werke.de/jobs/{slug}', description='Wir suchen dich.', raw_metadata={},
                      is_active=True)
            session.add(job)
            session.flush()
            if stage:
                session.add(JobApplication(profile_id=self.profile_id, job_id=job.id, status=stage, auto_created=True))
            return job.id

    def _sent(self, slug: str = 'lead', *, stage: str = 'automated_application') -> tuple[int, int, str]:
        job_id = self._job(slug, stage=stage)
        message_id = f'<sent-{slug}@fictional-mailbox.invalid>'
        with self.factory.begin() as session:
            row = AutoApplication(profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                                  company_keys=['lumen werke'], channel='email', target='jobs@lumen-werke.de',
                                  mode='live', state='sent', send_attempted=True, sent_at=utcnow(),
                                  message_id=message_id)
            session.add(row)
            session.flush()
            return job_id, row.id, message_id

    def _poll(self, imap: FakeImap, model_fn=None) -> dict:
        return auto_apply_inbox.poll_inbox_once(session_factory=self.factory, connect=lambda _cfg: imap,
                                                model_fn=model_fn or model('other'))

    def _stage(self, job_id: int) -> str | None:
        with self.factory() as session:
            return session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id))

    def _emails(self) -> list[ApplicationEmail]:
        with self.factory() as session:
            return list(session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.id)).all())

    def _cursor(self) -> AutoApplyInboxState:
        with self.factory() as session:
            return session.get(AutoApplyInboxState, (self.account_id, 'INBOX'))

    def _effects(self) -> int:
        with self.factory() as session:
            return int(session.scalar(select(func.count()).select_from(AutoApplyInboxEffect)))

    def _client(self) -> TestClient:
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        return TestClient(api.app)


class AutomaticEffectTests(InboxPostgresTestCase):
    def test_thread_reply_rejection_applies_at_most_once_per_message(self):
        job_id, _ledger, sent_id = self._sent()
        agree = model('rejection')
        reply = mail(in_reply_to=sent_id)
        self.assertEqual(self._poll(FakeImap({1: reply}), agree), {'stored': 1, 'error': None})
        (stored,) = self._emails()
        self.assertEqual((stored.kind, stored.state, stored.applied_by), ('rejection', 'applied', 'auto'))
        self.assertEqual(self._stage(job_id), 'rejected')
        self.assertEqual((len(agree.calls), self._effects()), (1, 1))
        self.assertIn(REJECTION, agree.calls[0])

        response = self._client().post(f'/api/v1/auto-apply/inbox/{stored.id}', json={'action': 'undo'})
        self.assertEqual(response.json()['state'], 'undone')
        self.assertEqual(self._stage(job_id), 'automated_application')
        self.assertEqual(self._effects(), 1, 'undo keeps the permanent effects log')

        self._poll(FakeImap({1: reply, 2: reply}), agree)
        self.assertEqual(len(self._emails()), 1)
        with self.factory.begin() as session:
            session.execute(ApplicationEmail.__table__.delete())
        self._poll(FakeImap({1: reply, 2: reply, 3: reply}), agree)
        (again,) = self._emails()
        self.assertEqual((again.uid, again.state), (3, 'suggested'))
        self.assertEqual(self._stage(job_id), 'automated_application')
        self.assertEqual(len(agree.calls), 1, 'no model call once the message had its effect')

    def test_interview_reply_counts_momentum_shows_in_focus_and_undo_removes_it(self):
        job_id, _ledger, sent_id = self._sent()
        self._poll(FakeImap({1: mail(body=INTERVIEW, in_reply_to=sent_id)}), model('interview'))
        (stored,) = self._emails()
        self.assertEqual((stored.state, self._stage(job_id)), ('applied', 'interview'))
        with self.factory() as session:
            event = session.get(ApplicationMomentumEvent, stored.momentum_event_id)
            self.assertEqual((event.event_type, event.job_id), ('interview', job_id))
            alerts = focus.todays_focus(session, self.profile_id)['inbox_alerts']
        self.assertEqual([alert['email_id'] for alert in alerts], [stored.id])
        self._client().post(f'/api/v1/auto-apply/inbox/{stored.id}', json={'action': 'undo'})
        with self.factory() as session:
            self.assertIsNone(session.get(ApplicationMomentumEvent, stored.momentum_event_id))
        self.assertEqual(self._stage(job_id), 'automated_application')

    def test_model_must_confirm_or_the_reply_is_a_suggestion(self):
        def unavailable(_prompt, _schema):
            raise TimeoutError

        verdicts = {
            'unavailable': unavailable,
            'disagrees': model('acknowledgement'),
            'unsure': model('rejection', confidence=0.5),
            'not_current': model('rejection', current=False),
            'wrong_role': model('rejection', matches_application=False),
        }
        for index, (name, fn) in enumerate(verdicts.items(), start=1):
            with self.subTest(name=name):
                job_id, _ledger, sent_id = self._sent(f'model{index}')
                self._poll(FakeImap({index: mail(in_reply_to=sent_id, message_id=f'<m{index}@lumen-werke.de>')}), fn)
                self.assertEqual(self._emails()[-1].state, 'suggested')
                self.assertEqual(self._stage(job_id), 'automated_application')
        self.assertEqual(self._effects(), 0)

    def test_unique_domain_rejection_moves_applied_job_when_confirmed(self):
        job_id = self._job('applied-manual', stage='waiting_for_reply')
        agree = model('rejection')
        self._poll(FakeImap({1: mail(message_id='<dom-rej-1@lumen-werke.de>')}), agree)
        (stored,) = self._emails()
        self.assertEqual((stored.kind, stored.state, stored.applied_by, stored.job_id),
                         ('rejection', 'applied', 'auto', job_id))
        self.assertEqual(self._stage(job_id), 'rejected')
        self.assertEqual((len(agree.calls), self._effects()), (1, 1))

    def test_domain_match_uses_company_domain_and_ats_reply_to_and_multi_profile(self):
        with self.factory.begin() as session:
            second_profile = UserProfile(name='Second Profile', preferences={})
            session.add(second_profile)
            session.flush()
            second_pid = second_profile.id
            company = Company(source='test', source_id='board-co', name='Nordlicht AG', domain='nordlicht-ag.de')
            session.add(company)
            session.flush()
            feed = JobFeed(company_id=company.id, provider='arbeitsagentur', status='parsed', enabled=True,
                           feed_url='https://www.arbeitsagentur.de/jobsuche/feed')
            session.add(feed)
            session.flush()
            job = Job(feed_id=feed.id, employer_company_id=company.id, external_id='ba-1', title='Platform Engineer',
                      url='https://www.arbeitsagentur.de/jobsuche/jobdetail/ba-1', description='Build systems.',
                      raw_metadata={}, is_active=True)
            session.add(job)
            session.flush()
            session.add(JobApplication(profile_id=second_pid, job_id=job.id, status='waiting_for_reply',
                                       auto_created=False))
            job_id = job.id

        ats_rejection = mail(
            from_addr='recruiting@nordlicht.m.personio.de',
            headers=[('Reply-To', 'hr@nordlicht-ag.de')],
            message_id='<ats-rej-1@m.personio.de>',
        )
        self._poll(FakeImap({1: ats_rejection}), model('rejection'))
        (stored,) = self._emails()
        self.assertEqual((stored.state, stored.job_id), ('applied', job_id))
        with self.factory() as session:
            stage = session.scalar(select(JobApplication.status).where(
                JobApplication.profile_id == second_pid, JobApplication.job_id == job_id))
        self.assertEqual(stage, 'rejected')
        # Undo restores the second profile's stage cleanly.
        response = self._client().post(f'/api/v1/auto-apply/inbox/{stored.id}', json={'action': 'undo'})
        self.assertEqual(response.status_code, 200)
        with self.factory() as session:
            stage = session.scalar(select(JobApplication.status).where(
                JobApplication.profile_id == second_pid, JobApplication.job_id == job_id))
        self.assertEqual(stage, 'waiting_for_reply')

    def test_markers_and_missing_ids_are_suggestions_without_a_model_call(self):
        job_id, _ledger, sent_id = self._sent()
        agree = model('rejection')
        messages = {
            1: mail(in_reply_to=sent_id, message_id='<a1@lumen-werke.de>', headers=[('Auto-Submitted', 'auto-replied')]),
            2: mail(in_reply_to=sent_id, message_id='<a2@lumen-werke.de>', headers=[('Precedence', 'bulk')]),
            3: mail(in_reply_to=sent_id, message_id='<a3@lumen-werke.de>', headers=[('List-Id', '<l.lumen-werke.de>')]),
            4: mail(in_reply_to=sent_id, message_id=None),
        }
        self._poll(FakeImap(messages), agree)
        emails = self._emails()
        self.assertEqual([(email.state, email.job_id) for email in emails], [('suggested', job_id)] * 4)
        self.assertEqual((self._stage(job_id), agree.calls, self._effects()), ('automated_application', [], 0))

    def test_ambiguous_domain_with_multiple_active_applications_does_not_match(self):
        self._job('role-a', stage='waiting_for_reply')
        self._job('role-b', stage='waiting_for_reply')
        agree = model('rejection')
        self._poll(FakeImap({1: mail(message_id='<ambig-1@lumen-werke.de>')}), agree)
        (stored,) = self._emails()
        self.assertEqual((stored.state, stored.job_id, agree.calls), ('info', None, []))

    def test_unrelated_or_shared_senders_get_no_target(self):
        self._sent()
        self._poll(FakeImap({
            1: mail(from_addr='someone@gmail.com', message_id='<g1@gmail.com>'),
            2: mail(from_addr='hr@orbit-werke.de', message_id='<o1@orbit-werke.de>'),
            3: mail(from_addr=APPLY_FROM, message_id='<own@fictional-mailbox.invalid>'),
        }))
        self.assertEqual([(email.state, email.job_id) for email in self._emails()], [('info', None)] * 3)

    def test_stage_transitions_across_applied_interview_rejected_and_guard_non_eligible_stages(self):
        # Applied -> Interview -> Rejected works automatically across stages.
        job_id = self._job('multi-stage', stage='waiting_for_reply')
        self._poll(FakeImap({1: mail(body=INTERVIEW, message_id='<stage-int@lumen-werke.de>')}), model('interview'))
        self.assertEqual(self._stage(job_id), 'interview')
        self._poll(FakeImap({
            1: mail(body=INTERVIEW, message_id='<stage-int@lumen-werke.de>'),
            2: mail(body=REJECTION, message_id='<stage-rej@lumen-werke.de>'),
        }), model('rejection'))
        self.assertEqual(self._stage(job_id), 'rejected')
        self.assertEqual(self._effects(), 2)

        # Unapplied ('open') jobs never auto-move and skip the model call; manual confirm still works.
        open_job_id, _ledger, sent_id = self._sent('still-open', stage='open')
        agree = model('rejection')
        self._poll(FakeImap({
            1: mail(body=INTERVIEW, message_id='<stage-int@lumen-werke.de>'),
            2: mail(body=REJECTION, message_id='<stage-rej@lumen-werke.de>'),
            3: mail(in_reply_to=sent_id, message_id='<open-rej@lumen-werke.de>'),
        }), agree)
        stored = self._emails()[-1]
        self.assertEqual((stored.state, self._stage(open_job_id), agree.calls), ('suggested', 'open', []))
        response = self._client().post(f'/api/v1/auto-apply/inbox/{stored.id}', json={'action': 'confirm'})
        self.assertEqual(response.json()['applied_by'], 'user')
        self.assertEqual(self._stage(open_job_id), 'rejected')

    def test_digests_radius_sent_are_ignored(self):
        with self.factory.begin() as session:
            session.add(AutoApplyNotification(message_id='<radius-notify.1@fictional-mailbox.invalid>'))
        result = self._poll(FakeImap({1: mail(from_addr=APPLY_FROM, message_id='<radius-notify.1@fictional-mailbox.invalid>')}))
        self.assertEqual(result['error'], None)
        self.assertEqual(self._emails(), [])
        self.assertEqual(self._cursor().last_uid, 1)


class BounceTests(InboxPostgresTestCase):
    def test_dsn_of_a_sent_email_marks_it_bounced_and_undo_restores_it(self):
        _job_id, ledger_id, sent_id = self._sent()
        self._poll(FakeImap({1: dsn(sent_id)}))
        (stored,) = self._emails()
        self.assertEqual((stored.kind, stored.state, stored.auto_application_id), ('bounce', 'applied', ledger_id))
        with self.factory() as session:
            row = session.get(AutoApplication, ledger_id)
            self.assertEqual((row.state, row.reason), ('needs_manual', 'bounced'))
        self._client().post(f'/api/v1/auto-apply/inbox/{stored.id}', json={'action': 'undo'})
        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

    def test_unusual_bounces_are_not_automatic(self):
        _job_id, ledger_id, sent_id = self._sent()
        self._poll(FakeImap({
            1: dsn(sent_id, status='4.4.1', action='delayed', message_id='<d1@mx.fictional-mailbox.invalid>'),
            2: dsn('<unknown@fictional-mailbox.invalid>', message_id='<d2@mx.fictional-mailbox.invalid>'),
            3: mail(from_addr='MAILER-DAEMON@mx.fictional-mailbox.invalid', message_id='<d3@mx.fictional-mailbox.invalid>',
                    subject='Undelivered Mail', body=f'Delivery failed. Original: {sent_id}'),
        }))
        self.assertEqual({email.state for email in self._emails()}, {'info'})
        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')


class CursorTests(InboxPostgresTestCase):
    def test_first_poll_reads_the_last_30_days_then_only_new_uids(self):
        imap = FakeImap({1: mail(message_id='<o1@lumen-werke.de>'), 2: mail(message_id='<o2@lumen-werke.de>'),
                         3: mail(message_id='<n3@lumen-werke.de>')}, old={1, 2})
        self.assertEqual(self._poll(imap)['stored'], 1)
        self.assertIn(('SEARCH', None, 'SINCE'), [cmd[:3] for cmd in imap.commands])
        self.assertEqual((self._cursor().uidvalidity, self._cursor().last_uid), (7, 3))
        imap.messages[4] = mail(message_id='<n4@lumen-werke.de>')
        imap.commands.clear()
        self.assertEqual(self._poll(imap)['stored'], 1)
        self.assertIn(('SEARCH', None, 'UID 4:*'), imap.commands)
        self.assertEqual(self._poll(imap)['stored'], 0, 'the n:* quirk never re-reads the last UID')
        self.assertEqual([email.uid for email in self._emails()], [3, 4])

    def test_a_transient_error_stops_before_that_uid_and_the_next_poll_retries(self):
        imap = FakeImap({uid: mail(message_id=f'<t{uid}@lumen-werke.de>') for uid in (1, 2, 3)}, fail_uids={2})
        self.assertEqual(self._poll(imap), {'stored': 1, 'error': 'protocol_error'})
        self.assertEqual(self._cursor().last_uid, 1)
        imap.fail_uids.clear()
        self.assertEqual(self._poll(imap), {'stored': 2, 'error': None})
        self.assertEqual([email.uid for email in self._emails()], [1, 2, 3])

        imap.messages[4] = mail(message_id='<t4@lumen-werke.de>')
        original = auto_apply_inbox.ingest_message
        with patch.object(auto_apply_inbox, 'ingest_message',
                          side_effect=OperationalError('SELECT 1', {}, Exception('connection lost'))):
            self.assertEqual(self._poll(imap)['error'], 'db')
        self.assertEqual(self._cursor().last_uid, 3)
        with patch.object(auto_apply_inbox, 'ingest_message', original):
            self.assertEqual(self._poll(imap)['stored'], 1)

    def test_batch_limit_and_uidvalidity_change(self):
        imap = FakeImap({uid: mail(message_id=f'<b{uid}@lumen-werke.de>') for uid in range(1, 56)})
        self.assertEqual(self._poll(imap)['stored'], 50)
        self.assertEqual(self._cursor().last_uid, 50)
        self.assertEqual(self._poll(imap)['stored'], 5)
        renumbered = FakeImap({uid + 100: raw for uid, raw in imap.messages.items() if uid <= 3}, uidvalidity=8)
        self._poll(renumbered)
        self.assertEqual(len(self._emails()), 55)
        self.assertEqual((self._cursor().uidvalidity, self._cursor().last_uid), (8, 103))

    def test_large_messages_are_stored_from_headers_only(self):
        _job_id, _ledger, sent_id = self._sent()
        agree = model('rejection')
        self._poll(FakeImap({1: mail(in_reply_to=sent_id)}, huge={1}), agree)
        (stored,) = self._emails()
        self.assertEqual((stored.snippet, stored.subject), ('', 'Ihre Bewerbung'))
        self.assertEqual(agree.calls, [])


class WorkerApiAndCleanupTests(InboxPostgresTestCase):
    def test_worker_polls_only_when_switched_on_and_due(self):
        imap = FakeImap({1: mail()})
        poll = lambda: auto_apply_worker.poll_inbox_if_due(session_factory=self.factory, connect=lambda _cfg: imap)  # noqa: E731
        with patch.object(auto_apply_inbox, 'model_confirms', return_value=False):
            self.assertTrue(poll())
            self.assertFalse(poll(), 'not due again within five minutes')
            with self.factory.begin() as session:
                session.get(AutoApplyInboxState, (self.account_id, 'INBOX')).last_attempt_at -= timedelta(minutes=6)
                auto_apply.get_or_create_settings(session).inbox_enabled = False
            self.assertFalse(poll())
        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_HOST': ''}), self.factory() as session:
            self.assertFalse(auto_apply_inbox.inbox_enabled(session))

    def test_api_lists_suggestions_and_guards_actions(self):
        job_id = self._job('domain', stage='waiting_for_reply')
        self._poll(FakeImap({1: mail(message_id='<s1@lumen-werke.de>'),
                             2: mail(body='Our newsletter.', message_id='<s2@lumen-werke.de>')}))
        client = self._client()
        response = client.get('/api/v1/auto-apply/inbox')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        (item,) = response.json()['items']
        self.assertEqual((item['state'], item['kind'], item['job_id']), ('suggested', 'rejection', job_id))
        self.assertEqual(len(client.get('/api/v1/auto-apply/inbox', params={'view': 'all'}).json()['items']), 2)
        url = f"/api/v1/auto-apply/inbox/{item['id']}"
        self.assertEqual(client.post(url, json={'action': 'undo'}).status_code, 409)
        self.assertEqual(client.post(url, json={'action': 'explode'}).status_code, 422)
        self.assertEqual(client.post('/api/v1/auto-apply/inbox/999999', json={'action': 'confirm'}).status_code, 404)
        self.assertEqual(client.post(url, json={'action': 'confirm'}).json()['state'], 'applied')
        self.assertEqual(self._stage(job_id), 'rejected')
        self.assertEqual(client.post(url, json={'action': 'dismiss'}).status_code, 409)
        with self.factory.begin() as session:
            session.scalar(select(JobApplication).where(JobApplication.job_id == job_id)).status = 'open'
        self.assertEqual(client.post(url, json={'action': 'undo'}).status_code, 409, 'the stage changed since')
        status = client.get('/api/v1/auto-apply').json()['inbox']
        self.assertEqual((status['enabled'], status['counts']), (True, {'suggestions': 0, 'total': 2}))
        self.assertNotIn(APPLY_FROM, client.get('/api/v1/auto-apply').text)

    def test_snippets_expire_after_180_days(self):
        self._poll(FakeImap({1: mail(message_id='<old@lumen-werke.de>'), 2: mail(message_id='<new@lumen-werke.de>')}))
        with self.factory.begin() as session:
            session.scalar(select(ApplicationEmail).where(ApplicationEmail.uid == 1)).received_at = utcnow() - timedelta(days=181)
        cleanup.reset_cursors()
        self.assertEqual(cleanup._cleanup_email_snippets(utcnow(), 100), 1)
        self.assertEqual([email.snippet != '' for email in self._emails()], [False, True])
        self.assertEqual(self._emails()[0].subject, 'Ihre Bewerbung')


if __name__ == '__main__':
    unittest.main()
