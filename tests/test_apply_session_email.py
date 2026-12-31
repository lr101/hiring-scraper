from __future__ import annotations

import asyncio
import contextlib
import email
from email import policy
import os
import smtplib
import unittest
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from hiring_scraper.app import (
    apply_session,
    auto_apply,
    auto_apply_browser,
)
from hiring_scraper.app.models import (
    ApplicationMomentumEvent,
    AutoApplySendReceipt,
    Job,
    JobApplication,
    UserProfile,
)
from tests.test_auto_apply import (
    APPLY_FROM,
    AutoApplyPostgresTestCase,
    FakeSmtp,
    GATE_OFF_ENV,
    LIVE_ENV,
    SMTP_ENV,
)


class FakeImap:
    def __init__(self, *, folder: str = 'Gesendet'):
        self.folder = folder
        self.appended: list[tuple[str, bytes]] = []

    def __call__(self, _cfg):
        return self

    def login(self, _user, _password):
        return 'OK', [b'LOGIN completed']

    def list(self, *_args):
        return 'OK', [f'(\\HasNoChildren \\Sent) "/" "{self.folder}"'.encode()]

    def append(self, folder, flags, _date_time, message):
        self.appended.append((folder, message))
        return 'OK', [b'APPEND completed']

    def logout(self):
        return 'BYE', [b'bye']


