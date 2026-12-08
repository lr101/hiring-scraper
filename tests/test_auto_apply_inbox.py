"""Tests for auto-apply phase 2: read-only IMAP application inbox, matching, classification, effects, API & UI."""
from __future__ import annotations

from dataclasses import replace as dataclass_replace
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import imaplib
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    api,
    auto_apply,
    auto_apply_api,
    auto_apply_inbox,
    auto_apply_worker,
    cleanup,
    focus,
    journey,
)
from hiring_scraper.app.applications import ApplicationRequest
from hiring_scraper.app.database import get_session
from hiring_scraper.app.models import (
    ApplicationEmail,
    ApplicationMomentumEvent,
    AutoApplication,
    AutoApplyInboxState,
    Company,
    ExternalApplication,
    Job,
    JobApplication,
    JobFeed,
    ProfileJobMatch,
    UserProfile,
    utcnow,
)
from hiring_scraper.auto_apply_inbox import (
    IMAP_ERROR_CATEGORIES,
    ImapConfig,
    ImapPollError,
    classify_email,
    fetch_new_emails,
    imap_account_id,
    imap_config,
    parse_email_bytes,
    strip_quoted_history,
)
from hiring_scraper import auto_apply_inbox as auto_apply_inbox_core
from hiring_scraper.auto_apply_sheet import company_keys
from tests import pg


# --- Invented .eml fixture builders (no real mail, no real names) -----------------

def _build_eml(
    *,
    from_addr: str,
    subject: str,
    body_text: str | None = None,
    body_html: str | None = None,
    message_id: str = '<msg-1@fictional.invalid>',
    in_reply_to: str | None = None,
    references: str | None = None,
    date_header: str = 'Tue, 08 Dec 2026 09:30:00 +0000',
    calendar_ics: str | None = None,
    calendar_method: str | None = None,
    attachment: tuple[str, bytes] | None = None,
    extra_headers: dict[str, str] | None = None,
    authenticated: bool = True,
) -> bytes:
    msg = EmailMessage()
    if authenticated:
        # Round 5 (5.2): the receiving provider's (topmost) Authentication-Results header.
        from_domain = from_addr.rsplit('@', 1)[-1].strip(' >').casefold()
        msg['Authentication-Results'] = f'mx.fictional-mailbox.invalid; dmarc=pass header.from={from_domain}'
    msg['From'] = from_addr
    msg['To'] = 'applicant@fictional-mailbox.invalid'
    msg['Subject'] = subject
    msg['Message-ID'] = message_id
    msg['Date'] = date_header
    if in_reply_to:
        msg['In-Reply-To'] = in_reply_to
    if references:
        msg['References'] = references
    for key, val in (extra_headers or {}).items():
        msg[key] = val

    if body_text is not None and body_html is not None:
        msg.set_content(body_text, charset='utf-8')
        msg.add_alternative(body_html, subtype='html', charset='utf-8')
    elif body_html is not None:
        msg.set_content(body_html, subtype='html', charset='utf-8')
    else:
        msg.set_content(body_text or '', charset='utf-8')

    if calendar_ics is not None:
        params = {'method': calendar_method} if calendar_method else {}
        msg.add_attachment(
            calendar_ics.encode('utf-8'),
            maintype='text',
            subtype='calendar',
            filename='invite.ics',
            params=params,
        )
    if attachment is not None:
        fname, payload = attachment
        msg.add_attachment(payload, maintype='application', subtype='pdf', filename=fname)

    return msg.as_bytes()


def _build_dsn_bounce_eml(
    *,
    failed_recipient: str,
    original_message_id: str,
    message_id: str = '<dsn-bounce-1@mail.fictional.invalid>',
    action: str = 'failed',
    status: str = '5.1.1',
) -> bytes:
    boundary = '==DSN-BOUNDARY-12345=='
    raw = (
        f'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
        f'To: applicant@fictional-mailbox.invalid\r\n'
        f'Subject: Undelivered Mail Returned to Sender\r\n'
        f'Message-ID: {message_id}\r\n'
        f'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
        f'Auto-Submitted: auto-replied\r\n'
        f'MIME-Version: 1.0\r\n'
        f'Content-Type: multipart/report; report-type=delivery-status; boundary="{boundary}"\r\n'
        f'\r\n'
        f'--{boundary}\r\n'
        f'Content-Type: text/plain; charset="utf-8"\r\n'
        f'\r\n'
        f'This is the mail system. Your message to {failed_recipient} status {status} ({action}).\r\n'
        f'--{boundary}\r\n'
        f'Content-Type: message/delivery-status\r\n'
        f'\r\n'
        f'Reporting-MTA: dns; mail.fictional.invalid\r\n'
        f'\r\n'
        f'Final-Recipient: rfc822; {failed_recipient}\r\n'
        f'Action: {action}\r\n'
        f'Status: {status}\r\n'
        f'--{boundary}\r\n'
        f'Content-Type: text/rfc822-headers\r\n'
        f'\r\n'
        f'From: applicant@fictional-mailbox.invalid\r\n'
        f'To: {failed_recipient}\r\n'
        f'Subject: Bewerbung als Backend Developer\r\n'
        f'Message-ID: {original_message_id}\r\n'
        f'--{boundary}--\r\n'
    )
    return raw.encode('utf-8')


class FakeReadOnlyImap:
    """Strict mock IMAP client that fails immediately on any mutating command."""

    FORBIDDEN_COMMANDS = frozenset({'STORE', 'EXPUNGE', 'MOVE', 'COPY', 'APPEND', 'CLOSE'})

    def __init__(
        self,
        *,
        uidvalidity: int,
        messages_by_uid: dict[int, bytes],
        sizes_by_uid: dict[int, int] | None = None,
        internaldates_by_uid: dict[int, str] | None = None,
        fail_fetch_uids: dict[int, Exception | str] | None = None,
        headers_by_uid: dict[int, bytes] | None = None,
        uidnext: int | None = None,
        honor_since: bool = False,
    ) -> None:
        self.uidvalidity = uidvalidity
        # Round 27: when True, ``UID SEARCH SINCE`` returns only UIDs whose INTERNALDATE day is not earlier.
        self.honor_since = honor_since
        # Round 26: the EXAMINE response's UIDNEXT code; None means the server sends none.
        self.uidnext = uidnext
        self.messages_by_uid = dict(messages_by_uid)
        self.sizes_by_uid = dict(sizes_by_uid or {})
        self.internaldates_by_uid = dict(internaldates_by_uid or {})
        self.fail_fetch_uids = dict(fail_fetch_uids or {})
        self.headers_by_uid = dict(headers_by_uid or {})
        self.commands: list[tuple] = []
        self.logged_out = False

    def login(self, user: str, password: str):
        self.commands.append(('LOGIN', user))
        return ('OK', [b'Logged in'])

    def select(self, mailbox: str = 'INBOX', readonly: bool = False):
        if not readonly:
            raise AssertionError('IMAP select() MUST be called with readonly=True (EXAMINE)!')
        self.commands.append(('EXAMINE', mailbox, readonly))
        return ('OK', [str(len(self.messages_by_uid)).encode('ascii')])

    def response(self, code: str):
        if code == 'UIDVALIDITY':
            return ('UIDVALIDITY', [str(self.uidvalidity).encode('ascii')])
        if code == 'UIDNEXT' and self.uidnext is not None:
            return ('UIDNEXT', [str(self.uidnext).encode('ascii')])
        return (code, [None])

    def status(self, mailbox: str, names: str):
        self.commands.append(('STATUS', mailbox, names))
        return ('OK', [f'"{mailbox}" (UIDVALIDITY {self.uidvalidity})'.encode('ascii')])

    def uid(self, command: str, *args):
        cmd_upper = command.upper()
        if cmd_upper in self.FORBIDDEN_COMMANDS:
            raise AssertionError(f'Forbidden mutating IMAP UID command: {cmd_upper}')
        self.commands.append(('UID', cmd_upper, *args))
        if cmd_upper == 'SEARCH':
            uids = sorted(set(self.messages_by_uid) | set(self.sizes_by_uid))
            if len(args) >= 2 and isinstance(args[1], str) and args[1].startswith('UID '):
                start_text, end_text = args[1].split()[1].split(':')
                start = int(start_text)
                if end_text == '*':
                    filtered = [u for u in uids if u >= start]
                    # RFC 3501: n:* always includes the highest UID.
                    if not filtered and uids:
                        filtered = [uids[-1]]
                else:
                    low, high = sorted((start, int(end_text)))
                    filtered = [u for u in uids if low <= u <= high]
                uids = filtered
            if self.honor_since and 'SINCE' in args:
                since = datetime.strptime(args[args.index('SINCE') + 1], '%d-%b-%Y').date()
                uids = [
                    u for u in uids
                    if datetime.strptime(
                        self.internaldates_by_uid.get(u, '08-Dec-2026 09:30:00 +0000'), '%d-%b-%Y %H:%M:%S %z',
                    ).date() >= since
                ]
            return ('OK', [' '.join(str(u) for u in uids).encode('ascii')])
        if cmd_upper == 'FETCH':
            uid_val = int(args[0])
            spec = str(args[1])
            spec_upper = spec.upper()
            if uid_val in self.fail_fetch_uids:
                err = self.fail_fetch_uids[uid_val]
                if isinstance(err, Exception):
                    raise err
                return (str(err), [b'Transient failure'])
            if 'RFC822.SIZE' in spec_upper:
                size = self.sizes_by_uid.get(uid_val, len(self.messages_by_uid.get(uid_val, b'')))
                idate = self.internaldates_by_uid.get(uid_val, '08-Dec-2026 09:30:00 +0000')
                return ('OK', [f'{uid_val} (UID {uid_val} RFC822.SIZE {size} INTERNALDATE "{idate}")'.encode('ascii')])
            if 'BODY.PEEK[HEADER.FIELDS' in spec_upper:
                hdr = self.headers_by_uid.get(uid_val, b'From: huge@fictional.invalid\r\nSubject: Big Mail\r\n\r\n')
                return ('OK', [(f'{uid_val} (UID {uid_val} BODY[HEADER.FIELDS] {{{len(hdr)}}})'.encode('ascii'), hdr), b')'])
            if 'BODY.PEEK[]' not in spec_upper:
                raise AssertionError(f'IMAP FETCH must use BODY.PEEK[], got {spec!r}')
            raw = self.messages_by_uid[uid_val]
            return ('OK', [(f'{uid_val} (UID {uid_val} BODY[] {{{len(raw)}}})'.encode('ascii'), raw), b')'])
        raise AssertionError(f'Unexpected IMAP UID command: {command} {args}')

    def store(self, *_args, **_kwargs):
        raise AssertionError('Forbidden IMAP command: STORE')

    def expunge(self, *_args, **_kwargs):
        raise AssertionError('Forbidden IMAP command: EXPUNGE')

    def copy(self, *_args, **_kwargs):
        raise AssertionError('Forbidden IMAP command: COPY')

    def append(self, *_args, **_kwargs):
        raise AssertionError('Forbidden IMAP command: APPEND')

    def close(self, *_args, **_kwargs):
        raise AssertionError('Forbidden IMAP command: CLOSE')

    def logout(self):
        self.logged_out = True
        self.commands.append(('LOGOUT',))
        return ('BYE', [b'Logged out'])


def _prompt_parts(prompt: str) -> tuple[str, str]:
    """Return ``(subject, message text)`` from an inbox model prompt."""
    subject = ''
    for line in prompt.splitlines():
        if line.startswith('Subject: '):
            subject = line[len('Subject: '):]
            break
    body = prompt.split('\n<<<\n', 1)[1].rsplit('\n>>>', 1)[0] if '\n<<<\n' in prompt else ''
    return subject, body


def rule_echo_model(prompt: str, schema: dict) -> dict:
    """Fake ``codex_runtime.generate`` that agrees with the rules and quotes the text verbatim."""
    from hiring_scraper.auto_apply_inbox import ParsedEmail as _Parsed
    subject, body = _prompt_parts(prompt)
    probe = _Parsed(
        uid=None, message_id='<probe@test.invalid>', in_reply_to=None, references=(), from_address='',
        from_name='', from_domain='', subject=subject, received_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
        snippet='', match_body=body, classify_body=body, has_calendar_invite=False, is_dsn_report=False,
        links=(), dsn_original_message_ids=(), dsn_failed_recipients=(),
    )
    kind, _conf = classify_email(probe, own_addresses=())
    if kind not in ('acknowledgement', 'rejection', 'interview', 'offer', 'request'):
        kind = 'other'
    quote = ' '.join(body.split())[:200]
    return {
        'kind': kind,
        'addressed_to_applicant': True,
        'decision_is_current': True,
        'evidence_quote': quote,
        'confidence': 0.9,
    }


def scripted_model(kind: str, quote: str, *, confidence: float = 0.95, addressed: bool = True,
                   current: bool = True):
    def fake(prompt: str, schema: dict) -> dict:
        return {
            'kind': kind,
            'addressed_to_applicant': addressed,
            'decision_is_current': current,
            'evidence_quote': quote,
            'confidence': confidence,
        }
    return fake


# --- Pure unit tests (no database required) ---------------------------------------

class AutoApplyInboxPureTests(unittest.TestCase):
    def test_imap_config_defaults_to_smtp_credentials_and_password_file(self):
        with TemporaryDirectory() as tmp:
            pw_file = Path(tmp) / 'pw.txt'
            pw_file.write_text('secret-from-file\n', encoding='utf-8')
            env = {
                'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
                'RADIUS_APPLY_SMTP_USER': 'apply@fictional.invalid',
                'RADIUS_APPLY_SMTP_PASSWORD_FILE': str(pw_file),
            }
            with patch.dict(os.environ, env, clear=True):
                cfg = imap_config()
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertEqual(cfg.host, 'imap.fictional.invalid')
            self.assertEqual(cfg.port, 993)
            self.assertEqual(cfg.user, 'apply@fictional.invalid')
            self.assertEqual(cfg.password, 'secret-from-file')
            self.assertEqual(cfg.folder, 'INBOX')

        # Missing IMAP host -> unconfigured even if SMTP is set.
        with patch.dict(os.environ, {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional.invalid',
            'RADIUS_APPLY_SMTP_USER': 'apply@fictional.invalid',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret',
        }, clear=True):
            self.assertIsNone(imap_config())

    def test_parse_html_only_truncates_snippet_and_ignores_attachments(self):
        long_para = 'Hello from Nordstern Energie! ' * 40
        html = (
            f'<html><head><style>.x{{color:red}}</style></head>'
            f'<body><p>{long_para}</p>'
            f'<a href="https://calendly.com/nordstern-hr/intro">Pick a slot</a></body></html>'
        )
        raw = _build_eml(
            from_addr='Nordstern Recruiting <hr@nordstern-energie.invalid>',
            subject='  Einladung   zum Gespräch  ',
            body_html=html,
            attachment=('brochure.pdf', b'%PDF-1.4 SECRET-BINARY-PAYLOAD'),
        )
        parsed = parse_email_bytes(raw, uid=7, uidvalidity=99)
        self.assertEqual(parsed.from_address, 'hr@nordstern-energie.invalid')
        self.assertEqual(parsed.from_domain, 'nordstern-energie.invalid')
        self.assertEqual(parsed.subject, 'Einladung zum Gespräch')
        self.assertEqual(len(parsed.snippet), 600)
        self.assertNotIn('color:red', parsed.snippet)
        self.assertNotIn('SECRET-BINARY-PAYLOAD', parsed.snippet)
        self.assertIn('https://calendly.com/nordstern-hr/intro', parsed.links)

    def test_classify_all_classes_in_de_en_es(self):
        cases = [
            # Acknowledgement (de / en / es)
            ('acknowledgement', 0.9, _build_eml(
                from_addr='hr@nordstern.invalid',
                subject='Eingangsbestätigung Ihrer Bewerbung',
                body_text='Vielen Dank für Ihre Bewerbung! Wir haben Ihre Bewerbung erhalten und prüfen Ihre Unterlagen.',
            )),
            ('acknowledgement', 0.9, _build_eml(
                from_addr='jobs@kestrel.invalid',
                subject='Thank you for applying',
                body_text='We received your application for Backend Engineer and our team will review it shortly.',
            )),
            ('acknowledgement', 0.9, _build_eml(
                from_addr='talento@valverde.invalid',
                subject='Confirmación de recepción',
                body_text='Hemos recibido tu candidatura para el puesto. Gracias por postularte.',
            )),
            # Rejection (de / en / es)
            ('rejection', 0.9, _build_eml(
                from_addr='hr@nordstern.invalid',
                subject='Rückmeldung zu Ihrer Bewerbung',
                body_text='Leider können wir Ihre Bewerbung nicht berücksichtigen und müssen Ihnen heute absagen.',
            )),
            ('rejection', 0.9, _build_eml(
                from_addr='jobs@kestrel.invalid',
                subject='Update on your application',
                body_text='Unfortunately we are not moving forward with your application. We decided to pursue other candidates.',
            )),
            ('rejection', 0.9, _build_eml(
                from_addr='talento@valverde.invalid',
                subject='Proceso de selección',
                body_text='Lamentablemente no continuaremos con tu candidatura porque la vacante ya ha sido cubierta.',
            )),
            # Interview (de / en / es + calendar invite + Calendly + MS Bookings)
            ('interview', 0.9, _build_eml(
                from_addr='hr@nordstern.invalid',
                subject='Einladung zum Vorstellungsgespräch',
                body_text='Wir möchten Sie gerne zu einem Kennenlerngespräch einladen. Lassen Sie uns einen Termin vereinbaren.',
            )),
            ('interview', 0.9, _build_eml(
                from_addr='jobs@kestrel.invalid',
                subject='Next steps: Technical interview',
                body_text='We would like to invite you to an interview next week. Please share your availability.',
            )),
            ('interview', 0.9, _build_eml(
                from_addr='talento@valverde.invalid',
                subject='Invitación a una entrevista',
                body_text='Nos gustaría agendar una entrevista técnica contigo la próxima semana.',
            )),
            ('interview', 0.9, _build_eml(
                from_addr='hr@nordstern.invalid',
                subject='Gespräch am Donnerstag',
                body_text='Details anbei.',
                calendar_ics=(
                    'BEGIN:VCALENDAR\nVERSION:2.0\nMETHOD:REQUEST\nBEGIN:VEVENT\nSUMMARY:Intro Call\n'
                    'ATTENDEE;CN=Applicant:mailto:applicant@fictional-mailbox.invalid\nEND:VEVENT\nEND:VCALENDAR'
                ),
                calendar_method='REQUEST',
            )),
            ('interview', 0.9, _build_eml(
                from_addr='hr@kestrel.invalid',
                subject='Quick chat',
                body_html='<p>We would like to invite you to an intro call. Please pick a time: <a href="https://outlook.office365.com/owa/calendar/Kestrel@kestrel.invalid/bookings/">Bookings</a></p>',
            )),
            # Offer (de / en / es)
            ('offer', 0.9, _build_eml(
                from_addr='hr@nordstern.invalid',
                subject='Vertragsangebot - Backend Engineer',
                body_text='Wir freuen uns sehr, Ihnen die Stelle als Backend Engineer anzubieten. Ihr Vertragsangebot ist anbei.',
            )),
            ('offer', 0.9, _build_eml(
                from_addr='jobs@kestrel.invalid',
                subject='Offer letter - Systems Engineer',
                body_text='We are pleased to offer you the Systems Engineer position. Please find the formal offer letter attached.',
            )),
            ('offer', 0.9, _build_eml(
                from_addr='talento@valverde.invalid',
                subject='Oferta laboral',
                body_text='Nos complace ofrecerte el puesto de Ingeniero Backend. Adjuntamos la carta de oferta.',
            )),
            # Request (de / en / es + HackerRank/Codility/aon/cut-e)
            ('request', 0.9, _build_eml(
                from_addr='hr@nordstern.invalid',
                subject='Rückfrage zu Ihren Unterlagen',
                body_text='Könnten Sie uns bitte noch Ihre Gehaltsvorstellungen mitteilen und Ihre Zeugnisse nachreichen?',
            )),
            ('request', 0.9, _build_eml(
                from_addr='jobs@kestrel.invalid',
                subject='Online coding assessment',
                body_text='Please complete the Codility coding challenge within 5 days to proceed.',
            )),
            ('request', 0.9, _build_eml(
                from_addr='talento@valverde.invalid',
                subject='Documentación adicional',
                body_text='Por favor envíanos tus expectativas salariales y completa la prueba técnica online.',
            )),
            ('request', 0.9, _build_eml(
                from_addr='assessments@kestrel.invalid',
                subject='Your assessment link',
                body_text='Access your cut-e / Aon assessment portal using the link below.',
            )),
            # Bounce
            ('bounce', 0.9, _build_dsn_bounce_eml(
                failed_recipient='jobs@nordstern.invalid',
                original_message_id='<sent-1@fictional-mailbox.invalid>',
            )),
            # Other
            ('other', 0.3, _build_eml(
                from_addr='newsletter@somewhere.invalid',
                subject='Quarterly company digest',
                body_text='Read our latest engineering blog post about wind turbines.',
            )),
        ]
        for expected_kind, expected_conf, raw in cases:
            parsed = parse_email_bytes(raw)
            kind, conf = classify_email(parsed, own_addresses=('applicant@fictional-mailbox.invalid',))
            self.assertEqual((kind, conf), (expected_kind, expected_conf), f'Failed for subject={parsed.subject!r}')

    def test_rejection_outranks_acknowledgement_and_ambiguous_classes_get_0_6(self):
        # Rejection + acknowledgement -> rejection at 0.9
        raw_rej = _build_eml(
            from_addr='hr@kestrel.invalid',
            subject='Your application at Kestrel',
            body_text=(
                'Thank you for applying and we received your application for Backend Engineer. '
                'Unfortunately we are not moving forward at this time.'
            ),
        )
        kind, conf = classify_email(parse_email_bytes(raw_rej))
        self.assertEqual(kind, 'rejection')
        self.assertEqual(conf, 0.9)

        # Ambiguous: both interview AND request (HackerRank) -> confidence 0.6 (routes to review)
        raw_ambig = _build_eml(
            from_addr='hr@kestrel.invalid',
            subject='Interview and HackerRank test',
            body_text='We would like to invite you to an interview and also ask you to complete our HackerRank test.',
        )
        kind2, conf2 = classify_email(parse_email_bytes(raw_ambig))
        self.assertEqual(kind2, 'interview')
        self.assertEqual(conf2, 0.6)

    def test_read_only_imap_commands_uid_resume_and_uidvalidity_reset(self):
        cfg = ImapConfig(
            host='imap.fictional.invalid', port=993, user='u@fictional.invalid',
            password='pw', folder='INBOX',
        )
        msg1 = _build_eml(from_addr='hr@nordstern.invalid', subject='Msg 1', message_id='<m1@fictional.invalid>')
        msg2 = _build_eml(from_addr='hr@nordstern.invalid', subject='Msg 2', message_id='<m2@fictional.invalid>')
        msg3 = _build_eml(from_addr='hr@nordstern.invalid', subject='Msg 3', message_id='<m3@fictional.invalid>')

        # 1. First poll (saved_uidvalidity=None) -> SINCE 30 days, EXAMINE + BODY.PEEK[]
        fake1 = FakeReadOnlyImap(uidvalidity=1001, messages_by_uid={10: msg1, 11: msg2})
        batch1 = fetch_new_emails(
            cfg, saved_uidvalidity=None, saved_last_uid=0,
            now=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc),
            imap_factory=lambda _c: fake1,
        )
        self.assertTrue(batch1.rescanned)
        self.assertEqual(batch1.uidvalidity, 1001)
        self.assertEqual(batch1.last_uid, 11)
        self.assertEqual([m.uid for m in batch1.messages], [10, 11])
        self.assertTrue(fake1.logged_out)
        self.assertIn(('EXAMINE', 'INBOX', True), fake1.commands)
        # Round 28: the first scan records a boundary (no UIDNEXT: SEARCH ALL) and filters by date only
        # up to it; UIDs above it are searched without a date filter.
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:11', 'SINCE', '08-Nov-2026'), fake1.commands)
        self.assertIn(('UID', 'SEARCH', None, 'UID 12:*'), fake1.commands)
        self.assertEqual(batch1.rescan_boundary_uid, 11)
        self.assertTrue(batch1.initial_scan)

        # 2. Incremental poll with same UIDVALIDITY and no new messages -> fetches nothing!
        fake2 = FakeReadOnlyImap(uidvalidity=1001, messages_by_uid={10: msg1, 11: msg2})
        batch2 = fetch_new_emails(
            cfg, saved_uidvalidity=1001, saved_last_uid=11,
            imap_factory=lambda _c: fake2,
        )
        self.assertFalse(batch2.rescanned)
        self.assertEqual(batch2.last_uid, 11)
        self.assertEqual(batch2.messages, ())
        self.assertIn(('UID', 'SEARCH', None, 'UID 12:*'), fake2.commands)

        # 3. Incremental poll with new UID 12 -> fetches ONLY UID 12
        fake3 = FakeReadOnlyImap(uidvalidity=1001, messages_by_uid={10: msg1, 11: msg2, 12: msg3})
        batch3 = fetch_new_emails(
            cfg, saved_uidvalidity=1001, saved_last_uid=11,
            imap_factory=lambda _c: fake3,
        )
        self.assertFalse(batch3.rescanned)
        self.assertEqual([m.uid for m in batch3.messages], [12])
        self.assertEqual(batch3.last_uid, 12)

        # 4. UIDVALIDITY changed (1001 -> 2002) -> rescans last 30 days via SINCE
        fake4 = FakeReadOnlyImap(uidvalidity=2002, messages_by_uid={1: msg1, 2: msg3})
        batch4 = fetch_new_emails(
            cfg, saved_uidvalidity=1001, saved_last_uid=12,
            now=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc),
            imap_factory=lambda _c: fake4,
        )
        self.assertTrue(batch4.rescanned)
        self.assertEqual(batch4.uidvalidity, 2002)
        self.assertEqual([m.uid for m in batch4.messages], [1, 2])
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:2', 'SINCE', '08-Nov-2026'), fake4.commands)
        self.assertFalse(batch4.initial_scan)


# --- PostgreSQL integration tests -------------------------------------------------


# --- Review round 4: pure regression tests (invented mails and companies only) -----

OWN = ('applicant@fictional-mailbox.invalid',)


def _kind(raw: bytes, **kwargs) -> str:
    kwargs.setdefault('own_addresses', OWN)
    return classify_email(parse_email_bytes(raw, uid=1), **kwargs)[0]


def _plain(body: str, *, subject: str = 'Ihre Bewerbung', **kwargs) -> bytes:
    return _build_eml(from_addr='talent@lumen-werke.invalid', subject=subject, body_text=body, **kwargs)


class AutoApplyInboxReview4PureTests(unittest.TestCase):
    def test_a5_conditional_process_and_negated_wording_is_not_a_decision(self):
        not_rejection = (
            'Vielen Dank für Ihre Bewerbung. Im Fall einer Absage benachrichtigen wir Sie ebenfalls per E-Mail.',
            'Danke! Falls wir Ihre Bewerbung nicht berücksichtigen können, erhalten Sie eine Absage.',
            'Sollten wir uns gegen Sie entscheiden, erhalten Sie eine kurze Absage.',
        )
        for body in not_rejection:
            with self.subTest(body=body):
                self.assertNotEqual(_kind(_plain(body)), 'rejection')
        not_interview = (
            # Workday-style receipt that explains the process.
            'Thank you for applying to Orbitline Systems. We have received your application.\n'
            'Next steps may include a phone screen. Here is how to schedule an interview once a recruiter '
            'reaches out: use the link in the invitation email.',
            'No nos gustaría invitarte a una entrevista en este momento.',
            # Wrapped prose: the guard sits on the line before the invitation wording.
            'Thanks for your application. If your\nprofile matches the role, we would like to invite you\n'
            'to an interview.',
            "We won't schedule an interview for this position.",
            'Only selected candidates will be invited to an interview.',
            'Should your profile match, we will invite you to an interview.',
        )
        for body in not_interview:
            with self.subTest(body=body):
                self.assertNotEqual(_kind(_plain(body, subject='Your application')), 'interview')

    def test_a5_missed_variants_are_caught(self):
        cases = (
            ('Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.', 'rejection'),
            ('We have decided to move forward with other candidates whose experience more closely matches '
             'the role.', 'rejection'),
            ('Lamentablemente hemos decidido continuar con otros candidatos.', 'rejection'),
            ("We'd like to invite you to a Teams video call to talk about the role.", 'interview'),
            ('¿Nos podrías indicar tu disponibilidad para una llamada por Teams la próxima semana?', 'interview'),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(_kind(_plain(body)), expected)

    def test_b1_html_quote_containers_are_removed(self):
        html = (
            '<html><body><p>Thanks for the update, we will get back to you.</p>'
            '<blockquote><p>We would like to invite you to an interview next week.</p></blockquote>'
            '</body></html>'
        )
        raw = _build_eml(from_addr='talent@lumen-werke.invalid', subject='Re: Interview', body_html=html)
        parsed = parse_email_bytes(raw, uid=1)
        self.assertNotIn('invite you', parsed.classify_body)
        self.assertNotEqual(classify_email(parsed, own_addresses=OWN)[0], 'interview')
        for container in (
            '<div class="gmail_quote">We would like to invite you to an interview.</div>',
            '<div type="cite">We would like to invite you to an interview.</div>',
            '<div id="divRplyFwdMsg">From: x</div><p>We would like to invite you to an interview.</p>',
            '<hr><p>From: Old Sender</p><p>We would like to invite you to an interview.</p>',
        ):
            with self.subTest(container=container):
                raw = _build_eml(
                    from_addr='talent@lumen-werke.invalid', subject='Re: Update',
                    body_html=f'<p>Short note, nothing new yet.</p>{container}',
                )
                parsed = parse_email_bytes(raw, uid=1)
                self.assertNotIn('invite you', parsed.classify_body)
                self.assertIn('nothing new', parsed.classify_body)

    def test_b2_root_attachment_has_no_text(self):
        msg = EmailMessage()
        msg['From'] = 'talent@lumen-werke.invalid'
        msg['To'] = 'applicant@fictional-mailbox.invalid'
        msg['Subject'] = 'Document'
        msg['Message-ID'] = '<root-att@lumen-werke.invalid>'
        msg['Date'] = 'Tue, 08 Dec 2026 09:30:00 +0000'
        msg.set_content('We would like to invite you to an interview.', charset='utf-8')
        msg['Content-Disposition'] = 'attachment; filename="notes.txt"'
        parsed = parse_email_bytes(msg.as_bytes(), uid=1)
        self.assertEqual(parsed.snippet, '')
        self.assertEqual(parsed.classify_body, '')
        self.assertNotEqual(classify_email(parsed, own_addresses=OWN)[0], 'interview')

    def test_b4_calendar_needs_request_attendee_and_interview_wording(self):
        def ics(summary: str, attendee: str = 'applicant@fictional-mailbox.invalid', method: str = 'REQUEST') -> str:
            return (
                'BEGIN:VCALENDAR\r\nVERSION:2.0\r\n'
                f'METHOD:{method}\r\nBEGIN:VEVENT\r\nUID:evt-1@lumen-werke.invalid\r\n'
                f'SUMMARY:{summary}\r\nATTENDEE;CN=Someone:mailto:{attendee}\r\n'
                'DTSTART:20261210T090000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
            )
        body = 'Please find the meeting attached.'
        unrelated = _plain(body, subject='Invitation', calendar_ics=ics('Quarterly all-hands'), calendar_method='REQUEST')
        self.assertNotEqual(_kind(unrelated), 'interview')
        not_attendee = _plain(
            body, subject='Invitation', calendar_ics=ics('Interview', attendee='someone@else.invalid'),
            calendar_method='REQUEST',
        )
        self.assertNotEqual(_kind(not_attendee), 'interview')
        interview = _plain(body, subject='Invitation', calendar_ics=ics('Interview – Backend'), calendar_method='REQUEST')
        self.assertEqual(_kind(interview), 'interview')
        by_title = _plain(body, subject='Invitation', calendar_ics=ics('Platform Engineer chat with Lumen'),
                          calendar_method='REQUEST')
        self.assertEqual(_kind(by_title, calendar_terms=('Platform Engineer',)), 'interview')
        # The applicant reached through a configured alias counts as an attendee.
        alias_invite = _plain(
            body, subject='Invitation', calendar_ics=ics('Interview', attendee='jobs-alias@fictional-mailbox.invalid'),
            calendar_method='REQUEST',
        )
        with patch.dict(os.environ, {'RADIUS_APPLY_ADDRESS_ALIASES': ' jobs-alias@fictional-mailbox.invalid , '},
                        clear=True):
            self.assertIn('jobs-alias@fictional-mailbox.invalid', auto_apply_inbox_core.own_application_addresses())
            self.assertEqual(classify_email(parse_email_bytes(alias_invite, uid=1))[0], 'interview')
        self.assertNotEqual(_kind(alias_invite), 'interview')

    def test_b5_control_characters_are_stripped_from_persisted_strings(self):
        raw = _plain('Hallo\x00 Welt\x07, wir laden Sie\x1b gerne ein.\n\tDanke', subject='Betreff\x00 mit NUL')
        parsed = parse_email_bytes(raw, uid=1)
        for value in (parsed.snippet, parsed.subject, parsed.classify_body, parsed.match_body):
            self.assertNotIn('\x00', value)
            self.assertNotIn('\x07', value)
            self.assertNotIn('\x1b', value)
        self.assertIn('\t', parsed.classify_body)
        self.assertEqual(auto_apply_inbox_core.clean_persisted_text('a\x00b\nc\td\x7f'), 'ab\nc\td')

    def test_c1_public_suffix_list_includes_private_suffixes(self):
        from hiring_scraper.auto_apply_inbox import normalize_domain_root
        from hiring_scraper.auto_apply_sheet import registrable_domain
        self.assertEqual(normalize_domain_root('acme.github.io'), 'acme.github.io')
        self.assertNotEqual(normalize_domain_root('acme.github.io'), normalize_domain_root('other.github.io'))
        self.assertEqual(normalize_domain_root('jobs.mail.lumen-werke.co.uk'), 'lumen-werke.co.uk')
        self.assertIsNone(normalize_domain_root('github.io'))
        self.assertEqual(registrable_domain('apply.acme.github.io'), 'acme.github.io')
        self.assertEqual(registrable_domain('127.0.0.1'), '')

    def test_c2_no_effect_headers_count_by_presence(self):
        body = 'We would like to invite you to an interview.'
        self.assertEqual(_kind(_plain(body, subject='Interview')), 'interview')
        excluded = (
            {'List-Id': ''},
            {'List-Unsubscribe': ''},
            {'X-Autoreply': 'yes'},
            {'X-Autorespond': ''},
            {'Auto-Submitted': 'auto-generated'},
        )
        for headers in excluded:
            with self.subTest(headers=headers):
                parsed = parse_email_bytes(_plain(body, subject='Interview', extra_headers=headers), uid=1)
                self.assertIsNotNone(auto_apply_inbox_core.no_effect_reason(parsed, own_addresses=OWN))
                self.assertEqual(classify_email(parsed, own_addresses=OWN), ('other', 0.3))
        allowed = ({'X-Autoreply': 'no'}, {'X-Autorespond': 'false'}, {'Auto-Submitted': 'no'})
        for headers in allowed:
            with self.subTest(headers=headers):
                parsed = parse_email_bytes(_plain(body, subject='Interview', extra_headers=headers), uid=1)
                self.assertIsNone(auto_apply_inbox_core.no_effect_reason(parsed, own_addresses=OWN))
                self.assertEqual(classify_email(parsed, own_addresses=OWN)[0], 'interview')

    def test_c3_address_alias_is_own_from(self):
        raw = _build_eml(from_addr='jobs-alias@fictional-mailbox.invalid', subject='Interview',
                         body_text='We would like to invite you to an interview.')
        parsed = parse_email_bytes(raw, uid=1)
        with patch.dict(os.environ, {'RADIUS_APPLY_ADDRESS_ALIASES': 'jobs-alias@fictional-mailbox.invalid'},
                        clear=True):
            self.assertEqual(auto_apply_inbox_core.no_effect_reason(parsed), 'own_from')
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(auto_apply_inbox_core.no_effect_reason(parsed))

    def test_d1_dsn_blocks_judged_alone(self):
        one = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@lumen-werke.invalid', original_message_id='<sent-1@fictional-mailbox.invalid>',
        ), uid=1)
        two = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='hr@orbitline.invalid', original_message_id='<sent-2@fictional-mailbox.invalid>',
        ), uid=2)
        self.assertEqual(classify_email(one, own_addresses=OWN)[0], 'bounce')
        self.assertEqual(classify_email(two, own_addresses=OWN)[0], 'bounce')
        for bad_status, bad_action in (('5.1.1, 4.0.0', 'failed'), ('5.1.1', 'failed, delayed'), ('5.1', 'failed')):
            with self.subTest(status=bad_status, action=bad_action):
                parsed = parse_email_bytes(_build_dsn_bounce_eml(
                    failed_recipient='jobs@lumen-werke.invalid', original_message_id='<sent-1@fictional-mailbox.invalid>',
                    status=bad_status, action=bad_action,
                ), uid=3)
                self.assertFalse(any(r.permanent_failure for r in parsed.dsn_recipients))
                self.assertNotEqual(classify_email(parsed, own_addresses=OWN)[0], 'bounce')
        two_recipients = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='a@lumen-werke.invalid, b@lumen-werke.invalid',
            original_message_id='<sent-1@fictional-mailbox.invalid>',
        ), uid=4)
        self.assertNotEqual(classify_email(two_recipients, own_addresses=OWN)[0], 'bounce')

    def test_g1_g2_g3_uidvalidity_size_and_deadline(self):
        cfg = ImapConfig(host='imap.fictional.invalid', port=993, user='u@fictional.invalid',
                         password='pw-not-real', folder='INBOX')
        raw = _plain('Danke für Ihre Bewerbung.')

        class NoUidValidity(FakeReadOnlyImap):
            def response(self, code):
                return (code, [None])

            def status(self, mailbox, names):
                return ('OK', [f'"{mailbox}" (MESSAGES 1)'.encode('ascii')])

        imap = NoUidValidity(uidvalidity=7, messages_by_uid={1: raw})
        with self.assertRaises(ImapPollError) as ctx:
            fetch_new_emails(cfg, saved_uidvalidity=7, saved_last_uid=0, imap_factory=lambda _c: imap)
        self.assertEqual(ctx.exception.category, 'protocol_error')
        self.assertFalse(any(c[:2] == ('UID', 'SEARCH') for c in imap.commands))

        class NoSize(FakeReadOnlyImap):
            def uid(self, command, *args):
                if command.upper() == 'FETCH' and 'RFC822.SIZE' in str(args[1]).upper():
                    self.commands.append(('UID', 'FETCH', *args))
                    return ('OK', [f'{args[0]} (UID {args[0]} INTERNALDATE "08-Dec-2026 09:30:00 +0000")'.encode()])
                return super().uid(command, *args)

        imap = NoSize(uidvalidity=7, messages_by_uid={1: raw})
        batch = fetch_new_emails(cfg, saved_uidvalidity=None, saved_last_uid=0, imap_factory=lambda _c: imap)
        self.assertEqual(len(batch.messages), 1)
        self.assertEqual(batch.messages[0].quarantine, 'size_unknown')
        self.assertIsNone(batch.messages[0].raw_bytes)
        self.assertFalse(any('BODY.PEEK[]' in str(c) and 'HEADER' not in str(c) for c in imap.commands))

        imap = FakeReadOnlyImap(uidvalidity=7, messages_by_uid={1: raw})
        fetch_new_emails(cfg, saved_uidvalidity=None, saved_last_uid=0, imap_factory=lambda _c: imap)
        body_fetches = [c for c in imap.commands if c[:2] == ('UID', 'FETCH') and 'BODY.PEEK[]' in str(c[3])]
        self.assertEqual(body_fetches[0][3], f'(BODY.PEEK[]<0.{5 * 1024 * 1024}>)')

        # A literal shorter than RFC822.SIZE is truncated -> quarantined, never parsed.
        imap = FakeReadOnlyImap(uidvalidity=7, messages_by_uid={1: raw}, sizes_by_uid={1: len(raw) + 500})
        batch = fetch_new_emails(cfg, saved_uidvalidity=None, saved_last_uid=0, imap_factory=lambda _c: imap)
        self.assertEqual(batch.messages[0].quarantine, 'truncated')

        # The deadline is checked before each IMAP command: time runs out after LOGIN, before EXAMINE.
        clock = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0])
        imap = FakeReadOnlyImap(uidvalidity=7, messages_by_uid={1: raw})
        with self.assertRaises(ImapPollError) as ctx:
            fetch_new_emails(cfg, saved_uidvalidity=7, saved_last_uid=0, imap_factory=lambda _c: imap,
                             deadline=10.0, monotonic_fn=lambda: next(clock))
        self.assertEqual(ctx.exception.category, 'timeout')
        self.assertFalse(any(c[0] == 'EXAMINE' for c in imap.commands))
        self.assertTrue(imap.logged_out)
        with self.assertRaises(ImapPollError):
            fetch_new_emails(cfg, saved_uidvalidity=7, saved_last_uid=0,
                             imap_factory=lambda _c: FakeReadOnlyImap(uidvalidity=7, messages_by_uid={}),
                             deadline=5.0, monotonic_fn=lambda: 6.0)



def _with_top_auth(raw: bytes, header_value: str) -> bytes:
    """Prepend an ``Authentication-Results`` header above everything (as a receiving MX would)."""
    return f'Authentication-Results: {header_value}\n'.encode() + raw


def _dsn_with_fields(extra_fields: str, *, final_recipient: str = 'jobs@lumen-werke.invalid') -> bytes:
    raw = _build_dsn_bounce_eml(
        failed_recipient=final_recipient, original_message_id='<sent-1@fictional-mailbox.invalid>',
    ).decode()
    # Drop the entire text/rfc822-headers returned part so only the DSN field carries the original id.
    marker = '--==DSN-BOUNDARY-12345==\r\nContent-Type: text/rfc822-headers\r\n'
    closing = '--==DSN-BOUNDARY-12345==--\r\n'
    start = raw.index(marker)
    end = raw.index(closing, start)
    raw = raw[:start] + raw[end:]
    raw = raw.replace('Reporting-MTA: dns; mail.fictional.invalid\r\n',
                      f'Reporting-MTA: dns; mail.fictional.invalid\r\n{extra_fields}', 1)
    return raw.encode()


class AutoApplyInboxReview5PureTests(unittest.TestCase):
    """Review round 5, section 5 (inbox) without a database; invented companies and mails only."""

    def test_5_1_guarded_sentences_veto_a_confident_model(self):
        probes = (
            ('Vielen Dank für Ihre Bewerbung. Im Fall einer Absage benachrichtigen wir Sie ebenfalls per E-Mail.',
             'rejection', 'Im Fall einer Absage benachrichtigen wir Sie'),
            ('Thanks for applying. Here is how to schedule an interview if your profile matches the role.',
             'interview', 'how to schedule an interview if your profile matches'),
            ('Gracias por tu candidatura. No nos gustaría invitarte a una entrevista en este momento.',
             'interview', 'nos gustaría invitarte a una entrevista'),
        )
        for body, kind, quote in probes:
            with self.subTest(body=body):
                parsed = parse_email_bytes(_plain(body, subject='Your application'), uid=1)
                rules = {_kind(_plain(body, subject='Your application'))}
                self.assertNotIn(kind, rules)
                verdict = auto_apply_inbox.ModelVerdict(kind, True, True, quote, 0.99)
                authored = auto_apply_inbox.model_authored_slice(parsed)
                self.assertTrue(auto_apply_inbox_core.quote_overlaps_guarded_span(parsed, quote))
                self.assertEqual(
                    auto_apply_inbox.model_review_reason(verdict, rules, authored, parsed), 'model_guarded',
                )
        # An unguarded decision sentence still passes.
        body = 'Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.'
        parsed = parse_email_bytes(_plain(body), uid=2)
        verdict = auto_apply_inbox.ModelVerdict('rejection', True, True, 'nicht weiter berücksichtigen', 0.95)
        self.assertIsNone(auto_apply_inbox.model_review_reason(
            verdict, {'rejection'}, auto_apply_inbox.model_authored_slice(parsed), parsed,
        ))

    def test_5_2_sender_authentication_uses_only_the_topmost_header(self):
        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional-mailbox.invalid'}):
            self._sender_authentication_probes()

    def _sender_authentication_probes(self):
        def parsed(raw):
            return parse_email_bytes(raw, uid=1)

        mail = dict(from_addr='talent@lumen-werke.invalid', subject='Einladung', body_text='Hallo')
        self.assertTrue(parsed(_build_eml(**mail)).sender_authenticated)
        self.assertFalse(parsed(_build_eml(**mail, authenticated=False)).sender_authenticated)
        # Spoofed: the sender added a "pass" header lower down; the receiver's topmost header failed.
        spoofed = _with_top_auth(
            _build_eml(**mail, authenticated=False, extra_headers={
                'Authentication-Results': 'mx.fictional-mailbox.invalid; dmarc=pass header.from=lumen-werke.invalid',
            }),
            'mx.fictional-mailbox.invalid; dmarc=fail header.from=lumen-werke.invalid',
        )
        self.assertFalse(parsed(spoofed).sender_authenticated)
        for header, expected in (
            ('mx.fictional-mailbox.invalid; dmarc=pass header.from=other-werke.invalid', False),
            ('mx.fictional-mailbox.invalid; dkim=pass header.d=mail.lumen-werke.invalid', True),
            ('mx.fictional-mailbox.invalid; dkim=pass header.d=bulk-sender.invalid', False),
            ('mx.fictional-mailbox.invalid; spf=pass smtp.mailfrom=lumen-werke.invalid', False),
            ('mx.fictional-mailbox.invalid; dmarc=fail header.from=lumen-werke.invalid; '
             'dkim=pass header.d=lumen-werke.invalid', True),
            # Round 6 (5): no header.i fallback.
            ('mx.fictional-mailbox.invalid; dkim=pass header.i=@lumen-werke.invalid', False),
        ):
            with self.subTest(header=header):
                raw = _with_top_auth(_build_eml(**mail, authenticated=False), header)
                self.assertEqual(parsed(raw).sender_authenticated, expected)
        pinned = _with_top_auth(_build_eml(**mail, authenticated=False),
                                'attacker.invalid; dmarc=pass header.from=lumen-werke.invalid')
        self.assertFalse(parsed(pinned).sender_authenticated)
        self.assertTrue(parsed(_build_eml(**mail)).sender_authenticated)

    def test_5_3_outlook_reply_boundary_drops_everything_after_it(self):
        old_rejection = 'Leider müssen wir Ihnen mitteilen, dass wir uns für andere Kandidaten entschieden haben.'
        variants = {
            'divRplyFwdMsg': (
                '<html><body><div>Danke, wir melden uns bald.</div>'
                '<div id="divRplyFwdMsg"><b>From:</b> HR Lumen<br><b>Sent:</b> Monday</div>'
                f'<div>{old_rejection}</div></body></html>'
            ),
            'OutlookMessageHeader': (
                '<html><body><p>Danke, wir melden uns bald.</p>'
                '<div class="OutlookMessageHeader"><b>Von:</b> HR Lumen</div>'
                f'<p>{old_rejection}</p></body></html>'
            ),
            'header-block': (
                '<html><body><p>Danke, wir melden uns bald.</p>'
                '<p>From: HR Lumen &lt;hr@lumen-werke.invalid&gt;<br>Sent: Monday, 1 December 2026<br>'
                'Subject: Ihre Bewerbung</p>'
                f'<p>{old_rejection}</p></body></html>'
            ),
        }
        for name, html in variants.items():
            with self.subTest(variant=name):
                raw = _build_eml(from_addr='talent@lumen-werke.invalid', subject='Re: Ihre Bewerbung', body_html=html)
                p = parse_email_bytes(raw, uid=1)
                self.assertNotEqual(classify_email(p, own_addresses=OWN)[0], 'rejection')
                self.assertNotIn('Kandidaten', p.snippet)
                self.assertNotIn('Kandidaten', p.classify_body)
                self.assertIn('melden uns', p.snippet)
        text = ('Danke, wir melden uns bald.\n\nFrom: HR Lumen <hr@lumen-werke.invalid>\n'
                f'Sent: Monday, 1 December 2026\nSubject: Ihre Bewerbung\n\n{old_rejection}\n')
        p = parse_email_bytes(_plain(text, subject='Re: Ihre Bewerbung'), uid=2)
        self.assertNotEqual(classify_email(p, own_addresses=OWN)[0], 'rejection')
        self.assertNotIn('Kandidaten', p.snippet)

    def test_5_4_dsn_fields_must_be_exact(self):
        # Round 11 (R9-I1): 2-part DSNs using delivery-status Original-Message-ID fallback are rejected.
        two_part_fallback = parse_email_bytes(
            _dsn_with_fields('Original-Message-ID: <sent-1@fictional-mailbox.invalid>\r\n'), uid=1,
        )
        self.assertEqual(two_part_fallback.dsn_original_message_ids, ())
        self.assertEqual(two_part_fallback.dsn_recipients, ())

        good = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@lumen-werke.invalid',
            original_message_id='<sent-1@fictional-mailbox.invalid>',
        ), uid=1)
        self.assertEqual(good.dsn_original_message_ids, ('<sent-1@fictional-mailbox.invalid>',))
        two_tokens = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@lumen-werke.invalid',
            original_message_id='<sent-1@fictional-mailbox.invalid> <sent-2@fictional-mailbox.invalid>',
        ), uid=2)
        self.assertEqual(two_tokens.dsn_original_message_ids, ())
        for recipient in ('<jobs@lumen-werke.invalid', 'jobs@lumen-werke.invalid trailing',
                          'jobs@lumen-werke.invalid>', 'a@lumen-werke.invalid b@lumen-werke.invalid'):
            with self.subTest(recipient=recipient):
                p = parse_email_bytes(_build_dsn_bounce_eml(
                    failed_recipient=recipient,
                    original_message_id='<sent-1@fictional-mailbox.invalid>',
                ), uid=3)
                self.assertFalse(any(r.permanent_failure for r in p.dsn_recipients))
                self.assertNotEqual(classify_email(p, own_addresses=OWN)[0], 'bounce')
        bracketed = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='<jobs@lumen-werke.invalid>',
            original_message_id='<sent-1@fictional-mailbox.invalid>',
        ), uid=4)
        self.assertTrue(any(r.permanent_failure for r in bracketed.dsn_recipients))

    def test_5_5_exact_5_mib_literal_is_accepted(self):
        cfg = ImapConfig(host='imap.fictional.invalid', port=993, user='u@fictional.invalid',
                         password='pw-not-real', folder='INBOX')
        limit = 5 * 1024 * 1024
        base = _plain('Danke für Ihre Bewerbung.\n')
        raw = base + b'x' * (limit - len(base))
        self.assertEqual(len(raw), limit)
        imap = FakeReadOnlyImap(uidvalidity=7, messages_by_uid={1: raw})
        batch = fetch_new_emails(cfg, saved_uidvalidity=None, saved_last_uid=0, imap_factory=lambda _c: imap)
        self.assertIsNone(batch.messages[0].quarantine)
        self.assertEqual(len(batch.messages[0].raw_bytes), limit)
        # One byte over the limit is never read.
        imap = FakeReadOnlyImap(uidvalidity=7, messages_by_uid={1: raw}, sizes_by_uid={1: limit + 1})
        batch = fetch_new_emails(cfg, saved_uidvalidity=None, saved_last_uid=0, imap_factory=lambda _c: imap)
        self.assertEqual(batch.messages[0].quarantine, 'too_large')

    def test_5_6_calendar_events_are_judged_alone_and_body_method_wins(self):
        def ics(method, events):
            return ('BEGIN:VCALENDAR\r\nVERSION:2.0\r\n' + (f'METHOD:{method}\r\n' if method else '')
                    + ''.join(events) + 'END:VCALENDAR\r\n')

        def event(attendee, summary, alarm=''):
            return (f'BEGIN:VEVENT\r\nUID:{summary}@fictional.invalid\r\nSUMMARY:{summary}\r\n'
                    f'ATTENDEE:mailto:{attendee}\r\n{alarm}END:VEVENT\r\n')

        def parsed(calendar, param=None):
            return parse_email_bytes(_build_eml(
                from_addr='talent@lumen-werke.invalid', subject='Termin', body_text='Siehe Anhang.',
                calendar_ics=calendar, calendar_method=param,
            ), uid=1)

        me = OWN[0]
        split = parsed(ics('REQUEST', [event(me, 'Team lunch'), event('other@fictional.invalid', 'Interview')]))
        self.assertEqual(len(split.calendar_events), 2)
        self.assertFalse(auto_apply_inbox_core.calendar_is_interview_evidence(split, own_addresses=OWN))
        alarm = 'BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Interview reminder\r\nEND:VALARM\r\n'
        nested = parsed(ics('REQUEST', [event(me, 'Team lunch', alarm)]))
        self.assertFalse(auto_apply_inbox_core.calendar_is_interview_evidence(nested, own_addresses=OWN))
        good = parsed(ics('REQUEST', [event(me, 'Interview Backend Engineer')]))
        self.assertTrue(auto_apply_inbox_core.calendar_is_interview_evidence(good, own_addresses=OWN))
        cancel = parsed(ics('CANCEL', [event(me, 'Interview Backend Engineer')]), param='REQUEST')
        self.assertEqual(cancel.calendar_method, 'CANCEL')
        self.assertFalse(auto_apply_inbox_core.calendar_is_interview_evidence(cancel, own_addresses=OWN))

    def test_5_7_folder_name_is_sanitised(self):
        env = {
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid', 'RADIUS_APPLY_IMAP_USER': 'u@fictional.invalid',
            'RADIUS_APPLY_IMAP_PASSWORD': 'pw-not-real', 'RADIUS_APPLY_IMAP_FOLDER': 'Bewerbungen\x07\x1b[31m\x7f',
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = imap_config()
        self.assertIsNotNone(cfg)
        self.assertFalse(any(ord(ch) < 32 or ord(ch) == 127 for ch in cfg.folder))
        self.assertTrue(cfg.folder.startswith('Bewerbungen'))


class AutoApplyInboxReview6PureTests(unittest.TestCase):
    """Review round 6 (inbox) without a database; invented companies and mails only."""

    _GOOD_ID = 'Original-Message-ID: <sent-1@fictional-mailbox.invalid>\r\n'

    def test_5_domain_authentication_needs_the_configured_authserv_id(self):
        mail = dict(from_addr='talent@kestrel-werke.invalid', subject='Einladung', body_text='Hallo')
        with patch.dict(os.environ):
            os.environ.pop('RADIUS_APPLY_IMAP_AUTHSERV_ID', None)
            # No provenance without the provider's authserv-id: never authenticated.
            self.assertFalse(parse_email_bytes(_build_eml(**mail), uid=1).sender_authenticated)
        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional-mailbox.invalid'}):
            self.assertTrue(parse_email_bytes(_build_eml(**mail), uid=1).sender_authenticated)
            for header in (
                'mx.other-provider.invalid; dmarc=pass header.from=kestrel-werke.invalid',
                'mx.fictional-mailbox.invalid.evil.invalid; dmarc=pass header.from=kestrel-werke.invalid',
                'mx.fictional-mailbox.invalid; dkim=pass header.i=talent@kestrel-werke.invalid',
            ):
                with self.subTest(header=header):
                    raw = _with_top_auth(_build_eml(**mail, authenticated=False), header)
                    self.assertFalse(parse_email_bytes(raw, uid=1).sender_authenticated)
            raw = _with_top_auth(_build_eml(**mail, authenticated=False),
                                 'mx.fictional-mailbox.invalid; dkim=pass header.d=kestrel-werke.invalid')
            self.assertTrue(parse_email_bytes(raw, uid=1).sender_authenticated)

    def test_6_folded_or_extra_dsn_values_are_malformed(self):
        good = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@kestrel-werke.invalid',
            original_message_id='<sent-1@fictional-mailbox.invalid>',
        ), uid=1)
        self.assertEqual(good.dsn_original_message_ids, ('<sent-1@fictional-mailbox.invalid>',))
        # A folded second ID (continuation line) in returned Message-ID is part of the field -> malformed.
        folded = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@kestrel-werke.invalid',
            original_message_id='<sent-1@fictional-mailbox.invalid>\r\n <sent-2@fictional-mailbox.invalid>',
        ), uid=2)
        self.assertEqual(folded.dsn_original_message_ids, ())
        self.assertIsNone(auto_apply_inbox.dsn_original_message_id(folded))  # nothing to match: no effect
        trailing = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@kestrel-werke.invalid',
            original_message_id='<sent-1@fictional-mailbox.invalid>\r\n trailing-text',
        ), uid=3)
        self.assertEqual(trailing.dsn_original_message_ids, ())
        for recipient in ('jobs@kestrel-werke.invalid\r\n <second@kestrel-werke.invalid>',
                          'jobs@kestrel-werke.invalid\r\n trailing'):
            with self.subTest(recipient=recipient):
                p = parse_email_bytes(_build_dsn_bounce_eml(
                    failed_recipient=recipient,
                    original_message_id='<sent-1@fictional-mailbox.invalid>',
                ), uid=4)
                self.assertFalse(any(r.permanent_failure for r in p.dsn_recipients))
                self.assertEqual(p.dsn_original_message_ids, ())
                self.assertNotEqual(classify_email(p, own_addresses=OWN)[0], 'bounce')
        # Two Message-ID headers in the returned original headers are ambiguous.
        raw = _build_dsn_bounce_eml(
            failed_recipient='jobs@kestrel-werke.invalid', original_message_id='<sent-1@fictional-mailbox.invalid>',
        ).decode().replace(
            'Message-ID: <sent-1@fictional-mailbox.invalid>\r\n',
            'Message-ID: <sent-1@fictional-mailbox.invalid>\r\nMessage-ID: <sent-2@fictional-mailbox.invalid>\r\n',
        ).encode()
        self.assertEqual(parse_email_bytes(raw, uid=5).dsn_original_message_ids, ())


class AutoApplyInboxReview12PureTests(unittest.TestCase):
    """Review round 12 (I1, I2a, I2b) without a database; invented mailboxes only."""

    ORIG_ID = '<sent-r12@fictional-mailbox.invalid>'
    RCPT = 'jobs@kestrel-werke.invalid'
    BOUNDARY = '==DSN-R12=='

    def _dsn(
        self,
        *,
        root_ct: bytes | None = None,
        p1_hdrs: bytes = b'Content-Type: text/plain\r\n',
        p2_hdrs: bytes = b'Content-Type: message/delivery-status\r\n',
        p2_body: bytes | None = None,
        p3_hdrs: bytes = b'Content-Type: text/rfc822-headers\r\n',
        p3_body: bytes | None = None,
    ) -> bytes:
        b = self.BOUNDARY.encode()
        if root_ct is None:
            root_ct = b'Content-Type: multipart/report; report-type=delivery-status; boundary="' + b + b'"\r\n'
        if p2_body is None:
            p2_body = (
                b'Reporting-MTA: dns; mail.fictional.invalid\r\n\r\n'
                + f'Final-Recipient: rfc822; {self.RCPT}\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
            )
        if p3_body is None:
            p3_body = f'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: {self.ORIG_ID}\r\n'.encode()
        return (
            b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
            b'To: applicant@fictional-mailbox.invalid\r\n'
            b'Subject: Delivery Status Notification\r\n'
            b'Message-ID: <dsn-r12@mail.fictional.invalid>\r\n'
            b'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
            b'Auto-Submitted: auto-replied\r\n'
            b'MIME-Version: 1.0\r\n'
            + root_ct + b'\r\n'
            + b'--' + b + b'\r\n' + p1_hdrs + b'\r\nBounce notice.\r\n'
            + b'--' + b + b'\r\n' + p2_hdrs + b'\r\n' + p2_body
            + b'--' + b + b'\r\n' + p3_hdrs + b'\r\n' + p3_body
            + b'\r\n--' + b + b'--\r\n'
        )

    def _assert_bounce(self, raw: bytes, label: str = '') -> None:
        parsed = parse_email_bytes(raw, uid=1)
        self.assertTrue(parsed.is_dsn_report, label)
        self.assertEqual(parsed.dsn_original_message_ids, (self.ORIG_ID,), label)
        self.assertTrue(any(r.permanent_failure for r in parsed.dsn_recipients), label)

    def _assert_malformed(self, raw: bytes, label: str = '') -> None:
        parsed = parse_email_bytes(raw, uid=1)
        self.assertTrue(parsed.is_dsn_report, label)
        self.assertEqual(parsed.dsn_original_message_ids, (), label)
        self.assertEqual(parsed.dsn_recipients, (), label)

    def test_r12_i1_layout_content_types_must_be_single_well_formed_and_defect_free(self):
        self._assert_bounce(self._dsn(), 'control')
        b = self.BOUNDARY.encode()
        root_param_defect = (
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="' + b + b'"; junk\r\n'
        )
        root_duplicate = (
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="' + b + b'"\r\n'
        ) * 2
        cases = {
            # get_content_type() falls back to text/plain for a missing or subtype-less header.
            'part1_missing_content_type': dict(p1_hdrs=b'Content-Language: en\r\n'),
            'part1_missing_subtype': dict(p1_hdrs=b'Content-Type: text\r\n'),
            'part1_text_after_type': dict(p1_hdrs=b'Content-Type: text/plain extra\r\n'),
            'part2_param_without_value': dict(p2_hdrs=b'Content-Type: message/delivery-status; foo\r\n'),
            'part2_empty_param': dict(p2_hdrs=b'Content-Type: message/delivery-status;; x=1\r\n'),
            'part3_duplicate_content_type': dict(
                p3_hdrs=b'Content-Type: text/rfc822-headers\r\nContent-Type: text/plain\r\n',
            ),
            'root_param_defect': dict(root_ct=root_param_defect),
            'root_duplicate_content_type': dict(root_ct=root_duplicate),
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                self._assert_malformed(self._dsn(**kwargs), label)

    def test_r12_i2a_returned_message_nodes_are_header_checked_and_leaves_decoded(self):
        import base64

        def returned(inner_part: bytes) -> bytes:
            return (
                b'From: applicant@fictional-mailbox.invalid\r\n'
                + f'To: {self.RCPT}\r\nMessage-ID: {self.ORIG_ID}\r\n'.encode()
                + b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="IN"\r\n\r\n'
                + b'--IN\r\nContent-Type: text/plain\r\n\r\nCover letter.\r\n'
                + b'--IN\r\n' + inner_part + b'\r\n--IN--\r\n'
            )

        good_leaf = (
            b'Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n'
            b'Content-Disposition: attachment; filename="cv.pdf"\r\n\r\n'
            + base64.encodebytes(b'%PDF-1.4 fictional')
        )
        rfc822 = b'Content-Type: message/rfc822\r\n'
        self._assert_bounce(self._dsn(p3_hdrs=rfc822, p3_body=returned(good_leaf)), 'control')
        # The same control wrapped in base64 still bounces.
        self._assert_bounce(self._dsn(
            p3_hdrs=rfc822 + b'Content-Transfer-Encoding: base64\r\n',
            p3_body=base64.encodebytes(returned(good_leaf)),
        ), 'control-b64')

        leaf = b'Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n'
        cases = {
            'leaf_base64_bad_characters': returned(leaf + b'JVBE=Ri0x\r\n'),
            'leaf_base64_bad_padding': returned(leaf + b'JVBERi0xLjQ\r\n'),
            'leaf_base64_bad_length': returned(leaf + b'!!!notbase64\r\n'),
            'node_disposition_defect': returned(
                b'Content-Type: text/plain\r\nContent-Disposition: attachment; filename\r\n\r\nx'
            ),
            'node_duplicate_disposition': returned(
                b'Content-Type: text/plain\r\nContent-Disposition: inline\r\n'
                b'Content-Disposition: attachment\r\n\r\nx'
            ),
            'node_cte_defect': returned(
                b'Content-Type: text/plain\r\nContent-Transfer-Encoding: 7bit extra\r\n\r\nx'
            ),
            'node_content_type_defect': returned(b'Content-Type: text/plain;; charset=utf-8\r\n\r\nx'),
            # The returned message itself is the leaf: its own base64 body must decode cleanly.
            'returned_root_leaf_bad_base64': (
                b'From: applicant@fictional-mailbox.invalid\r\n'
                + f'Message-ID: {self.ORIG_ID}\r\n'.encode()
                + b'Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\nSGVsbG8=x\r\n'
            ),
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                self._assert_malformed(self._dsn(p3_hdrs=rfc822, p3_body=body), label)

    def test_r12_i2b_one_budget_counts_mime_nodes_and_raw_delivery_status_blocks(self):
        from hiring_scraper import auto_apply_inbox as inbox_mod

        recipients = 5
        blocks = 1 + recipients  # per-message block + recipient blocks
        p2_body = b'Reporting-MTA: dns; mail.fictional.invalid\r\n' + b''.join(
            f'\r\nFinal-Recipient: rfc822; {self.RCPT}\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
            for _ in range(recipients)
        )
        # Each count alone fits; MIME nodes + raw top-level parts + raw blocks together do not.
        # message/delivery-status: compat32 also turns each block into a node (root, 3 parts, blocks).
        limits = {
            'message/delivery-status': (4 + blocks) + 3,
            'message/global-delivery-status': 5 + 3 + blocks - 1,
        }
        for status_type, limit in limits.items():
            raw = self._dsn(p2_hdrs=f'Content-Type: {status_type}\r\n'.encode(), p2_body=p2_body)
            with self.subTest(status_type=status_type):
                self._assert_bounce(raw, f'{status_type} control')
                with patch.object(inbox_mod, 'MAX_MIME_PARTS', limit):
                    self._assert_malformed(raw, f'{status_type} over budget')
                    malformed: list[str] = []
                    msg = inbox_mod.BytesParser(policy=inbox_mod.policy.compat32).parsebytes(raw)
                    inbox_mod._extract_dsn_info(msg, malformed, raw_bytes=raw)
                    self.assertIn('dsn:scan-limit-parts', malformed)


class AutoApplyInboxReview13PureTests(unittest.TestCase):
    """Review round 13 (I2a, I2b) without a database; invented mailboxes only."""

    ORIG_ID = AutoApplyInboxReview12PureTests.ORIG_ID
    RCPT = AutoApplyInboxReview12PureTests.RCPT
    BOUNDARY = AutoApplyInboxReview12PureTests.BOUNDARY
    _dsn = AutoApplyInboxReview12PureTests._dsn
    _assert_bounce = AutoApplyInboxReview12PureTests._assert_bounce
    _assert_malformed = AutoApplyInboxReview12PureTests._assert_malformed

    RFC822 = b'Content-Type: message/rfc822\r\n'

    def _returned(self, inner_part: bytes) -> bytes:
        return (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            + f'To: {self.RCPT}\r\nMessage-ID: {self.ORIG_ID}\r\n'.encode()
            + b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="IN"\r\n\r\n'
            + b'--IN\r\nContent-Type: text/plain\r\n\r\nCover letter.\r\n'
            + b'--IN\r\n' + inner_part + b'\r\n--IN--\r\n'
        )

    def test_r13_i2a_decoder_is_selected_by_the_parsed_cte_token(self):
        import base64

        pdf = base64.encodebytes(b'%PDF-1.4 fictional')
        # The parsed token (lowercased, comments removed) selects the decoder, so a commented or
        # upper-case CTE decodes exactly like the bare token.
        controls = {
            'leaf_commented_base64': self._returned(
                b'Content-Type: application/pdf\r\nContent-Transfer-Encoding: BASE64 (attachment)\r\n\r\n' + pdf
            ),
            'leaf_commented_qp': self._returned(
                b'Content-Type: text/plain\r\nContent-Transfer-Encoding: (soft) quoted-printable\r\n\r\n'
                b'Gr=C3=BC=C3=9Fe\r\n'
            ),
        }
        for label, body in controls.items():
            with self.subTest(control=label):
                self._assert_bounce(self._dsn(p3_hdrs=self.RFC822, p3_body=body), label)
        # The returned part itself: a commented base64 token is decoded (raw comparison rejected it).
        self._assert_bounce(self._dsn(
            p3_hdrs=self.RFC822 + b'Content-Transfer-Encoding: Base64 (returned)\r\n',
            p3_body=base64.encodebytes(self._returned(b'Content-Type: text/plain\r\n\r\nCV attached.')),
        ), 'returned_part_commented_base64')

        cases = {
            # Raw string comparison treated these as identity and never decoded them.
            'leaf_commented_base64_bad_characters': self._returned(
                b'Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64 (x)\r\n\r\n'
                b'JVBE=Ri0x\r\n'
            ),
            'leaf_commented_base64_bad_padding': self._returned(
                b'Content-Type: application/pdf\r\nContent-Transfer-Encoding: (x) Base64\r\n\r\n'
                b'JVBERi0xLjQ\r\n'
            ),
            # Strict quoted-printable: a stray "=" is malformed (lenient decoding passed it).
            'leaf_qp_stray_equals': self._returned(
                b'Content-Type: text/plain\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n'
                b'50% =ZZ off\r\n'
            ),
            # Any token other than base64, quoted-printable, 7bit, 8bit or binary is malformed.
            'leaf_uuencode': self._returned(
                b'Content-Type: application/pdf\r\nContent-Transfer-Encoding: x-uuencode\r\n\r\n'
                b'begin 644 cv.pdf\r\n`\r\nend\r\n'
            ),
            'leaf_unknown_token': self._returned(
                b'Content-Type: text/plain\r\nContent-Transfer-Encoding: gzip\r\n\r\nx'
            ),
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                self._assert_malformed(self._dsn(p3_hdrs=self.RFC822, p3_body=body), label)
        # Returned part with a commented token and an undecodable body is malformed too.
        self._assert_malformed(self._dsn(
            p3_hdrs=self.RFC822 + b'Content-Transfer-Encoding: base64 (returned)\r\n',
            p3_body=b'SGVsbG8=x\r\n',
        ), 'returned_part_commented_base64_bad')
        self._assert_malformed(self._dsn(
            p3_hdrs=self.RFC822 + b'Content-Transfer-Encoding: x-uuencode\r\n',
        ), 'returned_part_unknown_token')

    def test_r13_i2b_reaching_the_budget_is_malformed_and_headers_only_node_counts(self):
        from hiring_scraper import auto_apply_inbox as inbox_mod

        # Units for the default fixture: MIME nodes of the top-level walk, 3 raw top-level parts,
        # 2 raw delivery-status blocks and the headers-only returned node (compat32 also walks
        # message/global-headers as a message, so that report has one more node).
        units = {
            ('message/delivery-status', 'text/rfc822-headers'): 12,
            ('message/delivery-status', 'message/global-headers'): 13,
            ('message/global-delivery-status', 'text/rfc822-headers'): 11,
            ('message/global-delivery-status', 'message/global-headers'): 12,
        }
        for (status_type, returned_type), used in units.items():
            raw = self._dsn(
                p2_hdrs=f'Content-Type: {status_type}\r\n'.encode(),
                p3_hdrs=f'Content-Type: {returned_type}\r\n'.encode(),
            )
            label = f'{status_type} + {returned_type}'
            with self.subTest(report=label):
                # Strictly under the budget: still a bounce.
                with patch.object(inbox_mod, 'MAX_MIME_PARTS', used + 1):
                    self._assert_bounce(raw, f'{label} under budget')
                # Exactly at the budget: malformed. The last unit drawn is the headers-only node.
                with patch.object(inbox_mod, 'MAX_MIME_PARTS', used):
                    self._assert_malformed(raw, f'{label} at budget')
                    malformed: list[str] = []
                    msg = inbox_mod.BytesParser(policy=inbox_mod.policy.compat32).parsebytes(raw)
                    inbox_mod._extract_dsn_info(msg, malformed, raw_bytes=raw)
                    self.assertTrue(
                        any(m.startswith('returned-part:dsn:scan-limit-parts:') for m in malformed), malformed,
                    )


class AutoApplyInboxReview14PureTests(unittest.TestCase):
    """Review round 14 (I2a): padded quoted-printable soft breaks; invented mailboxes only."""

    ORIG_ID = AutoApplyInboxReview12PureTests.ORIG_ID
    RCPT = AutoApplyInboxReview12PureTests.RCPT
    BOUNDARY = AutoApplyInboxReview12PureTests.BOUNDARY
    _dsn = AutoApplyInboxReview12PureTests._dsn
    _assert_bounce = AutoApplyInboxReview12PureTests._assert_bounce
    _assert_malformed = AutoApplyInboxReview12PureTests._assert_malformed
    _returned = AutoApplyInboxReview13PureTests._returned

    RFC822 = AutoApplyInboxReview13PureTests.RFC822
    RFC822_QP = b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: quoted-printable (returned)\r\n'

    def _qp_returned(self, subject_end: bytes) -> bytes:
        return (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            + f'To: {self.RCPT}\r\n'.encode()
            + b'Subject: Bewerbung' + subject_end
            + f'Message-ID: {self.ORIG_ID}\r\n'.encode()
            + b'MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nCover letter.\r\n'
        )

    def test_r14_i2a_padded_qp_soft_break_is_malformed(self):
        from hiring_scraper import auto_apply_inbox as inbox_mod

        # Controls: the same reports without a padded soft break still bounce.
        self._assert_bounce(self._dsn(p3_hdrs=self.RFC822_QP, p3_body=self._qp_returned(b'\r\n')), 'control')
        self._assert_bounce(self._dsn(p3_hdrs=self.RFC822, p3_body=self._returned(
            b'Content-Type: text/plain\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n'
            b'Gr=C3=BC=C3=9Fe aus=\r\n Berlin\r\n'
        )), 'leaf_unpadded_soft_break')

        # Returned part: a padded soft break inside Subject hides the Message-ID from an RFC 2045
        # decoder (lines joined) while quopri keeps it as a header. Malformed, never a bounce.
        for label, pad in (('space', b'= \r\n'), ('spaces', b'=   \r\n'), ('tab', b'=\t\r\n'),
                           ('mixed_lf', b'= \t\n'), ('bare_cr', b'= \r')):
            with self.subTest(returned=label):
                self._assert_malformed(self._dsn(p3_hdrs=self.RFC822_QP, p3_body=self._qp_returned(pad)), label)
                self.assertIsNone(inbox_mod._decode_transfer_encoding('quoted-printable', b'a' + pad + b'b'))

        # Leaf inside the returned message: same rule.
        self._assert_malformed(self._dsn(p3_hdrs=self.RFC822, p3_body=self._returned(
            b'Content-Type: text/plain\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n'
            b'Gr=C3=BC=C3=9Fe aus=  \r\n Berlin\r\n'
        )), 'leaf_padded_soft_break')


def _dsn_with_root_headers(headers: str) -> bytes:
    """A standard 3-part bounce DSN with ``headers`` (CRLF lines) added to its root header block."""
    raw = _build_dsn_bounce_eml(
        failed_recipient='jobs@lumen-werke.invalid',
        original_message_id='<sent-r22@fictional-mailbox.invalid>',
    ).decode()
    return raw.replace('Auto-Submitted: auto-replied\r\n', f'Auto-Submitted: auto-replied\r\n{headers}', 1).encode()


class AutoApplyInboxReview22PureTests(unittest.TestCase):
    BODY = 'We would like to invite you to an interview.'

    def test_item3_dsn_exempt_only_from_auto_submitted(self):
        plain_dsn = parse_email_bytes(_dsn_with_root_headers(''), uid=1)
        self.assertTrue(plain_dsn.is_dsn_report)
        self.assertEqual(classify_email(plain_dsn, own_addresses=OWN)[0], 'bounce')
        # Auto-Submitted: auto-replied alone never suppresses a DSN.
        self.assertIsNone(auto_apply_inbox_core.no_effect_reason(plain_dsn, own_addresses=OWN))
        for headers in (
            'Precedence: bulk\r\n',
            'Precedence: list\r\n',
            'Precedence: junk\r\n',
            'List-Id: <alerts.fictional.invalid>\r\n',
            'List-Unsubscribe: <mailto:leave@fictional.invalid>\r\n',
            'List-Post: NO\r\n',
            'X-Autoreply: yes\r\n',
            'X-Auto-Response-Suppress: All\r\n',
        ):
            with self.subTest(headers=headers):
                parsed = parse_email_bytes(_dsn_with_root_headers(headers), uid=1)
                self.assertTrue(parsed.is_dsn_report)
                self.assertEqual(
                    auto_apply_inbox_core.no_effect_reason(parsed, own_addresses=OWN), 'bulk_or_auto_reply',
                )

    def test_item4_every_header_occurrence_counts(self):
        base = _plain(self.BODY, subject='Interview')
        self.assertEqual(classify_email(parse_email_bytes(base, uid=1), own_addresses=OWN)[0], 'interview')
        excluded = (
            ('Precedence: normal\nPrecedence: bulk\n', 'bulk_or_auto_reply'),
            ('Precedence: first-class\nPrecedence: junk\n', 'bulk_or_auto_reply'),
            ('Auto-Submitted: no\nAuto-Submitted: auto-generated\n', 'auto_submitted'),
            ('Auto-Submitted: no\nAuto-Submitted: auto-replied\n', 'auto_submitted'),
            ('X-Autoreply: no\nX-Autoreply: yes\n', 'bulk_or_auto_reply'),
            ('X-Autorespond: false\nX-Autorespond: true\n', 'bulk_or_auto_reply'),
            ('X-Auto-Response-Suppress: None\nX-Auto-Response-Suppress: OOF, AutoReply\n', 'bulk_or_auto_reply'),
        )
        for headers, reason in excluded:
            with self.subTest(headers=headers):
                parsed = parse_email_bytes(headers.encode() + base, uid=1)
                self.assertEqual(auto_apply_inbox_core.no_effect_reason(parsed, own_addresses=OWN), reason)
                self.assertEqual(classify_email(parsed, own_addresses=OWN), ('other', 0.3))
        allowed = (
            'Precedence: normal\nPrecedence: first-class\n',
            'Auto-Submitted: no\nAuto-Submitted: No\n',
            'X-Autoreply: no\nX-Autoreply: false\n',
            'X-Auto-Response-Suppress: None\n',
        )
        for headers in allowed:
            with self.subTest(allowed=headers):
                parsed = parse_email_bytes(headers.encode() + base, uid=1)
                self.assertIsNone(auto_apply_inbox_core.no_effect_reason(parsed, own_addresses=OWN))
                self.assertEqual(classify_email(parsed, own_addresses=OWN)[0], 'interview')

        # The DSN path checks every occurrence as well (bulk in the second Precedence header).
        dsn = parse_email_bytes(_dsn_with_root_headers('Precedence: normal\r\nPrecedence: bulk\r\n'), uid=1)
        self.assertTrue(dsn.is_dsn_report)
        self.assertEqual(auto_apply_inbox_core.no_effect_reason(dsn, own_addresses=OWN), 'bulk_or_auto_reply')

        # The headers-only (too large) path reads the same every-occurrence signals.
        header_block = b'Precedence: normal\nPrecedence: bulk\nAuto-Submitted: no\nAuto-Submitted: auto-generated\n'
        too_large = auto_apply_inbox_core.parse_too_large_email(
            auto_apply_inbox_core.FetchedRawEmail(
                uid=9, raw_bytes=None, size_bytes=9_000_000, too_large=True,
                header_bytes=header_block + base.split(b'\n\n', 1)[0] + b'\n\n', quarantine='too_large',
            ),
            folder='INBOX', uidvalidity=1, fallback_received_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
        )
        self.assertTrue(too_large.has_no_effect_header)
        self.assertTrue(too_large.auto_submitted_flag)
        self.assertEqual(too_large.auto_submitted, 'auto-generated')


class AutoApplyInboxReview23PureTests(unittest.TestCase):
    BODY = 'We would like to invite you to an interview.'

    def test_item4_any_list_prefixed_header_is_list_mail(self):
        base = _plain(self.BODY, subject='Interview')
        self.assertIsNone(auto_apply_inbox_core.no_effect_reason(parse_email_bytes(base, uid=1), own_addresses=OWN))
        for headers in (
            'List-Custom-Feed: weekly\n',
            'list-x-anything: \n',
            'LIST-Digest: yes\n',
            'List-Id: <alerts.fictional.invalid>\n',
        ):
            with self.subTest(headers=headers):
                parsed = parse_email_bytes(headers.encode() + base, uid=1)
                self.assertTrue(parsed.has_no_effect_header)
                self.assertEqual(
                    auto_apply_inbox_core.no_effect_reason(parsed, own_addresses=OWN), 'bulk_or_auto_reply',
                )
                self.assertEqual(classify_email(parsed, own_addresses=OWN), ('other', 0.3))
        # Only the prefix counts: a name that merely contains "List-" is not list mail.
        parsed = parse_email_bytes(b'X-List-Note: none\n' + base, uid=1)
        self.assertFalse(parsed.has_no_effect_header)
        self.assertEqual(classify_email(parsed, own_addresses=OWN)[0], 'interview')

    def test_r25_raw_sha256_is_the_digest_of_the_complete_raw_message(self):
        common = dict(from_addr='talent@lumen-werke.invalid', subject='Interview')
        shared = 'Thank you for your application. ' * 80
        self.assertGreater(len(shared), 2048)
        raw_a = _build_eml(message_id='<r25-a@lumen-werke.invalid>', body_text=shared + 'Reference A', **common)
        raw_b = _build_eml(message_id='<r25-a@lumen-werke.invalid>', body_text=shared + 'Reference B', **common)
        one, two = parse_email_bytes(raw_a, uid=1), parse_email_bytes(raw_b, uid=2)
        self.assertEqual(one.raw_sha256, hashlib.sha256(raw_a).hexdigest())
        self.assertEqual(parse_email_bytes(raw_a, uid=3, uidvalidity=9).raw_sha256, one.raw_sha256)
        # Any byte counts, even past the first 2,048 characters of text.
        self.assertNotEqual(one.raw_sha256, two.raw_sha256)
        # A body that was not read completely has no digest.
        fetched = auto_apply_inbox_core.FetchedRawEmail(
            uid=4, raw_bytes=None, size_bytes=len(raw_a), too_large=True,
            header_bytes=raw_a[:200], quarantine='truncated',
        )
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        for build in (auto_apply_inbox_core.parse_too_large_email, auto_apply_inbox_core.make_unparseable_email):
            with self.subTest(build=build.__name__):
                self.assertIsNone(build(fetched, folder='INBOX', uidvalidity=9, fallback_received_at=now).raw_sha256)

    def test_r24_item4_exact_message_id_kept_complete_up_to_line_limit(self):
        common = dict(from_addr='talent@lumen-werke.invalid', subject='Interview', body_text=self.BODY)
        placeholder = '<r24-placeholder@lumen-werke.invalid>'
        prefix = '<' + 'a' * 600

        def parse(message_id: str, uid: int):
            raw = _build_eml(message_id=placeholder, **common).replace(placeholder.encode(), message_id.encode())
            return parse_email_bytes(raw, uid=uid)

        one_id = f'{prefix}-one@lumen-werke.invalid>'
        two_id = f'{prefix}-two@lumen-werke.invalid>'
        self.assertEqual(one_id[:512], two_id[:512])
        one, two = parse(one_id, 1), parse(two_id, 2)
        self.assertEqual(one.exact_message_id, one_id)
        self.assertEqual(two.exact_message_id, two_id)
        # Up to the header line limit (998 characters) the ID is accepted; beyond it, it is not.
        at_limit = '<' + 'b' * (998 - len('<@lumen-werke.invalid>')) + '@lumen-werke.invalid>'
        self.assertEqual(len(at_limit), 998)
        self.assertEqual(parse(at_limit, 3).exact_message_id, at_limit)
        over_limit = '<b' + at_limit[1:]
        self.assertIsNone(parse(over_limit, 4).exact_message_id)


class _ClockImap(FakeReadOnlyImap):
    """Round 28: a fake mailbox that moves a shared monotonic clock past the deadline after a command."""

    def __init__(self, *, clock: list[float], expire_after, **kwargs) -> None:
        super().__init__(**kwargs)
        self.clock = clock
        self.expire_after = expire_after

    def uid(self, command: str, *args):
        result = super().uid(command, *args)
        if self.expire_after(command.upper(), args):
            self.clock[0] = 10_000.0
        return result


_R28_CFG = ImapConfig(
    host='imap.fictional.invalid', port=993, user='r28@fictional-mailbox.invalid', password='pw', folder='INBOX',
)
_R28_NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _r28_mail(uid: int) -> bytes:
    return _build_eml(
        from_addr=f'news@r28-{uid}.invalid', subject=f'Digest {uid}', body_text='Nothing to see here.',
        message_id=f'<r28-{uid}@r28-{uid}.invalid>',
    )


class AutoApplyInboxReview28PureTests(unittest.TestCase):
    def _fetch(self, imap, clock=None, **kwargs):
        clock = clock if clock is not None else [0.0]
        return fetch_new_emails(
            _R28_CFG, now=_R28_NOW, imap_factory=lambda _c: imap, monotonic_fn=lambda: clock[0], **kwargs,
        )

    def test_r28_1_deadline_after_search_is_a_partial_timeout(self):
        for name, saved in (
            ('first_scan', {'saved_uidvalidity': None, 'saved_last_uid': 0}),
            ('incremental', {'saved_uidvalidity': 2801, 'saved_last_uid': 1}),
        ):
            with self.subTest(name):
                clock = [0.0]
                imap = _ClockImap(
                    clock=clock, uidvalidity=2801, messages_by_uid={1: _r28_mail(1), 2: _r28_mail(2)}, uidnext=3,
                    expire_after=lambda cmd, args: cmd == 'SEARCH' and args[1].endswith(':*'),
                )
                batch = self._fetch(imap, clock, **saved)
                self.assertEqual(batch.messages, ())
                self.assertEqual(batch.partial_error, 'timeout')
                self.assertEqual(batch.last_uid, saved['saved_last_uid'])
                self.assertFalse(any(c[:2] == ('UID', 'FETCH') for c in imap.commands))

    def test_r28_1_deadline_after_metadata_is_a_partial_timeout(self):
        clock = [0.0]
        imap = _ClockImap(
            clock=clock, uidvalidity=2802, messages_by_uid={1: _r28_mail(1), 2: _r28_mail(2)}, uidnext=3,
            expire_after=lambda cmd, args: cmd == 'FETCH' and args[0] == '2' and 'RFC822.SIZE' in args[1],
        )
        batch = self._fetch(imap, clock, saved_uidvalidity=None, saved_last_uid=0)
        self.assertEqual([m.uid for m in batch.messages], [1])
        self.assertEqual(batch.partial_error, 'timeout')
        # The rescan did not cover its boundary, so the cursor stays below it.
        self.assertEqual(batch.last_uid, 1)
        self.assertEqual(batch.rescan_boundary_uid, 2)
        self.assertEqual(batch.rescan_since, date(2026, 11, 8))

    def test_r28_2_date_filter_applies_only_through_the_boundary(self):
        old = '10-Jan-2026 09:00:00 +0000'
        # A first scan that is retried: boundary 6, cursor 0. UID 7 was moved into the folder after
        # detection and keeps its old INTERNALDATE; UID 5 is older than the SINCE date.
        imap = FakeReadOnlyImap(
            uidvalidity=2803,
            messages_by_uid={uid: _r28_mail(uid) for uid in (5, 6, 7, 8)},
            internaldates_by_uid={5: old, 7: old},
            honor_since=True,
        )
        batch = self._fetch(
            imap, saved_uidvalidity=2803, saved_last_uid=0, saved_rescan_boundary_uid=6,
            saved_rescan_since=date(2026, 11, 8), saved_initial_scan=True,
        )
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:6', 'SINCE', '08-Nov-2026'), imap.commands)
        self.assertIn(('UID', 'SEARCH', None, 'UID 7:*'), imap.commands)
        self.assertEqual([m.uid for m in batch.messages], [6, 7, 8])
        self.assertEqual(batch.last_uid, 8)
        self.assertTrue(batch.initial_scan)

        # A rescan in progress (cursor 3 below boundary 6) keeps the date filter up to the boundary:
        # old UID 4 is skipped, old UID 7 above it is read. The union is paged in UID order.
        imap = FakeReadOnlyImap(
            uidvalidity=2804,
            messages_by_uid={uid: _r28_mail(uid) for uid in (4, 5, 7, 8)},
            internaldates_by_uid={4: old, 7: old},
            honor_since=True,
        )
        batch = self._fetch(
            imap, saved_uidvalidity=2804, saved_last_uid=3, saved_rescan_boundary_uid=6,
            saved_rescan_since=date(2026, 11, 8), max_messages=2,
        )
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:6', 'SINCE', '08-Nov-2026'), imap.commands)
        self.assertIn(('UID', 'SEARCH', None, 'UID 7:*'), imap.commands)
        self.assertEqual([m.uid for m in batch.messages], [5, 7])
        self.assertEqual(batch.last_uid, 7)
        self.assertTrue(batch.rescanned)

    def test_r28_2_first_scan_records_a_boundary_with_its_since_date(self):
        stored: list[tuple] = []
        imap = FakeReadOnlyImap(uidvalidity=2805, messages_by_uid={3: _r28_mail(3)}, uidnext=5)
        batch = self._fetch(
            imap, saved_uidvalidity=None, saved_last_uid=0, on_generation=lambda *args: stored.append(args),
        )
        self.assertEqual(stored, [('INBOX', 2805, 4, date(2026, 11, 8), True)])
        self.assertEqual((batch.rescan_boundary_uid, batch.initial_scan, batch.last_uid), (4, True, 4))

    def test_r28_4_account_id_is_a_hash_of_host_port_and_username(self):
        expected = hashlib.sha256(b'imap.fictional.invalid:993:r28@fictional-mailbox.invalid').hexdigest()[:32]
        self.assertEqual(imap_account_id(_R28_CFG), expected)
        shouting = ImapConfig(
            host='IMAP.Fictional.INVALID', port=993, user='R28@Fictional-Mailbox.INVALID', password='x', folder='Other',
        )
        self.assertEqual(imap_account_id(shouting), expected)
        other_port = ImapConfig(host=_R28_CFG.host, port=143, user=_R28_CFG.user, password='pw', folder='INBOX')
        self.assertNotEqual(imap_account_id(other_port), expected)
        self.assertNotIn('r28', imap_account_id(_R28_CFG))


def _imap_day(day: date) -> str:
    return auto_apply_inbox_core._imap_since_date(day)


def _inbox_state(session, account_id: str | None = None):
    """Round 29 (item 1): the cursor row of ``account_id``, else the most recently updated one."""
    query = select(AutoApplyInboxState)
    if account_id is not None:
        query = query.where(AutoApplyInboxState.account_id == account_id)
    return session.scalars(
        query.order_by(AutoApplyInboxState.updated_at.desc(), AutoApplyInboxState.account_id).limit(1)
    ).first()


def _with_pg_env(env: dict[str, str]) -> dict[str, str]:
    """Round 28 (item 3): a cleared test environment that keeps the libpq settings (PG*).

    The poll lock opens its own unpooled connection, which needs them like any new connection.
    """
    return {**{key: value for key, value in os.environ.items() if key.startswith('PG')}, **env}


class AutoApplyInboxPostgresTests(unittest.TestCase):
    def setUp(self):
        # Round 6 (5): domain-only strong matches need the provider's authserv-id configured; the
        # invented mailbox provider here stamps ``mx.fictional-mailbox.invalid``.
        env_patch = patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional-mailbox.invalid'})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # Every model check in these tests is mocked; by default the model agrees with the rules.
        self.model_calls: list[str] = []
        self.model_impl = rule_echo_model

        def fake_generate(prompt, schema, **_kwargs):
            self.model_calls.append(prompt)
            return self.model_impl(prompt, schema)

        generate_patch = patch('hiring_scraper.app.codex_runtime.generate', side_effect=fake_generate)
        generate_patch.start()
        self.addCleanup(generate_patch.stop)
        model_patch = patch('hiring_scraper.app.codex_runtime.selected_model', return_value='test-model')
        model_patch.start()
        self.addCleanup(model_patch.stop)
        self.engine = pg.engine(self)
        # Round 27: overlapping polls each use session connections. Open them now so polls under a
        # cleared environment reuse pooled connections (the poll lock's own unpooled connection keeps
        # the libpq settings through ``_with_pg_env``).
        with self.engine.connect(), self.engine.connect(), self.engine.connect():
            pass
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        with self.factory.begin() as session:
            self.profile = UserProfile(name='Fictional Applicant', preferences={})
            session.add(self.profile)
            session.flush()
            self.profile_id = self.profile.id
            # Round 5 (1.2): the inbox is off by default; these tests exercise it switched on.
            auto_apply.get_or_create_settings(session).inbox_enabled = True

    def tearDown(self):
        self.engine.dispose()

    def _fresh_mailbox_cursor(self) -> None:
        """Start the next poll on a separate test mailbox with a fresh cursor.

        Round 26: a UIDVALIDITY change from a saved cursor is a rescan (review-only rows), so a test that
        only wants a second, independent mailbox resets the cursor instead.
        """
        with self.factory.begin() as session:
            session.execute(AutoApplyInboxState.__table__.delete())

    def _ingest(self, session, parsed_emails, **kwargs):
        """Ingest like a poll does: store, then run the (mocked) model check for pending mails.

        Production runs the model after the poll's transaction; here it runs in the same session so
        tests can assert on one transaction.
        """
        rows = auto_apply_inbox.ingest_parsed_emails(session, parsed_emails, **kwargs)
        by_uid = {(p.folder, p.uidvalidity, p.uid, p.message_id): p for p in parsed_emails}
        profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
        for row in rows:
            if row.model_status != 'pending':
                continue
            parsed = by_uid.get((row.folder, row.uidvalidity, row.uid, row.message_id))
            if parsed is None:
                continue
            title, company = auto_apply_inbox._application_context(session, row)
            inp = auto_apply_inbox.ModelInput(row.id, parsed, title, company)
            try:
                verdict = auto_apply_inbox.call_model(inp)
            except auto_apply_inbox.ModelUnavailable:
                verdict = None
            auto_apply_inbox.apply_model_verdict(
                session, profile, row, inp, verdict, kwargs.get('now') or utcnow(),
                own_addresses=kwargs.get('own_addresses'),
            )
        session.flush()
        return rows

    def _create_company_and_job(
        self,
        session,
        *,
        company_name: str,
        title: str,
        url: str,
        domain: str | None = None,
        app_email: str | None = None,
        stage: str | None = None,
        auto_created: bool = True,
    ) -> tuple[Company, Job]:
        company = Company(
            source='test',
            source_id=f'{company_name}-{title}-{url}',
            name=company_name,
            domain=domain,
            website_url=f'https://{domain}' if domain else None,
        )
        feed = JobFeed(
            company=company,
            provider='html_jobs',
            feed_url=f'https://{domain or "jobs.fictional.invalid"}/feed/{title.replace(" ", "-")}',
            status='parsed',
        )
        raw_meta = {'application_email': app_email} if app_email else {}
        job = Job(
            feed=feed,
            employer_company=company,
            external_id=f'ext-{title}-{url}',
            title=title,
            url=url,
            is_active=True,
            raw_metadata=raw_meta,
        )
        session.add_all([company, feed, job])
        session.flush()
        if stage is not None:
            session.add(JobApplication(
                profile_id=self.profile_id,
                job_id=job.id,
                status=stage,
                auto_created=auto_created,
            ))
            session.flush()
        return company, job

    def _create_sent_ledger(
        self,
        session,
        job: Job,
        *,
        company_name: str,
        target: str,
        message_id: str,
    ) -> AutoApplication:
        now = utcnow()
        ledger = AutoApplication(
            profile_id=self.profile_id,
            job_id=job.id,
            vacancy_key=f'job:{job.id}',
            company_keys=company_keys(company_name),
            channel='email',
            target=target,
            mode='live',
            state='sent',
            send_attempted=True,
            message_id=message_id,
            sent_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(ledger)
        session.flush()
        return ledger

    def test_reply_chain_match_interview_stage_momentum_and_undo(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='Nordstern Energie GmbH',
                title='Backend Engineer (m/w/d)',
                url='https://careers.nordstern-energie.invalid/jobs/1',
                domain='nordstern-energie.invalid',
                app_email='jobs@nordstern-energie.invalid',
                stage='automated_application',
            )
            ledger = self._create_sent_ledger(
                session, job,
                company_name='Nordstern Energie GmbH',
                target='jobs@nordstern-energie.invalid',
                message_id='<sent-nordstern-1@fictional-mailbox.invalid>',
            )
            job_id, ledger_id = job.id, ledger.id

        # Reply comes from an unrelated domain, matched solely by In-Reply-To!
        raw = _build_eml(
            from_addr='recruiter@external-agency.invalid',
            subject='Re: Bewerbung als Backend Engineer',
            body_text='Hallo, wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.',
            message_id='<reply-1@external-agency.invalid>',
            in_reply_to='<sent-nordstern-1@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(raw, uid=1)])
            self.assertEqual(len(stored), 1)
            email_id = stored[0].id
            self.assertEqual(stored[0].auto_application_id, ledger_id)
            self.assertEqual(stored[0].job_id, job_id)
            self.assertEqual(stored[0].kind, 'interview')
            self.assertEqual(stored[0].confidence, 0.9)
            self.assertTrue(stored[0].applied)
            self.assertEqual(stored[0].previous_stage, 'automated_application')

            app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
            self.assertEqual(app.status, 'interview')
            events = session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.job_id == job_id,
                ApplicationMomentumEvent.event_type == 'interview',
            )).all()
            self.assertEqual(len(events), 1)

            # Highlighted on Today's focus!
            focus_data = focus.todays_focus(session, self.profile_id)
            self.assertEqual(len(focus_data['inbox_alerts']), 1)
            self.assertEqual(focus_data['inbox_alerts'][0]['kind'], 'interview')
            self.assertEqual(focus_data['inbox_alerts'][0]['job_id'], job_id)

        # Undo ("Not right?") restores automated_application and removes the interview momentum event.
        with self.factory.begin() as session:
            updated = auto_apply_inbox.update_inbox_email(session, email_id, undo=True)
            self.assertFalse(updated.applied)
            self.assertIsNone(updated.previous_stage)
            self.assertEqual(updated.resolved_by, 'user')
            app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
            self.assertEqual(app.status, 'automated_application')
            events = session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.job_id == job_id,
                ApplicationMomentumEvent.event_type == 'interview',
            )).all()
            self.assertEqual(len(events), 0)

    def test_ats_sender_requires_company_key_and_rejects_without_it(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='Kestrel Robotics Ltd',
                title='Embedded Software Engineer',
                url='https://boards.greenhouse.io/kestrel/jobs/42',
                stage='waiting_for_reply',
            )
            job_id = job.id

        # ATS mail mentioning company key "Kestrel Robotics" -> weak suggestion (review only, NO automatic stage change).
        raw_match = _build_eml(
            from_addr='no-reply@us.greenhouse-mail.io',
            subject='Your application to Kestrel Robotics',
            body_text='Thank you for applying to Kestrel Robotics. Unfortunately we are not moving forward.',
            message_id='<gh-match@greenhouse-mail.io>',
        )
        # ATS mail NOT mentioning Kestrel -> stays unmatched!
        raw_other = _build_eml(
            from_addr='no-reply@us.greenhouse-mail.io',
            subject='Your application to Unrelated Corp',
            body_text='Unfortunately we decided to pursue other candidates at Unrelated Corp.',
            message_id='<gh-other@greenhouse-mail.io>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(
                session,
                [parse_email_bytes(raw_match, uid=1), parse_email_bytes(raw_other, uid=2)],
            )
            self.assertEqual(stored[0].job_id, job_id)
            self.assertEqual(stored[0].kind, 'rejection')
            self.assertEqual(stored[0].match_strength, 'weak')
            self.assertEqual(stored[0].needs_review_reason, 'weak_match')
            self.assertFalse(stored[0].applied)
            self.assertIsNone(stored[1].job_id)
            self.assertFalse(stored[1].applied)

            # Stage stays waiting_for_reply until the user confirms!
            app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
            self.assertEqual(app.status, 'waiting_for_reply')

    def test_ambiguous_company_title_tie_break_and_unresolved_stays_unmatched(self):
        with self.factory.begin() as session:
            _co1, job_be = self._create_company_and_job(
                session,
                company_name='Valverde Sistemas S.L.',
                title='Senior Backend Engineer',
                url='https://valverde.invalid/jobs/backend',
                domain='valverde.invalid',
                stage='waiting_for_reply',
            )
            _co2, job_ds = self._create_company_and_job(
                session,
                company_name='Valverde Sistemas S.L.',
                title='Lead Data Scientist',
                url='https://valverde.invalid/jobs/datascience',
                domain='valverde.invalid',
                stage='waiting_for_reply',
            )
            be_id, ds_id = job_be.id, job_ds.id

        # Mentions "Lead Data Scientist" -> breaks tie to job_ds as a WEAK suggestion (review only, no auto effect).
        raw_tied_resolved = _build_eml(
            from_addr='Valverde Sistemas <talento@external-mail.invalid>',
            subject='Entrevista - Lead Data Scientist',
            body_text='Nos gustaría agendar una entrevista para el puesto de Lead Data Scientist en Valverde Sistemas.',
            message_id='<valverde-ds@external-mail.invalid>',
        )
        # Mentions company only, no title -> stays unmatched (does not guess!)
        raw_tied_ambig = _build_eml(
            from_addr='Valverde Sistemas <talento@external-mail.invalid>',
            subject='Actualización sobre tu candidatura',
            body_text='Lamentablemente no continuaremos con tu candidatura en Valverde Sistemas.',
            message_id='<valverde-ambig@external-mail.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(
                session,
                [parse_email_bytes(raw_tied_resolved, uid=1), parse_email_bytes(raw_tied_ambig, uid=2)],
            )
            self.assertEqual(stored[0].job_id, ds_id)
            self.assertEqual(stored[0].match_strength, 'weak')
            self.assertFalse(stored[0].applied)
            self.assertIsNone(stored[1].job_id)
            self.assertFalse(stored[1].applied)

            app_be = session.scalar(select(JobApplication).where(JobApplication.job_id == be_id))
            app_ds = session.scalar(select(JobApplication).where(JobApplication.job_id == ds_id))
            self.assertEqual(app_be.status, 'waiting_for_reply')
            self.assertEqual(app_ds.status, 'waiting_for_reply')

    def test_no_downgrade_rule_protects_interview_and_accepted(self):
        with self.factory.begin() as session:
            _c1, job_interview = self._create_company_and_job(
                session,
                company_name='Helios Wind GmbH',
                title='Controls Engineer',
                url='https://helios-wind.invalid/jobs/1',
                domain='helios-wind.invalid',
                stage='interview',
            )
            _c2, job_accepted = self._create_company_and_job(
                session,
                company_name='Solara Grid AG',
                title='Platform Architect',
                url='https://solara-grid.invalid/jobs/2',
                domain='solara-grid.invalid',
                stage='accepted',
            )
            int_id, acc_id = job_interview.id, job_accepted.id

        raw_rej_int = _build_eml(
            from_addr='hr@helios-wind.invalid',
            subject='Absage',
            body_text='Leider können wir Sie nicht berücksichtigen.',
            message_id='<no-downgrade-1@helios-wind.invalid>',
        )
        raw_rej_acc = _build_eml(
            from_addr='hr@solara-grid.invalid',
            subject='Position has been filled',
            body_text='Unfortunately we are not moving forward.',
            message_id='<no-downgrade-2@solara-grid.invalid>',
        )
        raw_int_acc = _build_eml(
            from_addr='hr@solara-grid.invalid',
            subject='Interview invitation',
            body_text='We would like to invite you to an interview.',
            message_id='<no-downgrade-3@solara-grid.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [
                parse_email_bytes(raw_rej_int, uid=1),
                parse_email_bytes(raw_rej_acc, uid=2),
                parse_email_bytes(raw_int_acc, uid=3),
            ])
            for row in stored:
                self.assertFalse(row.applied)
                self.assertIsNone(row.previous_stage)

            app_int = session.scalar(select(JobApplication).where(JobApplication.job_id == int_id))
            app_acc = session.scalar(select(JobApplication).where(JobApplication.job_id == acc_id))
            self.assertEqual(app_int.status, 'interview')
            self.assertEqual(app_acc.status, 'accepted')

    def test_bounce_marks_ledger_needs_manual_and_releases_company_dedupe(self):
        with self.factory.begin() as session:
            settings = auto_apply.get_or_create_settings(session)
            settings.enabled = True
            settings.mode = 'live'
            _c1, job1 = self._create_company_and_job(
                session,
                company_name='Boreal Photonics GmbH',
                title='Optics Engineer',
                url='https://boreal-photonics.invalid/jobs/1',
                domain='boreal-photonics.invalid',
                app_email='bad-address@boreal-photonics.invalid',
                stage='automated_application',
                auto_created=True,
            )
            ledger = self._create_sent_ledger(
                session, job1,
                company_name='Boreal Photonics GmbH',
                target='bad-address@boreal-photonics.invalid',
                message_id='<sent-boreal-1@fictional-mailbox.invalid>',
            )
            # Second role at same company; initially blocked by company dedupe!
            _c2, job2 = self._create_company_and_job(
                session,
                company_name='Boreal Photonics GmbH',
                title='Software Engineer',
                url='https://boreal-photonics.invalid/jobs/2',
                domain='boreal-photonics.invalid',
                app_email='careers@boreal-photonics.invalid',
            )
            profile = session.get(UserProfile, self.profile_id)
            from hiring_scraper.app.job_search import _profile_index_version
            from hiring_scraper.app.match_compute import current_score_version
            profile.match_index_version = _profile_index_version(profile)
            session.add(ProfileJobMatch(
                profile_id=self.profile_id,
                job_id=job2.id,
                match_score=75,
                match_tier='recommended',
                match_uncertain=False,
                score_version=current_score_version(),
            ))
            session.flush()
            before = auto_apply.check_eligibility(session, profile, job2, settings, mode='live')
            self.assertFalse(before.eligible)
            self.assertIn(before.reason, ('company_active_radius', 'company_active_ledger'))
            ledger_id, job2_id = ledger.id, job2.id

        # Bounce arrives via DSN multipart/report!
        dsn_raw = _build_dsn_bounce_eml(
            failed_recipient='bad-address@boreal-photonics.invalid',
            original_message_id='<sent-boreal-1@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(dsn_raw, uid=1)])
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].kind, 'bounce')
            self.assertEqual(stored[0].auto_application_id, ledger_id)
            self.assertTrue(stored[0].applied)

            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual(ledger.state, 'needs_manual')
            self.assertEqual(ledger.reason, 'bounced')

            # Company no longer counts as active -> second role is now eligible!
            profile = session.get(UserProfile, self.profile_id)
            settings = auto_apply.get_or_create_settings(session)
            job2 = session.get(Job, job2_id)
            after = auto_apply.check_eligibility(session, profile, job2, settings, mode='live')
            self.assertTrue(after.eligible, f'Expected eligible after bounce, got {after.reason}')

    def test_sheet_only_row_records_suggestion_without_changing_sheet(self):
        with self.factory.begin() as session:
            ext = ExternalApplication(
                row_key='sheet-row-key-1',
                title='Robotics Systems Engineer',
                company='Alba Dynamics GmbH',
                company_keys=company_keys('Alba Dynamics GmbH'),
                status='applied',
                link='https://alba-dynamics.invalid/careers/robotics',
                normalized_url='https://alba-dynamics.invalid/careers/robotics',
                matched_job_id=None,
            )
            session.add(ext)
            session.flush()
            ext_id = ext.id

        raw = _build_eml(
            from_addr='hr@alba-dynamics.invalid',
            subject='Einladung zum Vorstellungsgespräch',
            body_text='Wir laden Sie herzlich zum Kennenlerngespräch bei Alba Dynamics ein.',
            message_id='<alba-int@alba-dynamics.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(raw, uid=1)])
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].external_application_id, ext_id)
            self.assertIsNone(stored[0].job_id)
            self.assertFalse(stored[0].applied)
            self.assertEqual(auto_apply_inbox.suggested_status_for_email(stored[0]), 'interview')

            # External sheet row stays read-only ('applied').
            ext_after = session.get(ExternalApplication, ext_id)
            self.assertEqual(ext_after.status, 'applied')

    def test_worker_poll_uid_resume_uidvalidity_reset_and_error_handling(self):
        env = {
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
            'RADIUS_APPLY_IMAP_USER': 'apply@fictional.invalid',
            'RADIUS_APPLY_IMAP_PASSWORD': 'top-secret-password-999',
        }
        msg1 = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Eingangsbestätigung',
            body_text='Wir haben Ihre Bewerbung erhalten.',
            message_id='<worker-msg-1@nordstern.invalid>',
        )
        msg2 = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Einladung zum Vorstellungsgespräch',
            body_text='Wir möchten einen Termin vereinbaren.',
            message_id='<worker-msg-2@nordstern.invalid>',
        )

        # 1. Auth error records scrubbed last_error and never crashes worker loop.
        def failing_imap(_cfg):
            raise RuntimeError('LOGIN failed for apply@fictional.invalid password=top-secret-password-999')

        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_worker.run_cycle({'reconciled': True}, session_factory=self.factory, imap_factory=failing_imap)

        with self.factory() as session:
            st = _inbox_state(session)
            self.assertIsNotNone(st)
            self.assertIn(st.last_error, IMAP_ERROR_CATEGORIES)
            self.assertNotIn('top-secret-password-999', st.last_error)
            self.assertIsNone(st.last_poll_at)

        # 2. Retry when due (rewind last_attempt_at > 5 min) succeeds, advances UID.
        with self.factory.begin() as session:
            st = _inbox_state(session)
            st.last_attempt_at = utcnow() - timedelta(minutes=6)

        fake1 = FakeReadOnlyImap(uidvalidity=500, messages_by_uid={10: msg1})
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_worker.run_cycle({'reconciled': True}, session_factory=self.factory, imap_factory=lambda _c: fake1)

        with self.factory() as session:
            st = _inbox_state(session)
            self.assertIsNone(st.last_error)
            self.assertIsNotNone(st.last_poll_at)
            self.assertEqual(st.uidvalidity, 500)
            self.assertEqual(st.last_uid, 10)
            self.assertEqual(session.query(ApplicationEmail).count(), 1)

        # 3. Within 5 minutes -> poll_inbox_if_due skips without connecting!
        called = []
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_worker.run_cycle(
                {'reconciled': True},
                session_factory=self.factory,
                imap_factory=lambda _c: called.append(1),
            )
        self.assertEqual(called, [])

        # 4. UIDVALIDITY reset (500 -> 600) rescans 30 days, deduplicates msg1, ingests msg2.
        with self.factory.begin() as session:
            st = _inbox_state(session)
            st.last_attempt_at = utcnow() - timedelta(minutes=6)

        fake2 = FakeReadOnlyImap(uidvalidity=600, messages_by_uid={1: msg1, 2: msg2})
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_worker.run_cycle({'reconciled': True}, session_factory=self.factory, imap_factory=lambda _c: fake2)

        with self.factory() as session:
            st = _inbox_state(session)
            self.assertEqual(st.uidvalidity, 600)
            self.assertEqual(st.last_uid, 2)
            # msg1 was not duplicated; msg2 was added -> total 2.
            self.assertEqual(session.query(ApplicationEmail).count(), 2)

    def test_api_inbox_filters_review_assign_reclassify_ignore_timeline_and_focus(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='Vega Mobility GmbH',
                title='Python Backend Developer',
                url='https://vega-mobility.invalid/jobs/1',
                domain='vega-mobility.invalid',
                app_email='jobs@vega-mobility.invalid',
                stage='automated_application',
            )
            ledger = self._create_sent_ledger(
                session, job,
                company_name='Vega Mobility GmbH',
                target='jobs@vega-mobility.invalid',
                message_id='<sent-vega-1@fictional-mailbox.invalid>',
            )
            job_id, ledger_id = job.id, ledger.id

        # Ingest 3 emails:
        # 1) matched ack (timeline)
        # 2) matched offer (action_needed, Today's focus)
        # 3) unmatched ambiguous email (unmatched + needs_review)
        raw_ack = _build_eml(
            from_addr='jobs@vega-mobility.invalid',
            subject='Eingangsbestätigung',
            body_text='Vielen Dank für Ihre Bewerbung.',
            message_id='<vega-ack@vega-mobility.invalid>',
            in_reply_to='<sent-vega-1@fictional-mailbox.invalid>',
        )
        raw_offer = _build_eml(
            from_addr='jobs@vega-mobility.invalid',
            subject='Vertragsangebot',
            body_text='Wir freuen uns sehr, Ihnen das Vertragsangebot für Python Backend Developer zu senden.',
            message_id='<vega-offer@vega-mobility.invalid>',
            in_reply_to='<sent-vega-1@fictional-mailbox.invalid>',
        )
        raw_unmatched = _build_eml(
            from_addr='someone@unknown-sender.invalid',
            subject='Quick question',
            body_text='Could you please send your salary expectations?',
            message_id='<unknown-req@unknown-sender.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [
                parse_email_bytes(raw_ack, uid=1),
                parse_email_bytes(raw_offer, uid=2),
                parse_email_bytes(raw_unmatched, uid=3),
            ])
            offer_email_id = stored[1].id
            unmatched_email_id = stored[2].id

        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)

        env = {
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
            'RADIUS_APPLY_IMAP_USER': 'secret-user@fictional.invalid',
            'RADIUS_APPLY_IMAP_PASSWORD': 'secret-password-xyz',
        }
        with patch.dict(os.environ, _with_pg_env(env), clear=True), \
                patch.object(auto_apply_api, 'SessionLocal', self.factory):
            client = TestClient(api.app)

            # 1. Status endpoint reports inbox status without leaking credentials.
            res = client.get('/api/v1/auto-apply')
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body['inbox']['configured'])
            self.assertEqual(body['inbox']['folder'], 'INBOX')
            self.assertEqual(body['inbox']['counts']['unmatched'], 1)
            self.assertEqual(body['inbox']['counts']['action_needed'], 1)
            self.assertNotIn('secret-user', res.text)
            self.assertNotIn('secret-password-xyz', res.text)
            self.assertNotIn('imap.fictional.invalid', res.text)

            # 2. Filters on GET /api/v1/auto-apply/inbox
            self.assertEqual(client.get('/api/v1/auto-apply/inbox?filter=unmatched').json()['total'], 1)
            self.assertEqual(client.get('/api/v1/auto-apply/inbox?filter=needs_review').json()['total'], 1)
            act = client.get('/api/v1/auto-apply/inbox?filter=action_needed').json()
            self.assertEqual(act['total'], 1)
            self.assertEqual(act['items'][0]['id'], offer_email_id)

            # 3. Activity list includes application mail timeline!
            apps = client.get('/api/v1/auto-apply/applications').json()
            self.assertEqual(len(apps['items']), 1)
            self.assertEqual(len(apps['items'][0]['emails']), 2)
            self.assertEqual([e['kind'] for e in apps['items'][0]['emails']], ['acknowledgement', 'offer'])

            # 4. Today's focus surfaces the offer as Action needed.
            foc = client.get(f'/api/v1/profiles/{self.profile_id}/focus').json()
            self.assertEqual(len(foc['inbox_alerts']), 1)
            self.assertEqual(foc['inbox_alerts'][0]['badge'], 'Action needed')
            self.assertEqual(foc['inbox_alerts'][0]['kind'], 'offer')

            # 5. Targets endpoint returns assignable applications.
            targets = client.get('/api/v1/auto-apply/inbox/targets').json()['items']
            self.assertTrue(any(t['auto_application_id'] == ledger_id for t in targets))

            # 6. Assign + reclassify unmatched email as interview -> updates stage!
            upd = client.post(f'/api/v1/auto-apply/inbox/{unmatched_email_id}', json={
                'kind': 'interview',
                'application': {'auto_application_id': ledger_id},
            })
            self.assertEqual(upd.status_code, 200)
            upd_body = upd.json()
            self.assertEqual(upd_body['kind'], 'interview')
            self.assertEqual(upd_body['job_id'], job_id)
            self.assertEqual(upd_body['resolved_by'], 'user')
            self.assertEqual(upd_body['application_stage'], 'interview')
            self.assertTrue(upd_body['can_undo'])

            # 7. Undo reverts back to automated_application.
            undone = client.post(f'/api/v1/auto-apply/inbox/{unmatched_email_id}', json={'undo': True})
            self.assertEqual(undone.status_code, 200)
            self.assertEqual(undone.json()['application_stage'], 'automated_application')
            self.assertFalse(undone.json()['can_undo'])

            # 8. Ignore removes offer from action_needed & Today's focus.
            # Note: undo already suppressed unmatched_email_id's focus/action_needed alert!
            ign = client.post(f'/api/v1/auto-apply/inbox/{offer_email_id}', json={'ignore': True})
            self.assertEqual(ign.status_code, 200)
            self.assertTrue(ign.json()['ignored'])
            self.assertEqual(client.get('/api/v1/auto-apply/inbox?filter=action_needed').json()['total'], 0)
            self.assertEqual(client.get(f'/api/v1/profiles/{self.profile_id}/focus').json()['inbox_alerts'], [])

    def test_form_channel_confirmation_stores_message_id_for_later_reply_chain(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='FormConfirm AG',
                title='Platform Engineer',
                url='https://careers.formconfirm.invalid/jobs/42',
                domain='formconfirm.invalid',
                stage='automated_application',
                auto_created=True,
            )
            now = utcnow()
            ledger = AutoApplication(
                profile_id=self.profile_id,
                job_id=job.id,
                vacancy_key=f'job:{job.id}',
                company_keys=company_keys('FormConfirm AG'),
                channel='form',
                target='https://careers.formconfirm.invalid/jobs/42',
                mode='live',
                state='sent',
                send_attempted=True,
                message_id=None,
                sent_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(ledger)
            session.flush()
            ledger_id, job_id = ledger.id, job.id

        # 1. Confirmation email arrives from employer domain -> matched to form ledger & stores Message-ID!
        ack_raw = _build_eml(
            from_addr='no-reply@formconfirm.invalid',
            subject='Thank you for applying - Platform Engineer',
            body_text='Thank you for applying to FormConfirm AG. We received your application.',
            message_id='<form-ack-42@formconfirm.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(ack_raw, uid=1)])
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].kind, 'acknowledgement')
            self.assertEqual(stored[0].auto_application_id, ledger_id)
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual(ledger.message_id, '<form-ack-42@formconfirm.invalid>')

        # 2. Later interview reply from an unrelated recruiter domain referencing the confirmation Message-ID
        #    matches via Step 1 reply chain!
        followup_raw = _build_eml(
            from_addr='hiring@external-recruiter.invalid',
            subject='Re: Thank you for applying',
            body_text='We would like to invite you to an interview next week.',
            message_id='<followup-42@external-recruiter.invalid>',
            in_reply_to='<form-ack-42@formconfirm.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(followup_raw, uid=2)])
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].auto_application_id, ledger_id)
            self.assertEqual(stored[0].job_id, job_id)
            self.assertEqual(stored[0].kind, 'interview')
            app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
            self.assertEqual(app.status, 'interview')

    def test_rejection_unblocks_company_while_bounce_preserves_send_attempted_and_explicit_decisions(self):
        from hiring_scraper.app.job_search import _profile_index_version
        from hiring_scraper.app.match_compute import current_score_version

        with self.factory.begin() as session:
            settings = auto_apply.get_or_create_settings(session)
            settings.enabled = True
            settings.mode = 'live'
            profile = session.get(UserProfile, self.profile_id)
            profile.match_index_version = _profile_index_version(profile)

            _c1, job1 = self._create_company_and_job(
                session,
                company_name='Helios Systems GmbH',
                title='Systems Engineer',
                url='https://helios-systems.invalid/jobs/1',
                domain='helios-systems.invalid',
                stage='automated_application',
                auto_created=True,
            )
            ledger1 = self._create_sent_ledger(
                session, job1,
                company_name='Helios Systems GmbH',
                target='jobs@helios-systems.invalid',
                message_id='<sent-helios-1@fictional-mailbox.invalid>',
            )
            ledger1.send_attempted = True

            _c2, job2 = self._create_company_and_job(
                session,
                company_name='Helios Systems GmbH',
                title='Product Manager',
                url='https://helios-systems.invalid/jobs/2',
                domain='helios-systems.invalid',
            )
            session.add(ProfileJobMatch(
                profile_id=self.profile_id, job_id=job2.id,
                match_score=75, match_tier='recommended', match_uncertain=False,
                score_version=current_score_version(),
            ))

            # Explicit user-set automated_application for bounce protection test
            _c3, job3 = self._create_company_and_job(
                session,
                company_name='ExplicitBounce GmbH',
                title='Engineer',
                url='https://explicitbounce.invalid/jobs/1',
                domain='explicitbounce.invalid',
                stage='automated_application',
                auto_created=False,
            )
            ledger3 = self._create_sent_ledger(
                session, job3,
                company_name='ExplicitBounce GmbH',
                target='bad@explicitbounce.invalid',
                message_id='<sent-explicit-3@fictional-mailbox.invalid>',
            )
            ledger3.send_attempted = True
            session.flush()
            job1_id, job2_id, job3_id, ledger3_id = job1.id, job2.id, job3.id, ledger3.id

        # Rejection arrives for job1 -> stage becomes rejected -> job2 at Helios is now UNBLOCKED (Item 14)!
        rej_raw = _build_eml(
            from_addr='recruiting@helios-systems.invalid',
            subject='Ihre Bewerbung als Systems Engineer',
            body_text='Leider können wir Ihre Bewerbung nicht berücksichtigen.',
            message_id='<rej-helios-1@helios-systems.invalid>',
            in_reply_to='<sent-helios-1@fictional-mailbox.invalid>',
        )
        # Bounce arrives for job3 -> ledger3 becomes needs_manual with send_attempted=True,
        # and explicit user JobApplication (auto_created=False) is NOT overwritten back to 'new'!
        dsn_raw = _build_dsn_bounce_eml(
            failed_recipient='bad@explicitbounce.invalid',
            original_message_id='<sent-explicit-3@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as session:
            self._ingest(session, [
                parse_email_bytes(rej_raw, uid=1),
                parse_email_bytes(dsn_raw, uid=2),
            ])
            profile = session.get(UserProfile, self.profile_id)
            settings = auto_apply.get_or_create_settings(session)
            j2 = session.get(Job, job2_id)
            self.assertTrue(auto_apply.check_eligibility(session, profile, j2, settings, mode='live').eligible)

            # Bounce preserved send_attempted=True and did NOT clobber explicit user stage!
            l3 = session.get(AutoApplication, ledger3_id)
            self.assertEqual(l3.state, 'needs_manual')
            self.assertTrue(l3.send_attempted)
            app3 = session.scalar(select(JobApplication).where(JobApplication.job_id == job3_id))
            self.assertEqual(app3.status, 'automated_application')
            self.assertFalse(app3.auto_created)

    # --- Review round-2 regression tests (Items 1–14) -----------------------------

    def test_item1_imap_error_with_escaped_password_stored_and_returned_as_category_only(self):
        env = {
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
            'RADIUS_APPLY_IMAP_USER': 'apply@fictional.invalid',
            'RADIUS_APPLY_IMAP_PASSWORD': 'my"secret\\pass',
        }

        class AuthFailImap(FakeReadOnlyImap):
            def login(self, _user, _password):
                raise imaplib.IMAP4.error(b'NO [AUTHENTICATIONFAILED] Bad credentials for "my\\"secret\\\\pass"')

        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            with self.assertRaises(ImapPollError) as ctx:
                auto_apply_inbox.poll_inbox_once(
                    session_factory=self.factory,
                    imap_factory=lambda _c: AuthFailImap(uidvalidity=1, messages_by_uid={}),
                )
            self.assertEqual(ctx.exception.category, 'auth_failed')
            self.assertEqual(str(ctx.exception), 'auth_failed')

        with self.factory() as session:
            st = _inbox_state(session)
            self.assertIsNotNone(st)
            self.assertEqual(st.last_error, 'auth_failed')
            self.assertNotIn('secret', st.last_error)

        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        with patch.dict(os.environ, _with_pg_env(env), clear=True), \
                patch.object(auto_apply_api, 'SessionLocal', self.factory):
            client = TestClient(api.app)
            res = client.get('/api/v1/auto-apply')
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['inbox']['last_error'], 'auth_failed')
            self.assertNotIn('secret', res.text)
            self.assertNotIn('AUTHENTICATIONFAILED', res.text)

    def test_item2_delay_dsn_mismatched_5xx_dsn_and_exact_bounce_preserves_daily_limit(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='DsnExact GmbH',
                title='Backend Engineer',
                url='https://dsnexact.invalid/jobs/1',
                domain='dsnexact.invalid',
                app_email='jobs@dsnexact.invalid',
                stage='automated_application',
                auto_created=True,
            )
            ledger = self._create_sent_ledger(
                session, job,
                company_name='DsnExact GmbH',
                target='jobs@dsnexact.invalid',
                message_id='<sent-dsn-1@fictional-mailbox.invalid>',
            )
            ledger_id = ledger.id
            before_count = auto_apply.live_sends_today(session, self.profile_id)
            self.assertEqual(before_count, 1)

        # 1. Delay DSN (4.4.1 / Action: delayed) -> delivery_delay, NO effect!
        delay_dsn = _build_dsn_bounce_eml(
            failed_recipient='jobs@dsnexact.invalid',
            original_message_id='<sent-dsn-1@fictional-mailbox.invalid>',
            message_id='<dsn-delay-1@mail.fictional.invalid>',
            action='delayed',
            status='4.4.1',
        )
        # 2. 5.x.x DSN for a DIFFERENT Message-ID -> NO effect!
        wrong_mid_dsn = _build_dsn_bounce_eml(
            failed_recipient='jobs@dsnexact.invalid',
            original_message_id='<sent-other-999@fictional-mailbox.invalid>',
            message_id='<dsn-wrong-mid@mail.fictional.invalid>',
            action='failed',
            status='5.1.1',
        )
        # 3. 5.x.x DSN for a DIFFERENT recipient -> NO effect!
        wrong_rcpt_dsn = _build_dsn_bounce_eml(
            failed_recipient='someone-else@dsnexact.invalid',
            original_message_id='<sent-dsn-1@fictional-mailbox.invalid>',
            message_id='<dsn-wrong-rcpt@mail.fictional.invalid>',
            action='failed',
            status='5.1.1',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [
                parse_email_bytes(delay_dsn, uid=1),
                parse_email_bytes(wrong_mid_dsn, uid=2),
                parse_email_bytes(wrong_rcpt_dsn, uid=3),
            ])
            self.assertEqual(stored[0].kind, 'delivery_delay')
            self.assertFalse(stored[0].applied)
            self.assertEqual(stored[1].kind, 'other')
            self.assertFalse(stored[1].applied)
            self.assertEqual(stored[2].kind, 'other')
            self.assertFalse(stored[2].applied)

            l_mid = session.get(AutoApplication, ledger_id)
            self.assertEqual(l_mid.state, 'sent')

        # 4. Exact 5.x.x bounce (case-insensitive Final-Recipient + matching Message-ID) -> needs_manual, daily limit UNCHANGED!
        exact_dsn = _build_dsn_bounce_eml(
            failed_recipient='JOBS@DsnExact.Invalid',
            original_message_id='<sent-dsn-1@fictional-mailbox.invalid>',
            message_id='<dsn-exact-1@mail.fictional.invalid>',
            action='failed',
            status='5.1.1',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(exact_dsn, uid=4)])
            self.assertEqual(stored[0].kind, 'bounce')
            self.assertTrue(stored[0].applied)
            l_after = session.get(AutoApplication, ledger_id)
            self.assertEqual(l_after.state, 'needs_manual')
            self.assertEqual(l_after.reason, 'bounced')
            self.assertTrue(l_after.send_attempted)
            after_count = auto_apply.live_sends_today(session, self.profile_id)
            self.assertEqual(after_count, before_count)

    def test_item3_no_store_headers_and_snippet_expiry_in_cleanup(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='NoStore GmbH',
                title='Backend Engineer',
                url='https://nostore.invalid/jobs/1',
                domain='nostore.invalid',
                stage='automated_application',
            )
            now = utcnow()
            old_mail = ApplicationEmail(
                message_id='<old-snippet@nostore.invalid>',
                from_address='hr@nostore.invalid',
                from_domain='nostore.invalid',
                subject='Old acknowledgement',
                received_at=now - timedelta(days=181),
                snippet='Private mailbox text older than 180 days.',
                kind='acknowledgement',
                confidence=0.9,
                match_strength='strong',
                job_id=job.id,
            )
            recent_mail = ApplicationEmail(
                message_id='<recent-snippet@nostore.invalid>',
                from_address='hr@nostore.invalid',
                from_domain='nostore.invalid',
                subject='Recent acknowledgement',
                received_at=now - timedelta(days=30),
                snippet='Recent snippet still retained.',
                kind='acknowledgement',
                confidence=0.9,
                match_strength='strong',
                job_id=job.id,
            )
            session.add_all([old_mail, recent_mail])
            session.flush()
            old_id, recent_id = old_mail.id, recent_mail.id

        # 1. Verify Cache-Control: no-store on all endpoints carrying mailbox data.
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        with patch.object(auto_apply_api, 'SessionLocal', self.factory):
            client = TestClient(api.app)
            for path in (
                '/api/v1/auto-apply',
                '/api/v1/auto-apply/applications',
                '/api/v1/auto-apply/external',
                '/api/v1/auto-apply/inbox',
                '/api/v1/auto-apply/inbox/targets',
                f'/api/v1/profiles/{self.profile_id}/focus',
            ):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                self.assertEqual(resp.headers.get('cache-control'), 'no-store', f'Missing no-store on {path}')
            post_resp = client.post(f'/api/v1/auto-apply/inbox/{recent_id}', json={'ignore': False})
            self.assertEqual(post_resp.status_code, 200)
            self.assertEqual(post_resp.headers.get('cache-control'), 'no-store')

        # 2. Verify cleanup clears >180-day snippets while keeping metadata and recent snippets.
        cleanup.reset_cursors()
        with patch.object(cleanup, 'SessionLocal', self.factory):
            counts = cleanup.cleanup_once(now=now)
        self.assertEqual(counts['application_email_snippets'], 1)
        with self.factory() as session:
            old_row = session.get(ApplicationEmail, old_id)
            recent_row = session.get(ApplicationEmail, recent_id)
            self.assertEqual(old_row.snippet, '')
            self.assertEqual(old_row.subject, 'Old acknowledgement')
            self.assertEqual(old_row.from_address, 'hr@nostore.invalid')
            self.assertEqual(recent_row.snippet, 'Recent snippet still retained.')

    def test_item4_forwarded_rfc822_attachment_with_no_inline_text_yields_empty_snippet(self):
        boundary = '==FWD-BOUNDARY=='
        raw = (
            'From: colleague@fictional.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Fwd: Message\r\n'
            'Message-ID: <fwd-only-1@fictional.invalid>\r\n'
            'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
            'MIME-Version: 1.0\r\n'
            f'Content-Type: multipart/mixed; boundary="{boundary}"\r\n'
            '\r\n'
            f'--{boundary}\r\n'
            'Content-Type: message/rfc822\r\n'
            'Content-Disposition: attachment; filename="forwarded.eml"\r\n'
            '\r\n'
            'From: hr@nordstern.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Interview invitation\r\n'
            'Content-Type: text/plain; charset="utf-8"\r\n'
            '\r\n'
            'We would like to invite you to an interview! SECRET_FORWARDED_BODY\r\n'
            f'--{boundary}--\r\n'
        ).encode('utf-8')

        parsed = parse_email_bytes(raw)
        self.assertEqual(parsed.snippet, '')
        self.assertNotIn('SECRET_FORWARDED_BODY', parsed.snippet)
        self.assertNotIn('SECRET_FORWARDED_BODY', parsed.classify_body)
        self.assertNotIn('SECRET_FORWARDED_BODY', parsed.match_body)
        kind, conf = classify_email(parsed)
        self.assertEqual((kind, conf), ('other', 0.3))

    def test_item5_no_effect_mails_ats_review_only_and_conflicting_references(self):
        with self.factory.begin() as session:
            _c1, job1 = self._create_company_and_job(
                session,
                company_name='AlphaGrid GmbH',
                title='Systems Engineer',
                url='https://alphagrid.invalid/jobs/1',
                domain='alphagrid.invalid',
                stage='automated_application',
            )
            ledger1 = self._create_sent_ledger(
                session, job1,
                company_name='AlphaGrid GmbH',
                target='jobs@alphagrid.invalid',
                message_id='<sent-alpha-1@fictional-mailbox.invalid>',
            )
            _c2, job2 = self._create_company_and_job(
                session,
                company_name='BetaGrid GmbH',
                title='Platform Engineer',
                url='https://betagrid.invalid/jobs/2',
                domain='betagrid.invalid',
                stage='automated_application',
            )
            self._create_sent_ledger(
                session, job2,
                company_name='BetaGrid GmbH',
                target='jobs@betagrid.invalid',
                message_id='<sent-beta-2@fictional-mailbox.invalid>',
            )
            job1_id, job2_id = job1.id, job2.id

        mails = [
            # 1. Job-board alert -> no effect
            _build_eml(
                from_addr='alerts@stepstone.de',
                subject='New jobs at AlphaGrid',
                body_text='We would like to invite you to an interview at AlphaGrid.',
                message_id='<item5-board@stepstone.de>',
            ),
            # 2. Generic Gmail sender -> no automatic effect (weak review only)
            _build_eml(
                from_addr='recruiter@gmail.com',
                subject='AlphaGrid interview',
                body_text='We would like to invite you to an interview at AlphaGrid.',
                message_id='<item5-gmail@gmail.com>',
            ),
            # 3. List-Id header -> classified other (0.3), no effect
            _build_eml(
                from_addr='hr@alphagrid.invalid',
                subject='Interview invitation',
                body_text='We would like to invite you to an interview.',
                message_id='<item5-list@alphagrid.invalid>',
                extra_headers={'List-Id': '<careers.alphagrid.invalid>'},
            ),
            # 4. Out-of-office subject -> classified other (0.3), no effect
            _build_eml(
                from_addr='hr@alphagrid.invalid',
                subject='Abwesenheitsnotiz: Re: Bewerbung',
                body_text='Ich bin im Urlaub. Wir möchten Sie gerne einladen sobald ich zurück bin.',
                message_id='<item5-ooo@alphagrid.invalid>',
            ),
            # 5. Own-From mail -> classified other (0.3), no effect
            _build_eml(
                from_addr='applicant@fictional-mailbox.invalid',
                subject='Re: Interview at AlphaGrid',
                body_text='We would like to invite you to an interview.',
                message_id='<item5-own@fictional-mailbox.invalid>',
                in_reply_to='<sent-alpha-1@fictional-mailbox.invalid>',
            ),
            # 6. References pointing at TWO ledger rows -> conflict, review only, no effect
            _build_eml(
                from_addr='recruiter@external.invalid',
                subject='Re: Applications',
                body_text='We would like to invite you to an interview.',
                message_id='<item5-conflict@external.invalid>',
                references='<sent-alpha-1@fictional-mailbox.invalid> <sent-beta-2@fictional-mailbox.invalid>',
            ),
        ]

        with patch.dict(os.environ, {'RADIUS_APPLY_FROM': 'applicant@fictional-mailbox.invalid'}):
            with self.factory.begin() as session:
                stored = self._ingest(
                    session,
                    [parse_email_bytes(m, uid=idx + 1) for idx, m in enumerate(mails)],
                )
                self.assertEqual(len(stored), 6)
                for row in stored:
                    self.assertFalse(row.applied, f'Expected no automatic effect for {row.message_id}')

                # List-Id, OOO, Own-From are all classified ('other', 0.3)
                self.assertEqual((stored[2].kind, stored[2].confidence), ('other', 0.3))
                self.assertEqual((stored[3].kind, stored[3].confidence), ('other', 0.3))
                self.assertEqual((stored[4].kind, stored[4].confidence), ('other', 0.3))
                # Gmail sender is weak (review only)
                self.assertEqual(stored[1].match_strength, 'weak')
                # References conflict is flagged for review and unmatched
                self.assertEqual(stored[5].needs_review_reason, 'reference_conflict')
                self.assertIsNone(stored[5].auto_application_id)

                # Neither job's stage changed!
                self.assertEqual(
                    session.scalar(select(JobApplication.status).where(JobApplication.job_id == job1_id)),
                    'automated_application',
                )
                self.assertEqual(
                    session.scalar(select(JobApplication.status).where(JobApplication.job_id == job2_id)),
                    'automated_application',
                )

    def test_item6_classification_guards_quote_stripping_and_method_cancel(self):
        # 1. "selected candidates will be invited" -> NOT interview/rejection
        raw_selected = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Your application',
            body_text='Thank you for applying. Selected candidates will be invited to an interview next month.',
            message_id='<guard-1@nordstern.invalid>',
        )
        kind1, _ = classify_email(parse_email_bytes(raw_selected))
        self.assertNotIn(kind1, ('interview', 'rejection'))

        # 2. "we are unable to schedule an interview" -> NOT interview/rejection
        raw_unable = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Update on your application',
            body_text='We are unable to schedule an interview at this time.',
            message_id='<guard-2@nordstern.invalid>',
        )
        kind2, _ = classify_email(parse_email_bytes(raw_unable))
        self.assertNotIn(kind2, ('interview', 'rejection'))

        # 3. Quoted old rejection under a new acknowledgement -> acknowledgement (NOT rejection)
        raw_quoted = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Re: Your new application',
            body_text=(
                'Thank you for applying! We received your application for the new role.\n\n'
                'On Mon, 01 Dec 2026 at 10:00 HR <hr@nordstern.invalid> wrote:\n'
                '> Unfortunately we are not moving forward with your previous application.\n'
                '> We decided to pursue other candidates.\n'
            ),
            message_id='<guard-3@nordstern.invalid>',
        )
        parsed_quoted = parse_email_bytes(raw_quoted)
        self.assertNotIn('other candidates', parsed_quoted.classify_body)
        kind3, conf3 = classify_email(parsed_quoted)
        self.assertEqual((kind3, conf3), ('acknowledgement', 0.9))

        # 4. METHOD:CANCEL -> other (0.3)
        raw_cancel = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Canceled: Interview invitation',
            body_text='We would like to invite you to an interview (canceled).',
            calendar_ics='BEGIN:VCALENDAR\nVERSION:2.0\nMETHOD:CANCEL\nBEGIN:VEVENT\nSUMMARY:Interview\nEND:VEVENT\nEND:VCALENDAR',
            calendar_method='CANCEL',
            message_id='<guard-4@nordstern.invalid>',
        )
        kind4, conf4 = classify_email(parse_email_bytes(raw_cancel))
        self.assertEqual((kind4, conf4), ('other', 0.3))

        # 5. Conditional offer guard -> NOT offer
        raw_cond_offer = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Next steps',
            body_text='If your profile matches our needs, we would be pleased to extend an offer letter.',
            message_id='<guard-5@nordstern.invalid>',
        )
        kind5, _ = classify_email(parse_email_bytes(raw_cond_offer))
        self.assertNotEqual(kind5, 'offer')

        # 6. German header-block quote stripping
        stripped = strip_quoted_history(
            'Vielen Dank für Ihre Bewerbung.\n\n'
            'Von: HR <hr@example.invalid>\n'
            'Gesendet: Montag, 7. Dezember 2026 09:00\n'
            'Leider müssen wir Ihnen absagen.'
        )
        self.assertIn('Vielen Dank', stripped)
        self.assertNotIn('absagen', stripped)

    def test_item7_stage_reread_under_lock_and_refuse_auto_interview_from_open(self):
        with self.factory.begin() as session:
            _c1, job_open = self._create_company_and_job(
                session,
                company_name='OpenOnly GmbH',
                title='Backend Engineer',
                url='https://openonly.invalid/jobs/1',
                domain='openonly.invalid',
                stage='open',
            )
            _c2, job_race = self._create_company_and_job(
                session,
                company_name='RaceSafe GmbH',
                title='Systems Engineer',
                url='https://racesafe.invalid/jobs/1',
                domain='racesafe.invalid',
                stage='automated_application',
            )
            self._create_sent_ledger(
                session, job_race,
                company_name='RaceSafe GmbH',
                target='jobs@racesafe.invalid',
                message_id='<sent-race-1@fictional-mailbox.invalid>',
            )
            job_open_id, job_race_id = job_open.id, job_race.id

        # 1. Automatic interview from 'open' -> REFUSED!
        raw_open = _build_eml(
            from_addr='hr@openonly.invalid',
            subject='Interview invitation',
            body_text='We would like to invite you to an interview next week.',
            message_id='<open-int@openonly.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(raw_open, uid=1)])
            self.assertEqual(stored[0].kind, 'interview')
            self.assertEqual(stored[0].match_strength, 'strong')
            self.assertFalse(stored[0].applied)
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_open_id)),
                'open',
            )

        # 2. User saves 'accepted' between initial read and apply_email_effect -> inbox re-reads under lock and does NOT overwrite!
        raw_race = _build_eml(
            from_addr='hr@racesafe.invalid',
            subject='Interview invitation',
            body_text='We would like to invite you to an interview next week.',
            message_id='<race-int@racesafe.invalid>',
            in_reply_to='<sent-race-1@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as s_inbox:
            # Inbox session reads JobApplication early (cached in identity map as 'automated_application').
            cached = s_inbox.scalar(select(JobApplication).where(JobApplication.job_id == job_race_id))
            self.assertEqual(cached.status, 'automated_application')

            # Concurrent user saves 'accepted' via Journey in a separate committed session!
            with self.factory() as s_user:
                journey.set_job_application(
                    self.profile_id, job_race_id, ApplicationRequest(status='accepted', action='stage'), s_user,
                )

            # Now inbox ingests the interview email in s_inbox; under lock + populate_existing it MUST see 'accepted'!
            stored_race = self._ingest(s_inbox, [parse_email_bytes(raw_race, uid=2)])
            self.assertFalse(stored_race[0].applied)

        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_race_id)),
                'accepted',
            )

    def test_item8_exact_undo_refuses_changed_since_deletes_only_own_momentum_id_and_never_restores_sending(self):
        with self.factory.begin() as session:
            _c1, job1 = self._create_company_and_job(
                session,
                company_name='UndoExact GmbH',
                title='Backend Engineer',
                url='https://undoexact.invalid/jobs/1',
                domain='undoexact.invalid',
                stage='automated_application',
            )
            self._create_sent_ledger(
                session, job1,
                company_name='UndoExact GmbH',
                target='jobs@undoexact.invalid',
                message_id='<sent-undo-1@fictional-mailbox.invalid>',
            )
            # Pre-existing applied momentum event on the same job (must survive undo!).
            applied_evt = ApplicationMomentumEvent(
                profile_id=self.profile_id,
                job_id=job1.id,
                event_type='applied',
                source='radius',
                occurred_at=utcnow(),
                is_legacy=False,
            )
            session.add(applied_evt)
            session.flush()
            job1_id, applied_evt_id = job1.id, applied_evt.id

            # Second job for user-changed-since refusal test
            _c2, job2 = self._create_company_and_job(
                session,
                company_name='UndoChanged GmbH',
                title='Systems Engineer',
                url='https://undochanged.invalid/jobs/2',
                domain='undochanged.invalid',
                stage='waiting_for_reply',
            )
            self._create_sent_ledger(
                session, job2,
                company_name='UndoChanged GmbH',
                target='jobs@undochanged.invalid',
                message_id='<sent-undo-2@fictional-mailbox.invalid>',
            )
            job2_id = job2.id

        # 1. Interview arrives for job1 -> applied, momentum inserted, visible in focus alerts.
        raw1 = _build_eml(
            from_addr='hr@undoexact.invalid',
            subject='Interview invitation',
            body_text='We would like to invite you to an interview next week.',
            message_id='<undo-int-1@undoexact.invalid>',
            in_reply_to='<sent-undo-1@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as session:
            stored1 = self._ingest(session, [parse_email_bytes(raw1, uid=1)])
            email1_id = stored1[0].id
            self.assertTrue(stored1[0].applied)
            self.assertIsNotNone(stored1[0].effect_record)
            int_evt_id = stored1[0].effect_record['inserted_momentum_event_id']
            self.assertIsNotNone(int_evt_id)
            self.assertEqual(len(focus.todays_focus(session, self.profile_id)['inbox_alerts']), 1)

        # Undo deletes ONLY int_evt_id (keeps applied_evt_id), restores stage, and suppresses focus alert!
        with self.factory.begin() as session:
            auto_apply_inbox.update_inbox_email(session, email1_id, undo=True)
            self.assertIsNone(session.get(ApplicationMomentumEvent, int_evt_id))
            self.assertIsNotNone(session.get(ApplicationMomentumEvent, applied_evt_id))
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job1_id)),
                'automated_application',
            )
            self.assertEqual(focus.todays_focus(session, self.profile_id)['inbox_alerts'], [])

        # 2. Interview arrives for job2, then user manually changes job2 stage -> undo REFUSED with "changed since"!
        raw2 = _build_eml(
            from_addr='hr@undochanged.invalid',
            subject='Interview invitation',
            body_text='We would like to invite you to an interview next week.',
            message_id='<undo-int-2@undochanged.invalid>',
            in_reply_to='<sent-undo-2@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as session:
            stored2 = self._ingest(session, [parse_email_bytes(raw2, uid=2)])
            email2_id = stored2[0].id
            int2_evt_id = stored2[0].effect_record['inserted_momentum_event_id']

        with self.factory() as session:
            journey.set_job_application(
                self.profile_id, job2_id, ApplicationRequest(status='accepted', action='stage'), session,
            )

        with self.factory.begin() as session:
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as ctx:
                auto_apply_inbox.update_inbox_email(session, email2_id, undo=True)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn('changed since', ctx.exception.detail.lower())

        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job2_id)),
                'accepted',
            )
            self.assertIsNotNone(session.get(ApplicationMomentumEvent, int2_evt_id))

        # 3. Bounce undo NEVER restores ledger state 'sending' (restores prior terminal state).
        with self.factory.begin() as session:
            _c3, job3 = self._create_company_and_job(
                session,
                company_name='BounceSending GmbH',
                title='Engineer',
                url='https://bouncesending.invalid/jobs/3',
                domain='bouncesending.invalid',
                stage='automated_application',
            )
            now = utcnow()
            l_sending = AutoApplication(
                profile_id=self.profile_id,
                job_id=job3.id,
                vacancy_key=f'job:{job3.id}',
                company_keys=company_keys('BounceSending GmbH'),
                channel='email',
                target='bad@bouncesending.invalid',
                mode='live',
                state='sending',
                send_attempted=True,
                sending_started_at=now,
                message_id='<sent-sending-3@fictional-mailbox.invalid>',
                created_at=now,
                updated_at=now,
            )
            session.add(l_sending)
            session.flush()
            l_sending_id = l_sending.id

        dsn3 = _build_dsn_bounce_eml(
            failed_recipient='bad@bouncesending.invalid',
            original_message_id='<sent-sending-3@fictional-mailbox.invalid>',
            message_id='<dsn-sending-3@mail.fictional.invalid>',
        )
        with self.factory.begin() as session:
            stored3 = self._ingest(session, [parse_email_bytes(dsn3, uid=3)])
            email3_id = stored3[0].id
            self.assertEqual(session.get(AutoApplication, l_sending_id).state, 'needs_manual')

        with self.factory.begin() as session:
            auto_apply_inbox.update_inbox_email(session, email3_id, undo=True)
            restored = session.get(AutoApplication, l_sending_id)
            self.assertNotEqual(restored.state, 'sending')
            self.assertEqual(restored.state, 'uncertain')

    def test_item9_sheet_import_still_applied_after_inbox_interview_stays_interview(self):
        today = utcnow().date()
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='SheetRank GmbH',
                title='Backend Engineer',
                url='https://sheetrank.invalid/jobs/1',
                domain='sheetrank.invalid',
                stage='new',
                auto_created=True,
            )
            job_id = job.id
            settings = auto_apply.get_or_create_settings(session)
            settings.sheet_url = 'https://docs.google.com/spreadsheets/d/1RankSheet/edit#gid=0'

        csv_applied = (
            'Puesto,Empresa,Location,Estatus,Último movimiento,Link\n'
            f'Backend Engineer,SheetRank GmbH,Berlin,TBD,{today.isoformat()},https://sheetrank.invalid/jobs/1\n'
        ).encode('utf-8')

        # 1. Initial sheet import moves untouched 'new' -> 'waiting_for_reply'.
        auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=lambda _u: csv_applied)
        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                'waiting_for_reply',
            )

        # 2. Inbox interview invitation moves 'waiting_for_reply' -> 'interview'.
        raw_int = _build_eml(
            from_addr='hr@sheetrank.invalid',
            subject='Interview invitation',
            body_text='We would like to invite you to an interview next week.',
            message_id='<sheetrank-int@sheetrank.invalid>',
        )
        with self.factory.begin() as session:
            self._ingest(session, [parse_email_bytes(raw_int, uid=1)])
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                'interview',
            )

        # 3. Sheet re-imports still saying 'applied' -> MUST stay 'interview' (never moves backwards)!
        auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=lambda _u: csv_applied)
        with self.factory() as session:
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                'interview',
            )

    def test_item10_assignment_single_target_422_and_low_confidence_or_weak_requires_confirm(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='ConfirmGate GmbH',
                title='Platform Engineer',
                url='https://boards.greenhouse.io/confirmgate/jobs/1',
                stage='waiting_for_reply',
            )
            ledger = self._create_sent_ledger(
                session, job,
                company_name='ConfirmGate GmbH',
                target='jobs@confirmgate.invalid',
                message_id='<sent-confirm-1@fictional-mailbox.invalid>',
            )
            job_id, ledger_id = job.id, ledger.id

        # 1. Low-confidence email (0.6: both interview + HackerRank request) matched strongly by In-Reply-To.
        raw_low = _build_eml(
            from_addr='jobs@confirmgate.invalid',
            subject='Interview and HackerRank',
            body_text='We would like to invite you to an interview and please complete HackerRank.',
            message_id='<low-conf-1@confirmgate.invalid>',
            in_reply_to='<sent-confirm-1@fictional-mailbox.invalid>',
        )
        # 2. Weak-matched email (ATS sender) with high classification confidence (0.9).
        raw_weak = _build_eml(
            from_addr='no-reply@us.greenhouse-mail.io',
            subject='ConfirmGate interview',
            body_text='We would like to invite you to an interview at ConfirmGate.',
            message_id='<weak-ats-1@greenhouse-mail.io>',
        )
        # The model is unavailable, so the strong but ambiguous mail stays in review with the rule suggestion.
        def model_down(_prompt, _schema):
            raise HTTPException(429, 'quota')

        self.model_impl = model_down
        with self.factory.begin() as session:
            stored = self._ingest(session, [
                parse_email_bytes(raw_low, uid=1),
                parse_email_bytes(raw_weak, uid=2),
            ])
            low_id, weak_id = stored[0].id, stored[1].id
            self.assertEqual(stored[0].confidence, 0.6)
            self.assertEqual(stored[0].model_status, 'pending')
            self.assertEqual(stored[0].needs_review_reason, 'pending_model')
            self.assertFalse(stored[0].applied)
            self.assertEqual(stored[1].match_strength, 'weak')
            self.assertFalse(stored[1].applied)

        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        with patch.object(auto_apply_api, 'SessionLocal', self.factory):
            client = TestClient(api.app)

            # Assignment with TWO target ids -> 422!
            r_two = client.post(f'/api/v1/auto-apply/inbox/{low_id}', json={
                'application': {'auto_application_id': ledger_id, 'job_id': job_id},
                'confirm': True,
            })
            self.assertEqual(r_two.status_code, 422)

            # Assignment with ZERO target ids -> 422!
            r_zero = client.post(f'/api/v1/auto-apply/inbox/{low_id}', json={
                'application': {},
                'confirm': True,
            })
            self.assertEqual(r_zero.status_code, 422)

            # Low-confidence apply WITHOUT confirm -> REFUSED (409), stage untouched!
            r_low_no = client.post(f'/api/v1/auto-apply/inbox/{low_id}', json={'kind': 'interview'})
            self.assertEqual(r_low_no.status_code, 409)

            # Weak-match apply WITHOUT confirm -> REFUSED (409), stage untouched!
            r_weak_no = client.post(f'/api/v1/auto-apply/inbox/{weak_id}', json={'kind': 'interview'})
            self.assertEqual(r_weak_no.status_code, 409)

            with self.factory() as session:
                self.assertEqual(
                    session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                    'waiting_for_reply',
                )

            # With confirm=true -> SUCCEEDS and derives linked job_id server-side!
            r_ok = client.post(f'/api/v1/auto-apply/inbox/{low_id}', json={
                'kind': 'interview',
                'application': {'auto_application_id': ledger_id},
                'confirm': True,
            })
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()['job_id'], job_id)
            self.assertEqual(r_ok.json()['application_stage'], 'interview')

    def test_items12_13_cursor_transient_stop_quarantine_unparseable_too_large_and_bad_date(self):
        env = {
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
            'RADIUS_APPLY_IMAP_USER': 'apply@fictional.invalid',
            'RADIUS_APPLY_IMAP_PASSWORD': 'pw',
        }
        good_1 = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Good 1',
            body_text='Vielen Dank für Ihre Bewerbung.',
            message_id='<cursor-good-1@nordstern.invalid>',
        )
        good_bad_date = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Bad date mail',
            body_text='Vielen Dank für Ihre Bewerbung.',
            message_id='<cursor-baddate@nordstern.invalid>',
            date_header='Not A Real Date 99999 +9999',
        )
        good_after = _build_eml(
            from_addr='hr@nordstern.invalid',
            subject='Good after unparseable',
            body_text='Vielen Dank für Ihre Bewerbung.',
            message_id='<cursor-good-after@nordstern.invalid>',
        )

        # 1. Transient fetch failure on UID 12 after UID 11 succeeded -> cursor stops at 11!
        fake_transient = FakeReadOnlyImap(
            uidvalidity=700,
            messages_by_uid={11: good_1, 12: good_after, 13: good_bad_date},
            fail_fetch_uids={12: TimeoutError('simulated timeout')},
        )
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            res1 = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory,
                imap_factory=lambda _c: fake_transient,
            )
        self.assertEqual(res1['last_uid'], 11)
        self.assertEqual(res1['partial_error'], 'timeout')
        with self.factory() as session:
            st = _inbox_state(session)
            self.assertEqual(st.uidvalidity, 700)
            self.assertEqual(st.last_uid, 11)
            self.assertEqual(st.last_error, 'timeout')

        # 2. Next poll: UID 12 permanent parse failure -> quarantined as 'unparseable' (no content),
        #    UID 13 >5 MB -> quarantined as 'too_large' (BODY.PEEK[] NEVER called on UID 13!),
        #    UID 14 bad Date header -> falls back to INTERNALDATE without aborting batch!
        fake_quarantine = FakeReadOnlyImap(
            uidvalidity=700,
            messages_by_uid={11: good_1, 12: b'CORRUPT-BYTES', 14: good_bad_date, 15: good_after},
            sizes_by_uid={13: 6 * 1024 * 1024},
            headers_by_uid={13: b'From: big@nordstern.invalid\r\nSubject: Huge Portfolio\r\nMessage-ID: <huge-13@nordstern.invalid>\r\n\r\n'},
            internaldates_by_uid={14: '05-Dec-2026 14:15:00 +0000'},
        )

        def flaky_parser(raw_bytes, **kwargs):
            if raw_bytes == b'CORRUPT-BYTES':
                raise ValueError('permanent malformed MIME failure')
            return parse_email_bytes(raw_bytes, **kwargs)

        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            res2 = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory,
                imap_factory=lambda _c: fake_quarantine,
                parse_fn=flaky_parser,
            )
        self.assertIsNone(res2['partial_error'])
        self.assertEqual(res2['last_uid'], 15)
        # Ensure BODY.PEEK[] was NEVER called for >5 MB UID 13!
        body_fetches_uid13 = [
            cmd for cmd in fake_quarantine.commands
            if cmd[:3] == ('UID', 'FETCH', '13') and 'BODY.PEEK[]' in str(cmd[3]).upper()
        ]
        self.assertEqual(body_fetches_uid13, [])

        with self.factory() as session:
            st = _inbox_state(session)
            self.assertEqual(st.last_uid, 15)
            self.assertIsNone(st.last_error)

            rows_by_uid = {
                row.uid: row
                for row in session.scalars(select(ApplicationEmail)).all()
            }
            self.assertEqual(rows_by_uid[12].kind, 'unparseable')
            self.assertEqual(rows_by_uid[12].snippet, '')
            self.assertEqual(rows_by_uid[12].needs_review_reason, 'unparseable')

            self.assertEqual(rows_by_uid[13].kind, 'too_large')
            self.assertEqual(rows_by_uid[13].snippet, '')
            self.assertEqual(rows_by_uid[13].subject, 'Huge Portfolio')
            self.assertEqual(rows_by_uid[13].needs_review_reason, 'too_large')

            # Bad Date header fell back cleanly to INTERNALDATE (2026-12-05 14:15 UTC)
            self.assertEqual(rows_by_uid[14].received_at.year, 2026)
            self.assertEqual(rows_by_uid[14].received_at.month, 12)
            self.assertEqual(rows_by_uid[14].received_at.day, 5)
            self.assertEqual(rows_by_uid[15].subject, 'Good after unparseable')

    def test_item14_same_message_id_stored_and_flagged(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='DupMid GmbH',
                title='Backend Engineer',
                url='https://dupmid.invalid/jobs/1',
                domain='dupmid.invalid',
                stage='automated_application',
            )
            job_id = job.id

        msg_a = _build_eml(
            from_addr='hr@dupmid.invalid',
            subject='Eingangsbestätigung',
            body_text='Vielen Dank für Ihre Bewerbung bei DupMid.',
            message_id='<shared-mid@dupmid.invalid>',
        )
        msg_b = _build_eml(
            from_addr='hr@dupmid.invalid',
            subject='Einladung zum Vorstellungsgespräch',
            body_text='Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.',
            message_id='<shared-mid@dupmid.invalid>',
        )
        with self.factory.begin() as session:
            stored = self._ingest(session, [
                parse_email_bytes(msg_a, uid=1, uidvalidity=900, folder='INBOX'),
                parse_email_bytes(msg_b, uid=2, uidvalidity=900, folder='INBOX'),
            ])
            self.assertEqual(len(stored), 2)
            self.assertEqual(stored[0].message_id, stored[1].message_id)
            self.assertIsNone(stored[0].needs_review_reason)
            # A second message with the same Message-ID is stored and flagged needs_review, NOT auto-applied.
            self.assertEqual(stored[1].needs_review_reason, 'duplicate_message_id')
            self.assertFalse(stored[1].applied)
            self.assertTrue(auto_apply_inbox.application_email_json(stored[1])['needs_review'])
            self.assertEqual(
                session.scalar(select(JobApplication.status).where(JobApplication.job_id == job_id)),
                'automated_application',
            )

    def test_r3_e1_inbox_takes_authorise_lock_before_message_id_and_ledger_before_journey(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='LockOrder GmbH',
                title='Engineer',
                url='https://lockorder.invalid/jobs/1',
                domain='lockorder.invalid',
                stage='automated_application',
            )
            ledger = AutoApplication(
                profile_id=self.profile_id,
                job_id=job.id,
                vacancy_key=f'job:{job.id}',
                company_keys=['lockorder'],
                channel='form',
                target='https://lockorder.invalid/jobs/1',
                mode='live',
                state='sent',
                send_attempted=True,
                sent_at=utcnow(),
                message_id=None,
            )
            session.add(ledger)
            session.flush()
            ledger_id = ledger.id

        events: list[str] = []
        orig_acquire = auto_apply.acquire_authorise_lock
        orig_store_mid = auto_apply_inbox._store_form_confirmation_message_id

        def tracked_acquire(sess):
            events.append('acquire_authorise_lock')
            return orig_acquire(sess)

        def tracked_store_mid(sess, row, now):
            events.append('store_form_confirmation_message_id')
            return orig_store_mid(sess, row, now)

        msg = _build_eml(
            from_addr='recruiting@lockorder.invalid',
            subject='Eingangsbestätigung',
            body_text='Vielen Dank für Ihre Bewerbung bei LockOrder.',
            message_id='<confirm-lockorder@lockorder.invalid>',
        )
        with patch.object(auto_apply, 'acquire_authorise_lock', side_effect=tracked_acquire), \
                patch.object(auto_apply_inbox, '_store_form_confirmation_message_id', side_effect=tracked_store_mid), \
                self.factory.begin() as session:
            stored = self._ingest(
                session, [parse_email_bytes(msg, uid=1, uidvalidity=901, folder='INBOX')],
            )
            self.assertEqual(len(stored), 1)
            self.assertEqual(session.get(AutoApplication, ledger_id).message_id, '<confirm-lockorder@lockorder.invalid>')

        # E1: acquire_authorise_lock MUST happen BEFORE _store_form_confirmation_message_id!
        self.assertIn('acquire_authorise_lock', events)
        self.assertIn('store_form_confirmation_message_id', events)
        self.assertLess(events.index('acquire_authorise_lock'), events.index('store_form_confirmation_message_id'))


    # --- Review round 4 (invented mails and companies only) ---------------------------

    _R4_ENV = {
        'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
        'RADIUS_APPLY_IMAP_USER': 'apply@fictional-mailbox.invalid',
        'RADIUS_APPLY_IMAP_PASSWORD': 'not-a-real-password-r4',
    }

    def _r4_sent_job(self, session, slug: str, *, stage: str | None = 'automated_application'):
        company_name = f'{slug.title()} Werke GmbH'
        _co, job = self._create_company_and_job(
            session,
            company_name=company_name,
            title=f'{slug.title()} Backend Engineer',
            url=f'https://careers.{slug}.invalid/jobs/1',
            domain=f'{slug}.invalid',
            app_email=f'jobs@{slug}.invalid',
            stage=stage,
        )
        ledger = self._create_sent_ledger(
            session, job, company_name=company_name, target=f'jobs@{slug}.invalid',
            message_id=f'<sent-{slug}@fictional-mailbox.invalid>',
        )
        return job.id, ledger.id

    def _r4_reply(self, slug: str, body: str, *, uid: int, subject: str = 'Re: Ihre Bewerbung', **kwargs):
        raw = _build_eml(
            from_addr=f'talent@{slug}.invalid', subject=subject, body_text=body,
            message_id=f'<reply-{slug}-{uid}@{slug}.invalid>',
            in_reply_to=f'<sent-{slug}@fictional-mailbox.invalid>', **kwargs,
        )
        return parse_email_bytes(raw, uid=uid, uidvalidity=4040, folder='INBOX')

    def _stage(self, session, job_id: int) -> str | None:
        app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
        return app.status if app is not None else None

    def test_r4_a_model_and_rules_must_agree_before_a_stage_change(self):
        rejection = 'Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.'
        cases = {
            # slug: (model, expected review reason, expected stage)
            'agree': (scripted_model('rejection', 'Ihre Bewerbung nicht weiter berücksichtigen'), None, 'rejected'),
            'contra': (scripted_model('interview', 'Ihre Bewerbung nicht weiter berücksichtigen'),
                       'model_contradicted', 'automated_application'),
            'notverbatim': (scripted_model('rejection', 'Wir haben uns für andere Kandidaten entschieden'),
                            'model_unconfirmed', 'automated_application'),
            'lowconf': (scripted_model('rejection', 'nicht weiter berücksichtigen', confidence=0.7),
                        'model_unconfirmed', 'automated_application'),
            'notcurrent': (scripted_model('rejection', 'nicht weiter berücksichtigen', current=False),
                           'model_unconfirmed', 'automated_application'),
            'notaddressed': (scripted_model('rejection', 'nicht weiter berücksichtigen', addressed=False),
                             'model_unconfirmed', 'automated_application'),
        }
        for uid, (slug, (model, reason, stage)) in enumerate(cases.items(), start=1):
            with self.subTest(case=slug):
                with self.factory.begin() as session:
                    job_id, _ledger_id = self._r4_sent_job(session, slug)
                self.model_impl = model
                self.model_calls.clear()
                body = (f'{rejection}\n\nAm 01.12.2026 schrieb Bewerber:\n'
                        '> Ich freue mich auf ein Vorstellungsgespräch.')
                with self.factory.begin() as session:
                    row = self._ingest(session, [self._r4_reply(slug, body, uid=uid)])[0]
                    self.assertEqual(len(self.model_calls), 1)
                    prompt = self.model_calls[0]
                    self.assertIn(f'{slug.title()} Backend Engineer at {slug.title()} Werke GmbH', prompt)
                    self.assertIn('nicht weiter berücksichtigen', prompt)
                    self.assertNotIn('Vorstellungsgespräch', prompt.split('Message text:', 1)[1])
                    self.assertEqual(row.needs_review_reason, reason)
                    self.assertEqual(row.model_status, 'confirmed' if reason is None else 'disagreed')
                    self.assertEqual(self._stage(session, job_id), stage)
                    self.assertEqual(row.applied, reason is None)
                    self.assertEqual(row.model_kind, 'interview' if slug == 'contra' else 'rejection')
                    if slug == 'notverbatim':
                        # Round 6 (7): a quote that failed validation is never stored.
                        self.assertIsNone(row.evidence_quote)
                        self.assertTrue(row.model_quote_invalid)
                    else:
                        self.assertIsNotNone(row.evidence_quote)
                        self.assertLessEqual(len(row.evidence_quote), 300)
                        self.assertFalse(row.model_quote_invalid)
                    payload = auto_apply_inbox.application_email_json(row)
                    self.assertEqual(payload['model_kind'], row.model_kind)
                    self.assertEqual(payload['evidence_quote'], row.evidence_quote)

        # A2: rules finding only an acknowledgement do not contradict a model decision.
        verdict = auto_apply_inbox.ModelVerdict('rejection', True, True, 'nicht weiter berücksichtigen', 0.9)
        self.assertIsNone(auto_apply_inbox.model_review_reason(verdict, {'acknowledgement'}, rejection))
        self.assertEqual(
            auto_apply_inbox.model_review_reason(verdict, {'interview'}, rejection), 'model_contradicted',
        )

    def test_r4_a_only_strong_unexcluded_mails_reach_the_model(self):
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'listmail')
            job2_id, _ = self._r4_sent_job(session, 'noauto')
        body = 'We would like to invite you to an interview next week.'
        with self.factory.begin() as session:
            # C2: an empty List-Id still marks the mail as bulk -> no model call and no effect.
            row = self._ingest(session, [self._r4_reply('listmail', body, uid=1, extra_headers={'List-Id': ''})])[0]
            self.assertIsNone(row.model_status)
            self.assertEqual(self.model_calls, [])
            self.assertFalse(row.applied)
            self.assertEqual(self._stage(session, job_id), 'automated_application')
            # C2: "X-Autoreply: no" is not an auto-reply -> model check -> interview.
            row = self._ingest(session, [self._r4_reply('noauto', body, uid=2, extra_headers={'X-Autoreply': 'no'})])[0]
            self.assertEqual(len(self.model_calls), 1)
            self.assertEqual(row.model_status, 'confirmed')
            self.assertEqual(self._stage(session, job2_id), 'interview')
        # A weak (company-name-only) match never calls the model.
        weak = _build_eml(from_addr='someone@gmail.com', subject='Listmail Werke GmbH: interview',
                          body_text=body, message_id='<weak-1@gmail.com>')
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(weak, uid=3, uidvalidity=4040, folder='INBOX')])[0]
            self.assertEqual(row.match_strength, 'weak')
            self.assertIsNone(row.model_status)
            self.assertEqual(len(self.model_calls), 1)

    def test_r4_a3_model_unavailable_keeps_mail_pending_retries_then_review_and_never_blocks_poll(self):
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'offline')
            job2_id, _ = self._r4_sent_job(session, 'stale')
        mail1 = _build_eml(from_addr='talent@offline.invalid', subject='Re: Bewerbung',
                           body_text='We would like to invite you to an interview next week.',
                           message_id='<r4-offline@offline.invalid>',
                           in_reply_to='<sent-offline@fictional-mailbox.invalid>')
        mail2 = _build_eml(from_addr='talent@stale.invalid', subject='Re: Bewerbung',
                           body_text='We would like to invite you to an interview on Monday.',
                           message_id='<r4-stale@stale.invalid>',
                           in_reply_to='<sent-stale@fictional-mailbox.invalid>')
        imap = FakeReadOnlyImap(uidvalidity=4040, messages_by_uid={1: mail1, 2: mail2})
        t0 = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)

        def unavailable(_prompt, _schema):
            raise HTTPException(429, 'quota')

        self.model_impl = unavailable
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            result = auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap, now=t0)
        self.assertEqual(result['ingested'], 2)
        self.assertEqual(result['model_checked'], 2)
        self.assertIsNone(result['partial_error'])
        with self.factory() as session:
            state = _inbox_state(session)
            self.assertEqual((state.uidvalidity, state.last_uid, state.last_error), (4040, 2, None))
            rows = session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.uid)).all()
            for row in rows:
                self.assertEqual(row.model_status, 'pending')
                self.assertEqual(row.needs_review_reason, 'pending_model')
                self.assertEqual(row.model_attempts, 1)
                self.assertEqual(row.model_next_attempt_at, t0 + timedelta(hours=1))
                self.assertFalse(row.applied)
            self.assertEqual(self._stage(session, job_id), 'automated_application')
            stale_id = rows[1].id

        # Make the second mail older than the 24 h window: it goes to review without another model call.
        with self.factory.begin() as session:
            session.get(ApplicationEmail, stale_id).created_at = t0 - timedelta(hours=25)

        # Two hours later the model answers: the first mail is re-read by UID and confirmed.
        self.model_impl = rule_echo_model
        self.model_calls.clear()
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            result = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0 + timedelta(hours=2),
            )
        self.assertEqual(result['fetched'], 0)
        self.assertEqual(len(self.model_calls), 1)
        self.assertIn('invite you to an interview next week', self.model_calls[0])
        with self.factory() as session:
            rows = session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.uid)).all()
            self.assertEqual(rows[0].model_status, 'confirmed')
            self.assertTrue(rows[0].applied)
            self.assertEqual(self._stage(session, job_id), 'interview')
            self.assertEqual(rows[1].model_status, 'unavailable')
            self.assertEqual(rows[1].needs_review_reason, 'model_unavailable')
            self.assertFalse(rows[1].applied)
            self.assertEqual(self._stage(session, job2_id), 'automated_application')
            # A3: never more than three retries after the first attempt.
            probe = ApplicationEmail(created_at=t0, model_attempts=0)
            for _ in range(4):
                auto_apply_inbox._record_model_failure(probe, t0 + timedelta(hours=1))
            self.assertEqual(probe.model_status, 'unavailable')
            # The mail text was never stored, only the model's short quote.
            self.assertNotIn('Monday', rows[1].evidence_quote or '')

    def test_r4_d_dsn_tuple_must_match_one_ledger_row(self):
        with self.factory.begin() as session:
            job_a, ledger_a = self._r4_sent_job(session, 'alpha')
            _job_b, ledger_b = self._r4_sent_job(session, 'beta')
        # The original Message-ID belongs to ledger A, the failed recipient to ledger B.
        mixed = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@beta.invalid', original_message_id='<sent-alpha@fictional-mailbox.invalid>',
            message_id='<dsn-mixed@mx.invalid>',
        ), uid=1, uidvalidity=4040, folder='INBOX')
        # Case differs in the Message-ID: not exact.
        wrong_case = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='jobs@alpha.invalid', original_message_id='<SENT-alpha@fictional-mailbox.invalid>',
            message_id='<dsn-case@mx.invalid>',
        ), uid=2, uidvalidity=4040, folder='INBOX')
        exact = parse_email_bytes(_build_dsn_bounce_eml(
            failed_recipient='JOBS@alpha.invalid', original_message_id='<sent-alpha@fictional-mailbox.invalid>',
            message_id='<dsn-exact@mx.invalid>',
        ), uid=3, uidvalidity=4040, folder='INBOX')
        with self.factory.begin() as session:
            rows = self._ingest(session, [mixed, wrong_case])
            self.assertEqual([r.kind for r in rows], ['other', 'other'])
            self.assertFalse(any(r.applied for r in rows))
            for ledger_id in (ledger_a, ledger_b):
                self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')
            mixed_id = rows[0].id
        # D3: a manual "bounce" for the wrong tuple is refused.
        with self.factory.begin() as session:
            with self.assertRaises(HTTPException) as ctx:
                auto_apply_inbox.update_inbox_email(
                    session, mixed_id, kind='bounce', application={'auto_application_id': ledger_a}, confirm=True,
                )
            self.assertEqual(ctx.exception.status_code, 409)
        with self.factory.begin() as session:
            row = self._ingest(session, [exact])[0]
            self.assertEqual(row.kind, 'bounce')
            self.assertTrue(row.applied)
            self.assertEqual(session.get(AutoApplication, ledger_a).state, 'needs_manual')
            self.assertEqual(session.get(AutoApplication, ledger_b).state, 'sent')
            self.assertEqual(self._stage(session, job_a), 'new')
            # D3: revalidated under the ledger lock: a changed ledger Message-ID stops a re-apply.
            row.applied, row.effect_record = False, None
            session.get(AutoApplication, ledger_a).message_id = '<other@fictional-mailbox.invalid>'
            session.flush()
            self.assertFalse(auto_apply_inbox.apply_email_effect(session, None, row, utcnow(), force=True))

    def test_r4_e1_e2_reapply_keeps_record_and_undo_deletes_created_journey_row(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session, company_name='Quillon Labs', title='Data Engineer',
                url='https://quillon.invalid/jobs/9', domain='quillon.invalid', stage=None,
            )
            job_id = job.id
        raw = _build_eml(from_addr='people@unrelated-agency.invalid', subject='Interview',
                         body_text='We would like to invite you to an interview.', message_id='<r4-created@x.invalid>')
        with self.factory.begin() as session:
            email_id = self._ingest(session, [parse_email_bytes(raw, uid=1, uidvalidity=4040, folder='INBOX')])[0].id
        with self.factory.begin() as session:
            row = auto_apply_inbox.update_inbox_email(
                session, email_id, kind='interview', application={'job_id': job_id}, confirm=True,
            )
            self.assertTrue(row.applied)
            self.assertTrue(row.effect_record['created_job_application'])
            self.assertIsNone(row.effect_record['prior_status'])
            record = dict(row.effect_record)
            self.assertEqual(self._stage(session, job_id), 'interview')
            # E1: re-applying is idempotent and keeps the original undo record.
            profile = session.get(UserProfile, self.profile_id)
            self.assertTrue(auto_apply_inbox.apply_email_effect(session, profile, row, utcnow(), force=True))
            self.assertEqual(row.effect_record, record)
            auto_apply_inbox.update_inbox_email(session, email_id, confirm=True)
            self.assertEqual(session.get(ApplicationEmail, email_id).effect_record, record)
        with self.factory.begin() as session:
            row = auto_apply_inbox.update_inbox_email(session, email_id, undo=True)
            self.assertFalse(row.applied)
            # E2: the created Journey row is deleted, not set to a synthetic 'new'.
            self.assertIsNone(self._stage(session, job_id))
            self.assertEqual(session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.job_id == job_id)).all(), [])

    def test_r4_e3_e4_sheet_preview_and_weak_ack_message_id_needs_confirm(self):
        with self.factory.begin() as session:
            ext = ExternalApplication(
                row_key='r4-sheet-row', title='Field Robotics Engineer', company='Vantor Fieldworks',
                company_keys=company_keys('Vantor Fieldworks'), status='applied',
                link='https://vantor-fieldworks.invalid/careers/1',
                normalized_url='https://vantor-fieldworks.invalid/careers/1', matched_job_id=None,
            )
            session.add(ext)
            _co, job = self._create_company_and_job(
                session, company_name='Corvel Systems AG', title='Platform Engineer',
                url='https://careers.corvel.invalid/jobs/7', domain='corvel.invalid', stage='automated_application',
            )
            now = utcnow()
            ledger = AutoApplication(
                profile_id=self.profile_id, job_id=job.id, vacancy_key=f'job:{job.id}',
                company_keys=company_keys('Corvel Systems AG'), channel='form',
                target='https://careers.corvel.invalid/jobs/7', mode='live', state='sent', send_attempted=True,
                message_id=None, sent_at=now, created_at=now, updated_at=now,
            )
            session.add(ledger)
            session.flush()
            ext_id, ledger_id = ext.id, ledger.id

        sheet_mail = _build_eml(from_addr='hr@vantor-fieldworks.invalid', subject='Einladung',
                                body_text='Wir laden Sie herzlich zu einem Vorstellungsgespräch ein.',
                                message_id='<r4-sheet@vantor-fieldworks.invalid>')
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(sheet_mail, uid=1, uidvalidity=4040, folder='INBOX')])[0]
            self.assertEqual(row.external_application_id, ext_id)
            preview = auto_apply_inbox.effect_preview(session, row)
            self.assertEqual(preview['action'], 'sheet_suggestion')
            self.assertTrue(preview['text'].startswith('Record as suggestion for the sheet row'))
            self.assertNotIn('move', preview['text'].lower())
            listed = auto_apply_inbox.list_inbox_emails(session, filter_name='all')
            item = next(i for i in listed['items'] if i['id'] == row.id)
            self.assertEqual(item['effect_preview'], preview)

        # E4: a weak acknowledgement (company name only, generic sender) never writes the ledger Message-ID.
        weak_ack = _build_eml(from_addr='corvel.recruiting@gmail.com', subject='Corvel Systems AG: Eingangsbestätigung',
                              body_text='Vielen Dank für Ihre Bewerbung bei Corvel Systems AG.',
                              message_id='<r4-weak-ack@gmail.com>')
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(weak_ack, uid=2, uidvalidity=4040, folder='INBOX')])[0]
            self.assertEqual((row.match_strength, row.auto_application_id), ('weak', ledger_id))
            self.assertIsNone(session.get(AutoApplication, ledger_id).message_id)
            weak_id = row.id
        with self.factory.begin() as session:
            auto_apply_inbox.update_inbox_email(session, weak_id, kind='acknowledgement')
            self.assertIsNone(session.get(AutoApplication, ledger_id).message_id)
        with self.factory.begin() as session:
            auto_apply_inbox.update_inbox_email(session, weak_id, confirm=True)
            self.assertEqual(session.get(AutoApplication, ledger_id).message_id, '<r4-weak-ack@gmail.com>')

        # E3: the preview endpoint answers what a confirmation would do, without changing anything.
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        with self.factory() as session:
            before = session.get(ApplicationEmail, weak_id).updated_at
        resp = TestClient(api.app).post(f'/api/v1/auto-apply/inbox/{weak_id}/preview', json={'kind': 'rejection'})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers.get('cache-control'), 'no-store')
        self.assertEqual(resp.json()['effect_preview']['action'], 'stage_change')
        self.assertIn('Rejected', resp.json()['effect_preview']['text'])
        with self.factory() as session:
            self.assertEqual(session.get(ApplicationEmail, weak_id).updated_at, before)
            self.assertEqual(self._stage(session, job.id), 'automated_application')

    def test_r4_f_review_action_waits_on_the_advisory_lock_before_any_row_lock(self):
        import threading
        from sqlalchemy import text as sql_text
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'lockwait')
        with self.factory.begin() as session:
            row = self._ingest(session, [self._r4_reply(
                'lockwait', 'We would like to invite you to an interview.', uid=1)])[0]
            email_id = row.id
            self.assertEqual(self._stage(session, job_id), 'interview')

        holder = self.factory()
        holder.begin()
        auto_apply.acquire_authorise_lock(holder)
        done: list[object] = []

        def undo():
            try:
                with self.factory.begin() as session:
                    auto_apply_inbox.update_inbox_email(session, email_id, undo=True)
                done.append('ok')
            except Exception as error:  # noqa: BLE001
                done.append(error)

        worker = threading.Thread(target=undo)
        worker.start()
        try:
            waiting = None
            for _ in range(100):
                with self.engine.connect() as conn:
                    waiting = conn.execute(sql_text(
                        "SELECT wait_event FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                    )).scalars().all()
                if waiting:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(waiting, ['advisory'])
            # While it waits, neither the email row nor the Journey row is locked by it.
            with self.engine.connect() as conn:
                conn.execute(sql_text('SET lock_timeout = 200'))
                conn.execute(sql_text('SELECT id FROM application_emails WHERE id = :i FOR UPDATE NOWAIT'),
                             {'i': email_id})
                conn.execute(sql_text('SELECT id FROM job_applications WHERE job_id = :j FOR UPDATE NOWAIT'),
                             {'j': job_id})
                conn.rollback()
        finally:
            holder.rollback()
            holder.close()
            worker.join(10)
        self.assertEqual(done, ['ok'])
        with self.factory() as session:
            self.assertEqual(self._stage(session, job_id), 'automated_application')

    def test_r4_g_nul_cleaned_db_error_quarantined_and_quarantine_deduplicated(self):
        from sqlalchemy.exc import DataError
        nul = _build_eml(from_addr='hr@nulmail.invalid', subject='Danke\x00 für\x07 Ihre Bewerbung',
                         body_text='Wir haben\x00 Ihre Bewerbung erhalten.', message_id='<r4-nul@nulmail.invalid>')
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(nul, uid=1, uidvalidity=4040, folder='INBOX')])[0]
            self.assertNotEqual(row.kind, 'unparseable')
            self.assertNotIn('\x00', row.subject + row.snippet)
            self.assertIn('Ihre Bewerbung erhalten', row.snippet)

        bad = parse_email_bytes(_build_eml(from_addr='hr@dberror.invalid', subject='Secret subject 4711',
                                           body_text='Body that must not be logged', message_id='<r4-db@x.invalid>'),
                                uid=2, uidvalidity=4040, folder='INBOX')
        orig = auto_apply_inbox._ingest_one

        def failing(session, parsed, **kwargs):
            if parsed.uid == 2:
                raise DataError('INSERT ... Secret subject 4711', {'subject': 'Secret subject 4711'}, Exception('x'))
            return orig(session, parsed, **kwargs)

        with patch.object(auto_apply_inbox, '_ingest_one', side_effect=failing), \
                self.assertLogs('hiring_scraper.app.auto_apply_inbox', level='WARNING') as logs, \
                self.factory.begin() as session:
            rows = auto_apply_inbox.ingest_parsed_emails(session, [bad])
        self.assertEqual([r.kind for r in rows], ['unparseable'])
        self.assertEqual(rows[0].snippet, '')
        self.assertNotIn('Secret', rows[0].subject)
        self.assertTrue(any('DataError' in line for line in logs.output))
        self.assertFalse(any('Secret' in line or 'Body that' in line for line in logs.output))

        # G5: a quarantine of the same delivery is stored once; G2: size_unknown is its own kind.
        from hiring_scraper.auto_apply_inbox import FetchedRawEmail, parse_too_large_email
        fetched = FetchedRawEmail(uid=7, raw_bytes=None, size_bytes=None, too_large=True, quarantine='size_unknown',
                                  header_bytes=b'From: big@fictional.invalid\r\nSubject: Big\r\n\r\n')
        with self.factory.begin() as session:
            first = auto_apply_inbox.ingest_parsed_emails(session, [
                parse_too_large_email(fetched, folder='INBOX', uidvalidity=4040, fallback_received_at=utcnow())])
            again = auto_apply_inbox.ingest_parsed_emails(session, [
                parse_too_large_email(fetched, folder='INBOX', uidvalidity=4040, fallback_received_at=utcnow())])
            self.assertEqual([r.kind for r in first], ['size_unknown'])
            self.assertEqual(again, [])

    def test_r4_g1_poll_cursor_is_conditional_and_missing_uidvalidity_fails(self):
        mail = _build_eml(from_addr='hr@cursor.invalid', subject='Danke', body_text='Wir haben Ihre Bewerbung erhalten.',
                          message_id='<r4-cursor@cursor.invalid>')
        factory = self.factory

        class OverlappingPoll(FakeReadOnlyImap):
            def login(self, user, password):
                # Another poll finishes while this one is fetching and moves the cursor ahead.
                with factory.begin() as session:
                    state = _inbox_state(session)
                    state.folder, state.uidvalidity, state.last_uid = 'INBOX', 4040, 99
                return super().login(user, password)

        imap = OverlappingPoll(uidvalidity=4040, messages_by_uid={3: mail})
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap)
        with self.factory() as session:
            state = _inbox_state(session)
            self.assertEqual((state.uidvalidity, state.last_uid), (4040, 99))

        class NoUidValidity(FakeReadOnlyImap):
            def response(self, code):
                return (code, [None])

            def status(self, mailbox, names):
                return ('OK', [b'"INBOX" (MESSAGES 1)'])

        imap = NoUidValidity(uidvalidity=1, messages_by_uid={100: mail})
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True), self.assertRaises(ImapPollError):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap)
        with self.factory() as session:
            state = _inbox_state(session)
            self.assertEqual((state.uidvalidity, state.last_uid, state.last_error), (4040, 99, 'protocol_error'))

    # --- Review round 5 (inbox) ---------------------------------------------------------------

    def test_r5_inbox_switch_off_means_no_imap_and_no_model_calls(self):
        with self.factory.begin() as session:
            auto_apply.get_or_create_settings(session).inbox_enabled = False
            self._r4_sent_job(session, 'switchoff')
        env = {
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional.invalid',
            'RADIUS_APPLY_IMAP_USER': 'apply@fictional.invalid',
            'RADIUS_APPLY_IMAP_PASSWORD': 'pw-not-real',
        }
        connects = []

        def imap_factory(cfg):
            connects.append(cfg.host)
            return FakeReadOnlyImap(uidvalidity=1, messages_by_uid={1: self._r4_raw('switchoff')})

        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            self.assertFalse(auto_apply_worker.poll_inbox_if_due(session_factory=self.factory, imap_factory=imap_factory))
            auto_apply_worker.run_cycle({'reconciled': True}, session_factory=self.factory, imap_factory=imap_factory)
            result = auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=imap_factory)
        self.assertEqual(result, {'configured': True, 'enabled': False, 'fetched': 0, 'ingested': 0})
        self.assertEqual(connects, [])
        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            self.assertEqual(session.query(ApplicationEmail).count(), 0)
            self.assertFalse(auto_apply.settings_json(auto_apply.get_or_create_settings(session))['inbox_enabled'])

        # Switched on, the same configuration polls.
        with self.factory.begin() as session:
            auto_apply.get_or_create_settings(session).inbox_enabled = True
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            self.assertTrue(auto_apply_worker.poll_inbox_if_due(session_factory=self.factory, imap_factory=imap_factory))
        self.assertEqual(connects, ['imap.fictional.invalid'])

    def _r4_raw(self, slug: str) -> bytes:
        return _build_eml(
            from_addr=f'talent@{slug}.invalid', subject='Re: Ihre Bewerbung',
            body_text='Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.',
            message_id=f'<raw-{slug}@{slug}.invalid>', in_reply_to=f'<sent-{slug}@fictional-mailbox.invalid>',
        )

    def test_r5_guarded_sentences_with_a_confident_model_have_no_automatic_effect(self):
        probes = {
            'absagefall': ('Vielen Dank für Ihre Bewerbung. Im Fall einer Absage benachrichtigen wir Sie '
                           'ebenfalls per E-Mail.', 'rejection', 'Im Fall einer Absage benachrichtigen wir Sie'),
            'howto': ('Thanks for applying. Here is how to schedule an interview if your profile matches the role.',
                      'interview', 'how to schedule an interview if your profile matches'),
            'nonos': ('Gracias por tu candidatura. No nos gustaría invitarte a una entrevista en este momento.',
                      'interview', 'nos gustaría invitarte a una entrevista'),
        }
        for uid, (slug, (body, kind, quote)) in enumerate(probes.items(), start=1):
            with self.subTest(case=slug):
                with self.factory.begin() as session:
                    job_id, ledger_id = self._r4_sent_job(session, slug)
                self.model_impl = scripted_model(kind, quote, confidence=0.99)
                with self.factory.begin() as session:
                    row = self._ingest(session, [self._r4_reply(slug, body, uid=uid, subject='Your application')])[0]
                    self.assertEqual(row.match_strength, 'strong')
                    self.assertFalse(row.applied)
                    self.assertEqual(row.needs_review_reason, 'model_guarded')
                    self.assertEqual(self._stage(session, job_id), 'automated_application')
                    self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

    def test_r6_3_switching_the_inbox_off_during_a_poll_stops_model_calls(self):
        with self.factory.begin() as session:
            job_a, _ = self._r4_sent_job(session, 'kestrel')
            job_b, _ = self._r4_sent_job(session, 'boreal')
        mail_a = _build_eml(from_addr='talent@kestrel.invalid', subject='Re: Bewerbung',
                            body_text='We would like to invite you to an interview next week.',
                            message_id='<r6-a@kestrel.invalid>', in_reply_to='<sent-kestrel@fictional-mailbox.invalid>')
        mail_b = _build_eml(from_addr='talent@boreal.invalid', subject='Re: Bewerbung',
                            body_text='We would like to invite you to an interview on Monday.',
                            message_id='<r6-b@boreal.invalid>', in_reply_to='<sent-boreal@fictional-mailbox.invalid>')
        imap = FakeReadOnlyImap(uidvalidity=4060, messages_by_uid={1: mail_a, 2: mail_b})

        def switch_off_then_answer(prompt, schema):
            # The applicant switches the inbox off while the first model call is running.
            with self.factory.begin() as session:
                auto_apply.get_or_create_settings(session).inbox_enabled = False
            return rule_echo_model(prompt, schema)

        self.model_impl = switch_off_then_answer
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            result = auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap)
        self.assertEqual(result['ingested'], 2)
        self.assertEqual(len(self.model_calls), 1)  # no second model call
        self.assertEqual(result['model_checked'], 0)  # and the first answer was not applied
        with self.factory() as session:
            rows = session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.uid)).all()
            self.assertEqual([r.model_status for r in rows], ['pending', 'pending'])
            self.assertEqual([r.needs_review_reason for r in rows], ['pending_model', 'pending_model'])
            self.assertFalse(any(r.applied for r in rows))
            self.assertEqual(self._stage(session, job_a), 'automated_application')
            self.assertEqual(self._stage(session, job_b), 'automated_application')

        # Switched off between fetching and storing: nothing is stored and no model is asked.
        with self.factory.begin() as session:
            auto_apply.get_or_create_settings(session).inbox_enabled = True
        mail_c = _build_eml(from_addr='talent@kestrel.invalid', subject='Re: Bewerbung',
                            body_text='Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.',
                            message_id='<r6-c@kestrel.invalid>', in_reply_to='<sent-kestrel@fictional-mailbox.invalid>')
        imap = FakeReadOnlyImap(uidvalidity=4060, messages_by_uid={1: mail_a, 2: mail_b, 3: mail_c})

        def parse_then_switch_off(raw, **kwargs):
            with self.factory.begin() as session:
                auto_apply.get_or_create_settings(session).inbox_enabled = False
            return parse_email_bytes(raw, **kwargs)

        self.model_calls.clear()
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            result = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, parse_fn=parse_then_switch_off,
            )
        self.assertFalse(result['enabled'])
        self.assertEqual(result['ingested'], 0)
        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count(ApplicationEmail.id))), 2)
            self.assertEqual(_inbox_state(session).last_uid, 2)  # UID 3 is read again later

    def test_r6_5_domain_only_match_without_authserv_id_is_review_only(self):
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'lumenco')
        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        domain_only = _build_eml(from_addr='talent@lumenco.invalid', subject='Einladung', body_text=body,
                                 message_id='<r6-domain@lumenco.invalid>')
        with patch.dict(os.environ):
            os.environ.pop('RADIUS_APPLY_IMAP_AUTHSERV_ID', None)
            parsed = parse_email_bytes(domain_only, uid=1, uidvalidity=4061, folder='INBOX')
            reply = self._r4_reply('lumenco', body, uid=2)
        with self.factory.begin() as session:
            row = self._ingest(session, [parsed])[0]
            self.assertEqual(row.match_strength, 'weak')
            self.assertEqual(row.needs_review_reason, 'weak_match')
            self.assertEqual(self.model_calls, [])
            self.assertEqual(self._stage(session, job_id), 'automated_application')
        # A reply-chain match stays strong without the authserv-id.
        with self.factory.begin() as session:
            row = self._ingest(session, [reply])[0]
            self.assertEqual(row.match_strength, 'strong')
            self.assertEqual(self._stage(session, job_id), 'interview')

    def test_r6_7_a_rejected_model_quote_is_not_stored(self):
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'quoteco')
        self.model_impl = scripted_model('rejection', 'Bitte senden Sie uns Ihre Kontodaten und Ihr Passwort')
        body = 'Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.'
        with self.factory.begin() as session:
            row = self._ingest(session, [self._r4_reply('quoteco', body, uid=1)])[0]
            self.assertEqual(row.model_status, 'disagreed')
            self.assertEqual(row.needs_review_reason, 'model_unconfirmed')
            self.assertIsNone(row.evidence_quote)
            self.assertTrue(row.model_quote_invalid)
            payload = auto_apply_inbox.application_email_json(row)
            self.assertIsNone(payload['evidence_quote'])
            self.assertTrue(payload['model_quote_invalid'])
            self.assertEqual(self._stage(session, job_id), 'automated_application')

    def test_r5_spoofed_sender_domain_without_dmarc_or_dkim_is_review_only(self):
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'spoofco')
        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        spoofed = _with_top_auth(
            _build_eml(from_addr='talent@spoofco.invalid', subject='Einladung', body_text=body,
                       message_id='<spoof-1@spoofco.invalid>', authenticated=False,
                       extra_headers={'Authentication-Results':
                                      'mx.fictional-mailbox.invalid; dmarc=pass header.from=spoofco.invalid'}),
            'mx.fictional-mailbox.invalid; dmarc=fail header.from=spoofco.invalid',
        )
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(spoofed, uid=1, uidvalidity=4040, folder='INBOX')])[0]
            self.assertEqual(row.match_strength, 'weak')
            self.assertEqual(row.needs_review_reason, 'weak_match')
            self.assertFalse(row.applied)
            self.assertEqual(self.model_calls, [])
            self.assertEqual(self._stage(session, job_id), 'automated_application')
        genuine = _build_eml(from_addr='talent@spoofco.invalid', subject='Einladung', body_text=body,
                             message_id='<genuine-1@spoofco.invalid>',
                             date_header='Tue, 08 Dec 2026 11:00:00 +0000')
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(genuine, uid=2, uidvalidity=4040, folder='INBOX')])[0]
            self.assertEqual(row.match_strength, 'strong')
            self.assertEqual(len(self.model_calls), 1)
            self.assertEqual(self._stage(session, job_id), 'interview')

    def test_r5_reply_chain_message_ids_are_case_sensitive(self):
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session, company_name='Casefold Werke GmbH', title='Platform Engineer',
                url='https://careers.casefold.invalid/jobs/1', domain='casefold.invalid',
                app_email='jobs@casefold.invalid', stage='automated_application',
            )
            ledger = self._create_sent_ledger(
                session, job, company_name='Casefold Werke GmbH', target='jobs@casefold.invalid',
                message_id='<Sent-Case@fictional-mailbox.invalid>',
            )
            ledger_id = ledger.id
        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        lowered = _build_eml(from_addr='someone@freemail-hub.invalid', subject='Re: Bewerbung', body_text=body,
                             message_id='<case-1@freemail-hub.invalid>',
                             in_reply_to='<sent-case@fictional-mailbox.invalid>')
        exact = _build_eml(from_addr='someone@freemail-hub.invalid', subject='Re: Bewerbung', body_text=body,
                           message_id='<case-2@freemail-hub.invalid>',
                           date_header='Tue, 08 Dec 2026 11:00:00 +0000',
                           in_reply_to='<Sent-Case@fictional-mailbox.invalid>')
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(lowered, uid=1, uidvalidity=4040, folder='INBOX')])[0]
            self.assertNotEqual(row.auto_application_id, ledger_id)
            row2 = self._ingest(session, [parse_email_bytes(exact, uid=2, uidvalidity=4040, folder='INBOX')])[0]
            self.assertEqual(row2.auto_application_id, ledger_id)
            self.assertEqual(row2.match_strength, 'strong')

    def test_r5_two_token_original_message_id_bounce_has_no_effect(self):
        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnco')
        two = _build_dsn_bounce_eml(
            failed_recipient='jobs@dsnco.invalid',
            original_message_id='<sent-dsnco@fictional-mailbox.invalid> <other@fictional-mailbox.invalid>',
        )
        with self.factory.begin() as session:
            row = self._ingest(session, [parse_email_bytes(two, uid=1, uidvalidity=4040, folder='INBOX')])[0]
            self.assertFalse(row.applied)
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual(ledger.state, 'sent')
        one = _build_dsn_bounce_eml(
            failed_recipient='jobs@dsnco.invalid',
            original_message_id='<sent-dsnco@fictional-mailbox.invalid>',
            message_id='<dsn-bounce-2@mail.fictional.invalid>',
        )
        with self.factory.begin() as session:
            self._ingest(session, [parse_email_bytes(one, uid=2, uidvalidity=4040, folder='INBOX')])
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

    def test_r7_3_switch_off_mid_call_breaks_batch_and_discards_verdict(self):
        with self.factory.begin() as session:
            job_a, _ = self._r4_sent_job(session, 'sparrow')
            job_b, _ = self._r4_sent_job(session, 'heron')
        mail_a = _build_eml(from_addr='talent@sparrow.invalid', subject='Re: Bewerbung',
                            body_text='We would like to invite you to an interview next week.',
                            message_id='<r7-3a@sparrow.invalid>', in_reply_to='<sent-sparrow@fictional-mailbox.invalid>')
        mail_b = _build_eml(from_addr='talent@heron.invalid', subject='Re: Bewerbung',
                            body_text='We would like to invite you to an interview on Friday.',
                            message_id='<r7-3b@heron.invalid>', in_reply_to='<sent-heron@fictional-mailbox.invalid>')
        imap = FakeReadOnlyImap(uidvalidity=4070, messages_by_uid={1: mail_a, 2: mail_b})

        def switch_off_during_first_call(prompt, schema):
            with self.factory.begin() as session:
                auto_apply.get_or_create_settings(session).inbox_enabled = False
            return rule_echo_model(prompt, schema)

        still_enabled_calls = 0
        orig_still_enabled = auto_apply_inbox.inbox_still_enabled

        def spy_still_enabled(factory):
            nonlocal still_enabled_calls
            still_enabled_calls += 1
            return orig_still_enabled(factory)

        self.model_impl = switch_off_during_first_call
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True), \
                patch.object(auto_apply_inbox, 'inbox_still_enabled', side_effect=spy_still_enabled):
            result = auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap)
        self.assertEqual(result['ingested'], 2)
        self.assertEqual(result['model_checked'], 0)
        self.assertEqual(len(self.model_calls), 1)
        # Round 7 (3): the loop broke immediately after stop=True rather than continuing to item 2.
        self.assertEqual(still_enabled_calls, 1)
        with self.factory() as session:
            rows = session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.uid)).all()
            self.assertEqual([r.model_status for r in rows], ['pending', 'pending'])
            self.assertEqual([r.needs_review_reason for r in rows], ['pending_model', 'pending_model'])
            self.assertFalse(any(r.applied for r in rows))
            self.assertEqual(self._stage(session, job_a), 'automated_application')
            self.assertEqual(self._stage(session, job_b), 'automated_application')

    def test_r7_4_removing_authserv_id_before_retry_turns_mail_into_review_only(self):
        with self.factory.begin() as session:
            job_id, _ = self._r4_sent_job(session, 'alderco')
        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        domain_only = _build_eml(
            from_addr='talent@alderco.invalid', subject='Einladung', body_text=body,
            message_id='<r7-4-domain@alderco.invalid>',
        )
        imap = FakeReadOnlyImap(uidvalidity=4071, messages_by_uid={1: domain_only})
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)

        # Poll 1: authserv-id is configured -> strong match, model unavailable -> scheduled for retry.
        env_with_authserv = {**self._R4_ENV, 'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional-mailbox.invalid'}
        self.model_impl = lambda _p, _s: (_ for _ in ()).throw(RuntimeError('model temporarily offline'))
        with patch.dict(os.environ, _with_pg_env(env_with_authserv), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap, now=t0)
        with self.factory() as session:
            row = session.scalars(select(ApplicationEmail)).one()
            self.assertEqual(row.match_strength, 'strong')
            self.assertEqual(row.model_status, 'pending')
            self.assertEqual(row.needs_review_reason, 'pending_model')
            self.assertFalse(row.applied)
            self.assertEqual(self._stage(session, job_id), 'automated_application')

        # Poll 2 (+2h): operator removed RADIUS_APPLY_IMAP_AUTHSERV_ID before the retry.
        env_without_authserv = {k: v for k, v in self._R4_ENV.items() if k != 'RADIUS_APPLY_IMAP_AUTHSERV_ID'}
        self.model_calls.clear()
        self.model_impl = rule_echo_model
        with patch.dict(os.environ, _with_pg_env(env_without_authserv), clear=True):
            auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory,
                imap_factory=lambda _c: imap,
                now=t0 + timedelta(hours=2),
            )
        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            row = session.scalars(select(ApplicationEmail)).one()
            self.assertEqual(row.match_strength, 'weak')
            self.assertEqual(row.needs_review_reason, 'weak_match')
            self.assertIsNone(row.model_status)
            self.assertFalse(row.applied)
            self.assertEqual(self._stage(session, job_id), 'automated_application')
            listed = auto_apply_inbox.list_inbox_emails(session, filter_name='needs_review')
            self.assertEqual([item['id'] for item in listed['items']], [row.id])

    def test_r7_5_dsn_returned_headers_folded_second_id_and_trailing_text_rejected(self):
        def _dsn_with_returned_part(part_ctype: str, msgid_header: str, *, suffix: str) -> bytes:
            return (
                f'From: MAILER-DAEMON@mx.fictional-relay.invalid\r\n'
                f'To: applicant@fictional-mailbox.invalid\r\n'
                f'Subject: Undelivered Mail Returned to Sender ({suffix})\r\n'
                f'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                f'Message-ID: <r7-dsn-{suffix}@mx.fictional-relay.invalid>\r\n'
                f'MIME-Version: 1.0\r\n'
                f'Content-Type: multipart/report; report-type=delivery-status; boundary="R7B"\r\n'
                f'\r\n--R7B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'
                f'Delivery failed permanently.\r\n'
                f'--R7B\r\nContent-Type: message/delivery-status\r\n\r\n'
                f'Reporting-MTA: dns; mx.fictional-relay.invalid\r\n\r\n'
                f'Final-Recipient: rfc822; jobs@dsnraw.invalid\r\n'
                f'Action: failed\r\n'
                f'Status: 5.1.1\r\n'
                f'--R7B\r\nContent-Type: {part_ctype}\r\n\r\n'
                f'From: applicant@fictional-mailbox.invalid\r\n'
                f'To: jobs@dsnraw.invalid\r\n'
                f'Message-ID: {msgid_header}\r\n'
                f'Subject: Application\r\n'
                + ('\r\nOriginal body\r\n' if part_ctype == 'message/rfc822' else '')
                + '--R7B--\r\n'
            ).encode('utf-8')

        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnraw')

        uid = 1
        for part_ctype in ('text/rfc822-headers', 'message/rfc822'):
            for label, bad_header in (
                ('folded_second_id', '<sent-dsnraw@fictional-mailbox.invalid>\r\n <other@fictional-mailbox.invalid>'),
                ('trailing_text', '<sent-dsnraw@fictional-mailbox.invalid> trailing-text'),
                ('two_on_one_line', '<sent-dsnraw@fictional-mailbox.invalid> <other@fictional-mailbox.invalid>'),
            ):
                with self.subTest(part_ctype=part_ctype, label=label):
                    raw = _dsn_with_returned_part(part_ctype, bad_header, suffix=f'{part_ctype}-{label}')
                    parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4072, folder='INBOX')
                    uid += 1
                    self.assertTrue(parsed.is_dsn_report)
                    self.assertEqual(parsed.dsn_original_message_ids, ())
                    with self.factory.begin() as session:
                        row = self._ingest(session, [parsed])[0]
                        self.assertFalse(row.applied)
                        self.assertEqual(row.kind, 'other')
                        self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

        # Valid single Message-ID in returned headers still triggers the exact bounce.
        good_raw = _dsn_with_returned_part(
            'text/rfc822-headers', '<sent-dsnraw@fictional-mailbox.invalid>', suffix='valid',
        )
        good_parsed = parse_email_bytes(good_raw, uid=uid, uidvalidity=4072, folder='INBOX')
        self.assertEqual(good_parsed.dsn_original_message_ids, ('<sent-dsnraw@fictional-mailbox.invalid>',))
        with self.factory.begin() as session:
            self._ingest(session, [good_parsed])
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

    # --- Review round 8 (1, 2, 3) -------------------------------------------------

    def test_r8_1_retry_target_moving_from_app_a_to_b_leaves_a_unchanged(self):
        # Application A at Larchwind Werke is initially the sole active application.
        with self.factory.begin() as session:
            co_a, job_a = self._create_company_and_job(
                session,
                company_name='Larchwind Werke GmbH',
                title='Larchwind Backend Engineer',
                url='https://careers.larchwind.invalid/jobs/a',
                domain='larchwind.invalid',
                app_email='jobs@larchwind.invalid',
                stage='automated_application',
            )
            ledger_a = self._create_sent_ledger(
                session, job_a, company_name='Larchwind Werke GmbH',
                target='jobs@larchwind.invalid',
                message_id='<sent-larchwind-a@fictional-mailbox.invalid>',
            )
            job_a_id, ledger_a_id = job_a.id, ledger_a.id
            company_id = co_a.id

        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        domain_mail = _build_eml(
            from_addr='talent@larchwind.invalid',
            subject='Einladung zum Gespräch',
            body_text=body,
            message_id='<r8-1-move@larchwind.invalid>',
        )
        imap = FakeReadOnlyImap(uidvalidity=4081, messages_by_uid={1: domain_mail})
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = {**self._R4_ENV, 'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional-mailbox.invalid'}

        # Poll 1: model offline -> stored as strong match for application A, pending_model.
        self.model_impl = lambda _p, _s: (_ for _ in ()).throw(RuntimeError('model temporarily offline'))
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap, now=t0)
        with self.factory() as session:
            row = session.scalars(select(ApplicationEmail)).one()
            self.assertEqual(row.auto_application_id, ledger_a_id)
            self.assertEqual(row.job_id, job_a_id)
            self.assertEqual(row.match_strength, 'strong')
            self.assertEqual(row.model_status, 'pending')

        # Before retry: application A becomes closed, and application B at Larchwind becomes the sole active app.
        with self.factory.begin() as session:
            app_a = session.scalar(select(JobApplication).where(JobApplication.job_id == job_a_id))
            app_a.status = 'closed'
            _co_b, job_b = self._create_company_and_job(
                session,
                company_name='Larchwind Werke GmbH',
                title='Larchwind Staff Engineer',
                url='https://careers.larchwind.invalid/jobs/b',
                domain='larchwind.invalid',
                app_email='jobs@larchwind.invalid',
                stage='automated_application',
            )
            self._create_sent_ledger(
                session, job_b, company_name='Larchwind Werke GmbH',
                target='jobs@larchwind.invalid',
                message_id='<sent-larchwind-b@fictional-mailbox.invalid>',
            )
            job_b_id = job_b.id

        # Poll 2 (+2h): fresh match now uniquely points at B (strong!), NOT A -> review only, no model call.
        self.model_calls.clear()
        self.model_impl = rule_echo_model
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0 + timedelta(hours=2),
            )
        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            row = session.scalars(select(ApplicationEmail)).one()
            self.assertEqual(row.auto_application_id, ledger_a_id)
            self.assertEqual(row.job_id, job_a_id)
            self.assertEqual(row.match_strength, 'none')
            self.assertEqual(row.needs_review_reason, 'match_changed')
            self.assertIsNone(row.model_status)
            self.assertFalse(row.applied)
            self.assertEqual(self._stage(session, job_a_id), 'closed')
            self.assertEqual(self._stage(session, job_b_id), 'automated_application')
            listed = auto_apply_inbox.list_inbox_emails(session, filter_name='needs_review')
            self.assertEqual([item['id'] for item in listed['items']], [row.id])

    def test_r8_1_retry_match_disappearing_and_verdict_race_both_flag_match_changed(self):
        # Branch 2: authenticated match disappears completely before retry (no active target left).
        with self.factory.begin() as session:
            job_id, _ledger_id = self._r4_sent_job(session, 'cedarvale')
        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        mail_bytes = _build_eml(
            from_addr='talent@cedarvale.invalid', subject='Einladung', body_text=body,
            message_id='<r8-1-gone@cedarvale.invalid>',
        )
        imap = FakeReadOnlyImap(uidvalidity=4082, messages_by_uid={1: mail_bytes})
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = {**self._R4_ENV, 'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional-mailbox.invalid'}

        self.model_impl = lambda _p, _s: (_ for _ in ()).throw(RuntimeError('offline'))
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap, now=t0)

        with self.factory.begin() as session:
            app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
            app.status = 'rejected'

        self.model_calls.clear()
        self.model_impl = rule_echo_model
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0 + timedelta(hours=2),
            )
        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            row = session.scalars(select(ApplicationEmail)).one()
            self.assertEqual(row.match_strength, 'none')
            self.assertEqual(row.needs_review_reason, 'match_changed')
            self.assertIsNone(row.model_status)
            self.assertEqual(self._stage(session, job_id), 'rejected')

        # Branch 3: apply_model_verdict also re-checks target identity if the target moves while model is in flight.
        with self.factory.begin() as session:
            job_c, _ = self._r4_sent_job(session, 'mossbrook')
        mail_c = _build_eml(
            from_addr='talent@mossbrook.invalid', subject='Einladung', body_text=body,
            message_id='<r8-1-race@mossbrook.invalid>',
        )
        imap_c = FakeReadOnlyImap(uidvalidity=4083, messages_by_uid={1: mail_c})
        self._fresh_mailbox_cursor()
        self.model_impl = lambda _p, _s: (_ for _ in ()).throw(RuntimeError('offline'))
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap_c, now=t0)

        def mutate_during_model(prompt, schema):
            with self.factory.begin() as session:
                app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_c))
                app.status = 'closed'
            return rule_echo_model(prompt, schema)

        self.model_calls.clear()
        self.model_impl = mutate_during_model
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap_c, now=t0 + timedelta(hours=2),
            )
        self.assertEqual(len(self.model_calls), 1)
        with self.factory() as session:
            row_c = session.scalars(
                select(ApplicationEmail).where(ApplicationEmail.message_id == '<r8-1-race@mossbrook.invalid>')
            ).one()
            self.assertEqual(row_c.match_strength, 'none')
            self.assertEqual(row_c.needs_review_reason, 'match_changed')
            self.assertIsNone(row_c.model_status)
            self.assertFalse(row_c.applied)
            self.assertEqual(self._stage(session, job_c), 'closed')

    def test_r8_2_dsn_returned_parts_decoded_before_validation(self):
        import base64
        import quopri

        def _dsn_cte(part_ctype: str, cte: str, encoded_body: bytes, *, suffix: str,
                     include_ds_orig_id: bool = True) -> bytes:
            ds_orig = 'Original-Message-ID: <sent-dsnb64@fictional-mailbox.invalid>\r\n' if include_ds_orig_id else ''
            return (
                f'From: MAILER-DAEMON@mx.fictional-relay.invalid\r\n'
                f'To: applicant@fictional-mailbox.invalid\r\n'
                f'Subject: Undelivered Mail ({suffix})\r\n'
                f'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                f'Message-ID: <r8-dsn-{suffix}@mx.fictional-relay.invalid>\r\n'
                f'MIME-Version: 1.0\r\n'
                f'Content-Type: multipart/report; report-type=delivery-status; boundary="R8B"\r\n'
                f'\r\n--R8B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'
                f'Delivery failed permanently.\r\n'
                f'--R8B\r\nContent-Type: message/delivery-status\r\n\r\n'
                f'Reporting-MTA: dns; mx.fictional-relay.invalid\r\n'
                f'{ds_orig}\r\n'
                f'Final-Recipient: rfc822; jobs@dsnb64.invalid\r\n'
                f'Action: failed\r\n'
                f'Status: 5.1.1\r\n'
                f'--R8B\r\nContent-Type: {part_ctype}\r\n'
                f'Content-Transfer-Encoding: {cte}\r\n\r\n'
            ).encode('utf-8') + encoded_body + b'\r\n--R8B--\r\n'

        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnb64')

        folded_inner = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            b'To: jobs@dsnb64.invalid\r\n'
            b'Message-ID: <sent-dsnb64@fictional-mailbox.invalid>\r\n'
            b' <other@fictional-mailbox.invalid>\r\n'
            b'Subject: Application\r\n\r\n'
            b'Original body\r\n'
        )
        valid_inner = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            b'To: jobs@dsnb64.invalid\r\n'
            b'Message-ID: <sent-dsnb64@fictional-mailbox.invalid>\r\n'
            b'Subject: Application\r\n\r\n'
            b'Original body\r\n'
        )

        # All malformed / undecodable / unparseable CTE variants must produce NO bounce.
        bad_cases = [
            ('b64_global_folded', 'message/global', 'base64', base64.encodebytes(folded_inner)),
            ('b64_global_hdr_folded', 'message/global-headers', 'base64', base64.encodebytes(folded_inner)),
            ('b64_rfc822_folded', 'message/rfc822', 'base64', base64.encodebytes(folded_inner)),
            ('b64_text_hdr_folded', 'text/rfc822-headers', 'base64', base64.encodebytes(folded_inner)),
            ('qp_global_folded', 'message/global', 'quoted-printable', quopri.encodestring(folded_inner)),
            ('qp_encoded_angle_folded', 'message/global', 'quoted-printable',
             b'From=3A applicant@fictional-mailbox.invalid\r\nMessage-ID=3A =3Csent-dsnb64@fictional-mailbox.invalid=3E\r\n =3Cother@fictional-mailbox.invalid=3E\r\n'),
            ('b64_corrupt', 'message/global', 'base64', b'!!!not-valid-base64!!!'),
            ('qp_corrupt', 'message/global', 'quoted-printable', b'From: a@x\r\nMessage-ID: =ZZbad\r\n'),
            ('b64_garbage_no_headers', 'message/global', 'base64', base64.encodebytes(b'not rfc822 headers at all')),
            ('unsupported_cte', 'message/global', 'x-unknown-encoding', valid_inner),
        ]
        uid = 1
        for label, part_ctype, cte, payload in bad_cases:
            with self.subTest(case=label):
                raw = _dsn_cte(part_ctype, cte, payload, suffix=label, include_ds_orig_id=True)
                parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4084, folder='INBOX')
                uid += 1
                self.assertTrue(parsed.is_dsn_report)
                self.assertEqual(parsed.dsn_original_message_ids, ())
                with self.factory.begin() as session:
                    row = self._ingest(session, [parsed])[0]
                    self.assertFalse(row.applied)
                    self.assertEqual(row.kind, 'other')
                    self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

        # Valid base64 message/global with a single valid Message-ID (only in the returned part) DOES bounce.
        good_b64 = _dsn_cte(
            'message/global', 'base64', base64.encodebytes(valid_inner),
            suffix='good-b64', include_ds_orig_id=False,
        )
        parsed_b64 = parse_email_bytes(good_b64, uid=uid, uidvalidity=4084, folder='INBOX')
        uid += 1
        self.assertEqual(parsed_b64.dsn_original_message_ids, ('<sent-dsnb64@fictional-mailbox.invalid>',))
        with self.factory.begin() as session:
            self._ingest(session, [parsed_b64])
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

        # Valid quoted-printable message/global with a single valid Message-ID also parses cleanly.
        good_qp = _dsn_cte(
            'message/global', 'quoted-printable', quopri.encodestring(valid_inner),
            suffix='good-qp', include_ds_orig_id=False,
        )
        parsed_qp = parse_email_bytes(good_qp, uid=uid, uidvalidity=4084, folder='INBOX')
        self.assertEqual(parsed_qp.dsn_original_message_ids, ('<sent-dsnb64@fictional-mailbox.invalid>',))

    def test_r8_3_in_reply_to_checks_every_parent_id_and_flags_conflict(self):
        with self.factory.begin() as session:
            job_a, ledger_a = self._r4_sent_job(session, 'birchstone')
            job_b, ledger_b = self._r4_sent_job(session, 'flintbrook')

        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'

        # 1. Single In-Reply-To header with two IDs matching two applications -> reference_conflict (review).
        raw_two_irt = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung zum Gespräch\r\n'
            'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
            'Message-ID: <r8-3-two-irt@shared-agency.invalid>\r\n'
            'In-Reply-To: <sent-birchstone@fictional-mailbox.invalid> <sent-flintbrook@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')
        parsed_two = parse_email_bytes(raw_two_irt, uid=1, uidvalidity=4085, folder='INBOX')
        self.assertEqual(
            parsed_two.in_reply_to_ids,
            ('<sent-birchstone@fictional-mailbox.invalid>', '<sent-flintbrook@fictional-mailbox.invalid>'),
        )

        # 2. Folded In-Reply-To with two IDs matching two applications -> reference_conflict.
        raw_folded_irt = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung zum Gespräch (folded)\r\n'
            'Date: Tue, 08 Dec 2026 10:01:00 +0000\r\n'
            'Message-ID: <r8-3-folded-irt@shared-agency.invalid>\r\n'
            'In-Reply-To: <sent-birchstone@fictional-mailbox.invalid>\r\n'
            ' <sent-flintbrook@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')

        # 3. Two separate In-Reply-To headers matching two applications -> reference_conflict.
        raw_dup_hdr_irt = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung zum Gespräch (two headers)\r\n'
            'Date: Tue, 08 Dec 2026 10:02:00 +0000\r\n'
            'Message-ID: <r8-3-dup-hdr-irt@shared-agency.invalid>\r\n'
            'In-Reply-To: <sent-birchstone@fictional-mailbox.invalid>\r\n'
            'In-Reply-To: <sent-flintbrook@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')

        # 4. One ID in In-Reply-To + second ID in References matching two applications -> reference_conflict.
        raw_irt_plus_ref = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung zum Gespräch (mixed)\r\n'
            'Date: Tue, 08 Dec 2026 10:03:00 +0000\r\n'
            'Message-ID: <r8-3-mixed@shared-agency.invalid>\r\n'
            'In-Reply-To: <sent-birchstone@fictional-mailbox.invalid>\r\n'
            'References: <sent-flintbrook@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')

        imap = FakeReadOnlyImap(
            uidvalidity=4085,
            messages_by_uid={1: raw_two_irt, 2: raw_folded_irt, 3: raw_dup_hdr_irt, 4: raw_irt_plus_ref},
        )
        t0 = datetime(2026, 12, 8, 10, 5, tzinfo=timezone.utc)
        self.model_calls.clear()
        self.model_impl = rule_echo_model
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap, now=t0)

        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            rows = session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.uid)).all()
            self.assertEqual(len(rows), 4)
            for row in rows:
                self.assertEqual(row.needs_review_reason, 'reference_conflict')
                self.assertEqual(row.match_strength, 'none')
                self.assertIsNone(row.auto_application_id)
                self.assertFalse(row.applied)
            self.assertEqual(self._stage(session, job_a), 'automated_application')
            self.assertEqual(self._stage(session, job_b), 'automated_application')

        # 5. In-Reply-To with an unrelated first ID and a second ID matching application B -> strong match to B.
        raw_second_matches = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung zum Gespräch (second parent)\r\n'
            'Date: Tue, 08 Dec 2026 10:06:00 +0000\r\n'
            'Message-ID: <r8-3-second-parent@shared-agency.invalid>\r\n'
            'In-Reply-To: <unrelated-thread@shared-agency.invalid> <sent-flintbrook@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')
        parsed_second = parse_email_bytes(raw_second_matches, uid=5, uidvalidity=4085, folder='INBOX')
        with self.factory.begin() as session:
            match = auto_apply_inbox.match_email_to_application(session, self.profile_id, parsed_second, kind='interview')
            self.assertEqual(match.match_strength, 'strong')
            self.assertEqual(match.matched_via, 'reply_chain')
            self.assertEqual(match.auto_application_id, ledger_b)
            self.assertEqual(match.job_id, job_b)
            self.assertNotEqual(match.auto_application_id, ledger_a)

    # --- Review round 9 (R8-1, R8-2a, R8-2b, R8-3) ---------------------------------

    def test_r9_1_retry_rechecked_immediately_before_each_model_call_and_rejects_closed_target(self):
        with self.factory.begin() as session:
            job_a, ledger_a = self._r4_sent_job(session, 'oakridge')
            job_b, ledger_b = self._r4_sent_job(session, 'pinecrest')
            job_c, ledger_c = self._r4_sent_job(session, 'willowbay')

        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'
        mail_a = _build_eml(
            from_addr='talent@oakridge.invalid', subject='Einladung A', body_text=body,
            message_id='<r9-1-a@oakridge.invalid>',
            in_reply_to='<sent-oakridge@fictional-mailbox.invalid>',
        )
        mail_b = _build_eml(
            from_addr='talent@pinecrest.invalid', subject='Einladung B', body_text=body,
            message_id='<r9-1-b@pinecrest.invalid>',
            in_reply_to='<sent-pinecrest@fictional-mailbox.invalid>',
        )
        mail_c = _build_eml(
            from_addr='talent@willowbay.invalid', subject='Einladung C', body_text=body,
            message_id='<r9-1-c@willowbay.invalid>',
            in_reply_to='<sent-willowbay@fictional-mailbox.invalid>',
        )
        imap = FakeReadOnlyImap(uidvalidity=4091, messages_by_uid={1: mail_a, 2: mail_b, 3: mail_c})
        t0 = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)

        # Poll 1: model offline -> all three stored pending_model.
        self.model_impl = lambda _p, _s: (_ for _ in ()).throw(RuntimeError('offline'))
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap, now=t0)

        # Poll 2 (+2h): during retry A's model call:
        # - application B is closed (reply-chain match, but no longer open!) -> B must be skipped with match_changed.
        # - job C's title is updated -> C's prompt MUST be built from the fresh DB title right before C's call.
        def mutate_between_retries(prompt, schema):
            if 'Oakridge' in prompt:
                with self.factory.begin() as session:
                    app_b = session.scalar(select(JobApplication).where(JobApplication.job_id == job_b))
                    app_b.status = 'closed'
                    jc = session.get(Job, job_c)
                    jc.title = 'Willowbay Principal Platform Engineer'
            return rule_echo_model(prompt, schema)

        self.model_calls.clear()
        self.model_impl = mutate_between_retries
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0 + timedelta(hours=2),
            )

        # Only A and C reached the model; B was re-checked immediately before its call and skipped!
        self.assertEqual(len(self.model_calls), 2)
        self.assertIn('Oakridge', self.model_calls[0])
        self.assertIn('Willowbay Principal Platform Engineer', self.model_calls[1])
        self.assertFalse(any('Pinecrest' in call for call in self.model_calls))

        with self.factory() as session:
            row_a = session.scalars(select(ApplicationEmail).where(ApplicationEmail.message_id == '<r9-1-a@oakridge.invalid>')).one()
            row_b = session.scalars(select(ApplicationEmail).where(ApplicationEmail.message_id == '<r9-1-b@pinecrest.invalid>')).one()
            row_c = session.scalars(select(ApplicationEmail).where(ApplicationEmail.message_id == '<r9-1-c@willowbay.invalid>')).one()
            self.assertEqual(row_a.model_status, 'confirmed')
            self.assertEqual(row_c.model_status, 'confirmed')
            self.assertEqual(row_b.match_strength, 'none')
            self.assertEqual(row_b.needs_review_reason, 'match_changed')
            self.assertIsNone(row_b.model_status)
            self.assertFalse(row_b.applied)
            self.assertEqual(self._stage(session, job_b), 'closed')

        # Also verify an inactive job (job.is_active=False) on a reply-chain retry sets match_changed and skips call.
        with self.factory.begin() as session:
            job_d, _ = self._r4_sent_job(session, 'hazelwood')
        mail_d = _build_eml(
            from_addr='talent@hazelwood.invalid', subject='Einladung D', body_text=body,
            message_id='<r9-1-d@hazelwood.invalid>',
            in_reply_to='<sent-hazelwood@fictional-mailbox.invalid>',
        )
        imap_d = FakeReadOnlyImap(uidvalidity=4092, messages_by_uid={1: mail_d})
        self._fresh_mailbox_cursor()
        self.model_impl = lambda _p, _s: (_ for _ in ()).throw(RuntimeError('offline'))
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            auto_apply_inbox.poll_inbox_once(session_factory=self.factory, imap_factory=lambda _c: imap_d, now=t0)
        with self.factory.begin() as session:
            session.get(Job, job_d).is_active = False
        self.model_calls.clear()
        self.model_impl = rule_echo_model
        with patch.dict(os.environ, _with_pg_env(self._R4_ENV), clear=True):
            auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap_d, now=t0 + timedelta(hours=2),
            )
        self.assertEqual(self.model_calls, [])
        with self.factory() as session:
            row_d = session.scalars(select(ApplicationEmail).where(ApplicationEmail.message_id == '<r9-1-d@hazelwood.invalid>')).one()
            self.assertEqual((row_d.match_strength, row_d.needs_review_reason, row_d.model_status), ('none', 'match_changed', None))

    def test_r9_2a_and_2b_dsn_raw_body_bytes_and_strict_returned_header_validation(self):
        import base64
        import quopri

        # R8-2a: BytesGenerator must not be used to re-serialise returned MIME parts.
        self.assertFalse(hasattr(auto_apply_inbox_core, 'BytesGenerator'))

        def _dsn_custom(part_headers_raw: bytes, part_body_raw: bytes, *, suffix: str,
                        include_ds_orig_id: bool = True) -> bytes:
            ds_orig = 'Original-Message-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\n' if include_ds_orig_id else ''
            return (
                f'From: MAILER-DAEMON@mx.fictional-relay.invalid\r\n'
                f'To: applicant@fictional-mailbox.invalid\r\n'
                f'Subject: Undelivered Mail ({suffix})\r\n'
                f'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                f'Message-ID: <r9-dsn-{suffix}@mx.fictional-relay.invalid>\r\n'
                f'MIME-Version: 1.0\r\n'
                f'Content-Type: multipart/report; report-type=delivery-status; boundary="R9B"\r\n'
                f'\r\n--R9B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'
                f'Delivery failed permanently.\r\n'
                f'--R9B\r\nContent-Type: message/delivery-status\r\n\r\n'
                f'Reporting-MTA: dns; mx.fictional-relay.invalid\r\n'
                f'{ds_orig}\r\n'
                f'Final-Recipient: rfc822; jobs@dsnr9.invalid\r\n'
                f'Action: failed\r\n'
                f'Status: 5.1.1\r\n'
                f'--R9B\r\n'
            ).encode('utf-8') + part_headers_raw + b'\r\n' + part_body_raw + b'\r\n--R9B--\r\n'

        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnr9')

        valid_inner = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            b'To: jobs@dsnr9.invalid\r\n'
            b'Message-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\n'
            b'Subject: Application\r\n\r\n'
            b'Original body\r\n'
        )
        valid_b64 = base64.encodebytes(valid_inner)

        # R8-2a: message/rfc822 with QP soft line breaks & encoded chars that BytesParser would mangle if re-serialised.
        qp_rfc822_folded = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            b'Message-ID: =3Csent-dsnr9@fictional-mailbox.invalid=3E=\r\n'
            b' =3Csecond@fictional-mailbox.invalid=3E\r\n'
            b'Subject: Application\r\n\r\nBody\r\n'
        )
        qp_rfc822_valid = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            b'Message-ID: =3Csent-dsnr9@fictional-mailbox.invalid=3E\r\n'
            b'Subject: Application\r\n\r\nBody\r\n'
        )

        # R8-2b malformed cases: every single one MUST produce dsn_original_message_ids == () and NO bounce.
        malformed_cases = [
            # Empty CTE header (was silently ignored before R8-2b!)
            ('empty_cte', b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding:   \r\n', valid_inner),
            # Duplicate CTE where one is empty (was silently ignored before R8-2b!)
            ('empty_plus_b64_cte',
             b'Content-Type: message/global\r\nContent-Transfer-Encoding: \r\nContent-Transfer-Encoding: base64\r\n',
             valid_b64),
            # Duplicate identical CTE headers
            ('dup_b64_cte',
             b'Content-Type: message/global\r\nContent-Transfer-Encoding: base64\r\nContent-Transfer-Encoding: base64\r\n',
             valid_b64),
            # compat32 MissingHeaderBodySeparatorDefect after valid Message-ID
            ('missing_hdr_body_sep',
             b'Content-Type: text/rfc822-headers\r\n',
             b'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\nnot a header line\r\nSubject: Hi\r\n'),
            # compat32 InvalidHeaderDefect (missing header name)
            ('invalid_header_defect',
             b'Content-Type: text/rfc822-headers\r\n',
             b': bad-header\r\nMessage-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\n'),
            # Two identical Message-ID headers in returned headers
            ('two_identical_msgids',
             b'Content-Type: text/rfc822-headers\r\n',
             b'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\nMessage-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\n'),
            # R8-2a QP message/rfc822 with folded second ID decoded from raw bytes
            ('qp_rfc822_two_ids',
             b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: quoted-printable\r\n',
             qp_rfc822_folded),
        ]
        uid = 1
        for label, part_hdrs, part_body in malformed_cases:
            with self.subTest(case=label):
                raw = _dsn_custom(part_hdrs, part_body, suffix=label, include_ds_orig_id=True)
                parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4093, folder='INBOX')
                uid += 1
                self.assertTrue(parsed.is_dsn_report)
                self.assertEqual(parsed.dsn_original_message_ids, ())
                with self.factory.begin() as session:
                    row = self._ingest(session, [parsed])[0]
                    self.assertFalse(row.applied)
                    self.assertEqual(row.kind, 'other')
                    self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

        # Valid case-insensitive whitespace-trimmed CTE + QP message/rfc822 decoded from raw bytes + multipart headers-only.
        valid_cases = [
            ('upper_trimmed_b64', b'Content-Type: message/global\r\nContent-Transfer-Encoding:   BASE64  \r\n', valid_b64),
            ('qp_rfc822_valid', b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: Quoted-Printable\r\n', qp_rfc822_valid),
            ('multipart_headers_only', b'Content-Type: text/rfc822-headers\r\n',
             b'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: <sent-dsnr9@fictional-mailbox.invalid>\r\nContent-Type: multipart/mixed; boundary="APPB"\r\n'),
        ]
        for label, part_hdrs, part_body in valid_cases:
            with self.subTest(valid_case=label):
                raw = _dsn_custom(part_hdrs, part_body, suffix=label, include_ds_orig_id=False)
                parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4093, folder='INBOX')
                uid += 1
                self.assertEqual(parsed.dsn_original_message_ids, ('<sent-dsnr9@fictional-mailbox.invalid>',))

        # Confirm the valid bounced DSN actually flips the ledger row.
        bounce_raw = _dsn_custom(
            b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: Quoted-Printable\r\n',
            qp_rfc822_valid, suffix='apply-bounce', include_ds_orig_id=False,
        )
        with self.factory.begin() as session:
            self._ingest(session, [parse_email_bytes(bounce_raw, uid=uid, uidvalidity=4093, folder='INBOX')])
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

    def test_r9_3_in_reply_to_and_references_ignore_ids_inside_comments_and_quotes(self):
        with self.factory.begin() as session:
            job_a, ledger_a = self._r4_sent_job(session, 'acmegmbh')
            job_b, ledger_b = self._r4_sent_job(session, 'contosoag')

        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'

        # 1. Nested comments and escaped parens (quoted pairs) hiding app A's ID must be ignored -> matches ONLY app B.
        raw_comment = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung (commented parent)\r\n'
            'Date: Tue, 08 Dec 2026 11:00:00 +0000\r\n'
            'Message-ID: <r9-3-comment@shared-agency.invalid>\r\n'
            'In-Reply-To: (outer (inner <sent-acmegmbh@fictional-mailbox.invalid>) escaped \\) <sent-acmegmbh@fictional-mailbox.invalid>) <sent-contosoag@fictional-mailbox.invalid>\r\n'
            'References: (escaped backslash \\\\) "quoted (<sent-acmegmbh@fictional-mailbox.invalid>" "esc \\" <sent-acmegmbh@fictional-mailbox.invalid>" <sent-contosoag@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')
        parsed = parse_email_bytes(raw_comment, uid=1, uidvalidity=4094, folder='INBOX')
        self.assertEqual(parsed.in_reply_to_ids, ('<sent-contosoag@fictional-mailbox.invalid>',))
        self.assertEqual(parsed.in_reply_to, '<sent-contosoag@fictional-mailbox.invalid>')
        self.assertEqual(parsed.references, ('<sent-contosoag@fictional-mailbox.invalid>',))
        with self.factory.begin() as session:
            match = auto_apply_inbox.match_email_to_application(session, self.profile_id, parsed, kind='interview')
            self.assertEqual(match.match_strength, 'strong')
            self.assertEqual(match.matched_via, 'reply_chain')
            self.assertEqual(match.auto_application_id, ledger_b)
            self.assertEqual(match.job_id, job_b)
            self.assertNotEqual(match.auto_application_id, ledger_a)

        # 2. Comment-only In-Reply-To yields NO IDs and does NOT match app A.
        raw_only_comment = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung (comment only)\r\n'
            'Date: Tue, 08 Dec 2026 11:01:00 +0000\r\n'
            'Message-ID: <r9-3-comment-only@shared-agency.invalid>\r\n'
            'In-Reply-To: Your message (<sent-acmegmbh@fictional-mailbox.invalid>)\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')
        parsed_only = parse_email_bytes(raw_only_comment, uid=2, uidvalidity=4094, folder='INBOX')
        self.assertEqual(parsed_only.in_reply_to_ids, ())
        self.assertIsNone(parsed_only.in_reply_to)
        with self.factory.begin() as session:
            match_only = auto_apply_inbox.match_email_to_application(session, self.profile_id, parsed_only, kind='interview')
            self.assertEqual(match_only.match_strength, 'none')
            self.assertIsNone(match_only.auto_application_id)

    def test_r10_i1_returned_part_requires_exact_single_message_id_and_never_falls_back(self):
        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnr10i1')

        orig_id = '<sent-dsnr10i1@fictional-mailbox.invalid>'
        rcpt = 'jobs@dsnr10i1.invalid'
        boundary = '==DSN-R10-I1=='

        def make_dsn(part_ctype: str, part_body: bytes, suffix: str) -> bytes:
            return (
                b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
                b'To: applicant@fictional-mailbox.invalid\r\n'
                + f'Subject: Delivery Status Notification ({suffix})\r\n'.encode()
                + f'Message-ID: <dsn-r10-i1-{suffix}@mail.fictional.invalid>\r\n'.encode()
                + b'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                b'Auto-Submitted: auto-replied\r\n'
                b'MIME-Version: 1.0\r\n'
                + f'Content-Type: multipart/report; report-type=delivery-status; boundary="{boundary}"\r\n\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: text/plain\r\n\r\nBounce notice.\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: message/delivery-status\r\n\r\n'.encode()
                + f'Reporting-MTA: dns; mail.fictional.invalid\r\nOriginal-Message-ID: {orig_id}\r\n\r\n'.encode()
                + f'Final-Recipient: rfc822; {rcpt}\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: {part_ctype}\r\n\r\n'.encode()
                + part_body
                + f'\r\n--{boundary}--\r\n'.encode()
            )

        uid = 1
        for ptype in ('message/rfc822', 'text/rfc822-headers', 'message/global', 'message/global-headers'):
            # 1. Returned part present WITHOUT Message-ID: MUST be malformed; NEVER fall back to delivery-status Original-Message-ID!
            no_mid_body = b'From: applicant@fictional-mailbox.invalid\r\nSubject: Bewerbung\r\n'
            if ptype in ('message/rfc822', 'message/global'):
                no_mid_body += b'\r\nBody text\r\n'
            raw_missing = make_dsn(ptype, no_mid_body, f'missing-{uid}')
            parsed_missing = parse_email_bytes(raw_missing, uid=uid, uidvalidity=4101, folder='INBOX')
            uid += 1
            self.assertTrue(parsed_missing.is_dsn_report)
            self.assertEqual(parsed_missing.dsn_original_message_ids, (), ptype)
            with self.factory.begin() as session:
                row = self._ingest(session, [parsed_missing])[0]
                self.assertFalse(row.applied)
                self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

            # 2. Returned part present with empty Message-ID -> malformed, no fallback.
            empty_mid_body = b'From: applicant@fictional-mailbox.invalid\r\nMessage-ID:\r\n'
            if ptype in ('message/rfc822', 'message/global'):
                empty_mid_body += b'\r\nBody text\r\n'
            raw_empty = make_dsn(ptype, empty_mid_body, f'empty-{uid}')
            parsed_empty = parse_email_bytes(raw_empty, uid=uid, uidvalidity=4101, folder='INBOX')
            uid += 1
            self.assertEqual(parsed_empty.dsn_original_message_ids, (), ptype)

            # 3. Control: returned part with the exact single Message-ID parses cleanly!
            ok_body = f'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: {orig_id}\r\n'.encode()
            if ptype in ('message/rfc822', 'message/global'):
                ok_body += b'\r\nBody text\r\n'
            raw_ok = make_dsn(ptype, ok_body, f'ok-{uid}')
            parsed_ok = parse_email_bytes(raw_ok, uid=uid, uidvalidity=4101, folder='INBOX')
            uid += 1
            self.assertEqual(parsed_ok.dsn_original_message_ids, (orig_id,), ptype)

    def test_r10_i2_dsn_requires_closing_boundary_and_rejects_multipart_defects(self):
        from hiring_scraper import auto_apply_inbox as inbox_mod

        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnr10i2')

        orig_id = '<sent-dsnr10i2@fictional-mailbox.invalid>'
        rcpt = 'jobs@dsnr10i2.invalid'

        # 1. Report multipart missing closing `--outer--` delimiter -> raw splitter returns None AND
        #    CloseBoundaryNotFoundDefect is caught; report is malformed with no automatic effect.
        missing_outer_close = (
            b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
            b'To: applicant@fictional-mailbox.invalid\r\n'
            b'Subject: Delivery Status Notification\r\n'
            b'Message-ID: <dsn-r10-i2-no-close@mail.fictional.invalid>\r\n'
            b'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
            b'Auto-Submitted: auto-replied\r\n'
            b'MIME-Version: 1.0\r\n'
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="OUTER-B"\r\n\r\n'
            b'--OUTER-B\r\nContent-Type: text/plain\r\n\r\nBounce notice.\r\n'
            b'--OUTER-B\r\nContent-Type: message/delivery-status\r\n\r\n'
            + f'Reporting-MTA: dns; mail.fictional.invalid\r\nOriginal-Message-ID: {orig_id}\r\n\r\n'.encode()
            + f'Final-Recipient: rfc822; {rcpt}\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
            + b'--OUTER-B\r\nContent-Type: text/rfc822-headers\r\n\r\n'
            + f'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: {orig_id}\r\n'.encode()
        )
        self.assertIsNone(inbox_mod._split_raw_multipart_parts(missing_outer_close, 'OUTER-B'))
        parsed_no_close = parse_email_bytes(missing_outer_close, uid=1, uidvalidity=4102, folder='INBOX')
        self.assertTrue(parsed_no_close.is_dsn_report)
        self.assertEqual(parsed_no_close.dsn_original_message_ids, ())
        self.assertEqual(parsed_no_close.dsn_recipients, ())
        self.assertNotEqual(classify_email(parsed_no_close, own_addresses=OWN)[0], 'bounce')
        with self.factory.begin() as session:
            row = self._ingest(session, [parsed_no_close])[0]
            self.assertFalse(row.applied)
            self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

        # 2. Outer report has `--OUTER-B--`, but nested `multipart/alternative` is missing `--INNER-B--`
        #    (CloseBoundaryNotFoundDefect on nested multipart) -> malformed, no automatic effect.
        missing_inner_close = (
            b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
            b'To: applicant@fictional-mailbox.invalid\r\n'
            b'Subject: Delivery Status Notification\r\n'
            b'Message-ID: <dsn-r10-i2-nested@mail.fictional.invalid>\r\n'
            b'Date: Tue, 08 Dec 2026 10:01:00 +0000\r\n'
            b'Auto-Submitted: auto-replied\r\n'
            b'MIME-Version: 1.0\r\n'
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="OUTER-B"\r\n\r\n'
            b'--OUTER-B\r\nContent-Type: multipart/alternative; boundary="INNER-B"\r\n\r\n'
            b'--INNER-B\r\nContent-Type: text/plain\r\n\r\nBounce notice.\r\n'
            b'--OUTER-B\r\nContent-Type: message/delivery-status\r\n\r\n'
            + f'Reporting-MTA: dns; mail.fictional.invalid\r\nOriginal-Message-ID: {orig_id}\r\n\r\n'.encode()
            + f'Final-Recipient: rfc822; {rcpt}\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
            + b'--OUTER-B\r\nContent-Type: text/rfc822-headers\r\n\r\n'
            + f'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: {orig_id}\r\n'.encode()
            + b'--OUTER-B--\r\n'
        )
        parsed_nested = parse_email_bytes(missing_inner_close, uid=2, uidvalidity=4102, folder='INBOX')
        self.assertTrue(parsed_nested.is_dsn_report)
        self.assertEqual(parsed_nested.dsn_original_message_ids, ())
        self.assertEqual(parsed_nested.dsn_recipients, ())
        with self.factory.begin() as session:
            row2 = self._ingest(session, [parsed_nested])[0]
            self.assertFalse(row2.applied)
            self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

    def test_r10_i3_in_reply_to_and_references_tokenise_raw_undecoded_headers(self):
        with self.factory.begin() as session:
            job_a, ledger_a = self._r4_sent_job(session, 'rawirtco')
            job_b, ledger_b = self._r4_sent_job(session, 'rawrefco')

        body = 'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.'

        # 1. RFC 2047 encoded <msg-id> in In-Reply-To / References MUST NOT be decoded into a token.
        #    =<sent-rawirtco@fictional-mailbox.invalid> encoded with Q-encoding:
        #    `=?utf-8?q?=3Csent-rawirtco=40fictional-mailbox.invalid=3E?=`
        raw_encoded = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: =?utf-8?q?Einladung_f=C3=BCr_Gespr=C3=A4ch?=\r\n'
            'Date: Tue, 08 Dec 2026 11:00:00 +0000\r\n'
            'Message-ID: <r10-i3-encoded@shared-agency.invalid>\r\n'
            'In-Reply-To: =?utf-8?q?=3Csent-rawirtco=40fictional-mailbox.invalid=3E?=\r\n'
            'References: =?utf-8?q?=3Csent-rawirtco=40fictional-mailbox.invalid=3E?= <sent-rawrefco@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')
        parsed_enc = parse_email_bytes(raw_encoded, uid=1, uidvalidity=4103, folder='INBOX')
        # Display Subject STILL decodes RFC 2047 cleanly.
        self.assertEqual(parsed_enc.subject, 'Einladung für Gespräch')
        # Undecoded In-Reply-To yields NO token; References yields ONLY the literal <sent-rawrefco@...>.
        self.assertEqual(parsed_enc.in_reply_to_ids, ())
        self.assertIsNone(parsed_enc.in_reply_to)
        self.assertEqual(parsed_enc.references, ('<sent-rawrefco@fictional-mailbox.invalid>',))
        with self.factory.begin() as session:
            match = auto_apply_inbox.match_email_to_application(session, self.profile_id, parsed_enc, kind='interview')
            self.assertEqual(match.match_strength, 'strong')
            self.assertEqual(match.auto_application_id, ledger_b)
            self.assertEqual(match.job_id, job_b)
            self.assertNotEqual(match.auto_application_id, ledger_a)

        # 2. RFC 2047 encoded parentheses around a real Message-ID MUST NOT hide it as a comment,
        #    and encoded `)` / `(` inside a comment MUST NOT break out of the comment!
        raw_parens = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung\r\n'
            'Date: Tue, 08 Dec 2026 11:02:00 +0000\r\n'
            'Message-ID: <r10-i3-parens@shared-agency.invalid>\r\n'
            'In-Reply-To: (=?utf-8?q?=29_=3Csent-rawirtco=40fictional-mailbox.invalid=3E_=28?=) '
            '=?utf-8?q?=28?= <sent-rawrefco@fictional-mailbox.invalid> =?utf-8?q?=29?=\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            f'{body}\r\n'
        ).encode('utf-8')
        parsed_parens = parse_email_bytes(raw_parens, uid=2, uidvalidity=4103, folder='INBOX')
        self.assertEqual(parsed_parens.in_reply_to_ids, ('<sent-rawrefco@fictional-mailbox.invalid>',))
        self.assertEqual(parsed_parens.in_reply_to, '<sent-rawrefco@fictional-mailbox.invalid>')

    # --- Review round 11 (R9-I1, R9-I2, R9-I3) ------------------------------------

    def test_r11_i1_strict_three_part_dsn_layout_and_no_original_message_id_fallback(self):
        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnr11i1')

        orig_id = '<sent-dsnr11i1@fictional-mailbox.invalid>'
        rcpt = 'jobs@dsnr11i1.invalid'
        boundary = '==DSN-R11-I1=='

        def build_report(parts: list[bytes], suffix: str) -> bytes:
            head = (
                b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
                b'To: applicant@fictional-mailbox.invalid\r\n'
                + f'Subject: Delivery Status Notification ({suffix})\r\n'.encode()
                + f'Message-ID: <dsn-r11-i1-{suffix}@mail.fictional.invalid>\r\n'.encode()
                + b'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                b'Auto-Submitted: auto-replied\r\n'
                b'MIME-Version: 1.0\r\n'
                + f'Content-Type: multipart/report; report-type=Delivery-Status; boundary="{boundary}"\r\n\r\n'.encode()
            )
            body = b''.join(f'--{boundary}\r\n'.encode() + p + b'\r\n' for p in parts)
            return head + body + f'--{boundary}--\r\n'.encode()

        p_text = b'Content-Type: text/plain\r\n\r\nBounce notice.'
        p_ds_with_orig = (
            b'Content-Type: message/delivery-status\r\n\r\n'
            + f'Reporting-MTA: dns; mail.fictional.invalid\r\nOriginal-Message-ID: {orig_id}\r\n\r\n'.encode()
            + f'Final-Recipient: rfc822; {rcpt}\r\nAction: failed\r\nStatus: 5.1.1'.encode()
        )
        p_global_ds = (
            b'Content-Type: message/global-delivery-status\r\n\r\n'
            b'Reporting-MTA: dns; mail.fictional.invalid\r\n\r\n'
            + f'Final-Recipient: rfc822; {rcpt}\r\nAction: failed\r\nStatus: 5.1.1'.encode()
        )
        p_ret_ok = (
            b'Content-Type: text/rfc822-headers\r\n\r\n'
            + f'From: applicant@fictional-mailbox.invalid\r\nMessage-ID: {orig_id}'.encode()
        )
        p_extra = b'Content-Type: text/plain\r\n\r\nExtra 4th part.'

        bad_layouts = [
            # 2-part DSN (no returned original, only Original-Message-ID in delivery-status) -> MUST fail!
            ('two_parts_only', [p_text, p_ds_with_orig]),
            # 4-part DSN (extra part) -> MUST fail!
            ('four_parts', [p_text, p_ds_with_orig, p_ret_ok, p_extra]),
            # Part 1 not text/* -> MUST fail!
            ('part1_multipart', [
                b'Content-Type: multipart/alternative; boundary="P1"\r\n\r\n'
                b'--P1\r\nContent-Type: text/plain\r\n\r\nhi\r\n--P1--',
                p_ds_with_orig, p_ret_ok,
            ]),
            ('part1_octet_stream', [b'Content-Type: application/octet-stream\r\n\r\ndata', p_ds_with_orig, p_ret_ok]),
            # Part 2 not delivery-status -> MUST fail!
            ('part2_text', [p_text, p_text, p_ret_ok]),
            # Part 3 not returned original -> MUST fail!
            ('part3_text', [p_text, p_ds_with_orig, p_extra]),
            # Swapped order (part 2 and part 3 reversed) -> MUST fail!
            ('swapped_2_and_3', [p_text, p_ret_ok, p_ds_with_orig]),
        ]
        uid = 1
        for label, parts in bad_layouts:
            with self.subTest(layout=label):
                raw = build_report(parts, label)
                parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4111, folder='INBOX')
                uid += 1
                self.assertTrue(parsed.is_dsn_report)
                self.assertEqual(parsed.dsn_original_message_ids, ())
                self.assertEqual(parsed.dsn_recipients, ())
                self.assertNotEqual(classify_email(parsed, own_addresses=OWN)[0], 'bounce')
                with self.factory.begin() as session:
                    row = self._ingest(session, [parsed])[0]
                    self.assertFalse(row.applied)
                    self.assertEqual(row.kind, 'other')
                    self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

        # Control: valid 3-part DSN with message/global-delivery-status and text/rfc822-headers bounces!
        raw_ok = build_report([p_text, p_global_ds, p_ret_ok], 'valid-global-ds')
        parsed_ok = parse_email_bytes(raw_ok, uid=uid, uidvalidity=4111, folder='INBOX')
        self.assertEqual(parsed_ok.dsn_original_message_ids, (orig_id,))
        with self.factory.begin() as session:
            self._ingest(session, [parsed_ok])
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

    def test_r11_i2_full_returned_message_validation_and_scan_limits_fail_closed(self):
        import base64
        from hiring_scraper import auto_apply_inbox as inbox_mod

        with self.factory.begin() as session:
            _job_id, ledger_id = self._r4_sent_job(session, 'dsnr11i2')

        orig_id = '<sent-dsnr11i2@fictional-mailbox.invalid>'
        rcpt = 'jobs@dsnr11i2.invalid'
        boundary = '==DSN-R11-I2=='

        def make_dsn(part3_hdrs: bytes, part3_body: bytes, suffix: str) -> bytes:
            return (
                b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
                b'To: applicant@fictional-mailbox.invalid\r\n'
                + f'Subject: Delivery Status Notification ({suffix})\r\n'.encode()
                + f'Message-ID: <dsn-r11-i2-{suffix}@mail.fictional.invalid>\r\n'.encode()
                + b'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                b'Auto-Submitted: auto-replied\r\n'
                b'MIME-Version: 1.0\r\n'
                + f'Content-Type: multipart/report; report-type=delivery-status; boundary="{boundary}"\r\n\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: text/plain\r\n\r\nBounce notice.\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: message/delivery-status\r\n\r\n'.encode()
                + b'Reporting-MTA: dns; mail.fictional.invalid\r\n\r\n'
                + f'Final-Recipient: rfc822; {rcpt}\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
                + f'--{boundary}\r\n'.encode()
                + part3_hdrs + b'\r\n'
                + part3_body + f'\r\n--{boundary}--\r\n'.encode()
            )

        # Returned message/rfc822 and message/global with an unclosed inner multipart boundary
        # (both plain and base64-encoded so outer BytesParser cannot see the inner boundary!).
        unclosed_inner_msg = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            + f'To: {rcpt}\r\nMessage-ID: {orig_id}\r\n'.encode()
            + b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="INNER-UNCLOSED"\r\n\r\n'
            b'--INNER-UNCLOSED\r\nContent-Type: text/plain\r\n\r\nCover letter.\r\n'
        )
        closed_inner_msg = unclosed_inner_msg + b'--INNER-UNCLOSED--\r\n'

        uid = 1
        for label, p3_hdrs, p3_body in (
            ('plain_rfc822_unclosed', b'Content-Type: message/rfc822\r\n', unclosed_inner_msg),
            ('b64_rfc822_unclosed', b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n',
             base64.encodebytes(unclosed_inner_msg)),
            ('plain_global_unclosed', b'Content-Type: message/global\r\n', unclosed_inner_msg),
            ('b64_global_unclosed', b'Content-Type: message/global\r\nContent-Transfer-Encoding: base64\r\n',
             base64.encodebytes(unclosed_inner_msg)),
        ):
            with self.subTest(case=label):
                raw = make_dsn(p3_hdrs, p3_body, label)
                parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4112, folder='INBOX')
                uid += 1
                self.assertEqual(parsed.dsn_original_message_ids, ())
                self.assertEqual(parsed.dsn_recipients, ())
                with self.factory.begin() as session:
                    row = self._ingest(session, [parsed])[0]
                    self.assertFalse(row.applied)
                    self.assertEqual(session.get(AutoApplication, ledger_id).state, 'sent')

        # Scan limits fail closed: parts limit, depth limit, bytes limit!
        # 1. Parts limit exceeded inside returned message/rfc822 (base64):
        many_parts_inner = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            + f'To: {rcpt}\r\nMessage-ID: {orig_id}\r\n'.encode()
            + b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="MP"\r\n\r\n'
            + b''.join(f'--MP\r\nContent-Type: text/plain\r\n\r\np{i}\r\n'.encode() for i in range(8))
            + b'--MP--\r\n'
        )
        raw_many_parts = make_dsn(
            b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n',
            base64.encodebytes(many_parts_inner), 'parts-limit',
        )
        with patch.object(inbox_mod, 'MAX_MIME_PARTS', 6):
            parsed_parts = parse_email_bytes(raw_many_parts, uid=uid, uidvalidity=4112, folder='INBOX')
            uid += 1
        self.assertEqual(parsed_parts.dsn_original_message_ids, ())
        self.assertEqual(parsed_parts.dsn_recipients, ())

        # 2. Depth limit exceeded inside returned message/rfc822 (base64):
        deep_inner = (
            b'From: applicant@fictional-mailbox.invalid\r\n'
            + f'To: {rcpt}\r\nMessage-ID: {orig_id}\r\n'.encode()
            + b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="D0"\r\n\r\n'
        )
        for d in range(1, 6):
            deep_inner += f'--D{d-1}\r\nContent-Type: multipart/mixed; boundary="D{d}"\r\n\r\n'.encode()
        deep_inner += b'--D5\r\nContent-Type: text/plain\r\n\r\nleaf\r\n--D5--\r\n'
        for d in range(4, -1, -1):
            deep_inner += f'--D{d}--\r\n'.encode()
        raw_deep = make_dsn(
            b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n',
            base64.encodebytes(deep_inner), 'depth-limit',
        )
        with patch.object(inbox_mod, 'MAX_MIME_DEPTH', 4):
            parsed_deep = parse_email_bytes(raw_deep, uid=uid, uidvalidity=4112, folder='INBOX')
            uid += 1
        self.assertEqual(parsed_deep.dsn_original_message_ids, ())
        self.assertEqual(parsed_deep.dsn_recipients, ())

        # 3. Bytes limit exceeded:
        raw_closed = make_dsn(
            b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n',
            base64.encodebytes(closed_inner_msg), 'bytes-limit',
        )
        with patch.object(inbox_mod, 'DSN_MAX_SCAN_BYTES', len(raw_closed) - 10):
            parsed_bytes = parse_email_bytes(raw_closed, uid=uid, uidvalidity=4112, folder='INBOX')
            uid += 1
        self.assertEqual(parsed_bytes.dsn_original_message_ids, ())
        self.assertEqual(parsed_bytes.dsn_recipients, ())

        # Control: valid closed inner multipart within all scan limits bounces cleanly!
        parsed_ok = parse_email_bytes(
            make_dsn(
                b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n',
                base64.encodebytes(closed_inner_msg), 'valid-closed',
            ),
            uid=uid, uidvalidity=4112, folder='INBOX',
        )
        self.assertEqual(parsed_ok.dsn_original_message_ids, (orig_id,))
        with self.factory.begin() as session:
            self._ingest(session, [parsed_ok])
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

    def test_r14_i2a_padded_qp_soft_break_in_returned_subject_never_bounces(self):
        """Round 14 (I2a): a commented quoted-printable CTE plus a padded soft break inside the
        returned ``Subject`` (which hides the ``Message-ID`` from an RFC 2045 decoder) is malformed:
        the ledger row stays unchanged, with and without the authserv-id."""
        boundary = '==DSN-R14-I2A=='

        def make_dsn(slug: str, subject_end: bytes, suffix: str) -> bytes:
            returned = (
                b'From: applicant@fictional-mailbox.invalid\r\n'
                + f'To: jobs@{slug}.invalid\r\n'.encode()
                + b'Subject: Bewerbung' + subject_end
                + f'Message-ID: <sent-{slug}@fictional-mailbox.invalid>\r\n'.encode()
                + b'MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nCover letter.\r\n'
            )
            return (
                b'From: Mail Delivery System <MAILER-DAEMON@mail.fictional.invalid>\r\n'
                b'To: applicant@fictional-mailbox.invalid\r\n'
                + f'Subject: Delivery Status Notification ({suffix})\r\n'.encode()
                + f'Message-ID: <dsn-r14-i2a-{suffix}@mail.fictional.invalid>\r\n'.encode()
                + b'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
                b'Auto-Submitted: auto-replied\r\n'
                b'MIME-Version: 1.0\r\n'
                + f'Content-Type: multipart/report; report-type=delivery-status; boundary="{boundary}"\r\n\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: text/plain\r\n\r\nBounce notice.\r\n'.encode()
                + f'--{boundary}\r\nContent-Type: message/delivery-status\r\n\r\n'.encode()
                + b'Reporting-MTA: dns; mail.fictional.invalid\r\n\r\n'
                + f'Final-Recipient: rfc822; jobs@{slug}.invalid\r\nAction: failed\r\nStatus: 5.1.1\r\n'.encode()
                + f'--{boundary}\r\n'.encode()
                + b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: Quoted-Printable (returned)\r\n\r\n'
                + returned + f'\r\n--{boundary}--\r\n'.encode()
            )

        def snapshot(ledger_id: int):
            with self.factory() as session:
                row = session.get(AutoApplication, ledger_id)
                return (row.state, row.reason, row.send_attempted, row.updated_at, len(row.log or []))

        uid = 1
        for authserv in (True, False):
            slug = 'padqp' + ('auth' if authserv else 'noauth')
            with self.subTest(authserv=authserv), patch.dict(os.environ, {}, clear=False):
                if not authserv:
                    os.environ.pop('RADIUS_APPLY_IMAP_AUTHSERV_ID', None)
                with self.factory.begin() as session:
                    _job_id, ledger_id = self._r4_sent_job(session, slug)
                before = snapshot(ledger_id)
                for label, pad in (('spaces', b'=  \r\n'), ('tab', b'=\t\r\n')):
                    raw = make_dsn(slug, pad, f'{slug}-{label}')
                    parsed = parse_email_bytes(raw, uid=uid, uidvalidity=4114, folder='INBOX')
                    uid += 1
                    self.assertEqual(parsed.dsn_original_message_ids, (), label)
                    self.assertEqual(parsed.dsn_recipients, (), label)
                    with self.factory.begin() as session:
                        row = self._ingest(session, [parsed])[0]
                        self.assertFalse(row.applied, label)
                    self.assertEqual(snapshot(ledger_id), before, f'{label}: the ledger row must not change')

                # Control: the same report without the padded soft break is a bounce.
                control = parse_email_bytes(
                    make_dsn(slug, b'\r\n', f'{slug}-control'), uid=uid, uidvalidity=4114, folder='INBOX',
                )
                uid += 1
                self.assertEqual(control.dsn_original_message_ids, (f'<sent-{slug}@fictional-mailbox.invalid>',))
                with self.factory.begin() as session:
                    self._ingest(session, [control])
                    ledger = session.get(AutoApplication, ledger_id)
                    self.assertEqual((ledger.state, ledger.reason), ('needs_manual', 'bounced'))

    def test_r11_i3_rfc2047_encoded_words_are_opaque_before_comment_stripping(self):
        with self.factory.begin() as session:
            job_a, ledger_a = self._r4_sent_job(session, 'opaqueirt')
            job_b, ledger_b = self._r4_sent_job(session, 'opaqueref')

        id_a = '<sent-opaqueirt@fictional-mailbox.invalid>'
        id_b = '<sent-opaqueref@fictional-mailbox.invalid>'

        # Pure parse_references checks:
        parse_refs = auto_apply_inbox_core.parse_references
        # 1. Raw <msg-id> inside an RFC 2047 encoded word is replaced with space, NOT extracted.
        self.assertEqual(parse_refs(f'=?utf-8?q?{id_a}?= {id_b}'), [id_b])
        # 2. Raw `)` inside an encoded word inside a comment CANNOT close the comment early!
        self.assertEqual(parse_refs(f'(=?utf-8?q?)?= {id_a}) {id_b}'), [id_b])
        # 3. Raw `(` or `"` inside an encoded word CANNOT swallow a following real <msg-id>!
        self.assertEqual(parse_refs(f'=?utf-8?q?hello(world?= {id_b}'), [id_b])
        self.assertEqual(parse_refs(f'=?utf-8?q?quote"word?= {id_b}'), [id_b])
        # 4. Unterminated encoded word treats the rest of the line as opaque!
        self.assertEqual(parse_refs(f'=?utf-8?q?unterminated {id_a}'), [])
        self.assertEqual(parse_refs(f'{id_b} =?utf-8?q?unterminated {id_a}'), [id_b])
        # 5. Unterminated encoded word on line 1 of a folded header does NOT eat line 2.
        self.assertEqual(parse_refs(f'=?utf-8?q?unterminated {id_a}\n {id_b}'), [id_b])

        # End-to-end PG match check: spoofed IDs inside encoded words / after unterminated encoded
        # words never match ledger_a or cause reference_conflict; real ID matches ledger_b cleanly!
        raw_mail = (
            'From: recruiting@shared-agency.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Einladung zum Gespräch\r\n'
            'Date: Tue, 08 Dec 2026 12:00:00 +0000\r\n'
            'Message-ID: <r11-i3-opaque@shared-agency.invalid>\r\n'
            f'In-Reply-To: (=?utf-8?q?)?= {id_a}) =?utf-8?q?({id_a}?= {id_b}\r\n'
            f'References: =?utf-8?q?unterminated {id_a}\r\n {id_b}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.\r\n'
        ).encode('utf-8')
        parsed = parse_email_bytes(raw_mail, uid=1, uidvalidity=4113, folder='INBOX')
        self.assertEqual(parsed.in_reply_to_ids, (id_b,))
        self.assertEqual(parsed.in_reply_to, id_b)
        self.assertEqual(parsed.references, (id_b,))
        with self.factory.begin() as session:
            match = auto_apply_inbox.match_email_to_application(session, self.profile_id, parsed, kind='interview')
            self.assertEqual(match.match_strength, 'strong')
            self.assertEqual(match.auto_application_id, ledger_b)
            self.assertEqual(match.job_id, job_b)
            self.assertNotEqual(match.auto_application_id, ledger_a)

    # --- Round 19 regression tests (items 7 & 8) ----------------------------------

    def test_r19_item7_digest_suppression_requires_exact_single_message_id_all_parse_paths(self):
        from hiring_scraper.app.models import AutoApplyNotification
        from hiring_scraper.auto_apply_inbox import FetchedRawEmail, parse_too_large_email

        digest_id = '<radius-notify.r19-exact-1@fictional-mailbox.invalid>'
        with self.factory.begin() as session:
            session.add(AutoApplyNotification(
                message_id=digest_id,
                sent_at=utcnow(),
                row_count=1,
            ))

        now = utcnow()
        # 1. Exact single Message-ID (with surrounding whitespace) IS suppressed on both full and headers-only paths.
        exact_raw = (
            'From: radius@fictional-mailbox.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Radius: 1 application to complete\r\n'
            'Date: Tue, 08 Dec 2026 12:00:00 +0000\r\n'
            f'Message-ID:   {digest_id}  \r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Digest body.\r\n'
        ).encode('utf-8')
        parsed_full = parse_email_bytes(exact_raw, uid=7001, uidvalidity=9001, folder='INBOX')
        self.assertEqual(parsed_full.exact_message_id, digest_id)
        parsed_hdr = parse_too_large_email(
            FetchedRawEmail(uid=7002, raw_bytes=None, size_bytes=9_000_000, too_large=True, header_bytes=exact_raw),
            folder='INBOX', uidvalidity=9001, fallback_received_at=now,
        )
        self.assertEqual(parsed_hdr.exact_message_id, digest_id)
        with self.factory.begin() as session:
            self.assertEqual(self._ingest(session, [parsed_full, parsed_hdr]), [])

        # 2. Malformed / duplicated / commented / extra-token / encoded / bare Message-ID headers
        #    MUST NOT be suppressed on EITHER full parse OR headers-only parse!
        bypass_headers = [
            ('duplicate_first', f'Message-ID: {digest_id}\r\nMessage-ID: <extra@employer.invalid>\r\n'),
            ('duplicate_second', f'Message-ID: <extra@employer.invalid>\r\nMessage-ID: {digest_id}\r\n'),
            ('two_tokens', f'Message-ID: {digest_id} <extra@employer.invalid>\r\n'),
            ('leading_comment', f'Message-ID: (comment) {digest_id}\r\n'),
            ('trailing_comment', f'Message-ID: {digest_id} (comment)\r\n'),
            ('trailing_text', f'Message-ID: {digest_id} trailing\r\n'),
            ('encoded_word', 'Message-ID: =?utf-8?q?=3Cradius-notify.r19-exact-1@fictional-mailbox.invalid=3E?=\r\n'),
            ('bare_no_brackets', 'Message-ID: radius-notify.r19-exact-1@fictional-mailbox.invalid\r\n'),
        ]
        uid_seq = 7100
        for label, msgid_hdr in bypass_headers:
            uid_seq += 1
            raw = (
                f'From: hr@{label}.invalid\r\n'
                'To: applicant@fictional-mailbox.invalid\r\n'
                f'Subject: Interview invitation ({label})\r\n'
                'Date: Tue, 08 Dec 2026 12:05:00 +0000\r\n'
                f'{msgid_hdr}'
                'MIME-Version: 1.0\r\n'
                'Content-Type: text/plain; charset=utf-8\r\n\r\n'
                f'We would like to invite you to an interview ({label}).\r\n'
            ).encode('utf-8')
            p_full = parse_email_bytes(raw, uid=uid_seq, uidvalidity=9001, folder='INBOX')
            self.assertIsNone(p_full.exact_message_id, f'full parse must not accept {label}')
            uid_seq += 1
            p_hdr = parse_too_large_email(
                FetchedRawEmail(uid=uid_seq, raw_bytes=None, size_bytes=9_000_000, too_large=True, header_bytes=raw),
                folder='INBOX', uidvalidity=9001, fallback_received_at=now,
            )
            self.assertIsNone(p_hdr.exact_message_id, f'headers-only parse must not accept {label}')
            with self.factory.begin() as session:
                stored = self._ingest(session, [p_full, p_hdr])
                self.assertEqual(len(stored), 2, f'{label} must NOT be suppressed on either parse path')

    def test_r19_item8_manually_completed_form_threads_in_any_mode_while_dry_run_email_excluded(self):
        # 1. Dry-run form_ready row that the user completes manually and marks as sent.
        with self.factory.begin() as session:
            _co_form, job_form = self._create_company_and_job(
                session,
                company_name='FormThread GmbH',
                title='Backend Engineer',
                url='https://formthread.de/apply/42',
                domain='formthread.de',
            )
            form_ledger = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_form.id,
                vacancy_key=f'job:{job_form.id}',
                company_keys=['formthread'],
                channel='form',
                target='https://formthread.de/apply/42',
                mode='dry_run',
                state='needs_manual',
                reason='form_ready',
                send_attempted=False,
            )
            # 2. Dry-run email preview (must stay excluded from candidates and reply-chain matching!).
            _co_dry, job_dry_email = self._create_company_and_job(
                session,
                company_name='DryEmailPreview AG',
                title='Data Engineer',
                url='https://drypreview.de/jobs/99',
                domain='drypreview.de',
                app_email='jobs@drypreview.de',
            )
            dry_email_ledger = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_dry_email.id,
                vacancy_key=f'job:{job_dry_email.id}',
                company_keys=['dryemailpreview'],
                channel='email',
                target='jobs@drypreview.de',
                mode='dry_run',
                state='dry_run_done',
                send_attempted=False,
                message_id='<dry-preview-99@fictional-mailbox.invalid>',
            )
            session.add_all([form_ledger, dry_email_ledger])
            session.flush()
            form_job_id, form_ledger_id = job_form.id, form_ledger.id
            dry_email_ledger_id = dry_email_ledger.id

        # User marks the dry_run form_ready row as sent.
        with self.factory.begin() as session:
            auto_apply.resolve_auto_application(session, form_ledger_id, resolution='sent')

        # Employer acknowledgement from authenticated sender domain strongly matches the dry_run sent form row
        # and records its confirmation Message-ID for reply-chain threading.
        ack_msg_id = '<formthread-ack-42@formthread.de>'
        ack_raw = (
            'Authentication-Results: mx.fictional.invalid; dmarc=pass header.from=formthread.de\r\n'
            'From: recruiting@formthread.de\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Eingangsbestätigung Backend Engineer\r\n'
            'Date: Tue, 08 Dec 2026 12:00:00 +0000\r\n'
            f'Message-ID: {ack_msg_id}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Vielen Dank für Ihre Bewerbung. Wir haben Ihre Bewerbung erhalten.\r\n'
        ).encode('utf-8')
        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional.invalid'}, clear=False):
            parsed_ack = parse_email_bytes(ack_raw, uid=8001, uidvalidity=9002, folder='INBOX')
            with self.factory.begin() as session:
                stored_ack = self._ingest(session, [parsed_ack])
                self.assertEqual(len(stored_ack), 1)
                self.assertEqual(stored_ack[0].match_strength, 'strong')
                self.assertEqual(stored_ack[0].auto_application_id, form_ledger_id)
                self.assertEqual(stored_ack[0].job_id, form_job_id)
                # Confirm the form row stays open for model retries as well.
                profile = session.get(UserProfile, self.profile_id)
                self.assertTrue(auto_apply_inbox._retry_target_is_open(session, profile, stored_ack[0]))
                # Apply the acknowledgement effect (storing confirmation Message-ID on the form ledger row).
                auto_apply_inbox.apply_email_effect(session, profile, stored_ack[0], utcnow(), force=True)

        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, form_ledger_id).message_id, ack_msg_id)

        # Follow-up interview reply via In-Reply-To (from an agency/different domain) strongly matches
        # the manually completed dry_run form row via reply_chain!
        reply_raw = (
            'From: coordinator@external-recruiter.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Re: Eingangsbestätigung Backend Engineer\r\n'
            'Date: Tue, 08 Dec 2026 13:00:00 +0000\r\n'
            'Message-ID: <formthread-interview-42@external-recruiter.invalid>\r\n'
            f'In-Reply-To: {ack_msg_id}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'We would like to invite you to an interview next Tuesday.\r\n'
        ).encode('utf-8')
        parsed_reply = parse_email_bytes(reply_raw, uid=8002, uidvalidity=9002, folder='INBOX')
        with self.factory.begin() as session:
            match_reply = auto_apply_inbox.match_email_to_application(
                session, self.profile_id, parsed_reply, kind='interview',
            )
            self.assertEqual(match_reply.match_strength, 'strong')
            self.assertEqual(match_reply.matched_via, 'reply_chain')
            self.assertEqual(match_reply.auto_application_id, form_ledger_id)
            self.assertEqual(match_reply.job_id, form_job_id)

        # Dry-run email preview MUST remain excluded from both reply-chain and candidate matching!
        dry_reply_raw = (
            'Authentication-Results: mx.fictional.invalid; dmarc=pass header.from=drypreview.de\r\n'
            'From: hr@drypreview.de\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Re: Application: Data Engineer\r\n'
            'Date: Tue, 08 Dec 2026 14:00:00 +0000\r\n'
            'Message-ID: <drypreview-reply-99@drypreview.de>\r\n'
            'In-Reply-To: <dry-preview-99@fictional-mailbox.invalid>\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Thank you for applying to DryEmailPreview AG.\r\n'
        ).encode('utf-8')
        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional.invalid'}, clear=False):
            parsed_dry = parse_email_bytes(dry_reply_raw, uid=8003, uidvalidity=9002, folder='INBOX')
            with self.factory.begin() as session:
                match_dry = auto_apply_inbox.match_email_to_application(
                    session, self.profile_id, parsed_dry, kind='acknowledgement',
                )
                self.assertFalse(match_dry.matched)
                self.assertNotEqual(match_dry.auto_application_id, dry_email_ledger_id)

    # --- Round 20 regression tests ------------------------------------------------

    def test_r20_item10_no_digest_suppression_from_truncated_headers(self):
        from hiring_scraper.app.models import AutoApplyNotification
        from hiring_scraper.auto_apply_inbox import FetchedRawEmail, parse_too_large_email

        digest_id = '<radius-notify.r20-trunc-1@fictional-mailbox.invalid>'
        with self.factory.begin() as session:
            session.add(AutoApplyNotification(
                message_id=digest_id,
                sent_at=utcnow(),
                row_count=1,
            ))

        now = utcnow()
        # 1. A truncated message (quarantine='truncated') is NEVER suppressed, even if header_bytes
        #    happens to contain a blank-line separator and the digest Message-ID.
        complete_hdrs = (
            'From: radius@fictional-mailbox.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Truncated message\r\n'
            'Date: Tue, 08 Dec 2026 12:00:00 +0000\r\n'
            f'Message-ID: {digest_id}\r\n\r\n'
            'Body prefix...\r\n'
        ).encode('utf-8')
        parsed_trunc = parse_too_large_email(
            FetchedRawEmail(
                uid=9101, raw_bytes=None, size_bytes=100_000, too_large=True,
                header_bytes=complete_hdrs, quarantine='truncated',
            ),
            folder='INBOX', uidvalidity=9010, fallback_received_at=now,
        )
        self.assertIsNone(parsed_trunc.exact_message_id)
        with self.factory.begin() as session:
            stored_trunc = self._ingest(session, [parsed_trunc])
            self.assertEqual(len(stored_trunc), 1)
            self.assertEqual(stored_trunc[0].needs_review_reason, 'truncated')

        # 2. A headers-only fetch (too_large) WITHOUT a blank-line separator is NOT suppressed.
        unterminated_hdrs = (
            'From: radius@fictional-mailbox.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Cut-off headers\r\n'
            'Date: Tue, 08 Dec 2026 12:01:00 +0000\r\n'
            f'Message-ID: {digest_id}\r\n'
        ).encode('utf-8')
        parsed_cut_hdr = parse_too_large_email(
            FetchedRawEmail(
                uid=9102, raw_bytes=None, size_bytes=9_000_000, too_large=True,
                header_bytes=unterminated_hdrs, quarantine='too_large',
            ),
            folder='INBOX', uidvalidity=9010, fallback_received_at=now,
        )
        self.assertIsNone(parsed_cut_hdr.exact_message_id)
        with self.factory.begin() as session:
            stored_cut = self._ingest(session, [parsed_cut_hdr])
            self.assertEqual(len(stored_cut), 1)
            self.assertEqual(stored_cut[0].needs_review_reason, 'too_large')

        # 3. Full parse WITHOUT a blank-line separator is ALSO NOT suppressed.
        parsed_cut_full = parse_email_bytes(
            unterminated_hdrs, uid=9103, uidvalidity=9010, folder='INBOX',
        )
        self.assertIsNone(parsed_cut_full.exact_message_id)
        with self.factory.begin() as session:
            stored_cut_full = self._ingest(session, [parsed_cut_full])
            self.assertEqual(len(stored_cut_full), 1)

        # 4. Control: non-truncated message WITH complete blank-line separator IS still suppressed.
        parsed_ok = parse_email_bytes(
            complete_hdrs, uid=9104, uidvalidity=9010, folder='INBOX',
        )
        self.assertEqual(parsed_ok.exact_message_id, digest_id)
        with self.factory.begin() as session:
            self.assertEqual(self._ingest(session, [parsed_ok]), [])

    def test_r20_item11_rematch_unmatched_replies_after_thread_parent_confirmed(self):
        now = utcnow()
        with self.factory.begin() as session:
            _co, job = self._create_company_and_job(
                session,
                company_name='RematchForm AG',
                title='Platform Engineer',
                url='https://rematchform.de/apply/10',
                domain='rematchform.de',
            )
            form_ledger = AutoApplication(
                profile_id=self.profile_id,
                job_id=job.id,
                vacancy_key=f'job:{job.id}',
                company_keys=['rematchform'],
                channel='form',
                target='https://rematchform.de/apply/10',
                mode='dry_run',
                state='sent',
                sent_at=now - timedelta(days=2),
                send_attempted=False,
                message_id=None,
            )
            session.add(form_ledger)
            session.flush()
            form_ledger_id = form_ledger.id
            form_job_id = job.id

        parent_mid = '<form-ack-r20@rematchform.de>'
        parent_raw = (
            'Authentication-Results: mx.fictional.invalid; dmarc=pass header.from=rematchform.de\r\n'
            'From: recruiting@rematchform.de\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Eingangsbestaetigung Ihrer Bewerbung\r\n'
            'Date: Tue, 08 Dec 2026 10:00:00 +0000\r\n'
            f'Message-ID: {parent_mid}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Vielen Dank fuer Ihre Bewerbung bei RematchForm AG.\r\n'
        ).encode('utf-8')
        reply_irt_raw = (
            'From: coordinator@external-recruiter.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Next steps\r\n'
            'Date: Tue, 08 Dec 2026 11:00:00 +0000\r\n'
            'Message-ID: <reply-irt-r20@external-recruiter.invalid>\r\n'
            f'In-Reply-To: {parent_mid}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'We would like to invite you to an interview next Wednesday.\r\n'
        ).encode('utf-8')
        reply_refs_raw = (
            'From: coordinator@external-recruiter.invalid\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Scheduling\r\n'
            'Date: Tue, 08 Dec 2026 11:30:00 +0000\r\n'
            'Message-ID: <reply-refs-r20@external-recruiter.invalid>\r\n'
            f'References: <other-parent@external.invalid> {parent_mid}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Could you send your available slots for an interview?\r\n'
        ).encode('utf-8')

        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional.invalid'}, clear=False):
            parsed_parent = parse_email_bytes(parent_raw, uid=9201, uidvalidity=9020, folder='INBOX', fallback_received_at=now)
            parsed_irt = parse_email_bytes(reply_irt_raw, uid=9202, uidvalidity=9020, folder='INBOX', fallback_received_at=now)
            parsed_refs = parse_email_bytes(reply_refs_raw, uid=9203, uidvalidity=9020, folder='INBOX', fallback_received_at=now)
            with self.factory.begin() as session:
                rows = auto_apply_inbox.ingest_parsed_emails(session, [parsed_parent, parsed_irt, parsed_refs], now=now)
                parent_row, irt_row, refs_row = rows
                # Override received_at to be strictly within last 30 days relative to `now`.
                parent_row.received_at = now - timedelta(hours=2)
                irt_row.received_at = now - timedelta(hours=1)
                refs_row.received_at = now - timedelta(minutes=30)
                # Also add an unmatched reply older than 30 days (MUST NOT be rematched).
                old_row = ApplicationEmail(
                    folder='INBOX', uidvalidity=9020, uid=9200,
                    message_id='<reply-old-r20@external-recruiter.invalid>',
                    in_reply_to=parent_mid,
                    references=[parent_mid],
                    from_address='coordinator@external-recruiter.invalid',
                    from_domain='external-recruiter.invalid',
                    subject='Old thread reply',
                    received_at=now - timedelta(days=35),
                    snippet='We would like to invite you to an interview.',
                    kind='interview',
                    confidence=0.9,
                    match_strength='none',
                    created_at=now - timedelta(days=35),
                    updated_at=now - timedelta(days=35),
                )
                session.add(old_row)
                session.flush()
                parent_id, irt_id, refs_id, old_id = parent_row.id, irt_row.id, refs_row.id, old_row.id

        # Before model confirmation: parent is pending_model, ledger.message_id is None, replies are unmatched!
        with self.factory() as session:
            self.assertIsNone(session.get(AutoApplication, form_ledger_id).message_id)
            self.assertEqual(session.get(ApplicationEmail, parent_id).model_status, 'pending')
            self.assertIsNone(session.get(ApplicationEmail, irt_id).auto_application_id)
            self.assertIsNone(session.get(ApplicationEmail, refs_id).auto_application_id)

        # Model confirms the form confirmation -> records parent_mid and rematches stored replies!
        with self.factory.begin() as session:
            profile = session.get(UserProfile, self.profile_id)
            p_row = session.get(ApplicationEmail, parent_id)
            verdict = auto_apply_inbox.ModelVerdict(
                kind='acknowledgement',
                confidence=0.95,
                evidence_quote='Vielen Dank fuer Ihre Bewerbung bei RematchForm AG.',
                addressed_to_applicant=True,
                decision_is_current=True,
            )
            inp = auto_apply_inbox.ModelInput(parent_id, parsed_parent, 'Platform Engineer', 'RematchForm AG')
            auto_apply_inbox.apply_model_verdict(session, profile, p_row, inp, verdict, now)

        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, form_ledger_id).message_id, parent_mid)
            for rid in (irt_id, refs_id):
                r = session.get(ApplicationEmail, rid)
                self.assertEqual(r.auto_application_id, form_ledger_id)
                self.assertEqual(r.job_id, form_job_id)
                self.assertEqual(r.match_strength, 'strong')
                self.assertEqual(r.model_status, 'pending')
                self.assertEqual(r.needs_review_reason, 'pending_model')
            # Reply older than 30 days stays untouched!
            old = session.get(ApplicationEmail, old_id)
            self.assertIsNone(old.auto_application_id)
            self.assertEqual(old.match_strength, 'none')

        # Bounded to 50 messages: 55 unmatched stored replies -> exactly 50 rematched!
        with self.factory.begin() as session:
            _co2, job2 = self._create_company_and_job(
                session,
                company_name='BoundForm GmbH',
                title='Data Engineer',
                url='https://boundform.de/apply/20',
                domain='boundform.de',
            )
            form_ledger2 = AutoApplication(
                profile_id=self.profile_id,
                job_id=job2.id,
                vacancy_key=f'job:{job2.id}',
                company_keys=['boundform'],
                channel='form',
                target='https://boundform.de/apply/20',
                mode='live',
                state='sent',
                sent_at=now - timedelta(days=1),
                send_attempted=False,
                message_id=None,
            )
            session.add(form_ledger2)
            session.flush()
            form_ledger2_id = form_ledger2.id

        parent2_mid = '<form-ack-bound50@boundform.de>'
        parent2_raw = (
            'Authentication-Results: mx.fictional.invalid; dmarc=pass header.from=boundform.de\r\n'
            'From: hr@boundform.de\r\n'
            'To: applicant@fictional-mailbox.invalid\r\n'
            'Subject: Eingangsbestaetigung\r\n'
            'Date: Tue, 08 Dec 2026 12:00:00 +0000\r\n'
            f'Message-ID: {parent2_mid}\r\n'
            'MIME-Version: 1.0\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\n'
            'Vielen Dank fuer Ihre Bewerbung bei BoundForm GmbH.\r\n'
        ).encode('utf-8')
        with patch.dict(os.environ, {'RADIUS_APPLY_IMAP_AUTHSERV_ID': 'mx.fictional.invalid'}, clear=False):
            parsed_parent2 = parse_email_bytes(parent2_raw, uid=9300, uidvalidity=9020, folder='INBOX', fallback_received_at=now)
            with self.factory.begin() as session:
                p2_rows = auto_apply_inbox.ingest_parsed_emails(session, [parsed_parent2], now=now)
                p2_id = p2_rows[0].id
                reply_ids = []
                for idx in range(55):
                    rep = ApplicationEmail(
                        folder='INBOX', uidvalidity=9020, uid=9400 + idx,
                        message_id=f'<bound50-reply-{idx}@external-recruiter.invalid>',
                        in_reply_to=parent2_mid,
                        references=[parent2_mid],
                        from_address='coordinator@external-recruiter.invalid',
                        from_domain='external-recruiter.invalid',
                        subject=f'Follow-up {idx}',
                        received_at=now - timedelta(minutes=60 - idx),
                        snippet='Quick update on your application.',
                        kind='request',
                        confidence=0.85,
                        match_strength='none',
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(rep)
                    session.flush()
                    reply_ids.append(rep.id)

        with self.factory.begin() as session:
            profile = session.get(UserProfile, self.profile_id)
            p2_row = session.get(ApplicationEmail, p2_id)
            verdict2 = auto_apply_inbox.ModelVerdict(
                kind='acknowledgement',
                confidence=0.95,
                evidence_quote='Vielen Dank fuer Ihre Bewerbung bei BoundForm GmbH.',
                addressed_to_applicant=True,
                decision_is_current=True,
            )
            inp2 = auto_apply_inbox.ModelInput(p2_id, parsed_parent2, 'Data Engineer', 'BoundForm GmbH')
            auto_apply_inbox.apply_model_verdict(session, profile, p2_row, inp2, verdict2, now)

        with self.factory() as session:
            matched_count = session.scalar(
                select(func.count()).select_from(ApplicationEmail).where(
                    ApplicationEmail.id.in_(reply_ids),
                    ApplicationEmail.auto_application_id == form_ledger2_id,
                )
            )
            self.assertEqual(matched_count, 50)

    def test_r21_item3_no_effect_rules_enforced_across_rematch_retry_and_initial_ingest(self):
        rejection_body = 'Unfortunately we cannot move forward with your application.'
        interview_body = 'We would like to invite you to an interview next Wednesday.'

        for authserv in (True, False):
            tag = 'auth' if authserv else 'noauth'
            base_uid = 9600 if authserv else 9700
            uidvalidity = 9021 if authserv else 9022
            env = {
                **self._R4_ENV,
                'RADIUS_APPLY_FROM': 'applicant@fictional-mailbox.invalid',
            }
            if authserv:
                env['RADIUS_APPLY_IMAP_AUTHSERV_ID'] = 'mx.fictional-mailbox.invalid'

            with self.subTest(authserv=authserv), patch.dict(os.environ, _with_pg_env(env), clear=True):
                now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
                self.model_calls.clear()
                self.model_impl = rule_echo_model

                # --- Path A: Rematch of out-of-order no-effect replies ---
                with self.factory.begin() as session:
                    _co, form_job = self._create_company_and_job(
                        session,
                        company_name=f'NoEffectRematch {tag} GmbH',
                        title='Backend Engineer',
                        url=f'https://nerematch-{tag}.invalid/apply/1',
                        domain=f'nerematch-{tag}.invalid',
                        stage='automated_application',
                    )
                    form_ledger = AutoApplication(
                        profile_id=self.profile_id,
                        job_id=form_job.id,
                        vacancy_key=f'job:{form_job.id}',
                        company_keys=[f'noeffectrematch {tag}'],
                        channel='form',
                        target=f'https://nerematch-{tag}.invalid/apply/1',
                        mode='live',
                        state='sent',
                        sent_at=now - timedelta(days=1),
                        send_attempted=False,
                        message_id=None,
                    )
                    session.add(form_ledger)
                    session.flush()
                    form_ledger_id, form_job_id = form_ledger.id, form_job.id

                parent_mid = f'<form-parent-r21-{tag}@nerematch-{tag}.invalid>'
                parent_raw = _build_eml(
                    from_addr=f'recruiting@nerematch-{tag}.invalid',
                    subject='Application received',
                    body_text='Thank you for your application. We received your documents.',
                    message_id=parent_mid,
                    authenticated=authserv,
                )
                rematch_cases = [
                    ('auto_submitted', _build_eml(
                        from_addr='coordinator@external-recruiter.invalid',
                        subject='Re: Application received',
                        body_text=rejection_body,
                        message_id=f'<ne-autosub-{tag}@external-recruiter.invalid>',
                        in_reply_to=parent_mid,
                        extra_headers={'Auto-Submitted': 'auto-replied'},
                        authenticated=authserv,
                    )),
                    ('bulk_or_auto_reply', _build_eml(
                        from_addr='coordinator@external-recruiter.invalid',
                        subject='Re: Application received',
                        body_text=interview_body,
                        message_id=f'<ne-bulk-{tag}@external-recruiter.invalid>',
                        in_reply_to=parent_mid,
                        extra_headers={'Precedence': 'bulk'},
                        authenticated=authserv,
                    )),
                    ('out_of_office', _build_eml(
                        from_addr='coordinator@external-recruiter.invalid',
                        subject='Out of office: Application received',
                        body_text=rejection_body,
                        message_id=f'<ne-ooo-{tag}@external-recruiter.invalid>',
                        in_reply_to=parent_mid,
                        authenticated=authserv,
                    )),
                    ('own_from', _build_eml(
                        from_addr='applicant@fictional-mailbox.invalid',
                        subject='Re: Application received',
                        body_text=interview_body,
                        message_id=f'<ne-own-{tag}@fictional-mailbox.invalid>',
                        in_reply_to=parent_mid,
                        authenticated=authserv,
                    )),
                ]
                parsed_parent = parse_email_bytes(
                    parent_raw, uid=base_uid, uidvalidity=uidvalidity, folder='INBOX', fallback_received_at=now,
                )
                parsed_children = [
                    parse_email_bytes(
                        raw, uid=base_uid + 1 + idx, uidvalidity=uidvalidity, folder='INBOX', fallback_received_at=now,
                    )
                    for idx, (_exp, raw) in enumerate(rematch_cases)
                ]
                with self.factory.begin() as session:
                    ingested = auto_apply_inbox.ingest_parsed_emails(
                        session, [parsed_parent, *parsed_children], now=now,
                    )
                    parent_id = ingested[0].id
                    child_ids = [r.id for r in ingested[1:]]
                    for r in ingested:
                        r.received_at = now - timedelta(minutes=10)
                    for child in ingested[1:]:
                        self.assertIsNone(child.auto_application_id)
                        self.assertEqual(child.match_strength, 'none')

                # Confirm parent (triggers _store_form_confirmation_message_id -> _rematch_thread_replies).
                with self.factory.begin() as session:
                    if authserv:
                        profile = session.get(UserProfile, self.profile_id)
                        p_row = session.get(ApplicationEmail, parent_id)
                        verdict = auto_apply_inbox.ModelVerdict(
                            kind='acknowledgement',
                            confidence=0.95,
                            evidence_quote='Thank you for your application.',
                            addressed_to_applicant=True,
                            decision_is_current=True,
                        )
                        inp = auto_apply_inbox.ModelInput(parent_id, parsed_parent, 'Backend Engineer', f'NoEffectRematch {tag} GmbH')
                        auto_apply_inbox.apply_model_verdict(session, profile, p_row, inp, verdict, now)
                    else:
                        auto_apply_inbox.update_inbox_email(session, parent_id, confirm=True)

                with self.factory() as session:
                    self.assertEqual(session.get(AutoApplication, form_ledger_id).message_id, parent_mid)
                    for cid, (expected_reason, _raw) in zip(child_ids, rematch_cases):
                        child = session.get(ApplicationEmail, cid)
                        self.assertEqual(child.auto_application_id, form_ledger_id)
                        self.assertEqual(child.match_strength, 'strong')
                        self.assertEqual(child.kind, 'other')
                        self.assertEqual(child.no_effect_reason, expected_reason)
                        self.assertIsNone(child.model_status)
                        self.assertIsNone(child.needs_review_reason)
                        self.assertFalse(child.applied)
                    self.assertEqual(self._stage(session, form_job_id), 'automated_application')
                self.assertEqual(self.model_calls, [])

                # --- Path B: Refetch / model retry of pending rows with no_effect_reason=None in DB ---
                retry_slug = f'neretry{tag}'
                with self.factory.begin() as session:
                    retry_job_id, retry_ledger_id = self._r4_sent_job(session, retry_slug, stage='automated_application')
                    # Reset inbox cursor so FakeReadOnlyImap serves refetch UIDs cleanly.
                    state = auto_apply_inbox.get_or_create_inbox_state(
                        session, account_id=imap_account_id(imap_config()), folder='INBOX',
                    )
                    state.uidvalidity = uidvalidity
                    state.last_uid = base_uid + 50
                retry_parent = f'<sent-{retry_slug}@fictional-mailbox.invalid>'
                retry_cases = [
                    ('auto_submitted', base_uid + 20, _build_eml(
                        from_addr=f'talent@{retry_slug}.invalid',
                        subject='Re: Your application',
                        body_text=rejection_body,
                        message_id=f'<r21-retry-auto-{tag}@{retry_slug}.invalid>',
                        in_reply_to=retry_parent,
                        extra_headers={'Auto-Submitted': 'auto-replied'},
                        authenticated=authserv,
                    )),
                    ('bulk_or_auto_reply', base_uid + 21, _build_eml(
                        from_addr=f'talent@{retry_slug}.invalid',
                        subject='Re: Your application',
                        body_text=interview_body,
                        message_id=f'<r21-retry-bulk-{tag}@{retry_slug}.invalid>',
                        in_reply_to=retry_parent,
                        extra_headers={'List-Unsubscribe': '<mailto:unsub@example.invalid>'},
                        authenticated=authserv,
                    )),
                    ('out_of_office', base_uid + 22, _build_eml(
                        from_addr=f'talent@{retry_slug}.invalid',
                        subject='Out of office: Your application',
                        body_text=rejection_body,
                        message_id=f'<r21-retry-ooo-{tag}@{retry_slug}.invalid>',
                        in_reply_to=retry_parent,
                        authenticated=authserv,
                    )),
                ]
                retry_row_ids: list[tuple[int, str, bytes]] = []
                with self.factory.begin() as session:
                    for expected_reason, uid_val, raw in retry_cases:
                        parsed_tmp = parse_email_bytes(raw, uid=uid_val, uidvalidity=uidvalidity, folder='INBOX')
                        # Simulate a pending row in DB that did NOT record no_effect_reason yet.
                        pending_row = ApplicationEmail(
                            account_id=imap_account_id(imap_config()),
                            folder='INBOX',
                            uidvalidity=uidvalidity,
                            uid=uid_val,
                            message_id=parsed_tmp.message_id,
                            in_reply_to=retry_parent,
                            references=[retry_parent],
                            from_address=parsed_tmp.from_address,
                            from_domain=parsed_tmp.from_domain,
                            subject=parsed_tmp.subject,
                            received_at=now - timedelta(hours=1),
                            snippet=rejection_body,
                            kind='rejection',
                            confidence=0.9,
                            match_strength='strong',
                            needs_review_reason='pending_model',
                            auto_application_id=retry_ledger_id,
                            job_id=retry_job_id,
                            model_status='pending',
                            model_attempts=0,
                            model_next_attempt_at=now - timedelta(minutes=1),
                            no_effect_reason=None,
                            created_at=now - timedelta(hours=1),
                            updated_at=now - timedelta(hours=1),
                        )
                        session.add(pending_row)
                        session.flush()
                        retry_row_ids.append((pending_row.id, expected_reason, raw))

                imap_retry = FakeReadOnlyImap(
                    uidvalidity=uidvalidity,
                    messages_by_uid={uid_val: raw for _exp, uid_val, raw in retry_cases},
                )
                self.model_calls.clear()
                auto_apply_inbox.poll_inbox_once(
                    session_factory=self.factory,
                    imap_factory=lambda _c: imap_retry,
                    now=now,
                )
                self.assertEqual(self.model_calls, [])
                with self.factory() as session:
                    for rid, expected_reason, _raw in retry_row_ids:
                        row = session.get(ApplicationEmail, rid)
                        self.assertIsNone(row.model_status)
                        self.assertEqual(row.kind, 'other')
                        self.assertEqual(row.confidence, 0.3)
                        self.assertIsNone(row.needs_review_reason)
                        self.assertEqual(row.no_effect_reason, expected_reason)
                        self.assertFalse(row.applied)
                    self.assertEqual(self._stage(session, retry_job_id), 'automated_application')

                # Direct apply_model_verdict guard: even with a confirmed rejection verdict, never acts!
                with self.factory.begin() as session:
                    profile = session.get(UserProfile, self.profile_id)
                    direct_row = session.get(ApplicationEmail, retry_row_ids[0][0])
                    direct_row.no_effect_reason = None
                    direct_row.model_status = 'pending'
                    direct_row.kind = 'rejection'
                    direct_row.confidence = 0.9
                    direct_parsed = parse_email_bytes(
                        retry_cases[0][2], uid=retry_cases[0][1], uidvalidity=uidvalidity, folder='INBOX',
                    )
                    verdict_rej = auto_apply_inbox.ModelVerdict(
                        kind='rejection',
                        confidence=0.95,
                        evidence_quote=rejection_body,
                        addressed_to_applicant=True,
                        decision_is_current=True,
                    )
                    applied = auto_apply_inbox.apply_model_verdict(
                        session,
                        profile,
                        direct_row,
                        auto_apply_inbox.ModelInput(direct_row.id, direct_parsed, 'Backend Engineer', 'Co', is_retry=True),
                        verdict_rej,
                        now,
                    )
                    self.assertFalse(applied)
                    self.assertEqual(direct_row.kind, 'other')
                    self.assertEqual(direct_row.no_effect_reason, 'auto_submitted')
                    self.assertIsNone(direct_row.model_status)
                    self.assertFalse(direct_row.applied)
                with self.factory() as session:
                    self.assertEqual(self._stage(session, retry_job_id), 'automated_application')

                # --- Path C: Initial ingest via poll_inbox_once of no-effect emails ---
                init_slug = f'neinit{tag}'
                with self.factory.begin() as session:
                    init_job_id, _init_ledger_id = self._r4_sent_job(session, init_slug, stage='automated_application')
                    state = auto_apply_inbox.get_or_create_inbox_state(
                        session, account_id=imap_account_id(imap_config()), folder='INBOX',
                    )
                    state.uidvalidity = uidvalidity
                    state.last_uid = base_uid + 50
                init_parent = f'<sent-{init_slug}@fictional-mailbox.invalid>'
                init_raw_reply = _build_eml(
                    from_addr=f'talent@{init_slug}.invalid',
                    subject='Re: Your application',
                    body_text=rejection_body,
                    message_id=f'<r21-init-reply-{tag}@{init_slug}.invalid>',
                    in_reply_to=init_parent,
                    extra_headers={'Auto-Submitted': 'auto-replied'},
                    authenticated=authserv,
                )
                init_raw_domain = _build_eml(
                    from_addr=f'talent@{init_slug}.invalid',
                    subject='Your application update',
                    body_text=interview_body,
                    message_id=f'<r21-init-domain-{tag}@{init_slug}.invalid>',
                    extra_headers={'Precedence': 'bulk'},
                    authenticated=authserv,
                )
                imap_init = FakeReadOnlyImap(
                    uidvalidity=uidvalidity,
                    messages_by_uid={
                        base_uid + 51: init_raw_reply,
                        base_uid + 52: init_raw_domain,
                    },
                )
                self.model_calls.clear()
                auto_apply_inbox.poll_inbox_once(
                    session_factory=self.factory,
                    imap_factory=lambda _c: imap_init,
                    now=now + timedelta(minutes=5),
                )
                self.assertEqual(self.model_calls, [])
                with self.factory() as session:
                    for mid, expected_reason in (
                        (f'<r21-init-reply-{tag}@{init_slug}.invalid>', 'auto_submitted'),
                        (f'<r21-init-domain-{tag}@{init_slug}.invalid>', 'bulk_or_auto_reply'),
                    ):
                        row = session.scalar(select(ApplicationEmail).where(ApplicationEmail.message_id == mid))
                        self.assertIsNotNone(row)
                        self.assertEqual(row.kind, 'other')
                        self.assertEqual(row.no_effect_reason, expected_reason)
                        self.assertIsNone(row.model_status)
                        self.assertFalse(row.applied)
                    self.assertEqual(self._stage(session, init_job_id), 'automated_application')


    def test_r22_item3_bulk_dsn_bounce_has_no_automatic_effect(self):
        with self.factory.begin() as session:
            settings = auto_apply.get_or_create_settings(session)
            settings.enabled = True
            settings.mode = 'live'
            _c1, job1 = self._create_company_and_job(
                session,
                company_name='Nordlicht Optik GmbH',
                title='Optics Engineer',
                url='https://nordlicht-optik.invalid/jobs/1',
                domain='nordlicht-optik.invalid',
                app_email='bad-address@nordlicht-optik.invalid',
                stage='automated_application',
                auto_created=True,
            )
            ledger = self._create_sent_ledger(
                session, job1,
                company_name='Nordlicht Optik GmbH',
                target='bad-address@nordlicht-optik.invalid',
                message_id='<sent-nordlicht-1@fictional-mailbox.invalid>',
            )
            ledger_id = ledger.id

        dsn_raw = _build_dsn_bounce_eml(
            failed_recipient='bad-address@nordlicht-optik.invalid',
            original_message_id='<sent-nordlicht-1@fictional-mailbox.invalid>',
        ).decode().replace(
            'Auto-Submitted: auto-replied\r\n',
            'Auto-Submitted: auto-replied\r\nPrecedence: normal\r\nPrecedence: bulk\r\n',
            1,
        ).encode()
        with self.factory.begin() as session:
            stored = self._ingest(session, [parse_email_bytes(dsn_raw, uid=1)])
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].kind, 'bounce')
            self.assertEqual(stored[0].no_effect_reason, 'bulk_or_auto_reply')
            self.assertFalse(stored[0].applied)
            ledger = session.get(AutoApplication, ledger_id)
            self.assertEqual(ledger.state, 'sent')
            self.assertNotEqual(ledger.reason, 'bounced')


    # --- Round 25: UID identity within a generation, full raw digest across generations -------

    _R25_BODY = 'Thank you for your application. We will be in touch soon.'

    def _r25_raw(self, message_id: str | None, *, in_reply_to: str | None = None,
                 references: str | None = None, body_text: str | None = None) -> bytes:
        placeholder = '<r25-placeholder@r25-inbox.invalid>'
        raw = _build_eml(
            from_addr='talent@r25-inbox.invalid',
            subject='Your application',
            body_text=body_text or self._R25_BODY,
            message_id=placeholder,
            in_reply_to=in_reply_to,
            references=references,
        )
        if message_id is None:
            return b'\n'.join(
                line for line in raw.split(b'\n') if not line.lower().startswith(b'message-id:')
            )
        return raw.replace(placeholder.encode(), message_id.encode())

    def _r25_keys(self) -> list[tuple[int | None, int | None]]:
        with self.factory() as session:
            return [
                (row.uidvalidity, row.uid)
                for row in session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.id))
            ]

    def _r25_clear(self) -> None:
        with self.factory.begin() as session:
            session.execute(ApplicationEmail.__table__.delete())

    def test_r25_sol_reproductions_are_separate_rows(self):
        long_prefix = '<' + 'r' * 600
        shared = 'Thank you for your application. ' * 80
        cases = (
            ('added second parent',
             self._r25_raw('<r25-parent@r25-inbox.invalid>', in_reply_to='<sent-1@fictional-mailbox.invalid>'),
             self._r25_raw('<r25-parent@r25-inbox.invalid>',
                           in_reply_to='<sent-1@fictional-mailbox.invalid> <sent-2@fictional-mailbox.invalid>')),
            ('long IDs with a trailing comment',
             self._r25_raw(f'{long_prefix}-one@r25-inbox.invalid> (sent by the tracker)'),
             self._r25_raw(f'{long_prefix}-two@r25-inbox.invalid> (sent by the tracker)')),
            ('ID-less mails differing after 2,048 characters',
             self._r25_raw(None, body_text=shared + 'Reference A'),
             self._r25_raw(None, body_text=shared + 'Reference B')),
        )
        generations = (('same generation', 2500, 2500), ('after a UIDVALIDITY change', 2500, 2501))
        for name, first_raw, second_raw in cases:
            for generation, first_uv, second_uv in generations:
                with self.subTest(case=name, generation=generation):
                    self._r25_clear()
                    first = parse_email_bytes(first_raw, uid=1, uidvalidity=first_uv, folder='INBOX')
                    second = parse_email_bytes(second_raw, uid=2, uidvalidity=second_uv, folder='INBOX')
                    # After a UIDVALIDITY change the second message is a rescan (round 26 boundary).
                    boundary = 2 if second_uv != first_uv else None
                    with self.factory.begin() as session:
                        self.assertEqual(len(self._ingest(session, [first])), 1)
                        self.assertEqual(len(self._ingest(session, [second], rescan_boundary_uid=boundary)), 1)
                    # The first row keeps its delivery key; the second is a row of its own.
                    self.assertEqual(self._r25_keys(), [(first_uv, 1), (second_uv, 2)])

    def test_r25_two_uids_in_one_generation_are_two_rows_even_with_identical_bytes(self):
        raw = self._r25_raw('<r25-twice@r25-inbox.invalid>')
        with self.factory.begin() as session:
            rows = self._ingest(session, [
                parse_email_bytes(raw, uid=1, uidvalidity=2550, folder='INBOX'),
                parse_email_bytes(raw, uid=2, uidvalidity=2550, folder='INBOX'),
            ])
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].raw_sha256, rows[1].raw_sha256)
            # The duplicate Message-ID is only a review flag.
            self.assertEqual(rows[1].needs_review_reason, 'duplicate_message_id')
            # Rescanning the same generation is a delivery-key duplicate.
            self.assertEqual(self._ingest(session, [parse_email_bytes(raw, uid=2, uidvalidity=2550, folder='INBOX')]), [])
        # After a UIDVALIDITY change each copy re-keys one stored row; nothing is added.
        with self.factory.begin() as session:
            self.assertEqual(self._ingest(session, [
                parse_email_bytes(raw, uid=11, uidvalidity=2551, folder='INBOX'),
                parse_email_bytes(raw, uid=12, uidvalidity=2551, folder='INBOX'),
            ], rescan_boundary_uid=12), [])
        self.assertEqual(self._r25_keys(), [(2551, 11), (2551, 12)])

    def test_r25_uidvalidity_change_with_identical_raw_bytes_merges(self):
        raw = self._r25_raw('<r25-same@r25-inbox.invalid>', in_reply_to='<sent-1@fictional-mailbox.invalid>')
        original = parse_email_bytes(raw, uid=5, uidvalidity=2600, folder='INBOX')
        with self.factory.begin() as session:
            row = self._ingest(session, [original])[0]
            row_id = row.id
            # A decision the applicant made on this row must survive the merge.
            row.kind, row.resolved_by, row.ignored = 'other', 'user', True
            row.effect_record = {'note': 'kept'}
            session.flush()
            before = {
                column: getattr(row, column)
                for column in ('kind', 'confidence', 'match_strength', 'needs_review_reason', 'applied',
                               'effect_record', 'resolved_by', 'ignored', 'model_status', 'message_id',
                               'raw_sha256', 'created_at')
            }
        rescan = parse_email_bytes(raw, uid=41, uidvalidity=2601, folder='INBOX')
        self.assertEqual(rescan.raw_sha256, original.raw_sha256)
        with self.factory.begin() as session:
            self.assertEqual(self._ingest(session, [rescan], rescan_boundary_uid=41), [])
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count(ApplicationEmail.id))), 1)
            merged = session.get(ApplicationEmail, row_id)
            self.assertEqual((merged.folder, merged.uidvalidity, merged.uid), ('INBOX', 2601, 41))
            self.assertEqual({column: getattr(merged, column) for column in before}, before)

    def test_r25_uidvalidity_change_with_different_raw_bytes_inserts(self):
        raw = self._r25_raw('<r25-diff@r25-inbox.invalid>')
        # Only the raw bytes differ (extra whitespace in a header); the parsed content is the same.
        changed = raw.replace(b'Subject: Your application', b'Subject:  Your application')
        self.assertNotEqual(changed, raw)
        original = parse_email_bytes(raw, uid=5, uidvalidity=2700, folder='INBOX')
        rescan = parse_email_bytes(changed, uid=6, uidvalidity=2701, folder='INBOX')
        self.assertEqual((rescan.subject, rescan.message_id), (original.subject, original.message_id))
        with self.factory.begin() as session:
            self._ingest(session, [original])
            stored = self._ingest(session, [rescan], rescan_boundary_uid=6)
            self.assertEqual(len(stored), 1)
            # Round 26: a rescan that does not merge is review-only.
            self.assertEqual(stored[0].needs_review_reason, 'rescan_unverified')
        self.assertEqual(self._r25_keys(), [(2700, 5), (2701, 6)])
        self.assertNotEqual(rescan.raw_sha256, original.raw_sha256)

    def test_r25_truncated_fetch_never_merges(self):
        raw = self._r25_raw('<r25-cut@r25-inbox.invalid>')
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)

        def truncated(uid: int, uidvalidity: int):
            fetched = auto_apply_inbox_core.FetchedRawEmail(
                uid=uid, raw_bytes=None, size_bytes=len(raw), internal_date=now, too_large=True,
                header_bytes=raw[:200], quarantine='truncated',
            )
            return auto_apply_inbox_core.parse_too_large_email(
                fetched, folder='INBOX', uidvalidity=uidvalidity, fallback_received_at=now,
            )

        with self.factory.begin() as session:
            self._ingest(session, [parse_email_bytes(raw, uid=7, uidvalidity=2800, folder='INBOX')])
            # A truncated fetch of the same message in a new generation is a new row.
            cut = self._ingest(session, [truncated(7, 2801)], rescan_boundary_uid=7)
            self.assertEqual(len(cut), 1)
            self.assertIsNone(cut[0].raw_sha256)
            # Two truncated fetches never merge with each other either.
            self.assertEqual(len(self._ingest(session, [truncated(7, 2802)], rescan_boundary_uid=7)), 1)
        self.assertEqual(self._r25_keys(), [(2800, 7), (2801, 7), (2802, 7)])

    # --- Round 26: rescan boundary after a mailbox generation change ----------------------------

    _R26_REJECTION = 'Leider können wir Ihre Bewerbung nicht weiter berücksichtigen.'

    def _r26_env(self, *, authserv: bool, folder: str = 'INBOX') -> dict[str, str]:
        env = {**self._R4_ENV, 'RADIUS_APPLY_IMAP_FOLDER': folder}
        if authserv:
            env['RADIUS_APPLY_IMAP_AUTHSERV_ID'] = 'mx.fictional-mailbox.invalid'
        return env

    def _r26_poll(self, imap, env, *, now, max_messages=50):
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            return auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=now, max_messages=max_messages,
            )

    def _r26_state(self):
        with self.factory() as session:
            st = _inbox_state(session)
            return st.folder, st.uidvalidity, st.last_uid, st.rescan_boundary_uid

    def _r26_filler(self, slug: str) -> bytes:
        return _build_eml(
            from_addr=f'news@{slug}-letters.invalid', subject='Weekly digest', body_text='Nothing to see here.',
            message_id=f'<r26-filler-{slug}@{slug}-letters.invalid>',
        )

    def test_r26_sol_rescan_of_a_rewritten_rejection_is_review_only(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        cases = []
        for id_change in ('missing', 'rewritten'):
            for authserv in (True, False):
                for change in ('uidvalidity', 'folder'):
                    for page in ('first', 'second'):
                        cases.append((id_change, authserv, change, page))
        for index, (id_change, authserv, change, page) in enumerate(cases):
            slug = f'rescan{index}'
            with self.subTest(message_id=id_change, authserv=authserv, change=change, page=page):
                with self.factory.begin() as session:
                    job_id, _ledger_id = self._r4_sent_job(session, slug)
                self._fresh_mailbox_cursor()
                original = _build_eml(
                    from_addr=f'talent@{slug}.invalid', subject='Re: Ihre Bewerbung', body_text=self._R26_REJECTION,
                    message_id=f'<r26-reply-{slug}@{slug}.invalid>',
                    in_reply_to=f'<sent-{slug}@fictional-mailbox.invalid>',
                )
                uidvalidity = 5000 + index * 2
                self.model_impl = rule_echo_model
                self._r26_poll(
                    FakeReadOnlyImap(uidvalidity=uidvalidity, messages_by_uid={1: original}),
                    self._r26_env(authserv=authserv), now=t0,
                )
                with self.factory.begin() as session:
                    row = session.scalar(select(ApplicationEmail).where(ApplicationEmail.uidvalidity == uidvalidity))
                    self.assertTrue(row.applied)
                    self.assertEqual(self._stage(session, job_id), 'rejected')
                    original_id = row.id
                    # The applicant moves the Journey back.
                    session.scalar(select(JobApplication).where(JobApplication.job_id == job_id)).status = (
                        'automated_application'
                    )

                if id_change == 'missing':
                    copy = b'\n'.join(
                        line for line in original.split(b'\n') if not line.lower().startswith(b'message-id:')
                    )
                else:
                    copy = original.replace(
                        f'<r26-reply-{slug}@'.encode(), f'<r26-rewritten-{slug}@'.encode(),
                    )
                self.assertNotEqual(copy, original)
                if change == 'uidvalidity':
                    new_uidvalidity, env = uidvalidity + 1, self._r26_env(authserv=authserv)
                else:
                    new_uidvalidity, env = uidvalidity, self._r26_env(authserv=authserv, folder='Archive')
                messages = {7: copy} if page == 'first' else {6: self._r26_filler(slug), 7: copy}
                imap = FakeReadOnlyImap(uidvalidity=new_uidvalidity, messages_by_uid=messages)
                self.model_calls.clear()
                self._r26_poll(imap, env, now=t0 + timedelta(hours=1), max_messages=1)
                if page == 'second':
                    self.assertEqual(self._r26_state()[2:], (6, 7))
                    self._r26_poll(imap, env, now=t0 + timedelta(hours=2), max_messages=1)

                self.assertEqual(self.model_calls, [])
                self.assertIsNone(self._r26_state()[3])
                with self.factory() as session:
                    self.assertEqual(self._stage(session, job_id), 'automated_application')
                    rescanned = session.scalar(select(ApplicationEmail).where(
                        ApplicationEmail.uidvalidity == new_uidvalidity, ApplicationEmail.uid == 7,
                        ApplicationEmail.folder == env['RADIUS_APPLY_IMAP_FOLDER'],
                    ))
                    self.assertIsNotNone(rescanned)
                    self.assertNotEqual(rescanned.id, original_id)
                    self.assertEqual(rescanned.needs_review_reason, 'rescan_unverified')
                    self.assertFalse(rescanned.applied)
                    self.assertIsNone(rescanned.effect_record)
                    self.assertIsNone(rescanned.model_status)
                    listed = auto_apply_inbox.list_inbox_emails(session, filter_name='needs_review')
                    self.assertIn(rescanned.id, [item['id'] for item in listed['items']])

                # The applicant can still confirm it manually.
                with self.factory.begin() as session:
                    auto_apply_inbox.update_inbox_email(session, rescanned.id, confirm=True)
                with self.factory() as session:
                    self.assertEqual(self._stage(session, job_id), 'rejected')

    def test_r26_identical_delivery_after_the_rescan_is_a_new_row(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        with self.factory.begin() as session:
            job_id, _ledger_id = self._r4_sent_job(session, 'aftermath')
        raw = _build_eml(
            from_addr='talent@aftermath.invalid', subject='Re: Ihre Bewerbung', body_text=self._R26_REJECTION,
            message_id='<r26-twin@aftermath.invalid>', in_reply_to='<sent-aftermath@fictional-mailbox.invalid>',
        )
        env = self._r26_env(authserv=True)
        self._r26_poll(FakeReadOnlyImap(uidvalidity=5600, messages_by_uid={1: raw}), env, now=t0)
        with self.factory.begin() as session:
            old = session.scalars(select(ApplicationEmail)).one()
            old_id = old.id
            self.assertTrue(old.applied)
            session.scalar(select(JobApplication).where(JobApplication.job_id == job_id)).status = (
                'automated_application'
            )

        # The new generation no longer holds the message; the rescan covers its boundary at once.
        imap = FakeReadOnlyImap(uidvalidity=5601, messages_by_uid={4: self._r26_filler('aftermath')}, uidnext=7)
        self._r26_poll(imap, env, now=t0 + timedelta(hours=1))
        self.assertEqual(self._r26_state(), ('INBOX', 5601, 6, None))

        # A byte-identical copy delivered after the rescan is new mail: a row of its own, normal effects.
        imap.messages_by_uid[7] = raw
        self._r26_poll(imap, env, now=t0 + timedelta(hours=2))
        with self.factory() as session:
            old = session.get(ApplicationEmail, old_id)
            self.assertEqual((old.uidvalidity, old.uid), (5600, 1))
            new = session.scalar(select(ApplicationEmail).where(ApplicationEmail.uid == 7))
            self.assertNotEqual(new.id, old_id)
            self.assertEqual(new.raw_sha256, old.raw_sha256)
            self.assertEqual(new.needs_review_reason, 'duplicate_message_id')
            self.assertNotEqual(new.needs_review_reason, 'rescan_unverified')

    def test_r26_rescan_boundary_persists_across_polls(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        first = {uid: self._r26_filler(f'persist{uid}') for uid in (1, 2)}
        self._r26_poll(FakeReadOnlyImap(uidvalidity=5700, messages_by_uid=first), env, now=t0)
        self.assertEqual(self._r26_state(), ('INBOX', 5700, 2, None))

        # UIDVALIDITY changes; the server sends no UIDNEXT, so the boundary is the highest UID found.
        rescan = {uid: self._r26_filler(f'persist{uid}') for uid in (1, 2, 3)}
        imap = FakeReadOnlyImap(uidvalidity=5701, messages_by_uid=rescan)
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=5), max_messages=1)
        self.assertIn(('UID', 'SEARCH', None, 'ALL'), imap.commands)
        self.assertEqual(self._r26_state(), ('INBOX', 5701, 1, 3))
        # A failed poll keeps the boundary.
        broken = FakeReadOnlyImap(uidvalidity=5701, messages_by_uid=rescan, fail_fetch_uids={2: 'NO'})
        self._r26_poll(broken, env, now=t0 + timedelta(minutes=10), max_messages=1)
        self.assertEqual(self._r26_state(), ('INBOX', 5701, 1, 3))
        # A new mail arrives during the rescan (UID 4, beyond the boundary).
        imap.messages_by_uid[4] = _build_eml(
            from_addr='talent@persist-new.invalid', subject='Hello', body_text='A new message.',
            message_id='<r26-persist-new@persist-new.invalid>',
        )
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=15), max_messages=1)
        self.assertEqual(self._r26_state(), ('INBOX', 5701, 2, 3))
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=20), max_messages=1)
        self.assertEqual(self._r26_state(), ('INBOX', 5701, 3, None))
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=25), max_messages=1)
        self.assertEqual(self._r26_state(), ('INBOX', 5701, 4, None))
        with self.factory() as session:
            reasons = {
                row.uid: row.needs_review_reason
                for row in session.scalars(select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 5701))
            }
        # UIDs 1 and 2 merged on the digest; UID 3 is review-only; UID 4 is new mail.
        self.assertEqual(sorted(reasons), [1, 2, 3, 4])
        self.assertEqual(reasons[3], 'rescan_unverified')
        self.assertNotEqual(reasons[4], 'rescan_unverified')
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count(ApplicationEmail.id))), 4)

        # Round 28 (item 2): a first poll ever (no saved generation) records a boundary from UIDNEXT
        # too; once every UID up to it was read, the cursor covers it and the boundary is cleared.
        self._fresh_mailbox_cursor()
        fresh = FakeReadOnlyImap(uidvalidity=5800, messages_by_uid={9: self._r26_filler('fresh')}, uidnext=12)
        self._r26_poll(fresh, env, now=t0 + timedelta(minutes=30))
        self.assertEqual(self._r26_state(), ('INBOX', 5800, 11, None))
        self.assertNotIn(('UID', 'SEARCH', None, 'ALL'), fresh.commands)
        with self.factory() as session:
            fresh_row = session.scalars(select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 5800)).one()
            self.assertNotEqual(fresh_row.needs_review_reason, 'rescan_unverified')


    # --- Round 27: inbox poll robustness ------------------------------------------------------

    def _r27_state(self):
        with self.factory() as session:
            st = _inbox_state(session)
            return st.folder, st.uidvalidity, st.last_uid, st.rescan_boundary_uid, st.rescan_since

    def _r27_rejection(self, slug: str) -> bytes:
        return _build_eml(
            from_addr=f'talent@{slug}.invalid', subject='Re: Ihre Bewerbung', body_text=self._R26_REJECTION,
            message_id=f'<r27-reply-{slug}@{slug}.invalid>', in_reply_to=f'<sent-{slug}@fictional-mailbox.invalid>',
        )

    def test_r27_sol_retry_after_a_failed_first_fetch_does_not_merge_a_new_delivery(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        for index, authserv in enumerate((True, False)):
            slug = f'refetch{index}'
            with self.subTest(authserv=authserv):
                self._fresh_mailbox_cursor()
                with self.factory.begin() as session:
                    job_id, _ledger_id = self._r4_sent_job(session, slug)
                raw = self._r27_rejection(slug)
                env = self._r26_env(authserv=authserv)
                uidvalidity = 6000 + index * 2
                self._r26_poll(FakeReadOnlyImap(uidvalidity=uidvalidity, messages_by_uid={1: raw}), env, now=t0)
                with self.factory.begin() as session:
                    old = session.scalars(select(ApplicationEmail).where(ApplicationEmail.uidvalidity == uidvalidity)).one()
                    old_id = old.id
                    self.assertTrue(old.applied)
                    session.scalar(select(JobApplication).where(JobApplication.job_id == job_id)).status = (
                        'automated_application'
                    )

                # The generation changes; the first fetch after detection fails.
                imap = FakeReadOnlyImap(
                    uidvalidity=uidvalidity + 1, messages_by_uid={1: self._r26_filler(slug)}, uidnext=2,
                    fail_fetch_uids={1: 'NO'},
                )
                self._r26_poll(imap, env, now=t0 + timedelta(hours=1))
                # The generation, its boundary and the SINCE date were stored before the fetch.
                self.assertEqual(
                    self._r27_state(), ('INBOX', uidvalidity + 1, 0, 1, (t0 + timedelta(hours=1)).date() - timedelta(days=30)),
                )

                # A byte-identical copy is delivered after detection; the retry must treat it as new mail.
                imap.fail_fetch_uids.clear()
                imap.messages_by_uid[2] = raw
                imap.uidnext = 3
                self._r26_poll(imap, env, now=t0 + timedelta(hours=2))
                self.assertEqual(self._r27_state(), ('INBOX', uidvalidity + 1, 2, None, None))
                with self.factory() as session:
                    old = session.get(ApplicationEmail, old_id)
                    self.assertEqual((old.uidvalidity, old.uid), (uidvalidity, 1))
                    new = session.scalar(select(ApplicationEmail).where(
                        ApplicationEmail.uidvalidity == uidvalidity + 1, ApplicationEmail.uid == 2,
                    ))
                    self.assertIsNotNone(new)
                    self.assertNotEqual(new.id, old_id)
                    self.assertEqual(new.raw_sha256, old.raw_sha256)
                    self.assertNotEqual(new.needs_review_reason, 'rescan_unverified')
                    filler = session.scalar(select(ApplicationEmail).where(
                        ApplicationEmail.uidvalidity == uidvalidity + 1, ApplicationEmail.uid == 1,
                    ))
                    self.assertEqual(filler.needs_review_reason, 'rescan_unverified')

    def test_r27_sol_overlapping_initial_polls_reject_once(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        for index, authserv in enumerate((True, False)):
            slug = f'overlap{index}'
            with self.subTest(authserv=authserv):
                self._fresh_mailbox_cursor()
                with self.factory.begin() as session:
                    job_id, _ledger_id = self._r4_sent_job(session, slug)
                raw = self._r27_rejection(slug)
                env = self._r26_env(authserv=authserv)
                uidvalidity = 6100 + index * 2
                overlapping: list[dict] = []
                self.model_calls.clear()

                def connect_after_an_overlapping_poll(_cfg):
                    # A second initial poll runs while the first is already polling. The mailbox
                    # generation changes in between (a server rebuild).
                    overlapping.append(auto_apply_inbox.poll_inbox_once(
                        session_factory=self.factory, now=t0,
                        imap_factory=lambda _c: FakeReadOnlyImap(uidvalidity=uidvalidity, messages_by_uid={1: raw}),
                    ))
                    return FakeReadOnlyImap(uidvalidity=uidvalidity + 1, messages_by_uid={1: raw})

                with patch.dict(os.environ, _with_pg_env(env), clear=True):
                    result = auto_apply_inbox.poll_inbox_once(
                        session_factory=self.factory, imap_factory=connect_after_an_overlapping_poll, now=t0,
                    )
                self.assertEqual(overlapping[0].get('skipped'), 'poll_busy')
                self.assertEqual((overlapping[0]['fetched'], overlapping[0]['ingested']), (0, 0))
                self.assertEqual(result['ingested'], 1)
                self.assertEqual(len(self.model_calls), 1)
                with self.factory() as session:
                    rows = session.scalars(
                        select(ApplicationEmail).where(ApplicationEmail.from_domain == f'{slug}.invalid')
                    ).all()
                    self.assertEqual([(row.kind, row.applied) for row in rows], [('rejection', True)])
                    self.assertEqual(self._stage(session, job_id), 'rejected')

                # The lock is released after a poll, also after a failed one.
                again = FakeReadOnlyImap(uidvalidity=uidvalidity + 1, messages_by_uid={1: raw})
                with patch.dict(os.environ, _with_pg_env(env), clear=True):
                    with self.assertRaises(ImapPollError):
                        auto_apply_inbox.poll_inbox_once(
                            session_factory=self.factory, now=t0 + timedelta(minutes=5),
                            imap_factory=lambda _c: (_ for _ in ()).throw(OSError('connection refused')),
                        )
                after = self._r26_poll(again, env, now=t0 + timedelta(minutes=10))
                self.assertNotIn('skipped', after)
                self.assertIn(('UID', 'SEARCH', None, 'UID 2:*'), again.commands)

    def test_r27_sol_retry_across_midnight_still_fetches_the_oldest_day(self):
        before_midnight = datetime(2026, 12, 8, 23, 59, tzinfo=timezone.utc)
        after_midnight = before_midnight + timedelta(minutes=2)
        oldest_day = '08-Nov-2026'
        index = 0
        for start in ('first_poll', 'uidvalidity'):
            for authserv in (True, False):
                index += 1
                slug = f'midnight{index}'
                with self.subTest(start=start, authserv=authserv):
                    self._fresh_mailbox_cursor()
                    env = self._r26_env(authserv=authserv)
                    uidvalidity = 6200 + index * 2
                    if start == 'uidvalidity':
                        self._r26_poll(
                            FakeReadOnlyImap(uidvalidity=uidvalidity - 1, messages_by_uid={1: self._r26_filler(f'{slug}a')}),
                            env, now=before_midnight - timedelta(hours=1),
                        )
                    imap = FakeReadOnlyImap(
                        uidvalidity=uidvalidity,
                        messages_by_uid={5: self._r26_filler(slug), 6: self._r26_filler(f'{slug}b')},
                        internaldates_by_uid={5: f'{oldest_day} 12:00:00 +0000'},
                        uidnext=7 if start == 'uidvalidity' else None,
                        fail_fetch_uids={5: 'NO'},
                        honor_since=True,
                    )
                    self._r26_poll(imap, env, now=before_midnight)
                    self.assertIn(('UID', 'SEARCH', None, 'UID 1:6', 'SINCE', oldest_day), imap.commands)
                    # Round 28 (item 2): a first poll records a boundary too (SEARCH ALL without UIDNEXT).
                    boundary = 6
                    self.assertEqual(
                        self._r27_state(),
                        ('INBOX', uidvalidity, 0, boundary, before_midnight.date() - timedelta(days=30)),
                    )

                    # The retry after midnight searches the same day, so the oldest message is still read.
                    imap.fail_fetch_uids.clear()
                    imap.commands.clear()
                    self._r26_poll(imap, env, now=after_midnight)
                    self.assertIn(('UID', 'SEARCH', None, 'UID 1:6', 'SINCE', oldest_day), imap.commands)
                    self.assertEqual(self._r27_state(), ('INBOX', uidvalidity, 6, None, None))
                    with self.factory() as session:
                        uids = session.scalars(
                            select(ApplicationEmail.uid).where(ApplicationEmail.uidvalidity == uidvalidity)
                            .order_by(ApplicationEmail.uid)
                        ).all()
                    self.assertEqual(uids, [5, 6])

                    # Once the scan is done, later polls are incremental and store no SINCE date.
                    imap.commands.clear()
                    self._r26_poll(imap, env, now=after_midnight + timedelta(minutes=5))
                    self.assertIn(('UID', 'SEARCH', None, 'UID 7:*'), imap.commands)
                    self.assertIsNone(self._r27_state()[4])

    # --- Round 28: inbox scan correctness -------------------------------------------------------

    _R28_SECOND_USER = 'second-r28@fictional-mailbox.invalid'

    def _r28_state(self):
        with self.factory() as session:
            st = _inbox_state(session)
            return (
                st.account_id, st.uidvalidity, st.last_uid, st.rescan_boundary_uid, st.rescan_since,
                st.initial_scan, st.last_error,
            )

    def _r28_account(self, env) -> str:
        with patch.dict(os.environ, env, clear=True):
            return imap_account_id(imap_config())

    def test_r28_1_deadline_before_the_first_message_keeps_the_scan_pending(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        clock = [0.0]
        imap = _ClockImap(
            clock=clock, uidvalidity=7001, messages_by_uid={1: self._r26_filler('r28dl1'), 2: self._r26_filler('r28dl2')},
            uidnext=3, expire_after=lambda cmd, args: cmd == 'SEARCH' and args[1].endswith(':*'),
        )
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            result = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0, monotonic_fn=lambda: clock[0],
            )
        self.assertEqual(result['partial_error'], 'timeout')
        since = t0.date() - timedelta(days=30)
        self.assertEqual(self._r28_state(), (self._r28_account(env), 7001, 0, 2, since, True, 'timeout'))

        # The retry the next day still uses the stored SINCE date and completes the scan.
        clock[0] = 0.0
        imap.expire_after = lambda _cmd, _args: False
        imap.commands.clear()
        self._r26_poll(imap, env, now=t0 + timedelta(days=1))
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:2', 'SINCE', _imap_day(since)), imap.commands)
        self.assertEqual(self._r28_state(), (self._r28_account(env), 7001, 2, None, None, False, None))

    def test_r28_2_first_scan_reads_new_mail_whatever_its_date_and_is_not_review_only(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        with self.factory.begin() as session:
            job_id, _ledger_id = self._r4_sent_job(session, 'r28first')
        imap = FakeReadOnlyImap(
            uidvalidity=7101, messages_by_uid={1: self._r27_rejection('r28first'), 2: self._r26_filler('r28first')},
            uidnext=3, fail_fetch_uids={2: 'NO'}, honor_since=True,
        )
        self._r26_poll(imap, env, now=t0)
        since = t0.date() - timedelta(days=30)
        self.assertEqual(self._r28_state()[:6], (self._r28_account(env), 7101, 1, 2, since, True))
        with self.factory() as session:
            first = session.scalars(select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 7101)).one()
            # First-poll rules: the rejection below the first-scan boundary applies normally.
            self.assertNotEqual(first.needs_review_reason, 'rescan_unverified')
            self.assertTrue(first.applied)
            self.assertEqual(self._stage(session, job_id), 'rejected')

        # A mail moved into the folder after detection keeps an old INTERNALDATE; it is new mail.
        imap.fail_fetch_uids.clear()
        imap.messages_by_uid[3] = self._r26_filler('r28moved')
        imap.internaldates_by_uid[3] = '10-Jan-2026 09:00:00 +0000'
        imap.commands.clear()
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=5))
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:2', 'SINCE', _imap_day(since)), imap.commands)
        self.assertIn(('UID', 'SEARCH', None, 'UID 3:*'), imap.commands)
        self.assertEqual(self._r28_state()[:6], (self._r28_account(env), 7101, 3, None, None, False))
        with self.factory() as session:
            rows = session.scalars(
                select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 7101).order_by(ApplicationEmail.uid)
            ).all()
        self.assertEqual([row.uid for row in rows], [1, 2, 3])
        self.assertFalse(any(row.needs_review_reason == 'rescan_unverified' for row in rows))

    def test_r28_3_poll_lock_uses_its_own_connection_and_closes_it(self):
        params = {'ns': auto_apply.AUTO_APPLY_LOCK_NAMESPACE, 'key': auto_apply_inbox.AUTO_APPLY_INBOX_POLL_LOCK_KEY}
        lock_sql = text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = :ns AND objid = :key"
        )
        pool = self.engine.pool
        idle_before = pool.checkedin()
        with auto_apply_inbox._inbox_poll_lock(self.factory) as acquired:
            self.assertTrue(acquired)
            # No connection of the app pool is checked out (or held back) for the lock.
            self.assertEqual(pool.checkedout(), 0)
            self.assertEqual(pool.checkedin(), idle_before)
            with self.engine.connect() as other:
                self.assertEqual(other.scalar(lock_sql, params), 1)
                lock_pid = other.scalar(text(
                    "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND classid = :ns AND objid = :key"
                ), params)
                pooled_pids = {other.scalar(text('SELECT pg_backend_pid()'))}
            self.assertNotIn(lock_pid, pooled_pids)
        with self.engine.connect() as other:
            self.assertEqual(other.scalar(lock_sql, params), 0)
            # The lock connection was closed, not returned to any pool (its backend exits shortly after).
            for _attempt in range(100):
                alive = other.scalar(text('SELECT count(*) FROM pg_stat_activity WHERE pid = :pid'), {'pid': lock_pid})
                if not alive:
                    break
                time.sleep(0.05)
            self.assertEqual(alive, 0)

    def test_r28_4_account_change_starts_a_fresh_cursor(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env_a = self._r26_env(authserv=True)
        env_b = {**env_a, 'RADIUS_APPLY_IMAP_USER': self._R28_SECOND_USER}
        account_a, account_b = self._r28_account(env_a), self._r28_account(env_b)
        self.assertNotEqual(account_a, account_b)
        mailbox_a = {uid: self._r26_filler(f'r28a{uid}') for uid in (1, 2, 3)}
        self._r26_poll(FakeReadOnlyImap(uidvalidity=7201, messages_by_uid=mailbox_a), env_a, now=t0)
        self.assertEqual(self._r28_state()[:4], (account_a, 7201, 3, None))

        # Another account on a server that happens to report the same UIDVALIDITY and UIDs.
        mailbox_b = {uid: self._r26_filler(f'r28b{uid}') for uid in (1, 2)}
        imap_b = FakeReadOnlyImap(uidvalidity=7201, messages_by_uid=mailbox_b, uidnext=3)
        records: list[logging.LogRecord] = []

        class _Collect(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = _Collect(level=logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self._r26_poll(imap_b, env_b, now=t0 + timedelta(minutes=5))
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:2', 'SINCE', _imap_day(t0.date() - timedelta(days=30))), imap_b.commands)
        self.assertNotIn(('UID', 'SEARCH', None, 'UID 4:*'), imap_b.commands)
        self.assertEqual(self._r28_state()[:4], (account_b, 7201, 2, None))
        with self.factory() as session:
            rows = session.scalars(
                select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 7201)
                .order_by(ApplicationEmail.account_id, ApplicationEmail.uid)
            ).all()
            by_account = {}
            for row in rows:
                by_account.setdefault(row.account_id, []).append((row.uid, row.kind))
            self.assertEqual(sorted(by_account[account_a]), [(1, 'other'), (2, 'other'), (3, 'other')])
            # First-scan rules for the new account: stored rows, never review-only rescans.
            self.assertEqual(sorted(by_account[account_b]), [(1, 'other'), (2, 'other')])
            self.assertFalse(any(row.needs_review_reason == 'rescan_unverified' for row in rows))
            with patch.dict(os.environ, env_b, clear=True):
                status = auto_apply_inbox.inbox_status_json(session)
        # The username is never logged or returned (nor the account id).
        self.assertNotIn(self._R28_SECOND_USER, repr(status))
        self.assertNotIn(account_b, repr(status))
        for record in records:
            message = record.getMessage()
            self.assertNotIn(self._R28_SECOND_USER, message)
            self.assertNotIn('second-r28', message)

    def test_r28_4_delivery_key_and_digest_merge_are_scoped_to_the_account(self):
        now = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        account_a, account_b = 'a' * 32, 'b' * 32
        raw = self._r26_filler('r28key')

        def parsed(account_id: str, uidvalidity: int, uid: int = 1):
            return dataclass_replace(
                parse_email_bytes(raw, uid=uid, uidvalidity=uidvalidity, folder='INBOX'), account_id=account_id,
            )

        with self.factory.begin() as session:
            first = self._ingest(session, [parsed(account_a, 7301)], now=now)
            # The same (folder, uidvalidity, uid) in another account is another delivery.
            second = self._ingest(session, [parsed(account_b, 7301)], now=now)
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            self.assertNotEqual(second[0].kind, 'unparseable')
            self.assertEqual(second[0].account_id, account_b)
            # The same delivery in the same account is a duplicate.
            self.assertEqual(self._ingest(session, [parsed(account_b, 7301)], now=now), [])
        with self.factory() as session:
            keys = session.execute(
                select(ApplicationEmail.account_id, ApplicationEmail.uidvalidity, ApplicationEmail.uid)
                .where(ApplicationEmail.uidvalidity == 7301).order_by(ApplicationEmail.account_id)
            ).all()
        self.assertEqual([tuple(k) for k in keys], [(account_a, 7301, 1), (account_b, 7301, 1)])

        # A rescan in account C with the same raw bytes never re-keys a row of another account.
        account_c = 'c' * 32
        with self.factory.begin() as session:
            rescanned = self._ingest(session, [parsed(account_c, 7302, uid=4)], now=now, rescan_boundary_uid=4)
            self.assertEqual(len(rescanned), 1)
            self.assertEqual(rescanned[0].account_id, account_c)
            self.assertEqual(rescanned[0].needs_review_reason, 'rescan_unverified')
            # Within account B a rescan merges on the digest as before.
            merged = self._ingest(session, [parsed(account_b, 7303, uid=9)], now=now, rescan_boundary_uid=9)
            self.assertEqual(merged, [])
        with self.factory() as session:
            keys = session.execute(
                select(ApplicationEmail.account_id, ApplicationEmail.uidvalidity, ApplicationEmail.uid)
                .where(ApplicationEmail.raw_sha256 == hashlib.sha256(raw).hexdigest())
                .order_by(ApplicationEmail.account_id)
            ).all()
        self.assertEqual(
            [tuple(k) for k in keys], [(account_a, 7301, 1), (account_b, 7303, 9), (account_c, 7302, 4)],
        )

    def test_r28_4_model_retry_never_rereads_a_uid_of_another_account(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        mailbox = {uid: self._r26_filler(f'r28retry{uid}') for uid in (1, 2, 3)}
        imap = FakeReadOnlyImap(uidvalidity=7401, messages_by_uid=mailbox)
        self._r26_poll(imap, env, now=t0)
        self.assertEqual(self._r28_state()[1:3], (7401, 3))
        with self.factory.begin() as session:
            other = ApplicationEmail(
                account_id='d' * 32, folder='INBOX', uidvalidity=7401, uid=2,
                message_id='<r28-other-account@fictional.invalid>', from_address='talent@r28other.invalid',
                from_domain='r28other.invalid', subject='Re: Ihre Bewerbung', received_at=t0,
                snippet='', kind='rejection', confidence=0.9, match_strength='strong',
                needs_review_reason='pending_model', model_status='pending', model_attempts=1,
                model_next_attempt_at=t0, created_at=t0, updated_at=t0,
            )
            session.add(other)
            session.flush()
            other_id = other.id
        imap.commands.clear()
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=5))
        self.assertFalse(any(c[:3] == ('UID', 'FETCH', '2') for c in imap.commands))
        with self.factory() as session:
            row = session.get(ApplicationEmail, other_id)
            # The retry could not re-read the mail, which uses up one attempt.
            self.assertEqual(row.model_attempts, 2)

    # --- Round 29: per-account cursors, incremental persistence, transient DB errors -------------

    def _r29_state(self, account_id: str):
        with self.factory() as session:
            st = _inbox_state(session, account_id)
            return st.uidvalidity, st.last_uid, st.rescan_boundary_uid, st.last_error

    def _r29_rows(self, uidvalidity: int) -> list[tuple[int, str, str | None]]:
        with self.factory() as session:
            return [
                tuple(row) for row in session.execute(
                    select(ApplicationEmail.uid, ApplicationEmail.kind, ApplicationEmail.needs_review_reason)
                    .where(ApplicationEmail.uidvalidity == uidvalidity)
                    .order_by(ApplicationEmail.uid)
                ).all()
            ]

    @staticmethod
    def _r29_body_fetches(imap) -> list[int]:
        return [
            int(c[2]) for c in imap.commands
            if c[:2] == ('UID', 'FETCH') and str(c[3]).upper().startswith('(BODY.PEEK[]')
        ]

    def test_r29_1_each_account_keeps_its_own_cursor(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env_a = self._r26_env(authserv=True)
        env_b = {**env_a, 'RADIUS_APPLY_IMAP_USER': self._R28_SECOND_USER}
        account_a, account_b = self._r28_account(env_a), self._r28_account(env_b)
        mailbox_a = {uid: self._r26_filler(f'r29a{uid}') for uid in (1, 2, 3)}
        imap_a = FakeReadOnlyImap(uidvalidity=7931, messages_by_uid=mailbox_a, uidnext=4)
        self._r26_poll(imap_a, env_a, now=t0)

        # Account B's first scan stops at UID 2 (a transient fetch failure).
        imap_b = FakeReadOnlyImap(
            uidvalidity=7941, messages_by_uid={1: self._r26_filler('r29b1'), 2: self._r26_filler('r29b2')},
            uidnext=3, fail_fetch_uids={2: 'NO'},
        )
        self._r26_poll(imap_b, env_b, now=t0 + timedelta(minutes=5))
        self.assertEqual(self._r29_state(account_a), (7931, 3, None, None))
        self.assertEqual(self._r29_state(account_b), (7941, 1, 2, 'protocol_error'))
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyInboxState)), 2)
            # The status shows the active account's row only.
            with patch.dict(os.environ, env_a, clear=True):
                status_a = auto_apply_inbox.inbox_status_json(session)
            with patch.dict(os.environ, env_b, clear=True):
                status_b = auto_apply_inbox.inbox_status_json(session)
        self.assertEqual((status_a['last_error'], status_a['last_poll_at']), (None, t0.isoformat()))
        self.assertEqual((status_b['last_error'], status_b['last_poll_at']), ('protocol_error', None))
        self.assertNotIn(account_a, repr(status_a))
        self.assertNotIn(account_b, repr(status_b))

        # Back to A: its stored cursor resumes; only the new delivery is read, without a rescan.
        imap_a.messages_by_uid[4] = self._r26_filler('r29a4')
        imap_a.uidnext = 5
        imap_a.commands.clear()
        self._r26_poll(imap_a, env_a, now=t0 + timedelta(minutes=10))
        self.assertIn(('UID', 'SEARCH', None, 'UID 4:*'), imap_a.commands)
        self.assertFalse(any('SINCE' in command for command in imap_a.commands))
        self.assertEqual(self._r29_body_fetches(imap_a), [4])
        self.assertEqual(self._r29_state(account_a), (7931, 4, None, None))
        self.assertEqual(self._r29_state(account_b), (7941, 1, 2, 'protocol_error'))

        # Back to B: its pending first scan resumes at UID 2 under the first-scan rules.
        imap_b.fail_fetch_uids.clear()
        imap_b.commands.clear()
        self._r26_poll(imap_b, env_b, now=t0 + timedelta(minutes=15))
        self.assertEqual(self._r29_body_fetches(imap_b), [2])
        self.assertEqual(self._r29_state(account_b), (7941, 2, None, None))
        self.assertEqual(self._r29_rows(7941), [(1, 'other', None), (2, 'other', None)])

        # A's UIDVALIDITY changed while it was away: the generation-change rules apply (a boundary;
        # identical bytes merge, anything else below the boundary is review-only).
        imap_a2 = FakeReadOnlyImap(
            uidvalidity=7932, messages_by_uid={1: mailbox_a[1], 2: self._r26_filler('r29a-rewritten')}, uidnext=3,
        )
        self._r26_poll(imap_a2, env_a, now=t0 + timedelta(minutes=20))
        self.assertIn(('UID', 'SEARCH', None, 'UID 1:2', 'SINCE', _imap_day(t0.date() - timedelta(days=30))), imap_a2.commands)
        self.assertEqual(self._r29_state(account_a), (7932, 2, None, None))
        self.assertEqual(self._r29_rows(7932), [(1, 'other', None), (2, 'other', 'rescan_unverified')])
        self.assertEqual([uid for uid, _kind, _reason in self._r29_rows(7931)], [2, 3, 4])

    def test_r29_2_chunks_are_stored_and_the_cursor_advances_while_fetching(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        account = self._r28_account(env)
        factory = self.factory
        clock = [0.0]
        seen: dict[str, tuple[int, int]] = {}

        class Observing(FakeReadOnlyImap):
            def uid(imap_self, command, *args):
                if command.upper() == 'FETCH' and 'RFC822.SIZE' in str(args[1]) and args[0] in ('11', '21'):
                    with factory() as session:
                        seen[args[0]] = (
                            _inbox_state(session, account).last_uid,
                            session.scalar(
                                select(func.count(ApplicationEmail.id)).where(ApplicationEmail.uidvalidity == 7951)
                            ),
                        )
                result = super().uid(command, *args)
                if command.upper() == 'FETCH' and args[0] == '22' and str(args[1]).startswith('(BODY.PEEK[]'):
                    clock[0] = 10_000.0  # the deadline passes after UID 22 was fetched
                return result

        mailbox = {uid: self._r26_filler(f'r29chunk{uid}') for uid in range(1, 24)}
        imap = Observing(uidvalidity=7951, messages_by_uid=mailbox, uidnext=24)
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            result = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0, monotonic_fn=lambda: clock[0],
            )
        # Each message was committed, and the cursor moved past it, before the next fetch.
        self.assertEqual(seen, {'11': (10, 10), '21': (20, 20)})
        self.assertEqual(result['partial_error'], 'timeout')
        # Round 30 (item 1): UID 22, whose fetch completed after the deadline, is still stored.
        self.assertEqual(self._r29_state(account), (7951, 22, 23, 'timeout'))
        self.assertEqual([uid for uid, _kind, _reason in self._r29_rows(7951)], list(range(1, 23)))

        # The next poll resumes from the committed cursor.
        clock[0] = 0.0
        imap.commands.clear()
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=5))
        self.assertEqual(self._r29_body_fetches(imap), [23])
        self.assertEqual(self._r29_state(account), (7951, 23, None, None))
        self.assertEqual([uid for uid, _kind, _reason in self._r29_rows(7951)], list(range(1, 24)))

    def test_r29_2_model_checks_share_the_poll_deadline_and_carry_over(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        with self.factory.begin() as session:
            job_a, _ledger_a = self._r4_sent_job(session, 'r29mdla')
            job_b, _ledger_b = self._r4_sent_job(session, 'r29mdlb')
        imap = FakeReadOnlyImap(
            uidvalidity=7961, messages_by_uid={1: self._r27_rejection('r29mdla'), 2: self._r27_rejection('r29mdlb')},
            uidnext=3,
        )
        clock = [0.0]

        def slow_model(prompt, schema):
            clock[0] = 10_000.0  # the first check uses up the rest of the poll's budget
            return rule_echo_model(prompt, schema)

        self.model_impl = slow_model
        with patch.dict(os.environ, _with_pg_env(env), clear=True):
            result = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0, monotonic_fn=lambda: clock[0],
            )
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(result['model_checked'], 1)
        with self.factory() as session:
            rows = session.scalars(
                select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 7961).order_by(ApplicationEmail.uid)
            ).all()
            self.assertEqual([row.model_status for row in rows], ['confirmed', 'pending'])
            self.assertLessEqual(rows[1].model_next_attempt_at, t0)
            self.assertEqual(rows[1].model_attempts, 0)
            self.assertEqual((self._stage(session, job_a), self._stage(session, job_b)), ('rejected', 'automated_application'))

        # The pending check carries over to the next poll.
        clock[0] = 0.0
        self.model_impl = rule_echo_model
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=5))
        self.assertEqual(len(self.model_calls), 2)
        with self.factory() as session:
            self.assertEqual(self._stage(session, job_b), 'rejected')

    def test_r29_3_transient_database_errors_stop_before_the_uid(self):
        import psycopg
        from sqlalchemy.exc import OperationalError

        self._db_errors_stop_before_the_uid(7971, (
            ('serialization_failure', OperationalError, psycopg.errors.SerializationFailure),
            ('deadlock', OperationalError, psycopg.errors.DeadlockDetected),
            ('lock_timeout', OperationalError, psycopg.errors.LockNotAvailable),
            ('query_canceled', OperationalError, psycopg.errors.QueryCanceled),
            ('connection', OperationalError, psycopg.OperationalError),
        ))

    def _db_errors_stop_before_the_uid(self, first_uidvalidity: int, cases) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        account = self._r28_account(env)
        real_ingest_one = auto_apply_inbox._ingest_one
        for index, (name, wrapper_cls, orig_cls) in enumerate(cases):
            with self.subTest(name):
                self._fresh_mailbox_cursor()
                uidvalidity = first_uidvalidity + index
                mailbox = {uid: self._r26_filler(f'dberr{uidvalidity}u{uid}') for uid in range(1, 14)}
                imap = FakeReadOnlyImap(uidvalidity=uidvalidity, messages_by_uid=mailbox, uidnext=14)
                failures = [0]

                def failing(session, parsed, *, _wrapper=wrapper_cls, _orig_cls=orig_cls, **kwargs):
                    if parsed.uid == 12 and failures[0] == 0:
                        failures[0] += 1
                        raise _wrapper('INSERT INTO application_emails', {}, _orig_cls('database error'))
                    return real_ingest_one(session, parsed, **kwargs)

                with patch.object(auto_apply_inbox, '_ingest_one', side_effect=failing):
                    result = self._r26_poll(imap, env, now=t0)
                self.assertEqual(result['partial_error'], 'db')
                # Stopped before UID 12: UID 11 is stored, nothing is quarantined, UID 13 waits.
                self.assertEqual(self._r29_state(account), (uidvalidity, 11, 13, 'db'))
                self.assertEqual(
                    [(uid, kind) for uid, kind, _reason in self._r29_rows(uidvalidity)],
                    [(uid, 'other') for uid in range(1, 12)],
                )

                imap.commands.clear()
                result = self._r26_poll(imap, env, now=t0 + timedelta(minutes=5))
                self.assertIsNone(result['partial_error'])
                self.assertEqual(self._r29_body_fetches(imap), [12, 13])
                self.assertEqual(self._r29_state(account), (uidvalidity, 13, None, None))
                self.assertEqual(
                    [(uid, kind) for uid, kind, _reason in self._r29_rows(uidvalidity)],
                    [(uid, 'other') for uid in range(1, 14)],
                )

    # --- Round 30: inbox progress and error classes ----------------------------------------------

    def test_r30_1_slow_bodies_still_make_progress_on_every_poll(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        account = self._r28_account(env)
        factory = self.factory
        clock = [0.0]
        cursor_before_body: list[tuple[int, int]] = []

        class SlowBodies(FakeReadOnlyImap):
            def uid(imap_self, command, *args):
                is_body = command.upper() == 'FETCH' and str(args[1]).upper().startswith('(BODY.PEEK[]')
                if is_body:
                    with factory() as session:
                        cursor_before_body.append((int(args[0]), _inbox_state(session, account).last_uid))
                result = super().uid(command, *args)
                if is_body:
                    clock[0] += 7.0  # every body fetch takes 7 s of the poll's 60 s budget
                return result

        mailbox = {uid: self._r26_filler(f'r30slow{uid}') for uid in range(1, 21)}
        imap = SlowBodies(uidvalidity=8101, messages_by_uid=mailbox, uidnext=21)
        progress = []
        for poll in range(3):
            imap.commands.clear()
            with patch.dict(os.environ, _with_pg_env(env), clear=True):
                result = auto_apply_inbox.poll_inbox_once(
                    session_factory=self.factory, imap_factory=lambda _c: imap, now=t0 + timedelta(minutes=5 * poll),
                    monotonic_fn=lambda: clock[0], budget_seconds=60.0,
                )
            progress.append((result['partial_error'], self._r29_body_fetches(imap), self._r29_state(account)[1]))
        # Nine bodies fit in each poll; the ninth finishes after the deadline and is stored anyway.
        self.assertEqual(progress, [
            ('timeout', list(range(1, 10)), 9),
            ('timeout', list(range(10, 19)), 18),
            (None, [19, 20], 20),
        ])
        # Every message was committed, and the cursor moved past it, before the next body was fetched.
        self.assertEqual(cursor_before_body, [(uid, uid - 1) for uid in range(1, 21)])
        self.assertEqual([uid for uid, _kind, _reason in self._r29_rows(8101)], list(range(1, 21)))
        self.assertEqual(self._r29_state(account), (8101, 20, None, None))

    def test_r30_2_database_errors_that_are_not_the_messages_fault_are_retried(self):
        import psycopg
        from sqlalchemy.exc import DBAPIError, InternalError, OperationalError

        self._db_errors_stop_before_the_uid(8201, (
            ('disk_full_53100', OperationalError, psycopg.errors.DiskFull),
            ('out_of_memory_53200', OperationalError, psycopg.errors.OutOfMemory),
            ('object_state_55000', OperationalError, psycopg.errors.ObjectNotInPrerequisiteState),
            ('io_error_58030', OperationalError, psycopg.errors.IoError),
            ('internal_XX000', InternalError, psycopg.errors.InternalError_),
            ('unknown', DBAPIError, RuntimeError),
        ))

    def test_r30_2_data_and_integrity_errors_are_still_quarantined(self):
        import psycopg
        from sqlalchemy.exc import DataError, IntegrityError

        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        account = self._r28_account(env)
        real_ingest_one = auto_apply_inbox._ingest_one
        cases = (
            ('data_22001', DataError, psycopg.errors.StringDataRightTruncation),
            ('not_null_23502', IntegrityError, psycopg.errors.NotNullViolation),
        )
        for index, (name, wrapper_cls, orig_cls) in enumerate(cases):
            with self.subTest(name):
                self._fresh_mailbox_cursor()
                uidvalidity = 8251 + index
                mailbox = {uid: self._r26_filler(f'r30q{index}u{uid}') for uid in range(1, 4)}
                imap = FakeReadOnlyImap(uidvalidity=uidvalidity, messages_by_uid=mailbox, uidnext=4)

                def failing(session, parsed, *, _wrapper=wrapper_cls, _orig_cls=orig_cls, **kwargs):
                    if parsed.uid == 2:
                        raise _wrapper('INSERT INTO application_emails', {}, _orig_cls('bad value'))
                    return real_ingest_one(session, parsed, **kwargs)

                with patch.object(auto_apply_inbox, '_ingest_one', side_effect=failing):
                    result = self._r26_poll(imap, env, now=t0)
                self.assertIsNone(result['partial_error'])
                self.assertEqual(self._r29_state(account), (uidvalidity, 3, None, None))
                self.assertEqual(
                    [(uid, kind) for uid, kind, _reason in self._r29_rows(uidvalidity)],
                    [(1, 'other'), (2, 'unparseable'), (3, 'other')],
                )

    def test_r30_3_a_copy_of_an_applied_mail_in_another_folder_is_review_only(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        for index, message_id in enumerate(('missing', 'reliable')):
            slug = f'r30copy{index}'
            with self.subTest(message_id=message_id):
                self._fresh_mailbox_cursor()
                with self.factory.begin() as session:
                    job_id, _ledger_id = self._r4_sent_job(session, slug)
                original = self._r27_rejection(slug)
                if message_id == 'missing':
                    original = b'\n'.join(
                        line for line in original.split(b'\n') if not line.lower().startswith(b'message-id:')
                    )
                inbox_env = self._r26_env(authserv=True)
                archive_env = self._r26_env(authserv=True, folder='Archive')
                uidvalidity = 8301 + index * 2
                self.model_impl = rule_echo_model

                # The reply arrives in INBOX and applies its rejection.
                self._r26_poll(
                    FakeReadOnlyImap(uidvalidity=uidvalidity, messages_by_uid={1: original}, uidnext=2),
                    inbox_env, now=t0,
                )
                with self.factory.begin() as session:
                    first = session.scalar(select(ApplicationEmail).where(
                        ApplicationEmail.uidvalidity == uidvalidity, ApplicationEmail.folder == 'INBOX',
                    ))
                    self.assertTrue(first.applied)
                    self.assertEqual(self._stage(session, job_id), 'rejected')
                    first_id, digest = first.id, first.raw_sha256
                    # The applicant moves the Journey back.
                    session.scalar(select(JobApplication).where(JobApplication.job_id == job_id)).status = (
                        'automated_application'
                    )

                # The same account now reads Archive; a filter later copies the reply there as a new
                # delivery (above the rescan boundary, so it is not a rescan).
                archive = FakeReadOnlyImap(
                    uidvalidity=uidvalidity + 1, messages_by_uid={1: self._r26_filler(slug)}, uidnext=2,
                )
                self._r26_poll(archive, archive_env, now=t0 + timedelta(minutes=5))
                archive.messages_by_uid[2] = original
                archive.uidnext = 3
                self.model_calls.clear()
                self._r26_poll(archive, archive_env, now=t0 + timedelta(minutes=10))

                self.assertEqual(self.model_calls, [])
                with self.factory() as session:
                    self.assertEqual(self._stage(session, job_id), 'automated_application')
                    rows = session.scalars(
                        select(ApplicationEmail).where(ApplicationEmail.raw_sha256 == digest)
                        .order_by(ApplicationEmail.id)
                    ).all()
                    # Both rows are kept.
                    self.assertEqual([(row.folder, row.uid) for row in rows], [('INBOX', 1), ('Archive', 2)])
                    self.assertEqual(rows[0].id, first_id)
                    self.assertTrue(rows[0].applied)
                    copy = rows[1]
                    self.assertEqual(
                        copy.needs_review_reason,
                        'possible_copy' if message_id == 'missing' else 'duplicate_message_id',
                    )
                    self.assertFalse(copy.applied)
                    self.assertIsNone(copy.effect_record)
                    self.assertIsNone(copy.model_status)
                    listed = auto_apply_inbox.list_inbox_emails(session, filter_name='needs_review')
                    self.assertIn(copy.id, [item['id'] for item in listed['items']])

    def test_r30_3_a_copy_of_an_unapplied_mail_or_of_another_account_is_not_flagged(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        raw = b'\n'.join(
            line for line in self._r26_filler('r30plain').split(b'\n') if not line.lower().startswith(b'message-id:')
        )

        def parsed(account_id: str, folder: str, uid: int):
            return dataclass_replace(
                parse_email_bytes(raw, uid=uid, uidvalidity=8401, folder=folder), account_id=account_id,
            )

        account_a, account_b = 'a' * 32, 'b' * 32
        with self.factory.begin() as session:
            first = self._ingest(session, [parsed(account_a, 'INBOX', 1)], now=t0)
            self.assertFalse(first[0].applied)
            # The stored copy had no effect: a copy in another folder is an ordinary row.
            copy = self._ingest(session, [parsed(account_a, 'Archive', 2)], now=t0)
            self.assertIsNone(copy[0].needs_review_reason)
            # Mark the first one applied: only copies in the same account are flagged.
            first[0].applied = True
            session.flush()
            other_account = self._ingest(session, [parsed(account_b, 'Archive', 3)], now=t0)
            self.assertIsNone(other_account[0].needs_review_reason)
            same_folder = self._ingest(session, [parsed(account_a, 'INBOX', 4)], now=t0)
            self.assertIsNone(same_folder[0].needs_review_reason)
            flagged = self._ingest(session, [parsed(account_a, 'Spam', 5)], now=t0)
            self.assertEqual(flagged[0].needs_review_reason, 'possible_copy')

    def test_r30_4_the_deadline_is_checked_right_before_each_model_call(self):
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        env = self._r26_env(authserv=True)
        with self.factory.begin() as session:
            job_id, _ledger_id = self._r4_sent_job(session, 'r30mdl')
        imap = FakeReadOnlyImap(uidvalidity=8501, messages_by_uid={1: self._r27_rejection('r30mdl')}, uidnext=2)
        clock = [0.0]
        real_still_enabled = auto_apply_inbox.inbox_still_enabled

        def slow_still_enabled(session_factory):
            clock[0] = 10_000.0  # the pre-check before the call uses up the rest of the budget
            return real_still_enabled(session_factory)

        self.model_impl = rule_echo_model
        with patch.dict(os.environ, _with_pg_env(env), clear=True), \
                patch.object(auto_apply_inbox, 'inbox_still_enabled', side_effect=slow_still_enabled):
            result = auto_apply_inbox.poll_inbox_once(
                session_factory=self.factory, imap_factory=lambda _c: imap, now=t0, monotonic_fn=lambda: clock[0],
            )
        self.assertEqual(self.model_calls, [])
        self.assertEqual(result['model_checked'], 0)
        with self.factory() as session:
            row = session.scalar(select(ApplicationEmail).where(ApplicationEmail.uidvalidity == 8501))
            self.assertEqual((row.model_status, row.model_attempts), ('pending', 0))
            self.assertLessEqual(row.model_next_attempt_at, t0)
            self.assertEqual(self._stage(session, job_id), 'automated_application')

        # The pending check runs on the next poll.
        clock[0] = 0.0
        self._r26_poll(imap, env, now=t0 + timedelta(minutes=5))
        self.assertEqual(len(self.model_calls), 1)
        with self.factory() as session:
            self.assertEqual(self._stage(session, job_id), 'rejected')


class AutoApplyInboxReview29PureTests(unittest.TestCase):
    def test_r30_1_fetch_hands_over_each_message_before_fetching_the_next(self):
        imap = FakeReadOnlyImap(uidvalidity=2901, messages_by_uid={u: _r28_mail(u) for u in range(1, 24)}, uidnext=24)
        chunks: list[tuple[list[int], int, int]] = []

        def on_messages(messages, uidvalidity):
            fetched = [
                int(c[2]) for c in imap.commands
                if c[:2] == ('UID', 'FETCH') and str(c[3]).startswith('(BODY.PEEK[]')
            ]
            chunks.append(([m.uid for m in messages], uidvalidity, fetched[-1]))
            return True

        batch = fetch_new_emails(
            _R28_CFG, now=_R28_NOW, imap_factory=lambda _c: imap, saved_uidvalidity=None, saved_last_uid=0,
            on_messages=on_messages,
        )
        # Round 30 (item 1): a chunk size of 1, each handed over right after its own body fetch.
        self.assertEqual(chunks, [([uid], 2901, uid) for uid in range(1, 24)])
        self.assertFalse(batch.stopped)
        self.assertEqual(batch.last_uid, 23)

    def test_r29_2_a_refused_chunk_stops_the_fetch_loop(self):
        imap = FakeReadOnlyImap(uidvalidity=2902, messages_by_uid={u: _r28_mail(u) for u in range(1, 24)}, uidnext=24)
        batch = fetch_new_emails(
            _R28_CFG, now=_R28_NOW, imap_factory=lambda _c: imap, saved_uidvalidity=None, saved_last_uid=0,
            on_messages=lambda messages, _uidvalidity: messages[0].uid != 11,
        )
        self.assertTrue(batch.stopped)
        self.assertEqual(max(int(c[2]) for c in imap.commands if c[:2] == ('UID', 'FETCH')), 11)
        # The boundary was not covered, so the scan stays pending.
        self.assertEqual((batch.last_uid, batch.rescan_boundary_uid), (11, 23))

    def test_r30_2_only_data_and_integrity_errors_are_message_specific(self):
        import psycopg
        from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, InternalError, OperationalError

        def wrap(cls, orig):
            return cls('INSERT INTO application_emails', {}, orig)

        for error in (
            wrap(DataError, psycopg.errors.StringDataRightTruncation('x')),  # 22001
            wrap(DataError, psycopg.errors.InvalidTextRepresentation('x')),  # 22P02
            wrap(IntegrityError, psycopg.errors.UniqueViolation('x')),  # 23505
            wrap(IntegrityError, psycopg.errors.NotNullViolation('x')),  # 23502
        ):
            with self.subTest(type(error.orig).__name__):
                self.assertTrue(auto_apply_inbox.is_message_specific_db_error(error))
        for error in (
            wrap(OperationalError, psycopg.errors.SerializationFailure('x')),  # 40001
            wrap(OperationalError, psycopg.errors.DeadlockDetected('x')),  # 40P01
            wrap(OperationalError, psycopg.errors.LockNotAvailable('x')),  # 55P03
            wrap(OperationalError, psycopg.errors.ObjectNotInPrerequisiteState('x')),  # 55000
            wrap(OperationalError, psycopg.errors.QueryCanceled('x')),  # 57014
            wrap(OperationalError, psycopg.errors.AdminShutdown('x')),  # 57P01
            wrap(OperationalError, psycopg.errors.DiskFull('x')),  # 53100
            wrap(OperationalError, psycopg.errors.OutOfMemory('x')),  # 53200
            wrap(OperationalError, psycopg.errors.IoError('x')),  # 58030
            wrap(InternalError, psycopg.errors.InternalError_('x')),  # XX000
            wrap(OperationalError, psycopg.errors.ConnectionException('x')),  # 08000
            wrap(OperationalError, psycopg.OperationalError('connection lost')),  # no SQLSTATE
            wrap(DBAPIError, RuntimeError('unknown driver error')),  # unknown
        ):
            with self.subTest(type(error.orig).__name__):
                self.assertFalse(auto_apply_inbox.is_message_specific_db_error(error))
        self.assertFalse(auto_apply_inbox.is_message_specific_db_error(ValueError('not a database error')))
        self.assertIn('db', IMAP_ERROR_CATEGORIES)

if __name__ == '__main__':
    unittest.main()
