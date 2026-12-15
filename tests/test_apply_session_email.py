from __future__ import annotations

import asyncio
import contextlib
import email
from email import policy
import os
import smtplib
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    api,
    application_documents_v2 as documents,
    apply_session,
    auto_apply,
    auto_apply_browser,
    database,
)
from hiring_scraper.app.match_compute import current_score_version
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationDocumentRender,
    ApplicationMomentumEvent,
    AutoApplication,
    AutoApplySendReceipt,
    AutoApplySettings,
    Company,
    Job,
    JobApplication,
    ProfileJobMatch,
    UserProfile,
    utcnow,
)
from tests import pg
from tests.test_auto_apply import APPLY_FROM, FakeSmtp, GATE_OFF_ENV, LIVE_ENV, SMTP_ENV, _cv_doc, _letter_doc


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


class InteractiveEmailDbTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.factory = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        now = utcnow()
        with self.factory.begin() as session:
            profile = UserProfile(
                name='Ada Example',
                preferences={
                    'application_details': {
                        'first_name': 'Ada',
                        'last_name': 'Example',
                        'email': 'ada@fictional-mailbox.invalid',
                    }
                },
                created_at=now,
                updated_at=now,
            )
            session.add(profile)
            session.flush()
            self.profile_id = profile.id
            session.add(AutoApplySettings(
                id=1, enabled=True, mode='live', min_score=60, manual_score=85,
                daily_limit=25, form_automation=True, channels=['email', 'form'], updated_at=now,
            ))

    def _add_job(self, slug: str, *, company: str = 'Floth Real Estate GmbH',
                 title: str = 'Projektmanager/in',
                 description: str = 'Bewerbungen bitte per E-Mail an karriere@floth-real-estate.de.') -> int:
        now = utcnow()
        with self.factory.begin() as session:
            comp = session.scalar(select(Company).where(Company.name == company))
            if comp is None:
                comp = Company(name=company, domain=f'{slug}.de', created_at=now, updated_at=now)
                session.add(comp)
                session.flush()
            job = Job(
                employer_company_id=comp.id,
                title=title,
                url=f'https://{slug}.de/jobs/{slug}',
                description=description,
                location_text='Berlin',
                is_active=True,
                first_seen_at=now,
                last_seen_at=now,
                raw_metadata={'company_name': company},
            )
            session.add(job)
            session.flush()
            session.add(ProfileJobMatch(
                profile_id=self.profile_id,
                job_id=job.id,
                score=78,
                match_tier='good',
                eligible=True,
                score_version=current_score_version(),
                computed_at=now,
            ))
            return job.id

    def _add_docs(self, job_id: int, language: str = 'de') -> None:
        now = utcnow()
        with self.factory.begin() as session:
            for kind, body in (('cv', _cv_doc(language)), ('letter', _letter_doc(language))):
                doc = ApplicationDocument(
                    profile_id=self.profile_id, job_id=job_id, kind=kind, version=1,
                    language=language, origin='ai', body=body, created_at=now,
                )
                session.add(doc)
                session.flush()
                template_key = documents.render_key(session, self.profile_id, kind, body)
                session.add(ApplicationDocumentRender(
                    profile_id=self.profile_id, job_id=job_id, kind=kind, version=1,
                    template_key=template_key, pdf=b'%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n',
                    pages=1, checks={'text_layer': True, 'readable': True, 'contact_visible': True, 'overflow': False, 'errors': []},
                    created_at=now,
                ))

    def _client(self) -> TestClient:
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.pop, database.get_session, None)
        client = TestClient(api.app)
        self.addCleanup(client.close)
        return client

    def _receipts(self) -> list[AutoApplySendReceipt]:
        with self.factory() as session:
            return list(session.scalars(select(AutoApplySendReceipt)).all())

    def test_send_interactive_email_reserves_before_data_advances_journey_and_blocks_replay(self):
        job_id = self._add_job('floth-1')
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
        other_job = self._add_job('floth-2', company='Floth Real Estate GmbH', title='Bauleiter/in')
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
        job_id = self._add_job('floth-retry')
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
        job_id = self._add_job('floth-uncertain')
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
        job_id = self._add_job('floth-api')
        self._add_docs(job_id, 'de')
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
        self._add_docs(job_id, 'de')
        now = utcnow()
        with self.factory.begin() as session:
            doc_meta = auto_apply.verified_documents(session, session.get(UserProfile, self.profile_id), session.get(Job, job_id))
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['floth auto'],
                channel='form',
                target='https://floth-auto.de/jobs/floth-auto',
                mode='live',
                state='ready',
                documents=doc_meta,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        smtp = FakeSmtp()
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value={
                    'submitted': False,
                    'attempted': False,
                    'reason': 'No web application form exists on this employer site.',
                    'fallback_email': 'bewerbung@floth-auto.de',
                    'page_emails': [],
                }):
            outcome = auto_apply.execute_form_application(ledger_id, session_factory=self.factory, smtp_connect=smtp)
        self.assertEqual(outcome, 'sent')
        self.assertEqual(smtp.recipients, ['bewerbung@floth-auto.de'])


if __name__ == '__main__':
    unittest.main()