class InteractiveEmailUnitTests(unittest.TestCase):
    def test_default_email_drops_salary_and_start_date_unless_posting_asks(self):
        letter = {'salutation': {'text': 'Sehr geehrte Frau Berg,'}, 'email_body':
                  'ich bin Eli und lebe in Hamburg.\n\nLebenslauf und Anschreiben finden Sie im Anhang. '
                  'Meine Gehaltsvorstellung liegt bei 60.000 EUR. Ich bin ab dem 15.01.2027 verfügbar ab Januar. '
                  'Ich freue mich auf ein Gespräch.'}
        _, body = auto_apply.compose_application_email_content(
            job_title='Innovationsmanager Einkauf', language='de', letter_body=letter,
            applicant_name='Eli Example', job_description='Wir suchen Verstärkung im Einkauf.')
        self.assertNotIn('60.000', body)
        self.assertNotIn('2027', body)
        self.assertIn('ich bin Eli und lebe in Hamburg.', body)
        self.assertIn('Ich freue mich auf ein Gespräch.', body)

        _, asked = auto_apply.compose_application_email_content(
            job_title='Innovationsmanager Einkauf', language='de', letter_body=letter,
            applicant_name='Eli Example',
            job_description='Bitte nennen Sie Ihre Gehaltsvorstellung und den frühestmöglichen Eintrittstermin.')
        self.assertIn('60.000 EUR', asked)
        self.assertIn('15.01.2027', asked)

    def test_drop_unrequested_terms_handles_german_ordinal_dates_and_preserves_attachments(self):
        from hiring_scraper.documents import editorial

        merged_body = (
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT.\n\n'
            'Lebenslauf und Anschreiben habe ich angehängt, dazu nenne ich meinen möglichen '
            'Eintrittstermin am 15. Januar 2027 und meine Gehaltsvorstellung von 60.000 EUR pro Jahr. '
            'Über ein Gespräch freue ich mich sehr.'
        )
        self.assertEqual(
            editorial.sentences(merged_body.split('\n\n')[1]),
            [
                'Lebenslauf und Anschreiben habe ich angehängt, dazu nenne ich meinen möglichen '
                'Eintrittstermin am 15. Januar 2027 und meine Gehaltsvorstellung von 60.000 EUR pro Jahr.',
                'Über ein Gespräch freue ich mich sehr.',
            ],
        )
        for desc, expect_salary, expect_start in (
            ('Wir suchen Projektleitung.', False, False),
            ('Bitte nennen Sie Ihren frühestmöglichen Eintrittstermin.', False, False),
            ('Bitte nennen Sie Ihre Gehaltsvorstellung.', False, False),
            ('Bitte nennen Sie Eintrittstermin und Gehaltsvorstellung.', True, True),
        ):
            filtered = auto_apply.drop_unrequested_terms(merged_body, desc)
            self.assertIn('Lebenslauf und Anschreiben habe ich angehängt.', filtered if not (expect_salary and expect_start) else filtered.replace(',', '.'))
            self.assertNotIn('am 15.', filtered if not expect_start else '')
            self.assertEqual('60.000 EUR' in filtered, expect_salary)
            self.assertEqual('15. Januar 2027' in filtered, expect_start)
            self.assertIn('Über ein Gespräch freue ich mich sehr.', filtered)

        split_body = (
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT.\n\n'
            'Lebenslauf und Anschreiben finden Sie im Anhang. '
            'Ich kann am 15. Januar 2027 beginnen. '
            'Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr. '
            'Über ein Gespräch freue ich mich sehr.'
        )
        start_only = auto_apply.drop_unrequested_terms(split_body, 'Bitte nennen Sie Ihren Eintrittstermin.')
        self.assertIn('Lebenslauf und Anschreiben finden Sie im Anhang.', start_only)
        self.assertIn('Ich kann am 15. Januar 2027 beginnen.', start_only)
        self.assertNotIn('60.000 EUR', start_only)
        salary_only = auto_apply.drop_unrequested_terms(split_body, 'Bitte nennen Sie Ihre Gehaltsvorstellung.')
        self.assertIn('Lebenslauf und Anschreiben finden Sie im Anhang.', salary_only)
        self.assertNotIn('15. Januar 2027', salary_only)
        self.assertIn('60.000 EUR', salary_only)

        # Standard German closing invitation ("stehe ich Ihnen für ein Gespräch zur Verfügung") MUST survive,
        # abbreviated dates ("1. Jan. 2027") and "z. B." stay in one sentence, and English numeric/date commas
        # ("$65,000" / "June 1, 2027") are never split into stray fragments.
        self.assertEqual(
            editorial.sentences('Mein Eintrittstermin ist der 1. Jan. 2027. Ich habe z. B. Workshops geleitet.'),
            ['Mein Eintrittstermin ist der 1. Jan. 2027.', 'Ich habe z. B. Workshops geleitet.'],
        )
        closing_body = (
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT.\n\n'
            'Lebenslauf und Anschreiben finden Sie im Anhang. '
            'Ich kann am 1. Jan. 2027 beginnen. '
            'Gerne stehe ich Ihnen für ein Gespräch zur Verfügung.'
        )
        closing_filtered = auto_apply.drop_unrequested_terms(closing_body, 'Wir suchen Projektleitung.')
        self.assertNotIn('Jan. 2027', closing_filtered)
        self.assertIn('Gerne stehe ich Ihnen für ein Gespräch zur Verfügung.', closing_filtered)

        english_commas = (
            'My CV and cover letter are attached, and my desired salary is $65,000 starting June 1, 2027. '
            'I would be glad to speak with you.'
        )
        en_filtered = auto_apply.drop_unrequested_terms(english_commas, 'We are hiring a Product Manager.')
        self.assertEqual(en_filtered, 'My CV and cover letter are attached. I would be glad to speak with you.')

    def test_fallback_email_is_short_and_friendly(self):
        _, body = auto_apply.compose_application_email_content(
            job_title='Innovationsmanager Einkauf (m | w | d)', language='de', letter_body=None,
            applicant_name='Eli Example')
        self.assertEqual(
            body,
            'Liebes Team,\n\n'
            'im Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen für die Stelle als Innovationsmanager Einkauf.\n\n'
            'Bei eventuellen Rückfragen stehe ich Ihnen gerne zur Verfügung. '
            'Ich freue mich, von Ihnen zu hören und mich persönlich bei Ihnen vorstellen zu können.\n\n'
            'Mit freundlichen Grüßen\nEli Example\n',
        )
        _, english = auto_apply.compose_application_email_content(
            job_title='Buyer', language='en', letter_body=None, applicant_name='Eli Example')
        self.assertIn('I am happy to send you my application for the Buyer role.', english)

    def test_build_custom_application_email_deduplicates_attachments(self):
        msg = auto_apply.build_custom_application_email(
            from_address=APPLY_FROM,
            to_address='karriere@floth-real-estate.de',
            subject='Bewerbung als Projektmanager/in',
            text_body='Sehr geehrte Damen und Herren,\n\nanbei meine Unterlagen.',
            applicant_name='Ada Example',
            files={
                'cv': ('Dokument.pdf', b'%PDF-1.4\ncv\n%%EOF\n'),
                'cover_letter': ('Dokument.pdf', b'%PDF-1.4\nletter\n%%EOF\n'),
            },
            message_id='<test-1@fictional-mailbox.invalid>',
        )
        parsed = email.message_from_bytes(msg.as_bytes(policy=policy.SMTP), policy=policy.default)
        self.assertEqual(parsed['To'], 'karriere@floth-real-estate.de')
        self.assertEqual(parsed['Subject'], 'Bewerbung als Projektmanager/in')
        filenames = [part.get_filename() for part in parsed.iter_attachments()]
        self.assertEqual(filenames, ['Dokument.pdf', 'Dokument_2.pdf'])

    def test_autonomous_browser_records_fallback_email_and_blocks_direct_email_tools(self):
        session = auto_apply_browser.AutonomousApplySession(
            authorise=lambda: None,
            profile_id=-9,
            job_id=-9,
            url='https://floth-real-estate.de/jobs/1',
            title='Projektmanager/in',
            context={},
            files={'cv': ('cv.pdf', b'%PDF-1.4\n%%EOF\n')},
            autostart=False,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(session._folder, ignore_errors=True))
        session._agent_active = True
        session._observe = unittest.mock.AsyncMock(return_value={'frames': [], 'text': 'Bewerbung per E-Mail'})
        for tool_name in ('prepare_email', 'send_email'):
            with self.assertRaises(apply_session.ToolRefused):
                asyncio.run(session._tool(tool_name, {'to': 'karriere@floth-real-estate.de'}))
        asyncio.run(session._tool('finish', {
            'summary': 'Only email applications accepted.',
            'needs_user': ['Send to karriere@floth-real-estate.de'],
            'fallback_email': 'karriere@floth-real-estate.de',
        }))
        self.assertEqual(session.fallback_email, 'karriere@floth-real-estate.de')
        self.assertIn('fallback_email', session.agent_prompt(''))

    def _mock_factory(self, profile: UserProfile, job: Job):
        receipts: dict[int, AutoApplySendReceipt] = {}
        journey_calls: list[tuple] = []
        momentum_calls: list[tuple] = []

        class _FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def get(self, model, pk):
                if model is UserProfile and pk == profile.id:
                    return profile
                if model is Job and pk == job.id:
                    return job
                return None

            def execute(self, stmt):
                text_sql = str(stmt)
                if 'DELETE FROM auto_apply_send_receipts' in text_sql:
                    receipts.clear()
                return MagicMock()

            def add_all(self, items):
                for item in items:
                    if isinstance(item, AutoApplySendReceipt):
                        if item.job_id in receipts:
                            raise auto_apply.IntegrityError('dup', None, Exception('dup'))
                        receipts[item.job_id] = item

            def rollback(self):
                return None

        class _Factory:
            def __call__(self):
                return _FakeSession()

            @contextlib.contextmanager
            def begin(self):
                yield _FakeSession()

        return _Factory(), receipts, journey_calls, momentum_calls

    def test_send_interactive_email_unit_lifecycle_receipts_rollback_and_uncertain(self):
        profile = UserProfile(
            id=1, name='Ada Example',
            preferences={'application_details': {'first_name': 'Ada', 'last_name': 'Example', 'email': 'ada@personal.de'}},
        )
        job = Job(
            id=494112, title='Projektmanager/in', url='https://floth-real-estate.de/jobs/494112',
            description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.',
            raw_metadata={'company_name': 'Floth Real Estate'},
        )
        factory, receipts, journey_calls, momentum_calls = self._mock_factory(profile, job)
        files = {
            'cv': ('Lebenslauf_Ada.pdf', b'%PDF-1.4\ncv\n%%EOF\n'),
            'cover_letter': ('Anschreiben_Ada.pdf', b'%PDF-1.4\nletter\n%%EOF\n'),
        }

        def fake_limit(_session, _pid, _job, **_kw):
            if job.id in receipts:
                return {'blocked': True, 'message': 'Already applied to this role.'}
            return None

        # 1. Pre-DATA failure must release receipt so a retry succeeds.
        with patch.dict(os.environ, GATE_OFF_ENV), \
                patch.object(auto_apply, '_load_job', return_value=job), \
                patch.object(auto_apply, 'own_addresses', return_value=frozenset({'ada@personal.de', APPLY_FROM})), \
                patch.object(auto_apply, 'company_application_limit', side_effect=fake_limit), \
                patch.object(auto_apply, 'acquire_authorise_lock', return_value=None), \
                patch.object(auto_apply, 'vacancy_scope', return_value=(f'job:{job.id}', {job.id}, {f'job:{job.id}'})), \
                patch.object(auto_apply, '_canonical_job_id', return_value=job.id), \
                patch.object(auto_apply, '_upsert_job_application', side_effect=lambda *a: journey_calls.append(a)), \
                patch.object(auto_apply, 'record_momentum_once_returning_id', side_effect=lambda *a, **k: momentum_calls.append((a, k))):
            with self.assertRaises(auto_apply.InteractiveEmailError) as err_pre:
                auto_apply.send_interactive_application_email(
                    profile_id=1, job_id=job.id, to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung als Projektmanager/in', body='Anbei meine Unterlagen.',
                    files=files, session_factory=factory,
                    smtp_connect=FakeSmtp(fail={'rcpt': smtplib.SMTPConnectError(421, b'busy')}),
                    strict_employer_address=True,
                )
            self.assertEqual(err_pre.exception.status, 502)
            self.assertEqual(receipts, {})

            # 2. Retry succeeds, commits receipt BEFORE DATA, updates Journey to waiting_for_reply, and saves Sent copy.
            seen_at_data = []
            smtp = FakeSmtp(hooks={'data': lambda: seen_at_data.append(set(receipts))})
            imap = FakeImap(folder='Gesendet')
            env_imap = {
                **GATE_OFF_ENV,
                'RADIUS_APPLY_IMAP_HOST': 'imap.fictional-mailbox.invalid',
                'RADIUS_APPLY_IMAP_USER': 'imap-user',
                'RADIUS_APPLY_IMAP_PASSWORD': 'imap-password',
                'RADIUS_APPLY_SAVE_SENT': '1',
            }
            with patch.dict(os.environ, env_imap):
                result = auto_apply.send_interactive_application_email(
                    profile_id=1, job_id=job.id, to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung als Projektmanager/in', body='Anbei meine Unterlagen.',
                    files=files, session_factory=factory, smtp_connect=smtp, imap_connect=imap,
                    strict_employer_address=True,
                )
            self.assertEqual(result['status'], 'sent')
            self.assertEqual(result['sent_copy_folder'], 'Gesendet')
            self.assertEqual(seen_at_data, [{job.id}])
            self.assertEqual(len(smtp.messages), 1)
            self.assertEqual(len(imap.appended), 1)
            self.assertEqual(journey_calls[0][3], 'waiting_for_reply')
            self.assertEqual(len(momentum_calls), 1)

            # 3. Replay is blocked with 409 without sending a second email.
            with self.assertRaises(auto_apply.InteractiveEmailError) as err_dup:
                auto_apply.send_interactive_application_email(
                    profile_id=1, job_id=job.id, to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung als Projektmanager/in', body='Duplicate',
                    files=files, session_factory=factory, smtp_connect=smtp,
                )
            self.assertEqual(err_dup.exception.status, 409)
            self.assertEqual(len(smtp.messages), 1)

            # 4. Post-DATA failure preserves receipt and returns uncertain.
            receipts.clear()
            uncertain = auto_apply.send_interactive_application_email(
                profile_id=1, job_id=job.id, to_address='karriere@floth-real-estate.de',
                subject='Bewerbung als Projektmanager/in', body='Text',
                files=files, session_factory=factory,
                smtp_connect=FakeSmtp(fail={'data': smtplib.SMTPServerDisconnected('drop')}),
            )
            self.assertEqual(uncertain['status'], 'uncertain')
            self.assertIn(job.id, receipts)

    def test_send_interactive_email_unit_rejects_own_and_strict_invalid_addresses(self):
        profile = UserProfile(id=1, name='Ada', preferences={})
        job = Job(
            id=50, title='PM', url='https://example-co.de/jobs/50',
            description='Bitte keine Bewerbungen per E-Mail senden.',
        )
        factory, _, _, _ = self._mock_factory(profile, job)
        with patch.dict(os.environ, GATE_OFF_ENV), \
                patch.object(auto_apply, '_load_job', return_value=job), \
                patch.object(auto_apply, 'own_addresses', return_value=frozenset({APPLY_FROM})), \
                patch.object(auto_apply, 'company_application_limit', return_value=None):
            with self.assertRaises(auto_apply.InteractiveEmailError) as err_own:
                auto_apply.send_interactive_application_email(
                    profile_id=1, job_id=50, to_address=APPLY_FROM,
                    subject='Bewerbung', body='Text', files={}, session_factory=factory, smtp_connect=FakeSmtp(),
                )
            self.assertEqual(err_own.exception.status, 422)

            with self.assertRaises(auto_apply.InteractiveEmailError) as err_forb:
                auto_apply.send_interactive_application_email(
                    profile_id=1, job_id=50, to_address='jobs@example-co.de',
                    subject='Bewerbung', body='Text', files={}, session_factory=factory, smtp_connect=FakeSmtp(),
                    strict_employer_address=True,
                )
            self.assertEqual(err_forb.exception.status, 409)


class InteractiveEmailDbTests(AutoApplyPostgresTestCase):
    def setUp(self):
        super().setUp()
        self._settings(enabled=True, mode='live', form_automation=True, channels=['email', 'form'])

    def test_send_interactive_email_reserves_before_data_advances_journey_and_blocks_replay(self):
        job_id = self._add_job(
            'floth-1',
            company='Floth Real Estate GmbH',
            title='Projektmanager/in',
            description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.',
        )
        receipts_seen_at_data: list[int] = []

        def check_receipt_before_data():
            receipts_seen_at_data.append(len(self._receipts()))

        smtp = FakeSmtp(hooks={'data': check_receipt_before_data})
        imap = FakeImap(folder='Gesendet')
        files = {
            'cv': ('Lebenslauf_Ada_Example.pdf', b'%PDF-1.4\ncv\n%%EOF\n'),
            'cover_letter': ('Anschreiben_Ada_Example.pdf', b'%PDF-1.4\nletter\n%%EOF\n'),
        }
        env = {
            **GATE_OFF_ENV,
            'RADIUS_APPLY_IMAP_HOST': 'imap.fictional-mailbox.invalid',
            'RADIUS_APPLY_IMAP_USER': 'imap-user',
            'RADIUS_APPLY_IMAP_PASSWORD': 'imap-password',
            'RADIUS_APPLY_SAVE_SENT': '1',
        }
        with patch.dict(os.environ, env):
            result = auto_apply.send_interactive_application_email(
                profile_id=self.profile_id,
                job_id=job_id,
                to_address='karriere@floth-real-estate.de',
                subject='Bewerbung als Projektmanager/in',
                body='Sehr geehrte Damen und Herren,\n\nanbei sende ich meine Unterlagen.',
                files=files,
                session_factory=self.factory,
                smtp_connect=smtp,
                imap_connect=imap,
                strict_employer_address=True,
            )

        self.assertEqual(result['status'], 'sent')
        self.assertEqual(result['sent_copy_folder'], 'Gesendet')
        self.assertEqual(receipts_seen_at_data, [1])
        self.assertEqual(len(smtp.messages), 1)
        self.assertEqual(len(imap.appended), 1)

        with self.factory() as session:
            app_row = session.scalar(select(JobApplication).where(
                JobApplication.profile_id == self.profile_id, JobApplication.job_id == job_id
            ))
            self.assertIsNotNone(app_row)
            self.assertEqual(app_row.status, 'waiting_for_reply')
            momentum = session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.profile_id == self.profile_id,
                ApplicationMomentumEvent.job_id == job_id,
            )).all()
            self.assertEqual(len(momentum), 1)

        # Replay must be rejected without contacting SMTP again.
        with patch.dict(os.environ, GATE_OFF_ENV):
            with self.assertRaises(auto_apply.InteractiveEmailError) as ctx:
                auto_apply.send_interactive_application_email(
                    profile_id=self.profile_id,
                    job_id=job_id,
                    to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung als Projektmanager/in',
                    body='Duplicate attempt',
                    files=files,
                    session_factory=self.factory,
                    smtp_connect=smtp,
                )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(len(smtp.messages), 1)

        # A second role at the same company within 15 days is also blocked.
        other_job = self._add_job(
            'floth-2', company='Floth Real Estate GmbH', title='Bauleiter/in',
            description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.',
        )
        with patch.dict(os.environ, GATE_OFF_ENV):
            with self.assertRaises(auto_apply.InteractiveEmailError) as ctx2:
                auto_apply.send_interactive_application_email(
                    profile_id=self.profile_id,
                    job_id=other_job,
                    to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung als Bauleiter/in',
                    body='Second role at same company',
                    files=files,
                    session_factory=self.factory,
                    smtp_connect=smtp,
                )
        self.assertEqual(ctx2.exception.status, 409)

    def test_pre_data_failure_releases_receipt_and_allows_retry(self):
        job_id = self._add_job(
            'floth-retry', company='Floth Retry GmbH', title='Projektmanager/in',
            description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.',
        )
        failing_smtp = FakeSmtp(fail={'rcpt': smtplib.SMTPConnectError(421, b'try later')})
        files = {'cv': ('Lebenslauf.pdf', b'%PDF-1.4\ncv\n%%EOF\n')}
        with patch.dict(os.environ, GATE_OFF_ENV):
            with self.assertRaises(auto_apply.InteractiveEmailError) as ctx:
                auto_apply.send_interactive_application_email(
                    profile_id=self.profile_id,
                    job_id=job_id,
                    to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung',
                    body='Text',
                    files=files,
                    session_factory=self.factory,
                    smtp_connect=failing_smtp,
                )
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(self._receipts(), [])

        good_smtp = FakeSmtp()
        with patch.dict(os.environ, GATE_OFF_ENV):
            res = auto_apply.send_interactive_application_email(
                profile_id=self.profile_id,
                job_id=job_id,
                to_address='karriere@floth-real-estate.de',
                subject='Bewerbung',
                body='Text',
                files=files,
                session_factory=self.factory,
                smtp_connect=good_smtp,
            )
        self.assertEqual(res['status'], 'sent')
        self.assertEqual(len(self._receipts()), 1)

    def test_post_data_failure_keeps_receipt_and_returns_uncertain(self):
        job_id = self._add_job(
            'floth-uncertain', company='Floth Uncertain GmbH', title='Projektmanager/in',
            description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.',
        )
        dropping_smtp = FakeSmtp(fail={'data': smtplib.SMTPServerDisconnected('dropped during DATA')})
        files = {'cv': ('Lebenslauf.pdf', b'%PDF-1.4\ncv\n%%EOF\n')}
        with patch.dict(os.environ, GATE_OFF_ENV):
            res = auto_apply.send_interactive_application_email(
                profile_id=self.profile_id,
                job_id=job_id,
                to_address='karriere@floth-real-estate.de',
                subject='Bewerbung',
                body='Text',
                files=files,
                session_factory=self.factory,
                smtp_connect=dropping_smtp,
            )
        self.assertEqual(res['status'], 'uncertain')
        self.assertEqual(len(self._receipts()), 1)

        with patch.dict(os.environ, GATE_OFF_ENV):
            with self.assertRaises(auto_apply.InteractiveEmailError) as ctx:
                auto_apply.send_interactive_application_email(
                    profile_id=self.profile_id,
                    job_id=job_id,
                    to_address='karriere@floth-real-estate.de',
                    subject='Bewerbung',
                    body='Retry after uncertain',
                    files=files,
                    session_factory=self.factory,
                    smtp_connect=FakeSmtp(),
                )
        self.assertEqual(ctx.exception.status, 409)

    def test_strict_mode_blocks_forbidden_and_single_pdf_postings(self):
        forbidden_job = self._add_job(
            'no-email-co', company='NoEmail GmbH',
            description='Bitte nutzen Sie das Portal. Keine Bewerbungen per E-Mail.',
        )
        single_pdf_job = self._add_job(
            'single-pdf-co', company='SinglePdf GmbH',
            description='Bitte senden Sie alle Unterlagen in einer einzigen PDF-Datei an jobs@singlepdf.de.',
        )
        files = {'cv': ('Lebenslauf.pdf', b'%PDF-1.4\ncv\n%%EOF\n')}
        with patch.dict(os.environ, GATE_OFF_ENV):
            with self.assertRaises(auto_apply.InteractiveEmailError) as ctx1:
                auto_apply.send_interactive_application_email(
                    profile_id=self.profile_id, job_id=forbidden_job,
                    to_address='jobs@noemail.de', subject='Bewerbung', body='Text',
                    files=files, session_factory=self.factory, smtp_connect=FakeSmtp(),
                    strict_employer_address=True,
                )
            self.assertEqual(ctx1.exception.status, 409)

            with self.assertRaises(auto_apply.InteractiveEmailError) as ctx2:
                auto_apply.send_interactive_application_email(
                    profile_id=self.profile_id, job_id=single_pdf_job,
                    to_address='jobs@singlepdf.de', subject='Bewerbung', body='Text',
                    files=files, session_factory=self.factory, smtp_connect=FakeSmtp(),
                    strict_employer_address=True,
                )
            self.assertEqual(ctx2.exception.status, 422)

    def test_apply_sessions_api_exposes_email_suggestion_and_sends_direct_email(self):
        job_id = self._add_job(
            'floth-api', company='Floth Api GmbH', title='Projektmanager/in',
            description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.',
        )
        self._add_ready_docs(job_id, 'de')
        client = self._client()
        smtp = FakeSmtp()

        with patch.dict(os.environ, GATE_OFF_ENV):
            info = client.get(f'/api/v1/profiles/{self.profile_id}/apply-session?job_id={job_id}')
        self.assertEqual(info.status_code, 200)
        body = info.json()
        self.assertTrue(body['smtp_configured'])
        self.assertEqual(body['email_suggestion']['to'], 'karriere@floth-real-estate.de')
        self.assertEqual(body['documents'], ['cv', 'cover_letter'])
        self.assertNotIn(APPLY_FROM, info.text)

        # Opting into agent email send without SMTP must fail with 422.
        no_smtp_env = {**GATE_OFF_ENV, 'RADIUS_APPLY_SMTP_HOST': '', 'RADIUS_APPLY_FROM': ''}
        with patch.dict(os.environ, no_smtp_env), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}):
            res = client.post(
                f'/api/v1/profiles/{self.profile_id}/apply-session',
                json={'job_id': job_id, 'allow_email_send': True},
            )
        self.assertEqual(res.status_code, 422)

        with patch.dict(os.environ, GATE_OFF_ENV), \
                patch.object(auto_apply, '_smtp_connect', smtp):
            sent = client.post(
                f'/api/v1/profiles/{self.profile_id}/apply-email',
                json={
                    'job_id': job_id,
                    'to': 'karriere@floth-real-estate.de',
                    'subject': 'Bewerbung als Projektmanager/in',
                    'body': 'Sehr geehrte Damen und Herren,\n\nanbei sende ich meine Unterlagen.',
                    'attachments': ['cv', 'cover_letter'],
                },
            )
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual(sent.json()['email_send']['status'], 'sent')
        self.assertEqual(len(smtp.messages), 1)
        self.assertEqual(smtp.recipients, ['karriere@floth-real-estate.de'])

    def test_autonomous_form_fallback_uses_agent_reported_fallback_email(self):
        job_id = self._add_job(
            'floth-auto',
            company='Floth Auto GmbH',
            description='Wir suchen einen Projektmanager (m/w/d) für spannende Immobilienprojekte.',
        )
        self._add_ready_docs(job_id, 'de')
        smtp = FakeSmtp()
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': False,
                    'attempted': False,
                    'form_outcome': {'kind': 'form_unavailable', 'submit_clicked': False},
                    'reason': 'No web application form exists on this employer site.',
                    'fallback_email': 'bewerbung@floth-auto.de',
                    'page_emails': [],
                }):
            self._plan_and_prepare()
            self.assertEqual(self._rows(job_id)[0].channel, 'form')
            outcome = auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)
        self.assertEqual(outcome, 'sent')
        self.assertEqual(smtp.recipients, ['bewerbung@floth-auto.de'])


if __name__ == '__main__':
    unittest.main()


class ApplyDetailsDbTests(AutoApplyPostgresTestCase):
    def test_apply_details_return_paste_ready_text_and_the_posting_address(self):
        from hiring_scraper.app import apply_sessions
        from hiring_scraper.app.models import ApplicationDocument
        from tests.test_application_documents_v2_unit import letter
        job_id = self._add_job('details-1', company='Floth Real Estate GmbH', title='Projektmanager/in',
                               description='Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.')
        bare_id = self._add_job('details-2', company='Floth Real Estate GmbH', title='Assistenz',
                                description='Bitte bewerben Sie sich über unser Portal.')
        with self.factory.begin() as session:
            session.add(ApplicationDocument(profile_id=self.profile_id, job_id=job_id, kind='letter', version=1,
                                            language='en', body=letter('I plan projects end to end.'), origin='ai'))
        with self.factory() as session:
            details = apply_sessions.apply_details(self.profile_id, job_id, session)
            bare = apply_sessions.apply_details(self.profile_id, bare_id, session)

        self.assertEqual(details['contact_email'], 'karriere@floth-real-estate.de')
        self.assertEqual(details['letter_text'], 'I plan projects end to end.')
        self.assertIn('Projektmanager', details['subject'])
        self.assertTrue(details['email_body'].strip())
        self.assertIsNone(bare['contact_email'], 'a posting without an address must not get an invented one')
        self.assertEqual(bare['letter_text'], '')
        self.assertTrue(bare['subject'])
