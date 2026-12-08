"""Focused unit and PostgreSQL tests for auto-apply v1."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
import smtplib
from typing import Any
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    api,
    application_documents_v2 as documents,
    apply_mcp,
    apply_session,
    auto_apply,
    auto_apply_api,
    auto_apply_worker,
    database,
    job_search,
    journey,
)
from hiring_scraper.app.match_compute import current_score_version
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationDocumentRender,
    ApplicationMomentumEvent,
    AutoApplication,
    AutoApplyNotification,
    AutoApplyNotifiedJob,
    AutoApplySendReceipt,
    AutoApplySettings,
    Company,
    ExternalApplication,
    Job,
    JobApplication,
    JobFeed,
    JobVacancyGroup,
    MatchDirtyJob,
    ProfileCV,
    ProfileJobMatch,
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


SAMPLE_CSV = """Puesto,Empresa,Location,Estatus,Último movimiento,Link,Notes / Salary
IoT Programme Lead,Nordlicht,Rheinstadt,No,2/oct/26,https://www.nordlicht.example.org/careers/jobs/J-1001,
Strategy Analyst,Kurierwerk,Rheinbach,No,,,
Research Coordinator,Volta,Neckarau,Ya no disponible,,not-a-link,
Client Success Lead (f/m/d) - Graduate Academy,Walder,Waldhausen,,,https://jobs.walder.example.org/job/12345,
Product Owner - Commercial Platforms,AuWerk r.e.,"Talheim,
Hybrid",TBD,5/oct/26,https://jobs.auwerk.example.org/job/99,
Strategische:r Produktplaner:in,nordsol / AuWerk r.e.,Talheim,No,9/oct/26,https://example.org/jobs/nordsol-1,
"Product Manager, Cloud (F/M/D)",Kartograf,"Munich, Hybrid",No,11/oct/26,https://job-boards.eu.greenhouse.io/kartograf/jobs/5550001001?utm_source=chatgpt.com,INVENTED_SECRET_PASSWORD_999
Platform Lead,Acme GmbH,Berlin,Entrevista,15/ene/26,https://acme.example.org/jobs/1,INVENTED_SALARY_NOTE_888
Staff Engineer,Contoso AG,Munich,Oferta,2026-10-12,https://contoso.example.org/jobs/2,
"""


def _cv_doc(language: str = 'de') -> dict:
    return {
        'format': 'radius-cv-v2',
        'language': language,
        'template': 'classic-serif-v1',
        'page': 'a4',
        'header': {'name': 'Ada Lovelace', 'contacts': [{'kind': 'email', 'text': 'ada@example.org'}]},
        'headline': {'id': 'headline', 'text': 'Product Manager'},
        'sections': [],
    }


def _letter_doc(language: str = 'de') -> dict:
    return {
        'format': 'radius-letter-v2',
        'language': language,
        'template': 'classic-serif-v1',
        'page': 'a4',
        'sender': {'name': 'Ada Lovelace', 'lines': ['Berlin']},
        'recipient_lines': ['Example GmbH'],
        'place_date': 'Berlin, 2026-10-10',
        'subject': {'id': 'subject', 'text': 'Bewerbung'},
        'salutation': {'id': 'salutation', 'text': 'Sehr geehrte Damen und Herren,'},
        'paragraphs': [{'id': 'p1', 'text': 'Mit großem Interesse bewerbe ich mich auf die ausgeschriebene Stelle.'}],
        'closing': {'id': 'closing', 'text': 'Mit freundlichen Grüßen'},
        'signature': 'Ada Lovelace',
    }


class SheetPureTests(unittest.TestCase):
    def test_sheet_url_conversion(self):
        self.assertEqual(
            sheet_csv_url('https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/edit#gid=12345'),
            'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/export?format=csv&gid=12345',
        )
        self.assertEqual(
            sheet_csv_url('https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/edit?gid=77'),
            'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/export?format=csv&gid=77',
        )
        self.assertEqual(
            sheet_csv_url('https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/export?format=csv&gid=0'),
            'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/export?format=csv&gid=0',
        )
        self.assertEqual(
            sheet_csv_url('https://docs.google.com/spreadsheets/d/e/2PACX-1vTestPub/pub?gid=0&single=true&output=csv'),
            'https://docs.google.com/spreadsheets/d/e/2PACX-1vTestPub/pub?gid=0&single=true&output=csv',
        )
        for bad in (
            'https://evil.example.com/spreadsheets/d/1AbC/edit',
            'http://127.0.0.1/spreadsheets/d/1AbC/edit',
            'https://user:pass@docs.google.com/spreadsheets/d/1AbC/edit',
            'https://docs.google.com/document/d/1AbC/edit',
            'https://docs.google.com/spreadsheets/d/1AbC/export?format=xlsx',
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    sheet_csv_url(bad)

    def test_company_keys_normalization(self):
        self.assertEqual(company_keys('nordsol / AuWerk r.e.'), ['auwerk re', 'nordsol'])
        self.assertEqual(company_keys('AuWerk r.e. AG'), ['auwerk re'])
        self.assertEqual(company_keys('Muster GmbH & Co. KG'), ['muster'])
        self.assertEqual(company_keys('Walder SE'), ['walder'])
        self.assertEqual(company_keys('Kurierwerk Group'), ['kurierwerk'])
        self.assertEqual(company_keys('Verein für Technik e.V.'), ['verein fur technik'])
        self.assertEqual(company_keys('Alpha | Beta (Gamma Inc.)'), ['alpha', 'beta', 'gamma'])
        self.assertEqual(company_keys('Holding GmbH'), [])

    def test_date_and_status_mapping(self):
        self.assertEqual(parse_sheet_date('2/oct/26'), date(2026, 10, 2))
        self.assertEqual(parse_sheet_date('18/sep/26'), date(2026, 9, 18))
        self.assertEqual(parse_sheet_date('15/ene/26'), date(2026, 1, 15))
        self.assertEqual(parse_sheet_date('2026-10-12'), date(2026, 10, 12))
        self.assertEqual(parse_sheet_date('05.10.2026'), date(2026, 10, 5))
        self.assertIsNone(parse_sheet_date('not-a-date'))

        self.assertEqual(map_sheet_status('', None), 'planned')
        self.assertEqual(map_sheet_status('', date(2026, 10, 5)), 'applied')
        self.assertEqual(map_sheet_status('TBD', date(2026, 10, 5)), 'applied')
        self.assertEqual(map_sheet_status('No', None), 'rejected')
        self.assertEqual(map_sheet_status('Rechazado', None), 'rejected')
        self.assertEqual(map_sheet_status('Absage', None), 'rejected')
        self.assertEqual(map_sheet_status('Ya no disponible', None), 'closed')
        self.assertEqual(map_sheet_status('Entrevista', None), 'interview')
        self.assertEqual(map_sheet_status('Oferta', None), 'accepted')
        self.assertEqual(map_sheet_status('Submitted via portal', None), 'applied')

    def test_csv_parsing_drops_notes_and_handles_junk_links_and_multiline_locations(self):
        rows = parse_sheet_csv(SAMPLE_CSV)
        self.assertEqual(len(rows), 9)
        serialized = repr(rows)
        self.assertNotIn('INVENTED_SECRET_PASSWORD_999', serialized)
        self.assertNotIn('INVENTED_SALARY_NOTE_888', serialized)

        by_company = {(r.company, r.title): r for r in rows}
        volta = by_company[('Volta', 'Research Coordinator')]
        self.assertEqual(volta.status, 'closed')
        self.assertIsNone(volta.link)
        self.assertIsNone(volta.normalized_url)

        walder = by_company[('Walder', 'Client Success Lead (f/m/d) - Graduate Academy')]
        self.assertEqual(walder.status, 'planned')
        self.assertIsNone(walder.event_date)

        auwerk = by_company[('AuWerk r.e.', 'Product Owner - Commercial Platforms')]
        self.assertEqual(auwerk.status, 'applied')
        self.assertEqual(auwerk.event_date, date(2026, 10, 5))
        self.assertEqual(auwerk.location, 'Talheim, Hybrid')
        self.assertEqual(auwerk.company_keys, ('auwerk re',))

        nordsol = by_company[('nordsol / AuWerk r.e.', 'Strategische:r Produktplaner:in')]
        self.assertEqual(nordsol.company_keys, ('auwerk re', 'nordsol'))

        kartograf = by_company[('Kartograf', 'Product Manager, Cloud (F/M/D)')]
        self.assertEqual(kartograf.normalized_url, 'https://job-boards.eu.greenhouse.io/kartograf/jobs/5550001001')
        self.assertEqual(kartograf.event_date, date(2026, 10, 11))

    def test_linkedin_and_url_and_title_normalization(self):
        self.assertTrue(is_linkedin_url('https://www.linkedin.com/jobs/view/123'))
        self.assertTrue(is_linkedin_url('https://de.linkedin.com/jobs/view/123'))
        self.assertTrue(is_linkedin_url('https://lnkd.in/abc'))
        self.assertFalse(is_linkedin_url('https://jobs.walder.example.org/job/123'))
        self.assertEqual(
            normalize_url('HTTPS://Example.COM/jobs/42/?utm_source=x&id=9&gclid=abc'),
            'https://example.com/jobs/42?id=9',
        )
        self.assertIsNone(normalize_url('not-a-link'))
        self.assertEqual(normalize_title('Product Manager, Cloud (F/M/D)'), normalize_title('Product Manager Cloud'))
        self.assertEqual(normalize_title('Strategische:r Produktplaner:in'), 'strategische produktplaner')

    def test_interactive_mcp_has_no_autonomous_submit_tool(self):
        # Round 18 (item 1): autonomous browser path and submit_application tool are removed.
        self.assertNotIn('submit_application', [t['name'] for t in apply_mcp.TOOLS])
        self.assertFalse(hasattr(apply_mcp, 'AUTONOMOUS_TOOLS'))
        self.assertFalse(hasattr(apply_mcp, 'SUBMIT_TOOL'))
        self.assertFalse(hasattr(apply_session, 'run_autonomous'))
        self.assertFalse(hasattr(apply_session, 'AutonomousFormResult'))


_UNSET = object()



class Round5PureTests(unittest.TestCase):
    """Review round 5 without a database: negated email clauses (invented companies)."""

    def _email(self, description: str) -> str | None:
        job = Job(description=description, raw_metadata={}, title='PM', url='https://acme-werke.de/jobs/1')
        return auto_apply.extract_application_email(job)

    def test_3_1_negated_application_clauses_do_not_count(self):
        negated = (
            'Do not send your application to support@acme.example. Please apply online.',
            "Please don't send applications to info@acme-werke.de; use the portal.",
            'Bitte senden Sie Ihre Bewerbung nicht an info@acme-werke.de, sondern nutzen Sie unser Portal.',
            'Keine Bewerbungen an presse@acme-werke.de.',
            'No envíes tu candidatura a rrhh@acme-werke.es.',
            'Never send applications to ceo@acme-werke.de.',
        )
        for text_value in negated:
            with self.subTest(text=text_value):
                self.assertIsNone(self._email(text_value))
        # Clauses also split on punctuation not followed by whitespace.
        # Round 6 (1): an address glued to a capitalised word is ambiguous: no email channel at all.
        glued = (
            ('Questions? Write to support@acme-werke.de.Send your application to jobs@acme-werke.de', None),
            ('Send your application to jobs@acme-werke.de.Do not send it to hr@acme-werke.de.', None),
            ('Fragen?Kontakt: hr@acme-werke.de;Bewerbungen an jobs@acme-werke.de', 'jobs@acme-werke.de'),
            ('Do not send your application to hr@acme-werke.de!Bewerbungen an jobs@acme-werke.de', 'jobs@acme-werke.de'),
        )
        for text_value, expected in glued:
            with self.subTest(text=text_value):
                self.assertEqual(self._email(text_value), expected)
        # Dots inside addresses, host names and numbers do not split.
        self.assertEqual(self._email('Send your application to jobs@mail.acme-werke.co.uk'), 'jobs@mail.acme-werke.co.uk')
        self.assertEqual(
            self._email('Bitte senden Sie Ihre Bewerbung an jobs@acme-werke.de (www.acme-werke.de).'),
            'jobs@acme-werke.de',
        )
        job = Job(description='Do not send your application to support@acme.example.',
                  raw_metadata={'application_email': 'support@acme.example'}, title='PM',
                  url='https://acme.example/jobs/1')
        settings = AutoApplySettings(channels=['email', 'form'])
        resolved = auto_apply.resolve_channel(job, settings, smtp_configured=True)
        self.assertNotEqual(resolved.channel, 'email')


class Round6PureTests(unittest.TestCase):
    """Review round 6 without a database: address boundaries, negation around addresses, legacy rows."""

    def _email(self, description: str, meta: dict | None = None) -> str | None:
        job = Job(description=description, raw_metadata=meta or {}, title='PM', url='https://kestrel-werke.de/jobs/1')
        return auto_apply.extract_application_email(job)

    def _channel(self, description: str) -> str | None:
        job = Job(description=description, raw_metadata={}, title='PM', url='https://kestrel-werke.de/jobs/1')
        settings = AutoApplySettings(channels=['email', 'form'])
        return auto_apply.resolve_channel(job, settings, smtp_configured=True).channel

    def test_1_addresses_are_never_shortened(self):
        text_value = 'Send your application to jobs@acme.de.Hiring.example'
        found = [(address, ambiguous) for _s, _e, address, ambiguous in auto_apply._iter_emails(text_value)]
        self.assertEqual([address for address, _ in found], ['jobs@acme.de.Hiring.example'])
        self.assertNotEqual(self._email(text_value), 'jobs@acme.de')
        self.assertIsNone(self._email(text_value))
        # A sentence glued to the address: ambiguous, so the job gets no email channel (form instead).
        glued = 'Send your application to jobs@acme.de.Send your CV as a PDF.'
        self.assertIsNone(self._email(glued))
        self.assertEqual(self._channel(glued), 'form')
        self.assertIsNone(self._email('Send your application to jobs@acme.de.Über uns: Kestrel Werke'))
        # The ambiguous address also blocks a clean one and the structured field.
        self.assertIsNone(self._email('Bewerbungen an jobs@acme.de. Fragen an hr@acme.de.Danke'))
        self.assertIsNone(self._email('Send your application to jobs@acme.de.Thanks',
                                      meta={'application_email': 'jobs@acme.de'}))
        # A full stop followed by a space is an ordinary sentence end.
        self.assertEqual(self._email('Send your application to jobs@acme.de. Send your CV as a PDF.'), 'jobs@acme.de')
        self.assertEqual(self._channel('Send your application to jobs@acme.de. Send your CV as a PDF.'), 'email')
        # Valid multi-label domains and upper-case addresses stay whole.
        self.assertEqual(self._email('Send your application to jobs@mail.kestrel-werke.co.uk'),
                         'jobs@mail.kestrel-werke.co.uk')
        self.assertEqual(self._email('Send your application to JOBS@KESTREL-WERKE.DE'), 'JOBS@KESTREL-WERKE.DE')
        # No registrable domain under the Public Suffix List: rejected.
        self.assertIsNone(self._email('Send your application to jobs@co.uk'))
        self.assertIsNone(auto_apply._valid_email('jobs@co.uk'))

    def test_4_negation_is_matched_with_addresses_masked(self):
        negated = {
            'de': (
                'Bitte senden Sie Ihre Bewerbung nicht an jobs@kestrel-werke.de.',
                'Bitte Bewerbungen nicht an jobs@kestrel-werke.de senden, sondern das Portal nutzen.',
                'Bewerbungen an jobs@kestrel-werke.de werden nicht berücksichtigt.',
                'Bitte nicht an jobs@kestrel.example senden.',
            ),
            'en': (
                'Please do not send your application to jobs@kestrel-werke.de.',
                'Applications to jobs@kestrel-werke.de are not accepted.',
                'Applications sent to jobs@kestrel-werke.de will not be considered.',
            ),
            'es': (
                'No envíes tu candidatura a rrhh@kestrel-werke.es.',
                'Las candidaturas enviadas a rrhh@kestrel-werke.es no serán consideradas.',
                'Candidaturas a rrhh@kestrel-werke.es no se aceptan curriculums por correo.',
            ),
        }
        for language, texts in negated.items():
            for text_value in texts:
                with self.subTest(language=language, text=text_value):
                    self.assertTrue(auto_apply.clause_is_negated(text_value))
                    self.assertIsNone(self._email(text_value))
        # The same wording without the negation is still accepted (DE/EN).
        self.assertEqual(self._email('Bitte senden Sie Ihre Bewerbung an jobs@kestrel-werke.de.'), 'jobs@kestrel-werke.de')
        self.assertEqual(self._email('Send your application to jobs@kestrel-werke.de.'), 'jobs@kestrel-werke.de')
        self.assertFalse(auto_apply.clause_is_negated('Bitte senden Sie Ihre Bewerbung an jobs@kestrel-werke.de'))

    def test_10_null_settings_version_counts_as_older(self):
        row = AutoApplication(planned_score=70, planned_content_hash='h1', settings_version=None)
        self.assertTrue(auto_apply._row_inputs_changed(row, 70, 'h1', 2))
        row.settings_version = 2
        self.assertFalse(auto_apply._row_inputs_changed(row, 70, 'h1', 2))
        self.assertTrue(auto_apply._row_inputs_changed(row, 70, 'h1', 3))


class Round7PureTests(unittest.TestCase):
    """Review round 7 without a database: RFC 5322 local parts and preceding-character ambiguity."""

    def _email(self, description: str, meta: dict | None = None) -> str | None:
        job = Job(description=description, raw_metadata=meta or {}, title='PM', url='https://kestrel-werke.de/jobs/1')
        return auto_apply.extract_application_email(job)

    def _channel(self, description: str) -> str | None:
        job = Job(description=description, raw_metadata={}, title='PM', url='https://kestrel-werke.de/jobs/1')
        settings = AutoApplySettings(channels=['email', 'form'])
        return auto_apply.resolve_channel(job, settings, smtp_configured=True).channel

    def test_1_rfc5322_local_part_apostrophe_plus_and_preceding_ambiguity(self):
        # Apostrophe in local part stays whole and never becomes connor@....
        apostrophe = "Send your application to o'connor@kestrel-werke.de."
        self.assertEqual(self._email(apostrophe), "o'connor@kestrel-werke.de")
        self.assertEqual(self._channel(apostrophe), 'email')
        # Plus tag and other RFC 5322 atext characters stay whole.
        plus_tag = 'Send your application to jobs+berlin@kestrel-werke.de.'
        self.assertEqual(self._email(plus_tag), 'jobs+berlin@kestrel-werke.de')
        self.assertEqual(self._channel(plus_tag), 'email')
        full_atext = "Send your application to a!#$%&'*+-/=?^_`{|}~b@kestrel-werke.de."
        self.assertEqual(self._email(full_atext), "a!#$%&'*+-/=?^_`{|}~b@kestrel-werke.de")
        self.assertEqual(auto_apply._valid_email("o'connor@kestrel-werke.de"), "o'connor@kestrel-werke.de")
        self.assertEqual(auto_apply._valid_email('jobs+berlin@kestrel-werke.de'), 'jobs+berlin@kestrel-werke.de')
        # Preceding atext character or dot makes the match ambiguous -> no email channel.
        for ambiguous_desc in (
            'Send your application to .jobs@kestrel-werke.de.',
            'Send your application to a..b@kestrel-werke.de.',
            "Send your application to 'jobs@kestrel-werke.de'.",
            'Send your application to +jobs@kestrel-werke.de.',
            'Send your application to /jobs@kestrel-werke.de.',
            'Send your application to müller@kestrel-werke.de.',
            'Send your application to müller.jobs@kestrel-werke.de.',
        ):
            with self.subTest(desc=ambiguous_desc):
                self.assertIsNone(self._email(ambiguous_desc))
                self.assertEqual(self._channel(ambiguous_desc), 'form')
        # Non-atext delimiters around clean addresses remain valid.
        for clean_desc in (
            'Send your application to (jobs@kestrel-werke.de).',
            'Send your application to <jobs@kestrel-werke.de>.',
            'Send your application to "jobs@kestrel-werke.de".',
            'Send your application to mailto:jobs@kestrel-werke.de.',
        ):
            with self.subTest(desc=clean_desc):
                self.assertEqual(self._email(clean_desc), 'jobs@kestrel-werke.de')


class AutoApplyPostgresTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        self.now = utcnow()
        with self.factory.begin() as session:
            profile = UserProfile(
                name='Ada Lovelace',
                preferences={
                    'desired_roles': ['Product Manager'],
                    'skills': ['Product Strategy'],
                    'application_details': {
                        'first_name': 'Ada',
                        'last_name': 'Lovelace',
                        'email': 'personal@example.org',
                        'phone': '+49 170 0000000',
                    },
                },
            )
            session.add(profile)
            session.flush()
            cv = ProfileCV(
                profile_id=profile.id,
                filename='cv.tex',
                content_type='text/plain',
                size_bytes=10,
                data=b'cv',
                variants={'de': {'document': _cv_doc('de')}, 'en': {'document': _cv_doc('en')}},
                extracted_text='Product Manager',
            )
            session.add(cv)
            session.flush()
            profile.match_index_version = job_search._profile_index_version(profile)
            self.profile_id = profile.id

    def _add_job(
        self,
        *,
        company_name: str,
        title: str,
        url: str,
        score: int | None = 75,
        is_active: bool = True,
        application_email: str | None = None,
        description: str | None = None,
        external_id: str | None = None,
        raw_metadata: dict | None = None,
        company_category: str | None = None,
        score_version: Any = _UNSET,
        source_content_hash: str | None = None,
    ) -> int:
        if description is None:
            if application_email:
                description = f'Wir suchen dich für unser Team. Bitte senden Sie Ihre Bewerbung an {application_email}.'
            else:
                description = 'Wir suchen dich für unser Team.'
        resolved_score_version = current_score_version() if score_version is _UNSET else score_version
        with self.factory.begin() as session:
            company = Company(
                source='test',
                source_id=f'{company_name}-{external_id or url}'[:95],
                name=company_name,
                category=company_category,
            )
            session.add(company)
            session.flush()
            feed = JobFeed(
                company_id=company.id,
                provider='html_jobs',
                feed_url=f'https://careers.example.org/{company.id}',
                status='parsed',
                enabled=True,
            )
            session.add(feed)
            session.flush()
            meta = dict(raw_metadata or {})
            if application_email:
                meta['application_email'] = application_email
            job = Job(
                feed_id=feed.id,
                employer_company_id=company.id,
                external_id=external_id or f'ext-{company.id}',
                title=title,
                url=url,
                description=description,
                raw_metadata=meta,
                is_active=is_active,
                source_content_hash=source_content_hash,
            )
            session.add(job)
            session.flush()
            if score is not None:
                session.add(ProfileJobMatch(
                    profile_id=self.profile_id,
                    job_id=job.id,
                    match_score=score,
                    match_tier='possible',
                    match_uncertain=False,
                    score_version=resolved_score_version,
                ))
            return job.id

    def _add_ready_docs(self, job_id: int, *, language: str = 'de', origin: str = 'ai') -> dict:
        with self.factory.begin() as session:
            fresh_digest = auto_apply._documents_fresh_digest(session, self.profile_id, job_id, language)
            meta = {'language': language, 'input_digest': fresh_digest}
            for kind, body in (('cv', _cv_doc(language)), ('letter', _letter_doc(language))):
                doc = ApplicationDocument(
                    profile_id=self.profile_id,
                    job_id=job_id,
                    kind=kind,
                    version=1,
                    revision=f'rev-{kind}-{job_id}',
                    language=language,
                    body=body,
                    findings=[],
                    origin=origin,
                    stale_inputs=False,
                    input_digest=fresh_digest,
                )
                session.add(doc)
                session.flush()
                template = documents.render_key(session, self.profile_id, kind, body)
                render = ApplicationDocumentRender(
                    profile_id=self.profile_id,
                    job_id=job_id,
                    kind=kind,
                    version=1,
                    template=template,
                    pdf=b'%PDF-1.4 fake pdf bytes',
                    pages=1,
                    checks=[
                        {'code': code, 'status': 'passed'}
                        for code in ('text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')
                    ],
                )
                session.add(render)
                session.flush()
                meta[kind] = {
                    'version': 1,
                    'revision': doc.revision,
                    'template': template,
                    'render_id': auto_apply._render_id(render),
                }
            return meta

    def _enable_settings(self, **kwargs):
        with self.factory.begin() as session:
            s = auto_apply.get_or_create_settings(session)
            for k, v in kwargs.items():
                setattr(s, k, v)

    # --- Sheet import, replace, failure preservation, matching & momentum ----------

    def test_sheet_import_replace_and_failure_preserves_last_good_set(self):
        kartograf_job_id = self._add_job(
            company_name='Kartograf GmbH',
            title='Product Manager SaaS',
            url='https://job-boards.eu.greenhouse.io/kartograf/jobs/5550001001',
            score=72,
        )
        walder_job_id = self._add_job(
            company_name='Walder SE',
            title='Client Success Lead - Graduate Academy',
            url='https://other.walder.example.org/jobs/999',  # different URL -> matched via company+title
            score=70,
        )
        # Explicit Radius decision on Kartograf must NOT be overwritten by sheet import.
        with self.factory.begin() as session:
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=kartograf_job_id,
                status='interview', auto_created=False,
            ))

        sheet_url = 'https://docs.google.com/spreadsheets/d/1TestSheetId/edit#gid=0'
        self._enable_settings(sheet_url=sheet_url)

        res1 = auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'),
        )
        self.assertEqual(res1['imported'], 9)
        self.assertEqual(res1['matched'], 2)

        with self.factory() as session:
            ext_rows = session.scalars(select(ExternalApplication)).all()
            self.assertEqual(len(ext_rows), 9)
            by_comp = {r.company: r for r in ext_rows}
            self.assertEqual(by_comp['Kartograf'].matched_job_id, kartograf_job_id)
            self.assertEqual(by_comp['Walder'].matched_job_id, walder_job_id)
            first_seen_auwerk = by_comp['AuWerk r.e.'].first_seen_at

            # Kartograf explicit 'interview' was preserved; Walder (absent) was synced to 'open' (planned).
            kartograf_app = session.scalar(select(JobApplication).where(JobApplication.job_id == kartograf_job_id))
            walder_app = session.scalar(select(JobApplication).where(JobApplication.job_id == walder_job_id))
            self.assertEqual(kartograf_app.status, 'interview')
            self.assertFalse(kartograf_app.auto_created)
            self.assertEqual(walder_app.status, 'open')
            self.assertTrue(walder_app.auto_created)

        # Second import: update AuWerk status to Entrevista, drop Kurierwerk, add a new row.
        csv2 = """Puesto,Empresa,Location,Estatus,Último movimiento,Link,Notes / Salary
Product Owner - Commercial Platforms,AuWerk r.e.,Talheim,Entrevista,6/oct/26,https://jobs.auwerk.example.org/job/99,
New Role,NewCo GmbH,Berlin,TBD,10/oct/26,https://newco.example.org/jobs/1,
"""
        res2 = auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv2.encode('utf-8'),
        )
        self.assertEqual(res2['imported'], 2)
        with self.factory() as session:
            ext_rows = session.scalars(select(ExternalApplication)).all()
            self.assertEqual({r.company for r in ext_rows}, {'AuWerk r.e.', 'NewCo GmbH'})
            auwerk = next(r for r in ext_rows if r.company == 'AuWerk r.e.')
            self.assertEqual(auwerk.status, 'interview')
            self.assertEqual(auwerk.first_seen_at, first_seen_auwerk)

        # Third import fails -> keeps the 2 rows from res2 and records sheet_last_error.
        with self.assertRaises(RuntimeError):
            auto_apply.import_sheet_now(
                session_factory=self.factory,
                fetch_fn=lambda _u: (_ for _ in ()).throw(OSError('network down')),
            )
        with self.factory() as session:
            ext_rows = session.scalars(select(ExternalApplication)).all()
            self.assertEqual({r.company for r in ext_rows}, {'AuWerk r.e.', 'NewCo GmbH'})
            settings = session.get(AutoApplySettings, 1)
            self.assertIn('network down', settings.sheet_last_error or '')

    def test_momentum_counts_unmatched_sheet_rows_without_double_counting(self):
        today = utcnow().date()
        # Use today (guaranteed in current week) and last week for streak check.
        matched_job_id = self._add_job(
            company_name='MatchedCorp',
            title='Backend Engineer',
            url='https://matched.example.org/jobs/1',
            score=70,
        )
        csv_data = (
            'Puesto,Empresa,Location,Estatus,Último movimiento,Link,Notes / Salary\n'
            f'Backend Engineer,MatchedCorp,Berlin,TBD,{today.isoformat()},https://matched.example.org/jobs/1,\n'
            f'Role A,UnmatchedOne,Berlin,TBD,{today.isoformat()},,\n'
            f'Role B,UnmatchedTwo,Munich,No,{today.isoformat()},,\n'
            f'Role C,UnmatchedPlanned,Rheinbach,,,,\n'
            f'Role D,UnmatchedClosed,Rheinbach,Ya no disponible,{today.isoformat()},,\n'
            f'Role E,UnmatchedNoDate,Rheinbach,No,,,\n'
        )
        self._enable_settings(sheet_url='https://docs.google.com/spreadsheets/d/1MomentumSheet/edit#gid=0')
        res = auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv_data.encode('utf-8'),
        )
        self.assertEqual(res['matched'], 1)
        # Re-importing must not double count momentum events!
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv_data.encode('utf-8'),
        )
        with self.factory() as session:
            momentum = journey._application_momentum_json(session)
            # 1 matched (MatchedCorp via ApplicationMomentumEvent) + 2 unmatched with date (Role A TBD, Role B No)
            # Planned, Closed, and dateless rows do NOT count.
            self.assertEqual(momentum['applied_this_week'], 3)
            self.assertEqual(momentum['lifetime_applied'], 3)
            events = session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.job_id == matched_job_id
            )).all()
            self.assertEqual(len(events), 1)

    # --- Eligibility rules --------------------------------------------------------

    def test_eligibility_all_rules(self):
        self._enable_settings(enabled=True, mode='live', min_score=60, manual_score=85, daily_limit=2)

        # 1. Eligible email job
        j_ok = self._add_job(
            company_name='Fresh GmbH', title='PM', url='https://fresh.example.org/jobs/1',
            score=75, application_email='jobs@fresh.example.org',
        )
        # 2. Email extracted from description next to Bewerbung
        j_desc_email = self._add_job(
            company_name='DescMail AG', title='PM', url='https://descmail.example.org/jobs/1',
            score=72, description='Bitte senden Sie Ihre Bewerbung an karriere@descmail.de mit CV.',
        )
        # 3. LinkedIn excluded
        j_li = self._add_job(
            company_name='SomeCo', title='PM', url='https://www.linkedin.com/jobs/view/999', score=75,
        )
        # 4. Very fitting (>= manual_score)
        j_very_fit = self._add_job(
            company_name='DreamCo', title='PM', url='https://dream.example.org/jobs/1', score=90,
        )
        # 5. Below min_score
        j_low = self._add_job(
            company_name='LowCo', title='PM', url='https://low.example.org/jobs/1', score=55,
        )
        # 6. Inactive
        j_inactive = self._add_job(
            company_name='ClosedCo', title='PM', url='https://closed.example.org/jobs/1',
            score=75, is_active=False,
        )
        # 7. Dirty match
        j_dirty = self._add_job(
            company_name='DirtyCo', title='PM', url='https://dirty.example.org/jobs/1', score=75,
        )
        with self.factory.begin() as session:
            session.add(MatchDirtyJob(job_id=j_dirty, revision='rev1'))

        # 8. Vacancy group dedupe: j_vg1 tracked as waiting_for_reply -> j_vg2 in same vacancy group blocked!
        j_vg1 = self._add_job(
            company_name='GroupCo', title='Lead PM', url='https://groupco.example.org/jobs/10', score=75,
        )
        j_vg2 = self._add_job(
            company_name='GroupCo', title='Lead PM', url='https://groupco.example.org/jobs/10?utm_source=feed', score=75,
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=j_vg1, vacancy_group_id=j_vg1),
                JobVacancyGroup(job_id=j_vg2, vacancy_group_id=j_vg1),
                JobApplication(profile_id=self.profile_id, job_id=j_vg1, status='not_interested', auto_created=False),
            ])

        # 9. Company dedupe: multi-key active sheet row "nordsol / AuWerk r.e." (TBD) blocks "AuWerk r.e. AG"
        #    while rejected sheet row "Nordlicht" (No) does NOT block Nordlicht!
        self._enable_settings(sheet_url='https://docs.google.com/spreadsheets/d/1CoDedupe/edit#gid=0')
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: (
                'Puesto,Empresa,Location,Estatus,Último movimiento,Link,Notes / Salary\n'
                'PO,nordsol / AuWerk r.e.,Talheim,TBD,5/oct/26,,\n'
                'IOT PM,Nordlicht,Rheinstadt,No,2/oct/26,,\n'
            ).encode('utf-8'),
        )
        j_auwerk = self._add_job(
            company_name='AuWerk r.e. AG', title='Different Role', url='https://auwerk.example.org/jobs/77', score=75,
        )
        j_nordlicht = self._add_job(
            company_name='Nordlicht GmbH', title='Different Role', url='https://nordlicht.example.org/jobs/88', score=75,
        )

        # 10. Dry-run ledger row does NOT block live mode, but live ledger row blocks forever.
        j_dry_then_live = self._add_job(
            company_name='DryLiveCo', title='PM', url='https://drylive.example.org/jobs/1', score=75,
        )
        j_live_blocked = self._add_job(
            company_name='LiveBlockedCo', title='PM', url='https://liveblocked.example.org/jobs/1', score=75,
        )
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=j_dry_then_live, vacancy_key=f'job:{j_dry_then_live}',
                company_keys=['dryliveco'], channel='form', target='https://drylive.example.org/jobs/1',
                mode='dry_run', state='dry_run_done',
                # The planner always records the inputs it planned with (D4 compares them null-safely,
                # so a row without them would count as "inputs changed" and be reconsidered).
                # Round 6 (10): the same holds for the settings version (NULL counts as older).
                planned_score=75, planned_content_hash=None, settings_version=1,
            ))
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=j_live_blocked, vacancy_key=f'job:{j_live_blocked}',
                company_keys=['liveblockedco'], channel='form', target='https://liveblocked.example.org/jobs/1',
                mode='live', state='uncertain',
            ))

        smtp_env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, smtp_env, clear=False), self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)

            def check(jid, mode='live'):
                job = session.get(Job, jid)
                _ = job.employer_company, job.feed.company, job.locations
                return auto_apply.check_eligibility(session, profile, job, settings, mode=mode)

            r_ok = check(j_ok)
            self.assertTrue(r_ok.eligible)
            self.assertEqual((r_ok.channel, r_ok.target), ('email', 'jobs@fresh.example.org'))

            r_desc = check(j_desc_email)
            self.assertTrue(r_desc.eligible)
            self.assertEqual((r_desc.channel, r_desc.target), ('email', 'karriere@descmail.de'))

            self.assertEqual(check(j_li).reason, 'linkedin_excluded')
            self.assertEqual(check(j_very_fit).reason, 'very_fitting_manual')
            self.assertEqual(check(j_low).reason, 'score_below_min')
            self.assertEqual(check(j_inactive).reason, 'job_inactive')
            self.assertEqual(check(j_dirty).reason, 'job_match_dirty')
            self.assertEqual(check(j_vg2).reason, 'already_tracked')
            self.assertEqual(check(j_auwerk).reason, 'company_active_sheet')
            self.assertTrue(check(j_nordlicht).eligible)  # rejected sheet row does NOT block!
            self.assertTrue(check(j_dry_then_live, mode='live').eligible)
            self.assertEqual(check(j_dry_then_live, mode='dry_run').reason, 'already_in_dry_run_ledger')
            # D4: a changed planned input (null-safe) reopens the dry-run row.
            dry_row = session.scalar(select(AutoApplication).where(AutoApplication.job_id == j_dry_then_live))
            dry_row.planned_score = 70
            session.flush()
            self.assertTrue(check(j_dry_then_live, mode='dry_run').eligible)
            dry_row.planned_score = None
            session.flush()
            self.assertTrue(check(j_dry_then_live, mode='dry_run').eligible)
            session.rollback()
            self.assertEqual(check(j_live_blocked, mode='live').reason, 'already_in_live_ledger')

        # 11. Daily limit (live email channel only; form jobs are never deferred by quota)
        with self.factory.begin() as session:
            for idx in range(2):
                session.add(AutoApplication(
                    profile_id=self.profile_id, job_id=None, vacancy_key=f'sent:{idx}',
                    company_keys=[f'other{idx}'], channel='email', target=f'hr{idx}@other.de',
                    mode='live', state='sent', send_attempted=True, sent_at=utcnow(),
                ))
        smtp_env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }
        with patch.dict(os.environ, smtp_env, clear=False), self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job_email = session.get(Job, j_ok)
            _ = job_email.employer_company, job_email.feed.company, job_email.locations
            self.assertEqual(auto_apply.check_eligibility(session, profile, job_email, settings, mode='live').reason, 'daily_limit_reached')
            self.assertTrue(auto_apply.check_eligibility(session, profile, job_email, settings, mode='dry_run').eligible)
            # Form channel is never deferred by the email daily limit.
            job_form = session.get(Job, j_nordlicht)
            _ = job_form.employer_company, job_form.feed.company, job_form.locations
            res_form = auto_apply.check_eligibility(session, profile, job_form, settings, mode='live')
            self.assertTrue(res_form.eligible, res_form.reason)
            self.assertEqual(res_form.channel, 'form')

    # --- Never-twice, crash -> uncertain, dry-run never sends, recheck in sending ---

    def test_unique_partial_index_never_allows_two_live_rows(self):
        job_id = self._add_job(company_name='UniqueCo', title='PM', url='https://unique.example.org/jobs/1', score=75)
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['uniqueco'], channel='email', target='hr@unique.de',
                mode='live', state='queued',
            ))
        with self.assertRaises(IntegrityError):
            with self.factory.begin() as session:
                session.add(AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=['uniqueco'], channel='email', target='hr@unique.de',
                    mode='live', state='queued',
                ))
        # Dry-run row on same vacancy IS allowed alongside live, and skipped rows don't conflict.
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['uniqueco'], channel='email', target='hr@unique.de',
                mode='dry_run', state='dry_run_done',
            ))

    def test_dry_run_never_calls_smtp_and_live_commits_sending_before_smtp(self):
        job_id = self._add_job(
            company_name='MailCo', title='Product Manager', url='https://mailco.example.org/jobs/1',
            score=75, application_email='bewerbung@mailco.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='dry_run')

        # Dry-run email: must NEVER invoke smtp_send_fn!
        with self.factory.begin() as session:
            dry_row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['mailco'], channel='email', target='bewerbung@mailco.de',
                mode='dry_run', state='ready', documents=docs_meta,
            )
            session.add(dry_row)
            session.flush()
            dry_id = dry_row.id

        called_smtp = []
        outcome = auto_apply.execute_email_application(
            dry_id,
            session_factory=self.factory,
            smtp_send_fn=lambda cfg, msg: called_smtp.append((cfg, msg)),
        )
        self.assertEqual(outcome, 'dry_run_done')
        self.assertEqual(called_smtp, [])

        # Live email: commits 'sending' + Message-ID BEFORE smtp_send_fn runs!
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            live_row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['mailco'], channel='email', target='bewerbung@mailco.de',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(live_row)
            session.flush()
            live_id = live_row.id

        observed_state_during_smtp = []

        def fake_smtp(cfg, msg):
            # Read from a brand-new connection to verify 'sending' is ALREADY committed!
            with self.factory() as probe:
                row = probe.get(AutoApplication, live_id)
                observed_state_during_smtp.append((row.state, row.message_id, msg['Subject'], msg['From'], msg['To']))

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-smtp-password',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, env, clear=False):
            outcome = auto_apply.execute_email_application(
                live_id, session_factory=self.factory, smtp_send_fn=fake_smtp,
            )
        self.assertEqual(outcome, 'sent')
        self.assertEqual(len(observed_state_during_smtp), 1)
        state_at_send, msg_id, subject, from_addr, to_addr = observed_state_during_smtp[0]
        self.assertEqual(state_at_send, 'sending')
        self.assertTrue(msg_id and '@' in msg_id)
        self.assertEqual(subject, 'Bewerbung als Product Manager')
        self.assertEqual(from_addr, 'apply@my-domain.de')
        self.assertEqual(to_addr, 'bewerbung@mailco.de')

        with self.factory() as session:
            row = session.get(AutoApplication, live_id)
            self.assertEqual(row.state, 'sent')
            self.assertIsNotNone(row.sent_at)
            # JobApplication set to automated_application + applied momentum recorded once.
            app = session.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
            self.assertEqual(app.status, 'automated_application')
            events = session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.job_id == job_id,
                ApplicationMomentumEvent.event_type == 'applied',
            )).all()
            self.assertEqual(len(events), 1)

    def test_crash_in_sending_becomes_uncertain_and_never_auto_retries(self):
        job_id = self._add_job(
            company_name='CrashCo', title='PM', url='https://crashco.example.org/jobs/1',
            score=75, application_email='jobs@crashco.de',
        )
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['crashco'], channel='email', target='jobs@crashco.de',
                mode='live', state='sending', send_attempted=True,
                sending_started_at=utcnow() - timedelta(minutes=50),
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        smtp_calls = []
        worker_state = {'reconciled': False, 'next_send_at': 0.0}
        auto_apply_worker.run_cycle(
            worker_state,
            session_factory=self.factory,
            smtp_send_fn=lambda *a: smtp_calls.append(a),
        )
        # Run a second cycle too: must NEVER re-plan or auto-retry the uncertain row!
        auto_apply_worker.run_cycle(
            worker_state,
            session_factory=self.factory,
            smtp_send_fn=lambda *a: smtp_calls.append(a),
        )
        self.assertEqual(smtp_calls, [])
        with self.factory() as session:
            rows = session.scalars(select(AutoApplication).where(AutoApplication.job_id == job_id)).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].id, ledger_id)
            self.assertEqual(rows[0].state, 'uncertain')

    def test_recheck_in_sending_transaction_blocks_if_user_applied_meanwhile(self):
        job_id = self._add_job(
            company_name='RaceCo', title='PM', url='https://raceco.example.org/jobs/1',
            score=75, application_email='hr@raceco.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['raceco'], channel='email', target='hr@raceco.de',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
            # Applicant manually applies before the send step runs!
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=job_id, status='waiting_for_reply', auto_created=False,
            ))

        smtp_calls = []
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, env, clear=False):
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, smtp_send_fn=lambda *a: smtp_calls.append(a),
            )
        self.assertEqual(outcome, 'skipped')
        self.assertEqual(smtp_calls, [])

    def test_form_dry_run_and_live_mode_go_straight_to_form_ready_without_browser(self):
        job_id = self._add_job(
            company_name='FormCo', title='Product Lead', url='https://formco.example.org/apply/1',
            score=75, description='We are looking for a Product Lead to join our team.',
        )
        docs_meta = self._add_ready_docs(job_id, language='en')
        self._enable_settings(enabled=True, mode='dry_run')
        with self.factory.begin() as session:
            dry_row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['formco'], channel='form', target='https://formco.example.org/apply/1',
                mode='dry_run', state='ready', documents=docs_meta,
            )
            session.add(dry_row)
            session.flush()
            dry_id = dry_row.id

        # Both dry_run and live modes go straight to needs_manual (form_ready) with no browser run.
        outcome = auto_apply.execute_form_application(dry_id, session_factory=self.factory)
        self.assertEqual(outcome, 'needs_manual')
        with self.factory() as probe:
            dry = probe.get(AutoApplication, dry_id)
            self.assertEqual((dry.state, dry.reason), ('needs_manual', 'form_ready'))
            self.assertFalse(dry.send_attempted)
            self.assertIsNone(dry.sent_at)
            self.assertIsNone(dry.claim_token)

        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            live_row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['formco'], channel='form', target='https://formco.example.org/apply/1',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(live_row)
            session.flush()
            live_id = live_row.id

        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            outcome = auto_apply.execute_form_application(live_id, session_factory=self.factory)
        self.assertEqual(outcome, 'needs_manual')
        with self.factory() as probe:
            r = probe.get(AutoApplication, live_id)
            self.assertEqual((r.state, r.reason), ('needs_manual', 'form_ready'))
            self.assertFalse(r.send_attempted)
            self.assertIsNone(r.sent_at)
            self.assertIsNone(r.claim_token)

    def test_api_endpoints_never_expose_smtp_password_or_sheet_notes(self):
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.secret-host.invalid',
            'RADIUS_APPLY_SMTP_USER': 'secret-user',
            'RADIUS_APPLY_SMTP_PASSWORD': 'SUPER_SECRET_PASSWORD_123',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'owner@private-mail.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'owner@private-mail.example.org',  # Round 22 (item 2): owned recipient
        }
        with patch.dict(os.environ, env, clear=False), \
                patch.object(auto_apply_api, 'SessionLocal', self.factory):
            resp = client.get('/api/v1/auto-apply')
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body['settings']['enabled'])
            self.assertEqual(body['settings']['mode'], 'dry_run')
            self.assertEqual(body['smtp'], {'configured': True})
            self.assertEqual(body['notify'], {'configured': True, 'recipient_configured': True, 'recipient_owned': True})
            self.assertNotIn('from_address', body['smtp'])
            self.assertNotIn('apply@my-domain.de', resp.text)
            self.assertNotIn('owner@private-mail.example.org', resp.text)
            self.assertNotIn('SUPER_SECRET_PASSWORD_123', resp.text)
            self.assertNotIn('secret-user', resp.text)
            self.assertNotIn('smtp.secret-host.invalid', resp.text)

            # Reject non-Google sheet URL
            bad = client.put('/api/v1/auto-apply', json={'sheet_url': 'https://evil.example.org/sheet.csv'})
            self.assertEqual(bad.status_code, 422)

            # Save valid sheet URL + import
            ok = client.put('/api/v1/auto-apply', json={
                'sheet_url': 'https://docs.google.com/spreadsheets/d/1ApiSheet/edit#gid=0',
                'min_score': 65,
                'manual_score': 88,
            })
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()['settings']['min_score'], 65)

            with patch.object(auto_apply, 'fetch_sheet_csv', return_value=SAMPLE_CSV.encode('utf-8')):
                imp = client.post('/api/v1/auto-apply/sheet/import')
            self.assertEqual(imp.status_code, 200)
            self.assertEqual(imp.json()['imported'], 9)

            ext = client.get('/api/v1/auto-apply/external')
            self.assertEqual(ext.status_code, 200)
            self.assertEqual(ext.json()['total'], 9)
            self.assertNotIn('INVENTED_SECRET_PASSWORD_999', ext.text)
            self.assertNotIn('INVENTED_SALARY_NOTE_888', ext.text)

            # Resolve an uncertain row to 'sent'
            job_id = self._add_job(company_name='ResolveCo', title='PM', url='https://resolve.example.org/1', score=75)
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=['resolveco'], channel='email', target='hr@resolve.de',
                    mode='live', state='uncertain', reason='Check Sent folder',
                )
                session.add(row)
                session.flush()
                ledger_id = row.id

            resolved = client.post(
                f'/api/v1/auto-apply/applications/{ledger_id}/resolve',
                json={'resolution': 'sent'},
            )
            self.assertEqual(resolved.status_code, 200)
            self.assertEqual(resolved.json()['state'], 'sent')
            self.assertIsNotNone(resolved.json()['sent_at'])

            # Resolving an already-sent row returns 409
            again = client.post(
                f'/api/v1/auto-apply/applications/{ledger_id}/resolve',
                json={'resolution': 'skipped'},
            )
            self.assertEqual(again.status_code, 409)

    def test_planning_records_very_fitting_manual_and_queues_best_eligible_first(self):
        j_best = self._add_job(
            company_name='VeryFitCo', title='Dream PM', url='https://veryfit.example.org/jobs/1',
            score=92, application_email='jobs@veryfit.de',
        )
        j_high = self._add_job(
            company_name='HighFitCo', title='Strong PM', url='https://highfit.example.org/jobs/1',
            score=80, application_email='jobs@highfit.de',
        )
        j_mid = self._add_job(
            company_name='MidFitCo', title='Good PM', url='https://midfit.example.org/jobs/1',
            score=68, application_email='jobs@midfit.de',
        )
        self._enable_settings(enabled=True, mode='dry_run', min_score=60, manual_score=85, daily_limit=5)
        planned = auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(planned, 2)
        # Second planning pass must not create duplicate skipped or queued rows.
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        with self.factory() as session:
            rows = session.scalars(select(AutoApplication).order_by(AutoApplication.id)).all()
            by_job = {r.job_id: r for r in rows}
            self.assertEqual(by_job[j_best].state, 'skipped')
            self.assertEqual(by_job[j_best].reason, 'very_fitting_manual')
            self.assertEqual(by_job[j_high].state, 'queued')
            self.assertEqual(by_job[j_mid].state, 'queued')

    def test_pre_send_smtp_connect_retries_up_to_three_times_and_mid_send_becomes_uncertain(self):
        job1 = self._add_job(
            company_name='RetryCo', title='PM', url='https://retry.example.org/jobs/1',
            score=75, application_email='jobs@retry.de',
        )
        docs1 = self._add_ready_docs(job1, language='de')
        job2 = self._add_job(
            company_name='MidFailCo', title='PM', url='https://midfail.example.org/jobs/1',
            score=75, application_email='jobs@midfail.de',
        )
        docs2 = self._add_ready_docs(job2, language='de')
        self._enable_settings(enabled=True, mode='live', daily_limit=5)
        with self.factory.begin() as session:
            r1 = AutoApplication(
                profile_id=self.profile_id, job_id=job1, vacancy_key=f'job:{job1}',
                company_keys=['retryco'], channel='email', target='jobs@retry.de',
                mode='live', state='ready', documents=docs1,
            )
            r2 = AutoApplication(
                profile_id=self.profile_id, job_id=job2, vacancy_key=f'job:{job2}',
                company_keys=['midfailco'], channel='email', target='jobs@midfail.de',
                mode='live', state='ready', documents=docs2,
            )
            session.add_all([r1, r2])
            session.flush()
            id1, id2 = r1.id, r2.id

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, env, clear=False):
            # 3 pre-send connection failures -> attempts 1, 2 retry ('ready' with backoff), attempt 3 -> 'failed'
            def fail_connect(_cfg, _msg):
                raise auto_apply._PreSendSmtpError('connect_failed')

            self.assertEqual(auto_apply.execute_email_application(id1, session_factory=self.factory, smtp_send_fn=fail_connect), 'ready')
            self.assertEqual(auto_apply.execute_email_application(id1, session_factory=self.factory, smtp_send_fn=fail_connect), 'ready')
            self.assertEqual(auto_apply.execute_email_application(id1, session_factory=self.factory, smtp_send_fn=fail_connect), 'failed')

            # Mid-send error -> immediately 'uncertain', never retried.
            def fail_mid_send(_cfg, _msg):
                raise RuntimeError('connection reset after DATA')

            self.assertEqual(auto_apply.execute_email_application(id2, session_factory=self.factory, smtp_send_fn=fail_mid_send), 'uncertain')

    def test_user_edited_documents_are_never_auto_applied(self):
        job_id = self._add_job(
            company_name='EditedCo', title='PM', url='https://edited.example.org/jobs/1',
            score=75, application_email='jobs@edited.de',
        )
        self._add_ready_docs(job_id, language='de', origin='user')
        self._enable_settings(enabled=True, mode='dry_run')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['editedco'], channel='email', target='jobs@edited.de',
                mode='dry_run', state='queued',
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
        auto_apply.advance_preparing_once(session_factory=self.factory)
        with self.factory() as session:
            row = session.get(AutoApplication, ledger_id)
            self.assertEqual(row.state, 'needs_manual')

    # --- Review round 1 hardening regression tests (Items 3-7, 9-16, 19-20) --------

    def test_item3_and_20_mode_switch_and_disable_during_form_fill_refuses_and_commits(self):
        job_id = self._add_job(
            company_name='SwitchCo', title='Product Manager',
            url='https://switchco.example.org/apply/1',
            score=75, description='Join our product team in Berlin.',
        )
        docs_meta = self._add_ready_docs(job_id, language='en')
        self._enable_settings(enabled=True, mode='live')

        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['switchco'], channel='form', target='https://switchco.example.org/apply/1',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        # Case A (A1): settings switched to dry_run -> deferred!
        self._enable_settings(enabled=True, mode='dry_run')
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            outcome = auto_apply.execute_form_application(ledger_id, session_factory=self.factory)
        self.assertEqual(outcome, 'deferred')
        with self.factory() as probe:
            r = probe.get(AutoApplication, ledger_id)
            self.assertEqual(r.state, 'ready')
            self.assertIsNotNone(r.next_attempt_at)
            self.assertFalse(r.send_attempted)

        # Case B: auto-apply disabled -> deferred!
        self._enable_settings(enabled=False, mode='live')
        with self.factory.begin() as session:
            r = session.get(AutoApplication, ledger_id)
            r.next_attempt_at = None
            r.claim_token = None

        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            outcome = auto_apply.execute_form_application(ledger_id, session_factory=self.factory)
        self.assertEqual(outcome, 'deferred')
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertFalse(r.send_attempted)

    def test_item3_target_change_marks_skipped_target_changed_without_sending(self):
        job_id = self._add_job(
            company_name='TargetCo', title='PM', url='https://targetco.example.org/jobs/1',
            score=75, application_email='new-jobs@targetco.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['targetco'], channel='email', target='old-jobs@targetco.de',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        smtp_calls = []
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, env, clear=False):
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, smtp_send_fn=lambda *a: smtp_calls.append(a),
            )
        self.assertEqual(outcome, 'skipped')
        self.assertEqual(smtp_calls, [])
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.state, 'skipped')
            self.assertEqual(r.reason, 'target_changed')
            self.assertFalse(r.send_attempted)

    def test_item4_null_score_version_is_refused(self):
        job_id = self._add_job(
            company_name='NullVerCo', title='PM', url='https://nullver.example.org/jobs/1',
            score=75, score_version=None,
        )
        self._enable_settings(enabled=True, mode='live')
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'match_stale_version')

    def test_item5_owner_token_protects_fresh_sending_and_recovers_stale_rows(self):
        job_fresh = self._add_job(
            company_name='FreshLeaseCo', title='PM', url='https://freshlease.example.org/jobs/1',
            score=75, application_email='jobs@freshlease.de',
        )
        job_stale = self._add_job(
            company_name='StaleLeaseCo', title='PM', url='https://stalelease.example.org/jobs/1',
            score=75, application_email='jobs@stalelease.de',
        )
        now = utcnow()
        tok_fresh = str(uuid.uuid4())
        tok_stale = str(uuid.uuid4())
        with self.factory.begin() as session:
            r_fresh = AutoApplication(
                profile_id=self.profile_id, job_id=job_fresh, vacancy_key=f'job:{job_fresh}',
                company_keys=['freshleaseco'], channel='email', target='jobs@freshlease.de',
                mode='live', state='sending', send_attempted=True,
                claim_token=tok_fresh, sending_started_at=now - timedelta(minutes=35),
            )
            r_stale = AutoApplication(
                profile_id=self.profile_id, job_id=job_stale, vacancy_key=f'job:{job_stale}',
                company_keys=['staleleaseco'], channel='email', target='jobs@stalelease.de',
                mode='live', state='sending', send_attempted=True,
                claim_token=tok_stale, sending_started_at=now - timedelta(minutes=46),
            )
            session.add_all([r_fresh, r_stale])
            session.flush()
            fresh_id, stale_id = r_fresh.id, r_stale.id

        # Second worker runs recovery: must NOT touch <45 min fresh row, MUST mark >45 min stale row uncertain!
        recovered = auto_apply.reconcile_sending_once(session_factory=self.factory, now=now)
        self.assertEqual(recovered, 1)
        with self.factory() as session:
            rf = session.get(AutoApplication, fresh_id)
            rs = session.get(AutoApplication, stale_id)
            self.assertEqual(rf.state, 'sending')
            self.assertEqual(rf.claim_token, tok_fresh)
            self.assertEqual(rs.state, 'uncertain')
            self.assertIsNone(rs.claim_token)

        # Form runner claim token prevents a second worker from claiming an already-claimed ready form row.
        job_form = self._add_job(
            company_name='ClaimFormCo', title='PM', url='https://claimform.example.org/apply/1',
            score=75, description='Join our product team.',
        )
        docs_meta = self._add_ready_docs(job_form, language='en')
        self._enable_settings(enabled=True, mode='dry_run')
        with self.factory.begin() as session:
            r_form = AutoApplication(
                profile_id=self.profile_id, job_id=job_form, vacancy_key=f'job:{job_form}',
                company_keys=['claimformco'], channel='form', target='https://claimform.example.org/apply/1',
                mode='dry_run', state='ready', documents=docs_meta,
                claim_token=str(uuid.uuid4()), updated_at=now,
            )
            session.add(r_form)
            session.flush()
            form_id = r_form.id

        self.assertEqual(
            auto_apply.execute_form_application(form_id, session_factory=self.factory),
            'noop',
        )

    def test_item6_skipping_uncertain_keeps_deduped_unless_explicitly_confirmed(self):
        job_id = self._add_job(
            company_name='UncertainCo', title='PM', url='https://uncertain.example.org/jobs/1',
            score=75, application_email='jobs@uncertain.de',
        )
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['uncertainco'], channel='email', target='jobs@uncertain.de',
                mode='live', state='uncertain', send_attempted=True,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        # Skipping WITHOUT confirm_not_sent keeps send_attempted=True -> role stays deduped!
        with self.factory.begin() as session:
            resolved = auto_apply.resolve_auto_application(session, ledger_id, resolution='skipped')
            self.assertEqual(resolved.state, 'skipped')
            self.assertTrue(resolved.send_attempted)

        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'already_in_live_ledger')

        # Unique partial index also blocks inserting a second live row while send_attempted=True!
        with self.assertRaises(IntegrityError):
            with self.factory.begin() as session:
                session.add(AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=['uncertainco'], channel='email', target='jobs@uncertain.de',
                    mode='live', state='queued',
                ))

        # Reset to uncertain and explicitly confirm didn't go out -> clears send_attempted -> role allowed again!
        with self.factory.begin() as session:
            r = session.get(AutoApplication, ledger_id)
            r.state = 'uncertain'
        with self.factory.begin() as session:
            resolved = auto_apply.resolve_auto_application(
                session, ledger_id, resolution='skipped', confirm_not_sent=True,
            )
            self.assertEqual(resolved.state, 'skipped')
            self.assertFalse(resolved.send_attempted)

        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertTrue(res.eligible)

    def test_item7_muller_sheet_row_without_link_blocks_role(self):
        # Sheet row says "Muller" (no umlaut, no link, rejected so company dedupe wouldn't block).
        sheet_url = 'https://docs.google.com/spreadsheets/d/1MullerSheet/edit#gid=0'
        self._enable_settings(enabled=True, mode='live', sheet_url=sheet_url)
        csv_data = (
            'Puesto,Empresa,Location,Estatus,Último movimiento,Link\n'
            'Senior Product Manager (m/w/d),Muller,Berlin,No,2/oct/26,\n'
        )
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv_data.encode('utf-8'),
        )
        # Job added AFTER sheet import (matched_job_id is None!) with umlaut "Müller GmbH" and no link overlap!
        job_id = self._add_job(
            company_name='Müller GmbH',
            title='Senior Product Manager',
            url='https://mueller.example.org/jobs/999',
            score=75,
        )
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'in_sheet')

        # Re-importing the sheet now matches Müller GmbH directly without SQL ILIKE!
        res2 = auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv_data.encode('utf-8'),
        )
        self.assertEqual(res2['matched'], 1)

    def test_item9_live_gate_env_var_blocks_api_and_forces_worker_dry_run(self):
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        # Without RADIUS_AUTO_APPLY_LIVE=1: PUT mode='live' returns 409!
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '0'}, clear=False):
            resp = client.put('/api/v1/auto-apply', json={'mode': 'live'})
            self.assertEqual(resp.status_code, 409)
            status_resp = client.get('/api/v1/auto-apply')
            self.assertFalse(status_resp.json()['live_allowed'])

        # With RADIUS_AUTO_APPLY_LIVE=1: PUT mode='live' succeeds (200)!
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            resp = client.put('/api/v1/auto-apply', json={'mode': 'live', 'enabled': True})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()['settings']['mode'], 'live')
            self.assertTrue(resp.json()['live_allowed'])

        # If server env later drops RADIUS_AUTO_APPLY_LIVE, worker treats even a live row as dry_run (never SMTP!).
        job_id = self._add_job(
            company_name='GateCo', title='PM', url='https://gateco.example.org/jobs/1',
            score=75, application_email='jobs@gateco.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['gateco'], channel='email', target='jobs@gateco.de',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        smtp_calls = []
        env_no_live = {
            'RADIUS_AUTO_APPLY_LIVE': '0',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        # D3: If server env drops RADIUS_AUTO_APPLY_LIVE, worker leaves live ready rows completely untouched!
        with patch.dict(os.environ, env_no_live, clear=False):
            next_out = auto_apply.send_next_ready_once(
                session_factory=self.factory, smtp_send_fn=lambda *a: smtp_calls.append(a),
            )
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, smtp_send_fn=lambda *a: smtp_calls.append(a),
            )
        self.assertIsNone(next_out)
        self.assertEqual(outcome, 'noop')
        self.assertEqual(smtp_calls, [])
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.state, 'ready')
            self.assertFalse(r.send_attempted)

    def test_item10_application_email_evidence_rejects_contact_and_accepts_intent(self):
        # Contact-only email in description AND raw_metadata.application_email -> REJECTED.
        j_contact = self._add_job(
            company_name='ContactOnlyCo', title='PM', url='https://contactonly.example.org/jobs/1',
            score=75,
            application_email='fragen@contactonly.de',
            description='Bei Fragen wenden Sie sich an unseren Ansprechpartner: fragen@contactonly.de. Datenschutz: privacy@contactonly.de.',
        )
        # "Send your application to" -> ACCEPTED.
        j_en_ok = self._add_job(
            company_name='ApplyEnCo', title='PM', url='https://applyen.example.org/jobs/1',
            score=75,
            application_email='careers@applyen.de',
            description='For general questions contact info@applyen.de. Please send your application to careers@applyen.de.',
        )
        # German Bewerbungsunterlagen per E-Mail an -> ACCEPTED.
        j_de_ok = self._add_job(
            company_name='ApplyDeCo', title='PM', url='https://applyde.example.org/jobs/1',
            score=75,
            description='Bitte senden Sie Ihre Bewerbungsunterlagen per E-Mail an bewerbung@applyde.de.',
        )
        # Mixed sentence containing both contact and application wording -> ACCEPTED.
        j_mixed = self._add_job(
            company_name='MixedCo', title='PM', url='https://mixed.example.org/jobs/1',
            score=75,
            description='Bei Fragen oder für Ihre Bewerbung per E-Mail an jobs@mixed.de stehen wir zur Verfügung.',
        )
        # raw_metadata.application_email without description evidence -> REJECTED.
        j_meta_no_desc = self._add_job(
            company_name='MetaNoDescCo', title='PM', url='https://metanodesc.example.org/jobs/1',
            score=75,
            application_email='hr@metanodesc.de',
            description='We are hiring a Product Manager in Munich.',
        )

        with self.factory() as session:
            self.assertIsNone(auto_apply.extract_application_email(session.get(Job, j_contact)))
            self.assertEqual(auto_apply.extract_application_email(session.get(Job, j_en_ok)), 'careers@applyen.de')
            self.assertEqual(auto_apply.extract_application_email(session.get(Job, j_de_ok)), 'bewerbung@applyde.de')
            self.assertEqual(auto_apply.extract_application_email(session.get(Job, j_mixed)), 'jobs@mixed.de')
            self.assertIsNone(auto_apply.extract_application_email(session.get(Job, j_meta_no_desc)))

        # When only email channel is allowed and email is contact-only -> planner marks needs_manual!
        self._enable_settings(enabled=True, mode='dry_run', channels=['email'], min_score=60, manual_score=85)
        auto_apply.plan_candidates_once(session_factory=self.factory)
        with self.factory() as session:
            r = session.scalar(select(AutoApplication).where(AutoApplication.job_id == j_contact))
            self.assertIsNotNone(r)
            self.assertEqual(r.state, 'needs_manual')
            self.assertEqual(r.reason, 'ambiguous_channel')

    def test_item11_smtp_errors_persist_only_category_and_code_never_server_text(self):
        # Pure classification checks
        self.assertEqual(
            auto_apply.classify_smtp_error(smtplib.SMTPAuthenticationError(535, b'5.7.8 SECRET_AUTH_BANNER')),
            ('auth_failed', 535),
        )
        self.assertEqual(
            auto_apply.classify_smtp_error(smtplib.SMTPRecipientsRefused({'a@b.de': (550, b'SECRET_USER_UNKNOWN')})),
            ('recipient_refused', 550),
        )
        self.assertEqual(
            auto_apply.classify_smtp_error(smtplib.SMTPSenderRefused(553, b'SECRET_SENDER_TEXT', 'a@b.de')),
            ('sender_refused', 553),
        )
        self.assertEqual(
            auto_apply.classify_smtp_error(smtplib.SMTPDataError(554, b'SECRET_SPAM_DETAILS')),
            ('data_error', 554),
        )
        self.assertEqual(auto_apply.classify_smtp_error(TimeoutError('SECRET_TIMED_OUT_IP')), ('timeout', None))

        # Integration check: server text must NEVER appear in DB reason or log!
        job_id = self._add_job(
            company_name='SmtpErrCo', title='PM', url='https://smtperr.example.org/jobs/1',
            score=75, application_email='jobs@smtperr.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['smtperrco'], channel='email', target='jobs@smtperr.de',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        def fail_with_secret_server_text(_cfg, _msg):
            raise smtplib.SMTPDataError(554, b'INTERNAL_MAIL_SERVER_SECRET_TEXT_XYZ')

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, env, clear=False):
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, smtp_send_fn=fail_with_secret_server_text,
            )
        self.assertEqual(outcome, 'uncertain')
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.reason, 'smtp:data_error (554)')
            self.assertNotIn('INTERNAL_MAIL_SERVER_SECRET_TEXT_XYZ', r.reason)
            self.assertNotIn('INTERNAL_MAIL_SERVER_SECRET_TEXT_XYZ', repr(r.log))

    def test_item12_sheet_validation_generation_and_required_import_for_live(self):
        # Empty / no-header CSV is a failure
        with self.assertRaises(ValueError):
            parse_sheet_csv('')
        with self.assertRaises(ValueError):
            parse_sheet_csv('   \n\n')

        sheet_url = 'https://docs.google.com/spreadsheets/d/1GenSheet/edit#gid=0'
        self._enable_settings(enabled=True, mode='live', sheet_url=sheet_url)

        # Before first successful import of sheet_url, live eligibility returns sheet_not_imported!
        job_id = self._add_job(
            company_name='WaitSheetCo', title='PM', url='https://waitsheet.example.org/jobs/1',
            score=75, application_email='jobs@waitsheet.de',
        )
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'sheet_not_imported')

        # Import 9 rows -> generation 1, source_url recorded; now live eligibility passes!
        r1 = auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'),
        )
        self.assertEqual(r1['generation'], 1)
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            self.assertTrue(auto_apply.check_eligibility(session, profile, job, settings, mode='live').eligible)

        # 0 data rows when last good set had >3 rows -> fails and keeps the 9 rows!
        with self.assertRaises(RuntimeError):
            auto_apply.import_sheet_now(
                session_factory=self.factory,
                fetch_fn=lambda _u: b'Puesto,Empresa,Location,Estatus,Link\n',
            )
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(ExternalApplication)).all()), 9)
            self.assertEqual(session.get(AutoApplySettings, 1).sheet_generation, 1)

    def test_item13_explicit_decision_protection_and_sheet_momentum_row_key(self):
        today = utcnow().date()
        j_undone = self._add_job(
            company_name='UndoneCo', title='PM', url='https://undone.example.org/jobs/1', score=75,
        )
        j_manual_new = self._add_job(
            company_name='ManualNewCo', title='PM', url='https://manualnew.example.org/jobs/1', score=75,
        )
        j_untouched = self._add_job(
            company_name='UntouchedCo', title='PM', url='https://untouched.example.org/jobs/1', score=75,
        )
        with self.factory.begin() as session:
            # User explicitly undid back to 'new' (previous_status != None) -> MUST NOT be overwritten!
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j_undone, status='new',
                previous_status='not_interested', auto_created=True,
            ))
            # User explicitly set 'new' (auto_created=False) -> MUST NOT be overwritten!
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j_manual_new, status='new',
                previous_status=None, auto_created=False,
            ))
            # Untouched auto-created 'new' -> MAY be updated!
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j_untouched, status='new',
                previous_status=None, auto_created=True,
            ))

        csv_data = (
            'Puesto,Empresa,Location,Estatus,Último movimiento,Link\n'
            f'PM,UndoneCo,Berlin,TBD,{today.isoformat()},https://undone.example.org/jobs/1\n'
            f'PM,ManualNewCo,Berlin,TBD,{today.isoformat()},https://manualnew.example.org/jobs/1\n'
            f'PM,UntouchedCo,Berlin,TBD,{today.isoformat()},https://untouched.example.org/jobs/1\n'
            f'Later Matched Role,LaterCo,Berlin,TBD,{today.isoformat()},https://later.example.org/jobs/1\n'
        )
        self._enable_settings(sheet_url='https://docs.google.com/spreadsheets/d/1SyncSheet/edit#gid=0')
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv_data.encode('utf-8'),
        )
        with self.factory() as session:
            self.assertEqual(session.scalar(select(JobApplication.status).where(JobApplication.job_id == j_undone)), 'new')
            self.assertEqual(session.scalar(select(JobApplication.status).where(JobApplication.job_id == j_manual_new)), 'new')
            self.assertEqual(session.scalar(select(JobApplication.status).where(JobApplication.job_id == j_untouched)), 'waiting_for_reply')
            # Sheet momentum events carry source='sheet' + sheet_row_key (4 rows counted once each).
            sheet_events = session.scalars(select(ApplicationMomentumEvent).where(
                ApplicationMomentumEvent.source == 'sheet',
            )).all()
            self.assertEqual(len(sheet_events), 4)
            self.assertTrue(all(e.sheet_row_key for e in sheet_events))
            self.assertEqual(journey._application_momentum_json(session)['lifetime_applied'], 4)

        # Now the previously unmatched "LaterCo" job enters Radius and sheet re-imports: STILL counted once!
        self._add_job(
            company_name='LaterCo', title='Later Matched Role', url='https://later.example.org/jobs/1', score=75,
        )
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: csv_data.encode('utf-8'),
        )
        with self.factory() as session:
            self.assertEqual(journey._application_momentum_json(session)['lifetime_applied'], 4)

    def test_item14_sent_ledger_unblocks_company_after_terminal_journey_stage(self):
        job1 = self._add_job(
            company_name='TermStage GmbH', title='PM One', url='https://termstage.example.org/jobs/1',
            score=75, application_email='jobs@termstage.de',
        )
        job2 = self._add_job(
            company_name='TermStage GmbH', title='PM Two', url='https://termstage.example.org/jobs/2',
            score=75, application_email='jobs@termstage.de',
        )
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=job1, vacancy_key=f'job:{job1}',
                company_keys=['termstage'], channel='email', target='jobs@termstage.de',
                mode='live', state='sent', send_attempted=True, sent_at=utcnow(),
            ))
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=job1, status='automated_application', auto_created=True,
            ))

        # While job1 is active (automated_application), job2 at same company is blocked.
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            j2 = session.get(Job, job2)
            _ = j2.employer_company, j2.feed.company, j2.locations
            res = auto_apply.check_eligibility(session, profile, j2, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertIn(res.reason, ('company_active_radius', 'company_active_ledger'))

        # Move job1 to terminal 'rejected': company is now UNBLOCKED for job2, while job1 stays permanently deduped!
        with self.factory.begin() as session:
            app1 = session.scalar(select(JobApplication).where(JobApplication.job_id == job1))
            app1.status = 'rejected'

        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            j1 = session.get(Job, job1)
            j2 = session.get(Job, job2)
            _ = j1.employer_company, j1.feed.company, j1.locations
            _ = j2.employer_company, j2.feed.company, j2.locations
            self.assertTrue(auto_apply.check_eligibility(session, profile, j2, settings, mode='live').eligible)
            self.assertFalse(auto_apply.check_eligibility(session, profile, j1, settings, mode='live').eligible)

    def test_item15_rotating_planner_cursor_and_reconsideration_on_change(self):
        # Seed 27 high-scoring jobs all at one active/blocked company, plus 1 lower-scoring eligible job.
        self._enable_settings(
            enabled=True, mode='dry_run', min_score=60, manual_score=85, daily_limit=5,
            sheet_url='https://docs.google.com/spreadsheets/d/1CursorSheet/edit#gid=0',
        )
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: b'Puesto,Empresa,Location,Estatus,Link\nActive Role,BlockedCorp,Berlin,TBD,\n',
        )
        for i in range(27):
            self._add_job(
                company_name='BlockedCorp', title=f'Role {i}', url=f'https://blocked.example.org/jobs/{i}',
                score=80, external_id=f'blocked-{i}',
            )
        j_fair = self._add_job(
            company_name='FairCo', title='Eligible PM', url='https://fairco.example.org/jobs/1',
            score=65, source_content_hash='hash-v1',
        )

        # First pass inspects the first 25 (all blocked) and advances cursor without persisting transient rejections.
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(AutoApplication)).all()), 0)
            s = session.get(AutoApplySettings, 1)
            self.assertIsNotNone(s.planner_cursor_score)

        # Second pass continues from the cursor and finds FairCo!
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
        with self.factory() as session:
            row = session.scalar(select(AutoApplication).where(AutoApplication.job_id == j_fair))
            self.assertIsNotNone(row)
            self.assertEqual(row.planned_score, 65)
            self.assertEqual(row.planned_content_hash, 'hash-v1')
            row.state = 'dry_run_done'
            session.commit()

        # Unchanged dry_run_done is NOT reconsidered.
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)

        # After source_content_hash changes, dry_run_done IS reconsidered and queued again!
        with self.factory.begin() as session:
            session.get(Job, j_fair).source_content_hash = 'hash-v2'
            s = session.get(AutoApplySettings, 1)
            s.planner_cursor_score = None
            s.planner_cursor_job_id = None

        planned = 0
        for _ in range(3):
            planned += auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(planned, 1)

    def test_item16_stale_documents_return_to_preparing_at_authorisation(self):
        job_id = self._add_job(
            company_name='StaleDocCo', title='PM', url='https://staledoc.example.org/jobs/1',
            score=75, application_email='jobs@staledoc.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='live')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['staledocco'], channel='email', target='jobs@staledoc.de',
                mode='live', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
            # Bump CV revision so stored metadata no longer matches latest revision!
            cv_doc = session.scalar(select(ApplicationDocument).where(
                ApplicationDocument.job_id == job_id, ApplicationDocument.kind == 'cv',
            ))
            cv_doc.revision = 'rev-changed-newer'

        smtp_calls = []
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, env, clear=False):
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, smtp_send_fn=lambda *a: smtp_calls.append(a),
            )
        self.assertEqual(outcome, 'preparing')
        self.assertEqual(smtp_calls, [])
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.state, 'preparing')
            self.assertFalse(r.send_attempted)

    def test_item19_header_normalization_subject_cap_and_build_error_marks_failed(self):
        long_title = 'Senior\r\nProduct\t\tManager ' + ('X' * 250)
        msg = auto_apply.build_application_email(
            from_address='apply@my-domain.de',
            to_address='jobs@acme.de',
            job_title=long_title,
            language='en',
            letter_body=_letter_doc('en'),
            applicant_name='Ada\nLovelace',
            applicant_phone='+49 170 0000000',
            files={'cv': ('CV\nFile.pdf', b'%PDF-1.4')},
            message_id='<msg-1@my-domain.de>',
        )
        subj = str(msg['Subject'])
        self.assertNotIn('\r', subj)
        self.assertNotIn('\n', subj)
        self.assertLessEqual(len(subj), 200)

        # Build error inside execute_email_application marks row 'failed' instead of raising.
        job_id = self._add_job(
            company_name='BuildErrCo', title='PM', url='https://builderr.example.org/jobs/1',
            score=75, application_email='jobs@builderr.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='dry_run')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['builderrco'], channel='email', target='jobs@builderr.de',
                mode='dry_run', state='ready', documents=docs_meta,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        with patch.object(auto_apply, 'build_application_email', side_effect=ValueError('bad header')):
            outcome = auto_apply.execute_email_application(ledger_id, session_factory=self.factory)
        self.assertEqual(outcome, 'failed')
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.state, 'failed')
            self.assertIn('Email construction failed', r.reason or '')

    # --- Review round 3 regression tests (Sections A, C4, D1–D7, E1–E2) -----------

    def test_r3_d1_sent_row_still_blocks_company_with_explicit_new_journey(self):
        j1 = self._add_job(company_name='NewStageCo', title='PM 1', url='https://newstage.example.org/jobs/1', score=75)
        j2 = self._add_job(company_name='NewStageCo', title='PM 2', url='https://newstage.example.org/jobs/2', score=75)
        self._enable_settings(enabled=True, mode='live', channels=['form'])
        with self.factory.begin() as session:
            # Explicit 'new' Journey row (e.g., applicant kept it at 'new' before send).
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j1, status='new', auto_created=False,
            ))
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=j1, vacancy_key=f'job:{j1}',
                company_keys=['newstageco'], channel='form', target='https://newstage.example.org/jobs/1',
                mode='live', state='sent', send_attempted=True, sent_at=utcnow(),
            ))

        # Sent row MUST still block NewStageCo while Journey is explicit 'new'!
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job2 = session.get(Job, j2)
            _ = job2.employer_company, job2.feed.company, job2.locations
            res = auto_apply.check_eligibility(session, profile, job2, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'company_active_ledger')

        # Only moving Journey to a terminal stage ('closed'/'rejected'/'not_interested') releases the company.
        with self.factory.begin() as session:
            app1 = session.scalar(select(JobApplication).where(JobApplication.job_id == j1))
            app1.status = 'closed'
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job2 = session.get(Job, j2)
            _ = job2.employer_company, job2.feed.company, job2.locations
            res = auto_apply.check_eligibility(session, profile, job2, settings, mode='live')
            self.assertTrue(res.eligible)

    def test_r3_d2_unified_channel_resolver_no_smtp_both_channels_no_target_changed_loop(self):
        job_id = self._add_job(
            company_name='BothChanCo', title='PM', url='https://bothchan.example.org/apply/1',
            score=75,
            description='Send your application to jobs@bothchan.de or apply online.',
        )
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'], min_score=60, manual_score=85)

        env_no_smtp = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': '', 'RADIUS_APPLY_FROM': '',
        }
        with patch.dict(os.environ, env_no_smtp, clear=False):
            with self.factory() as session:
                job = session.get(Job, job_id)
                settings = session.get(AutoApplySettings, 1)
                # Direct unified resolver check: no SMTP + both channels -> falls back to form cleanly.
                resolved = auto_apply.resolve_channel(job, settings, smtp_configured=False)
                self.assertEqual((resolved.channel, resolved.target, resolved.reason), ('form', 'https://bothchan.example.org/apply/1', None))

            # Plan -> queues 'form' row.
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
            with self.factory() as session:
                row = session.scalar(select(AutoApplication).where(AutoApplication.job_id == job_id))
                self.assertEqual(row.channel, 'form')
                ledger_id = row.id

            # Prepare docs + advance -> moves to 'ready'.
            docs_meta = self._add_ready_docs(job_id, language='en')
            with self.factory.begin() as session:
                r = session.get(AutoApplication, ledger_id)
                r.documents = docs_meta
                r.state = 'ready'

            # Execute form -> MUST NOT fail with target_changed; goes straight to needs_manual (form_ready).
            outcome = auto_apply.execute_form_application(ledger_id, session_factory=self.factory)
            self.assertEqual(outcome, 'needs_manual')
            with self.factory() as session:
                r = session.get(AutoApplication, ledger_id)
                self.assertEqual((r.state, r.reason), ('needs_manual', 'form_ready'))

    def test_r3_d3_gate_off_worker_leaves_live_ready_rows_untouched(self):
        j_live_form = self._add_job(company_name='LiveFormCo', title='PM', url='https://liveform.example.org/apply/1', score=75)
        j_dry_email = self._add_job(
            company_name='DryMailCo', title='PM', url='https://drymail.example.org/jobs/1',
            score=75, application_email='jobs@drymail.de',
        )
        docs_f = self._add_ready_docs(j_live_form, language='en')
        docs_e = self._add_ready_docs(j_dry_email, language='de')
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        with self.factory.begin() as session:
            r_live = AutoApplication(
                profile_id=self.profile_id, job_id=j_live_form, vacancy_key=f'job:{j_live_form}',
                company_keys=['liveformco'], channel='form', target='https://liveform.example.org/apply/1',
                mode='live', state='ready', documents=docs_f,
            )
            r_dry = AutoApplication(
                profile_id=self.profile_id, job_id=j_dry_email, vacancy_key=f'job:{j_dry_email}',
                company_keys=['drymailco'], channel='email', target='jobs@drymail.de',
                mode='dry_run', state='ready', documents=docs_e,
            )
            session.add_all([r_live, r_dry])
            session.flush()
            live_id, dry_id = r_live.id, r_dry.id

        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '0'}, clear=False):
            # Direct form execution on live row -> noop, row untouched!
            self.assertEqual(auto_apply.execute_form_application(live_id, session_factory=self.factory), 'noop')
            # send_next_ready_once picks the dry_run row, never the live row!
            self.assertEqual(auto_apply.send_next_ready_once(session_factory=self.factory), 'dry_run_done')
            # Second call with only the live ready row remaining -> returns None, leaves live row untouched!
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory))

        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, live_id).state, 'ready')
            self.assertFalse(session.get(AutoApplication, live_id).send_attempted)
            self.assertEqual(session.get(AutoApplication, dry_id).state, 'dry_run_done')

    def test_r3_d4_rearm_reconsidered_with_unchanged_inputs_and_null_safe_comparisons(self):
        job_id = self._add_job(
            company_name='RearmCo', title='PM', url='https://rearm.example.org/apply/1',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            job = session.get(Job, job_id)
            job.source_content_hash = None  # Also exercise NULL content hash comparison!
        self._enable_settings(enabled=True, mode='live', channels=['form'])

        with self.factory.begin() as session:
            now = utcnow()
            old_row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['rearmco'], channel='form', target='https://rearm.example.org/apply/1',
                mode='live', state='uncertain', send_attempted=True,
                sending_started_at=now, planned_score=75, planned_content_hash=None,
            )
            session.add(old_row)
            session.flush()
            old_id = old_row.id

        # Resolve with confirm_not_sent=True -> sets rearmed_at and clears send_attempted.
        with self.factory.begin() as session:
            resolved = auto_apply.resolve_auto_application(
                session, old_id, resolution='skipped', confirm_not_sent=True,
            )
            self.assertEqual(resolved.state, 'skipped')
            self.assertFalse(resolved.send_attempted)
            self.assertIsNotNone(resolved.rearmed_at)

        # Planner MUST reconsider the job even though score (75) and source_content_hash (None) are UNCHANGED!
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            planned = auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(planned, 1)
        with self.factory() as session:
            rows = session.scalars(
                select(AutoApplication).where(AutoApplication.job_id == job_id).order_by(AutoApplication.id)
            ).all()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1].state, 'queued')

        # Null-safe IS DISTINCT FROM: skipped row (not rearmed) with planned_content_hash=None IS reconsidered when job hash changes to non-null!
        job_null = self._add_job(
            company_name='NullHashCo', title='PM', url='https://nullhash.example.org/apply/1',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=job_null, vacancy_key=f'job:{job_null}',
                company_keys=['nullhashco'], channel='form', target='https://nullhash.example.org/apply/1',
                mode='live', state='skipped', reason='manual_skip', send_attempted=False,
                planned_score=75, planned_content_hash=None,
            ))
            session.get(Job, job_null).source_content_hash = 'new-hash-123'
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)

    def test_r3_d5_preparing_with_company_block_stays_preparing_with_defer_time(self):
        job_id = self._add_job(
            company_name='PrepBlockCo', title='PM', url='https://prepblock.example.org/apply/1',
            score=75, description='Apply online.',
        )
        self._enable_settings(
            enabled=True, mode='dry_run', channels=['form'],
            sheet_url='https://docs.google.com/spreadsheets/d/1PrepBlock/edit#gid=0',
        )
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: b'Puesto,Empresa,Location,Estatus,Link\nOther Role,PrepBlockCo,Berlin,TBD,\n',
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['prepblockco'], channel='form', target='https://prepblock.example.org/apply/1',
                mode='dry_run', state='preparing',
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        auto_apply.advance_preparing_once(session_factory=self.factory)
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.state, 'preparing')
            self.assertEqual(r.reason, 'company_active_sheet')
            self.assertIsNotNone(r.next_attempt_at)

    def test_r3_d6_null_digest_and_missing_render_id_count_as_stale(self):
        job_id = self._add_job(
            company_name='NullDigestCo', title='PM', url='https://nulldigest.example.org/jobs/1',
            score=75, application_email='jobs@nulldigest.de',
        )
        docs_meta = self._add_ready_docs(job_id, language='de')
        self._enable_settings(enabled=True, mode='dry_run', channels=['email'])

        # Case 1: null input_digest on ledger documents metadata -> stale -> back to 'preparing'!
        docs_null_digest = dict(docs_meta, input_digest=None)
        with self.factory.begin() as session:
            row1 = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['nulldigestco'], channel='email', target='jobs@nulldigest.de',
                mode='dry_run', state='ready', documents=docs_null_digest,
            )
            session.add(row1)
            session.flush()
            id1 = row1.id

        self.assertEqual(auto_apply.execute_email_application(id1, session_factory=self.factory), 'preparing')
        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, id1).state, 'preparing')

        # Case 2: missing render_id -> stale -> back to 'preparing'!
        docs_no_rid = {
            'language': docs_meta['language'],
            'input_digest': docs_meta['input_digest'],
            'cv': {k: v for k, v in docs_meta['cv'].items() if k != 'render_id'},
            'letter': dict(docs_meta['letter']),
        }
        with self.factory.begin() as session:
            r = session.get(AutoApplication, id1)
            r.state = 'ready'
            r.documents = docs_no_rid
        self.assertEqual(auto_apply.execute_email_application(id1, session_factory=self.factory), 'preparing')

        # Case 3: _documents_fresh_digest returns None -> fail closed -> back to 'preparing'!
        with self.factory.begin() as session:
            r = session.get(AutoApplication, id1)
            r.state = 'ready'
            r.documents = docs_meta
        with patch.object(auto_apply, '_documents_fresh_digest', return_value=None):
            self.assertEqual(auto_apply.execute_email_application(id1, session_factory=self.factory), 'preparing')

    def test_r3_d7_email_clause_split_rejects_onlineportal_plus_fragen_address(self):
        job_semi = self._add_job(
            company_name='PortalFragenCo', title='PM', url='https://portalfragen.example.org/jobs/1',
            score=75,
            description='Bewerbung an unser Onlineportal; Fragen an recruiter@acme.test',
        )
        job_comma = self._add_job(
            company_name='PortalFragen2Co', title='PM', url='https://portalfragen2.example.org/jobs/1',
            score=75,
            description='Bewerbung an unser Onlineportal, Fragen an recruiter@acme.test',
        )
        job_both = self._add_job(
            company_name='BothClausesCo', title='PM', url='https://bothclauses.example.org/jobs/1',
            score=75,
            description='Bewerbung per E-Mail an jobs@acme.test; Fragen an recruiter@acme.test',
        )
        self._enable_settings(enabled=True, mode='dry_run', channels=['email'])
        with self.factory() as session:
            settings = session.get(AutoApplySettings, 1)
            self.assertIsNone(auto_apply.extract_application_email(session.get(Job, job_semi)))
            self.assertIsNone(auto_apply.extract_application_email(session.get(Job, job_comma)))
            self.assertEqual(auto_apply.extract_application_email(session.get(Job, job_both)), 'jobs@acme.test')
            res = auto_apply.resolve_channel(session.get(Job, job_semi), settings, smtp_configured=True)
            self.assertIsNone(res.channel)
            self.assertEqual(res.reason, 'ambiguous_channel')

    def test_r3_e2_clearing_sheet_url_during_import_aborts_publish(self):
        sheet_url = 'https://docs.google.com/spreadsheets/d/1ClearDuringImport/edit#gid=0'
        self._enable_settings(sheet_url=sheet_url)

        def fetch_while_clearing(_u):
            # User clears sheet_url in settings while HTTP fetch is in flight!
            self._enable_settings(sheet_url=None)
            return b'Puesto,Empresa,Location,Estatus,Link\nPM,Acme,Berlin,TBD,\n'

        with self.assertRaises(RuntimeError):
            auto_apply.import_sheet_now(
                session_factory=self.factory,
                sheet_url=sheet_url,
                fetch_fn=fetch_while_clearing,
            )
        with self.factory() as session:
            self.assertEqual(session.scalars(select(ExternalApplication)).all(), [])
            s = session.get(AutoApplySettings, 1)
            self.assertIsNone(s.sheet_url)
            self.assertEqual(s.sheet_generation, 0)

    def test_r3_e2_concurrent_imports_coalesce_and_one_connection_pool_works(self):
        import threading
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        sheet_url = 'https://docs.google.com/spreadsheets/d/1CoalesceSheet/edit#gid=0'
        self._enable_settings(sheet_url=sheet_url)

        # 1. In-process concurrent import coalesces immediately with 'import already running'.
        in_fetch = threading.Event()
        release_fetch = threading.Event()
        fetch_calls = []

        def slow_fetch(_u):
            fetch_calls.append(True)
            in_fetch.set()
            release_fetch.wait(timeout=5)
            return b'Puesto,Empresa,Location,Estatus,Link\nPM,CoalesceCo,Berlin,TBD,\n'

        results: list[dict] = []

        def run_first():
            results.append(auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=slow_fetch))

        t = threading.Thread(target=run_first, daemon=True)
        t.start()
        self.assertTrue(in_fetch.wait(timeout=5))
        second = auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: b'Puesto,Empresa,Location,Estatus,Link\nPM,Other,Berlin,TBD,\n',
        )
        release_fetch.set()
        t.join(timeout=10)
        self.assertEqual(len(fetch_calls), 1)
        self.assertTrue(second.get('coalesced'))
        self.assertEqual(second.get('message'), 'import already running')
        self.assertEqual(results[0]['imported'], 1)

        # 2. Cross-transaction pg_try_advisory_xact_lock coalesces when another transaction holds the import key.
        with self.factory.begin() as blocker:
            blocker.execute(
                text('SELECT pg_advisory_xact_lock(:ns, :key)'),
                {'ns': auto_apply.AUTO_APPLY_LOCK_NAMESPACE, 'key': auto_apply.AUTO_APPLY_SHEET_LOCK_KEY},
            )
            coalesced = auto_apply.import_sheet_now(
                session_factory=self.factory,
                fetch_fn=lambda _u: b'Puesto,Empresa,Location,Estatus,Link\nPM,BlockedTxCo,Berlin,TBD,\n',
            )
        self.assertTrue(coalesced.get('coalesced'))
        self.assertEqual(coalesced.get('message'), 'import already running')

        # 3. Sheet import works cleanly with a ONE-connection pool (pool_size=1, max_overflow=0) and bounded batches!
        self._add_job(company_name='OnePoolA', title='Role A', url='https://onepoola.example.org/jobs/1', score=75)
        self._add_job(company_name='OnePoolB', title='Role B', url='https://onepoolb.example.org/jobs/2', score=75)
        one_conn_engine = create_engine(pg.url(), pool_size=1, max_overflow=0, pool_timeout=3)
        self.addCleanup(one_conn_engine.dispose)
        one_conn_factory = sessionmaker(one_conn_engine, autoflush=False, expire_on_commit=False)

        res_one = auto_apply.import_sheet_now(
            session_factory=one_conn_factory,
            fetch_fn=lambda _u: (
                b'Puesto,Empresa,Location,Estatus,Link\n'
                b'Role A,OnePoolA,Berlin,TBD,https://onepoola.example.org/jobs/1\n'
                b'Role B,OnePoolB,Berlin,TBD,\n'
            ),
            match_batch_size=1,
        )
        self.assertEqual(res_one['imported'], 2)
        self.assertEqual(res_one['matched'], 2)


    # --- Review round 5 -------------------------------------------------------------------------

    def _r5_ledger(self, job_id, company, *, state, send_attempted=False, reason=None, channel='form', mode='live'):
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=company_keys(company), channel=channel,
                target=f'https://{company.lower()}.example.org/apply/{job_id}',
                mode=mode, state=state, send_attempted=send_attempted, reason=reason,
            )
            session.add(row)
            session.flush()
            return row.id

    def _r5_check(self, job_id, mode='live'):
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            return auto_apply.check_eligibility(session, profile, job, settings, mode=mode)

    def test_r5_2_5_uncertain_row_blocks_other_roles_at_its_company(self):
        self._enable_settings(enabled=True, mode='live', channels=['form'])
        cases = (
            ('UncertainCo', dict(state='uncertain', send_attempted=True), False),
            ('AttemptedCo', dict(state='needs_manual', send_attempted=True, reason='websocket_required'), False),
            ('BouncedCo', dict(state='needs_manual', send_attempted=True, reason='bounced'), True),
            ('NothingLeftCo', dict(state='needs_manual', send_attempted=False, reason='login_required'), True),
        )
        env = {'RADIUS_AUTO_APPLY_LIVE': '1'}
        for company, ledger, eligible in cases:
            with self.subTest(company=company), patch.dict(os.environ, env, clear=False):
                first = self._add_job(company_name=company, title='Product Manager',
                                      url=f'https://{company.lower()}.example.org/apply/1', score=75,
                                      description='Apply online.', external_id=f'{company}-1')
                other = self._add_job(company_name=company, title='Product Owner',
                                      url=f'https://{company.lower()}.example.org/apply/2', score=75,
                                      description='Apply online.', external_id=f'{company}-2')
                self._r5_ledger(first, company, **ledger)
                result = self._r5_check(other)
                self.assertEqual(result.eligible, eligible, result.reason)
                if not eligible:
                    self.assertEqual(result.reason, 'company_active_ledger')

    def _r5_live_form_row(self, company, *, score=75):
        job_id = self._add_job(company_name=company, title='PM', url=f'https://{company.lower()}.example.org/apply/1',
                               score=score, description='Apply online.')
        docs = self._add_ready_docs(job_id, language='en')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=company_keys(company), channel='form',
                target=f'https://{company.lower()}.example.org/apply/1',
                mode='live', state='ready', documents=docs, planned_score=score,
            )
            session.add(row)
            session.flush()
            return job_id, row.id

    def _r5_execute(self, ledger_id):
        env = {'RADIUS_AUTO_APPLY_LIVE': '1'}
        with patch.dict(os.environ, env, clear=False):
            return auto_apply.execute_form_application(ledger_id, session_factory=self.factory)

    def test_r5_4_1_changing_manual_score_alone_reconsiders_a_skipped_role(self):
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)
        job_id = self._add_job(company_name='TopFitCo', title='PM', url='https://topfit.example.org/apply/1',
                               score=90, description='Apply online.')
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'], min_score=60, manual_score=85)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        with self.factory() as session:
            rows = session.scalars(select(AutoApplication).where(AutoApplication.job_id == job_id)).all()
            self.assertEqual([(r.state, r.reason) for r in rows], [('skipped', 'very_fitting_manual')])
            version = rows[0].settings_version
        # Unrelated saves keep the version (no re-planning churn).
        self.assertEqual(client.put('/api/v1/auto-apply', json={'inbox_enabled': True}).status_code, 200)
        self.assertEqual(client.put('/api/v1/auto-apply', json={'daily_limit': 3}).status_code, 200)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        resp = client.put('/api/v1/auto-apply', json={'manual_score': 95})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['settings']['settings_version'], version + 1)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
        with self.factory() as session:
            rows = session.scalars(
                select(AutoApplication).where(AutoApplication.job_id == job_id).order_by(AutoApplication.id)
            ).all()
            self.assertEqual([r.state for r in rows], ['skipped', 'queued'])
            self.assertEqual(rows[1].settings_version, version + 1)

    def test_r6_10_legacy_row_without_settings_version_is_reconsidered_after_a_threshold_edit(self):
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)
        job_id = self._add_job(company_name='Kestrel Werke', title='PM', url='https://kestrel-werke.example.org/apply/1',
                               score=90, description='Apply online.')
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'], min_score=60, manual_score=85)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 0)
        with self.factory.begin() as session:
            row = session.scalars(select(AutoApplication).where(AutoApplication.job_id == job_id)).one()
            self.assertEqual((row.state, row.reason), ('skipped', 'very_fitting_manual'))
            row.settings_version = None  # planned before the column existed
        resp = client.put('/api/v1/auto-apply', json={'manual_score': 95})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(auto_apply.plan_candidates_once(session_factory=self.factory), 1)
        with self.factory() as session:
            states = session.scalars(
                select(AutoApplication.state).where(AutoApplication.job_id == job_id).order_by(AutoApplication.id)
            ).all()
            self.assertEqual(states, ['skipped', 'queued'])

    def test_r5_4_2_stale_sheet_fetch_is_discarded(self):
        sheet_url = 'https://docs.google.com/spreadsheets/d/1TestSheetId/edit#gid=0'
        self._enable_settings(sheet_url=sheet_url)

        def slow_fetch(_url):
            # Another import publishes while this fetch is in flight.
            with self.factory.begin() as session:
                settings = session.get(AutoApplySettings, 1)
                settings.sheet_generation = int(settings.sheet_generation or 0) + 1
            return SAMPLE_CSV.encode('utf-8')

        result = auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=slow_fetch)
        self.assertTrue(result['discarded'])
        self.assertEqual(result['imported'], 0)
        with self.factory() as session:
            self.assertEqual(session.query(ExternalApplication).count(), 0)
            self.assertEqual(session.get(AutoApplySettings, 1).sheet_generation, 1)
        fresh = auto_apply.import_sheet_now(session_factory=self.factory,
                                            fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'))
        self.assertFalse(fresh.get('discarded', False))
        self.assertEqual(fresh['imported'], 9)

    def test_r7_7_smtp_builds_and_connects_before_authorisation_and_retries_on_drop(self):
        import smtplib

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])

        # 1. Ordering: message is built and SMTP connects+authenticates BEFORE committing 'sending'.
        job1 = self._add_job(
            company_name='Kestrel Solar', title='Product Manager',
            url='https://kestrel-solar.example.org/jobs/1',
            score=75, application_email='jobs@kestrel-solar.de',
        )
        docs1 = self._add_ready_docs(job1, language='de')
        with self.factory.begin() as session:
            row1 = AutoApplication(
                profile_id=self.profile_id, job_id=job1, vacancy_key=f'job:{job1}',
                company_keys=['kestrel solar'], channel='email', target='jobs@kestrel-solar.de',
                mode='live', state='ready', documents=docs1,
            )
            session.add(row1)
            session.flush()
            id1 = row1.id

        events = []
        orig_build = auto_apply.build_application_email
        factory = self.factory

        def spy_build(*args, **kwargs):
            with factory() as probe:
                r = probe.get(AutoApplication, id1)
                events.append(('build', r.state, bool(r.send_attempted)))
            return orig_build(*args, **kwargs)

        class FakeSmtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}

            def __init__(self, host, port, timeout=None):
                with factory() as probe:
                    r = probe.get(AutoApplication, id1)
                    events.append(('connect', r.state, bool(r.send_attempted)))

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def auth(self, mechanism, authobject):
                with factory() as probe:
                    r = probe.get(AutoApplication, id1)
                    events.append(('login', r.state, bool(r.send_attempted)))
                return (235, b'OK')

            def mail(self, sender):
                with factory() as probe:
                    r = probe.get(AutoApplication, id1)
                    events.append(('mail', r.state, bool(r.send_attempted)))
                return (250, b'OK')

            def rcpt(self, recip):
                with factory() as probe:
                    r = probe.get(AutoApplication, id1)
                    events.append(('rcpt', r.state, bool(r.send_attempted)))
                return (250, b'OK')

            def noop(self):
                with factory() as probe:
                    r = probe.get(AutoApplication, id1)
                    events.append(('noop', r.state, bool(r.send_attempted)))
                return (250, b'OK')

            def rset(self):
                events.append(('rset',))
                return (250, b'OK')

            def data(self, raw_bytes):
                with factory() as probe:
                    r = probe.get(AutoApplication, id1)
                    events.append(('data', r.state, bool(r.send_attempted), bool(r.message_id), isinstance(raw_bytes, bytes)))
                return (250, b'OK')

            def quit(self):
                events.append(('quit',))

        with patch.dict(os.environ, env, clear=False), \
                patch.object(auto_apply, 'build_application_email', side_effect=spy_build), \
                patch.object(smtplib, 'SMTP', FakeSmtp):
            outcome = auto_apply.execute_email_application(id1, session_factory=self.factory)
        self.assertEqual(outcome, 'sent')
        self.assertEqual(events, [
            ('build', 'ready', False),
            ('connect', 'ready', False),
            ('login', 'ready', False),
            ('mail', 'ready', False),
            ('rcpt', 'ready', False),
            ('noop', 'ready', False),
            ('data', 'sending', True, True, True),
            ('quit',),
        ])

        # 2. If the applicant applies while SMTP login is in flight, authorisation skips and never calls data().
        job2 = self._add_job(
            company_name='Bramble Wind', title='Product Lead',
            url='https://bramble-wind.example.org/jobs/2',
            score=75, application_email='jobs@bramble-wind.de',
        )
        docs2 = self._add_ready_docs(job2, language='de')
        with self.factory.begin() as session:
            row2 = AutoApplication(
                profile_id=self.profile_id, job_id=job2, vacancy_key=f'job:{job2}',
                company_keys=['bramble wind'], channel='email', target='jobs@bramble-wind.de',
                mode='live', state='ready', documents=docs2,
            )
            session.add(row2)
            session.flush()
            id2 = row2.id

        race_sent = []
        race_rset = []
        race_closed = []
        profile_id = self.profile_id

        class RaceSmtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}

            def __init__(self, *a, **kw):
                pass

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def auth(self, mechanism, authobject):
                with factory.begin() as session:
                    session.add(JobApplication(
                        profile_id=profile_id, job_id=job2, status='waiting_for_reply', auto_created=False,
                    ))
                return (235, b'OK')

            def mail(self, sender):
                return (250, b'OK')

            def rcpt(self, recip):
                return (250, b'OK')

            def noop(self):
                return (250, b'OK')

            def rset(self):
                race_rset.append(True)
                return (250, b'OK')

            def data(self, raw_bytes):
                race_sent.append(raw_bytes)
                return (250, b'OK')

            def quit(self):
                race_closed.append(True)

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', RaceSmtp):
            outcome2 = auto_apply.execute_email_application(id2, session_factory=self.factory)
        self.assertEqual(outcome2, 'skipped')
        self.assertEqual(race_sent, [])
        self.assertEqual(race_rset, [True])
        self.assertEqual(race_closed, [True])
        with self.factory() as session:
            r2 = session.get(AutoApplication, id2)
            self.assertFalse(r2.send_attempted)

        # 3. If the SMTP connection drops before authorisation, retry normally with send_attempted NOT set.
        job3 = self._add_job(
            company_name='Alder Grid', title='Energy PM',
            url='https://alder-grid.example.org/jobs/3',
            score=75, application_email='jobs@alder-grid.de',
        )
        docs3 = self._add_ready_docs(job3, language='de')
        with self.factory.begin() as session:
            row3 = AutoApplication(
                profile_id=self.profile_id, job_id=job3, vacancy_key=f'job:{job3}',
                company_keys=['alder grid'], channel='email', target='jobs@alder-grid.de',
                mode='live', state='ready', documents=docs3,
            )
            session.add(row3)
            session.flush()
            id3 = row3.id

        drop_sent = []

        class DroppingSmtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}

            def __init__(self, *a, **kw):
                pass

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def auth(self, mechanism, authobject):
                raise ConnectionResetError('dropped before auth')

            def data(self, raw_bytes):
                drop_sent.append(raw_bytes)
                return (250, b'OK')

            def quit(self):
                pass

            def close(self):
                pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', DroppingSmtp):
            outcome3 = auto_apply.execute_email_application(id3, session_factory=self.factory)
        self.assertEqual(outcome3, 'ready')
        self.assertEqual(drop_sent, [])
        with self.factory() as session:
            r3 = session.get(AutoApplication, id3)
            self.assertEqual(r3.state, 'ready')
            self.assertEqual(r3.attempts, 1)
            self.assertFalse(r3.send_attempted)
            self.assertIsNone(r3.sending_started_at)
            self.assertEqual(r3.reason, 'smtp:connect_failed')

    def test_r8_4_live_email_low_level_envelope_noop_timeout_and_data_started_branches(self):
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        def make_ready_email(slug: str) -> int:
            job_id = self._add_job(
                company_name=f'{slug.title()} Works',
                title='Product Manager',
                url=f'https://{slug}.example.org/jobs/1',
                score=75,
                application_email=f'jobs@{slug}.invalid',
            )
            docs = self._add_ready_docs(job_id, language='de')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=[f'{slug} works'], channel='email', target=f'jobs@{slug}.invalid',
                    mode='live', state='ready', documents=docs,
                )
                session.add(row)
                session.flush()
                return row.id

        # Branch A: MAIL FROM refused (non-250) -> pre-auth retry, send_attempted stays False, no data().
        id_mail = make_ready_email('mailref')
        mail_data = []

        class MailRefusedSmtp:
            def __init__(self, *a, **kw):
                pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (553, b'SECRET_MAIL_FROM_DENIED')
            def rcpt(self, recip): raise AssertionError('rcpt should not run')
            def rset(self): return (250, b'OK')
            def data(self, raw): mail_data.append(raw); return (250, b'OK')
            def quit(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', MailRefusedSmtp):
            self.assertEqual(auto_apply.execute_email_application(id_mail, session_factory=self.factory), 'ready')
        self.assertEqual(mail_data, [])
        with self.factory() as session:
            r = session.get(AutoApplication, id_mail)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('ready', False, 'smtp:sender_refused (553)'))

        # Branch B: RCPT TO refused (non-250/251) -> pre-auth retry, send_attempted stays False, no data().
        id_rcpt = make_ready_email('rcptref')
        rcpt_data = []

        class RcptRefusedSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (550, b'SECRET_USER_UNKNOWN')
            def rset(self): return (250, b'OK')
            def data(self, raw): rcpt_data.append(raw); return (250, b'OK')
            def quit(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', RcptRefusedSmtp):
            self.assertEqual(auto_apply.execute_email_application(id_rcpt, session_factory=self.factory), 'ready')
        self.assertEqual(rcpt_data, [])
        with self.factory() as session:
            r = session.get(AutoApplication, id_rcpt)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('ready', False, 'smtp:recipient_refused (550)'))

        # Branch C: NOOP right before commit fails (dropped idle connection) -> pre-auth retry, send_attempted False.
        id_noop = make_ready_email('noopdrop')
        noop_data = []

        class NoopDropSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (251, b'Will forward')
            def noop(self): raise ConnectionResetError('idle connection dropped')
            def data(self, raw): noop_data.append(raw); return (250, b'OK')
            def quit(self): raise ConnectionResetError('closed')
            def close(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', NoopDropSmtp):
            self.assertEqual(auto_apply.execute_email_application(id_noop, session_factory=self.factory), 'ready')
        self.assertEqual(noop_data, [])
        with self.factory() as session:
            r = session.get(AutoApplication, id_noop)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('ready', False, 'smtp:connect_failed'))

        # Branch D: DB wait between RCPT and commit > 30s -> RSET, close, retry later, send_attempted False, no data().
        id_slow = make_ready_email('slowdb')
        slow_events = []
        clock_ticks = iter([100.0, 131.5])

        class SlowWaitSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): slow_events.append('rcpt'); return (250, b'OK')
            def noop(self): slow_events.append('noop'); return (250, b'OK')
            def rset(self): slow_events.append('rset'); return (250, b'OK')
            def data(self, raw): slow_events.append('data'); return (250, b'OK')
            def quit(self): slow_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', SlowWaitSmtp):
            outcome = auto_apply.execute_email_application(
                id_slow, session_factory=self.factory, monotonic_fn=lambda: next(clock_ticks),
            )
        self.assertEqual(outcome, 'ready')
        self.assertEqual(slow_events, ['rcpt', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_slow)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('ready', False, 'smtp:timeout'))
            self.assertIsNotNone(r.next_attempt_at)

        # Branch E: Exception AFTER commit, BEFORE data() starts (data_started=False) -> ready + send_attempted cleared!
        id_predata = make_ready_email('predataerr')
        predata_events = []

        class PreDataFailSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def rset(self): predata_events.append('rset'); return (250, b'OK')
            @property
            def data(self):
                predata_events.append('before_data')
                raise RuntimeError('local failure before DATA started')
            def quit(self): predata_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', PreDataFailSmtp):
            outcome = auto_apply.execute_email_application(id_predata, session_factory=self.factory)
        self.assertEqual(outcome, 'ready')
        self.assertEqual(predata_events, ['before_data', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_predata)
            self.assertEqual((r.state, r.send_attempted, r.attempts), ('ready', False, 1))
            self.assertIsNone(r.claim_token)
            self.assertIsNone(r.sending_started_at)

        # Branch E2: Post-commit >30s timeout before data() starts -> RSET + claim-token-fenced clear of send_attempted.
        id_postcommit_slow = make_ready_email('postcommitslow')
        postcommit_events = []
        # 1: rcpt_deadline=100+30, 2: pre-noop=102, 3: post-noop=106, 4: post-commit=135 (>30s!)
        post_ticks = iter([100.0, 102.0, 106.0, 135.0])

        class PostCommitSlowSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def rset(self): postcommit_events.append('rset'); return (250, b'OK')
            def data(self, raw): postcommit_events.append('data'); return (250, b'OK')
            def quit(self): postcommit_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', PostCommitSlowSmtp):
            outcome = auto_apply.execute_email_application(
                id_postcommit_slow, session_factory=self.factory, monotonic_fn=lambda: next(post_ticks),
            )
        self.assertEqual(outcome, 'ready')
        self.assertEqual(postcommit_events, ['rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_postcommit_slow)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('ready', False, 'smtp:timeout'))

        # Branch F: Once data() has been called, ANY error (exception or non-250 reply) -> uncertain, send_attempted True.
        id_data_exc = make_ready_email('dataexc')

        class DataRaisesSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def data(self, raw): raise TimeoutError('timed out after sending dot')
            def quit(self): pass
            def close(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', DataRaisesSmtp):
            self.assertEqual(auto_apply.execute_email_application(id_data_exc, session_factory=self.factory), 'uncertain')
        with self.factory() as session:
            r = session.get(AutoApplication, id_data_exc)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('uncertain', True, 'smtp:timeout'))

        id_data_554 = make_ready_email('data554')

        class DataNon250Smtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def data(self, raw): return (554, b'INTERNAL_SECRET_DATA_BANNER')
            def quit(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', DataNon250Smtp):
            self.assertEqual(auto_apply.execute_email_application(id_data_554, session_factory=self.factory), 'uncertain')
        with self.factory() as session:
            r = session.get(AutoApplication, id_data_554)
            self.assertEqual((r.state, r.send_attempted, r.reason), ('uncertain', True, 'smtp:data_error (554)'))
            self.assertNotIn('INTERNAL_SECRET_DATA_BANNER', str(r.log))

    def test_r9_4a_rcpt_deadline_sets_db_timeouts_skips_under_1s_bounds_noop_and_recovers_on_lock_timeout(self):
        from contextlib import contextmanager
        from sqlalchemy import text as sa_text

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        def make_ready_email(slug: str) -> int:
            job_id = self._add_job(
                company_name=f'{slug.title()} Works',
                title='Backend Engineer',
                url=f'https://{slug}.example.org/jobs/1',
                score=75,
                application_email=f'jobs@{slug}.invalid',
            )
            docs = self._add_ready_docs(job_id, language='de')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=[f'{slug} works'], channel='email', target=f'jobs@{slug}.invalid',
                    mode='live', state='ready', documents=docs,
                )
                session.add(row)
                session.flush()
                return row.id

        # 1. Under 1s remaining after RCPT -> authorising transaction is NOT started; RSET + close + retry.
        id_under1s = make_ready_email('under1s')
        tx_sqls: list[str] = []
        base_factory = self.factory

        class RecordingFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                with base_factory.begin() as sess:
                    orig_exec = sess.execute

                    def spy_exec(stmt, *a, **kw):
                        tx_sqls.append(str(stmt))
                        return orig_exec(stmt, *a, **kw)

                    sess.execute = spy_exec
                    yield sess

        under1s_events = []
        # 1: rcpt_deadline=100+30=130, 2: pre-noop=129.2, 3: post-noop=129.3, 4: post-checkout=129.4 (0.6s < 1.0s!)
        ticks_under1s = iter([100.0, 129.2, 129.3, 129.4])

        class Under1sSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): under1s_events.append('rcpt'); return (250, b'OK')
            def noop(self): under1s_events.append('noop'); return (250, b'OK')
            def rset(self): under1s_events.append('rset'); return (250, b'OK')
            def data(self, raw): under1s_events.append('data'); return (250, b'OK')
            def quit(self): under1s_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', Under1sSmtp):
            outcome = auto_apply.execute_email_application(
                id_under1s, session_factory=RecordingFactory(), monotonic_fn=lambda: next(ticks_under1s),
            )
        self.assertEqual(outcome, 'ready')
        self.assertEqual(under1s_events, ['rcpt', 'noop', 'rset', 'quit'])
        # Under 1 s after checkout -> rolled back before any SET LOCAL ran!
        self.assertFalse(any('synchronous_commit' in s for s in tx_sqls), tx_sqls)
        self.assertFalse(any('transaction_timeout' in s for s in tx_sqls), tx_sqls)
        with self.factory() as session:
            r = session.get(AutoApplication, id_under1s)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

        # 2. Normal run: NOOP runs BEFORE the tx bounded by remaining time, then transaction_timeout
        #    (first!), lock_timeout & statement_timeout are set to the post-checkout remaining ms (rounded down).
        id_bounded = make_ready_email('bounded')
        tx_sqls.clear()
        sock_timeouts: list[float | None] = []
        # 1: rcpt_deadline=130, 2: pre-noop=118.0 (12.0s), 3: post-noop=118.2, 4: post-checkout=118.5 (11500ms), 5: post-commit=119.0
        ticks_bounded = iter([100.0, 118.0, 118.2, 118.5, 119.0])

        class FakeSock:
            def __init__(self):
                self._t = 30.0

            def gettimeout(self):
                return self._t

            def settimeout(self, val):
                sock_timeouts.append(val)
                self._t = val

        class BoundedSmtp:
            def __init__(self, *a, **kw):
                self.sock = FakeSock()
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self):
                self.noop_seen_timeout = self.sock.gettimeout()
                return (250, b'OK')
            def data(self, raw):
                self.data_seen_timeout = self.sock.gettimeout()
                return (250, b'OK')
            def quit(self): pass

        created_smtp = []

        def make_bounded(*a, **kw):
            inst = BoundedSmtp(*a, **kw)
            created_smtp.append(inst)
            return inst

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', side_effect=make_bounded):
            outcome_b = auto_apply.execute_email_application(
                id_bounded, session_factory=RecordingFactory(), monotonic_fn=lambda: next(ticks_bounded),
            )
        self.assertEqual(outcome_b, 'sent')
        self.assertTrue(any("SET LOCAL transaction_timeout = '11500ms'" in s for s in tx_sqls), tx_sqls)
        self.assertTrue(any("SET LOCAL lock_timeout = '11500ms'" in s for s in tx_sqls), tx_sqls)
        self.assertTrue(any("SET LOCAL statement_timeout = '11500ms'" in s for s in tx_sqls), tx_sqls)
        self.assertEqual(sock_timeouts, [12.0, 30.0])
        self.assertEqual(created_smtp[0].noop_seen_timeout, 12.0)
        self.assertEqual(created_smtp[0].data_seen_timeout, 30.0)

        # 3. Real PostgreSQL lock_timeout/transaction_timeout fires when another session holds the authorise advisory lock:
        #    NOOP runs outside the lock, then Phase 3 times out, rolls back, sends RSET + close, retries with send_attempted=False.
        id_lockto = make_ready_email('lockto')
        lock_events: list[str] = []
        holder_sess = self.factory()
        holder_tx = holder_sess.begin()
        self.addCleanup(lambda: (holder_tx.rollback() if holder_tx.is_active else None, holder_sess.close()))
        # Hold the advisory lock only AFTER Phase 1 succeeds (right inside rcpt()).
        # 1: rcpt_deadline=130, 2: pre-noop=128.5 (1.5s), 3: post-noop=128.8, 4: post-checkout=129.0 (1.0s -> 1000ms).
        ticks_lockto = iter([100.0, 128.5, 128.8, 129.0])

        class LockTimeoutSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip):
                lock_events.append('rcpt')
                # Acquire the authorise advisory lock on the second connection while Phase 3 tries to acquire it.
                holder_sess.execute(
                    sa_text('SELECT pg_advisory_xact_lock(:ns, :key)'),
                    {'ns': auto_apply.AUTO_APPLY_LOCK_NAMESPACE, 'key': auto_apply.AUTO_APPLY_AUTHORISE_LOCK_KEY},
                )
                return (250, b'OK')
            def noop(self): lock_events.append('noop'); return (250, b'OK')
            def rset(self):
                lock_events.append('rset')
                # Release holder lock during RSET so the subsequent retry-recording transaction succeeds!
                if holder_tx.is_active:
                    holder_tx.rollback()
                return (250, b'OK')
            def data(self, raw): lock_events.append('data'); return (250, b'OK')
            def quit(self): lock_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', LockTimeoutSmtp):
            outcome_l = auto_apply.execute_email_application(
                id_lockto, session_factory=self.factory, monotonic_fn=lambda: next(ticks_lockto),
            )
        self.assertEqual(outcome_l, 'ready')
        self.assertEqual(lock_events, ['rcpt', 'noop', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_lockto)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

        # 4. NOOP times out -> rolls back authorising tx, sends RSET + close, records retry with send_attempted=False.
        id_noopto = make_ready_email('noopto')
        noopto_events: list[str] = []

        class NoopTimeoutSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): noopto_events.append('rcpt'); return (250, b'OK')
            def noop(self):
                noopto_events.append('noop')
                raise TimeoutError('noop timed out')
            def rset(self): noopto_events.append('rset'); return (250, b'OK')
            def data(self, raw): noopto_events.append('data'); return (250, b'OK')
            def quit(self): noopto_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', NoopTimeoutSmtp):
            outcome_n = auto_apply.execute_email_application(id_noopto, session_factory=self.factory)
        self.assertEqual(outcome_n, 'ready')
        self.assertEqual(noopto_events, ['rcpt', 'noop', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_noopto)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

    def test_r9_4b_commit_exception_covered_by_pre_data_handler(self):
        from contextlib import contextmanager
        from sqlalchemy.exc import OperationalError

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        def make_ready_email(slug: str) -> int:
            job_id = self._add_job(
                company_name=f'{slug.title()} Works',
                title='Platform Engineer',
                url=f'https://{slug}.example.org/jobs/1',
                score=75,
                application_email=f'jobs@{slug}.invalid',
            )
            docs = self._add_ready_docs(job_id, language='de')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=[f'{slug} works'], channel='email', target=f'jobs@{slug}.invalid',
                    mode='live', state='ready', documents=docs,
                )
                session.add(row)
                session.flush()
                return row.id

        base_factory = self.factory

        other_claim_token = '11111111-1111-4111-8111-111111111111'

        def make_commit_fault_factory(*, commit_actually_succeeded: bool, tamper_claim: bool = False):
            call_count = [0]

            class CommitFaultFactory:
                def __call__(self):
                    return base_factory()

                @contextmanager
                def begin(self):
                    call_count[0] += 1
                    n = call_count[0]
                    if n == 2:  # Phase 3 authorising transaction
                        if commit_actually_succeeded:
                            with base_factory.begin() as sess:
                                yield sess
                            if tamper_claim:
                                with base_factory.begin() as tamper:
                                    r = tamper.scalar(
                                        select(AutoApplication).where(AutoApplication.state == 'sending')
                                    )
                                    if r is not None:
                                        r.claim_token = other_claim_token
                            # Simulate lost commit acknowledgement AFTER PostgreSQL committed!
                            raise OperationalError('COMMIT', {}, ConnectionResetError('lost commit ack'))
                        else:
                            sess = base_factory()
                            try:
                                yield sess
                                sess.rollback()
                            finally:
                                sess.close()
                            raise OperationalError('COMMIT', {}, ConnectionResetError('commit never happened'))
                    else:
                        with base_factory.begin() as sess:
                            yield sess

            return CommitFaultFactory()

        # Case 1: Lost commit ack where PostgreSQL DID commit (state='sending', send_attempted=True).
        # Must close SMTP without DATA, then reset to ready + send_attempted=False fenced by claim_token.
        id_lost_ack = make_ready_email('lostack')
        events_1: list[str] = []

        class RecordingSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def rset(self): events_1.append('rset'); return (250, b'OK')
            def data(self, raw): events_1.append('data'); return (250, b'OK')
            def quit(self): events_1.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', RecordingSmtp):
            outcome_1 = auto_apply.execute_email_application(
                id_lost_ack, session_factory=make_commit_fault_factory(commit_actually_succeeded=True),
            )
        self.assertEqual(outcome_1, 'ready')
        self.assertEqual(events_1, ['quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_lost_ack)
            self.assertEqual((r.state, r.send_attempted, r.attempts), ('ready', False, 1))
            self.assertIsNone(r.claim_token)
            self.assertIsNone(r.sending_started_at)

        # Case 2: Commit exception where PostgreSQL rolled back (commit never happened).
        # The sending+claim_token update matches nothing, so the existing pre-auth retry path applies!
        id_no_commit = make_ready_email('nocommit')
        events_1.clear()
        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', RecordingSmtp):
            outcome_2 = auto_apply.execute_email_application(
                id_no_commit, session_factory=make_commit_fault_factory(commit_actually_succeeded=False),
            )
        self.assertEqual(outcome_2, 'ready')
        self.assertEqual(events_1, ['quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_no_commit)
            self.assertEqual((r.state, r.send_attempted, r.attempts), ('ready', False, 1))
            self.assertIsNone(r.claim_token)

        # Case 3: Claim token changed after lost commit ack -> fenced update matches nothing, row untouched!
        id_fenced = make_ready_email('fencedack')
        events_1.clear()
        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', RecordingSmtp):
            outcome_3 = auto_apply.execute_email_application(
                id_fenced,
                session_factory=make_commit_fault_factory(commit_actually_succeeded=True, tamper_claim=True),
            )
        self.assertEqual(outcome_3, 'noop')
        self.assertEqual(events_1, ['quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_fenced)
            self.assertEqual((r.state, r.send_attempted, r.claim_token), ('sending', True, other_claim_token))

    def test_r10_e1_transaction_timeout_first_statement_real_pg17_and_post_commit_deadline(self):
        from contextlib import contextmanager
        from sqlalchemy import text as sa_text

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        def make_ready_email(slug: str) -> int:
            job_id = self._add_job(
                company_name=f'{slug.title()} Works',
                title='Systems Engineer',
                url=f'https://{slug}.example.org/jobs/1',
                score=75,
                application_email=f'jobs@{slug}.invalid',
            )
            docs = self._add_ready_docs(job_id, language='de')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=[f'{slug} works'], channel='email', target=f'jobs@{slug}.invalid',
                    mode='live', state='ready', documents=docs,
                )
                session.add(row)
                session.flush()
                return row.id

        # 1. SET LOCAL transaction_timeout is the FIRST statement in Phase 3, rounded down in ms,
        #    with lock_timeout and statement_timeout at the exact same value.
        id_order = make_ready_email('txorder')
        tx_batches: list[list[str]] = []
        base_factory = self.factory

        class BatchRecordingFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                batch: list[str] = []
                tx_batches.append(batch)
                with base_factory.begin() as sess:
                    orig_exec = sess.execute

                    def spy_exec(stmt, *a, **kw):
                        batch.append(str(stmt))
                        return orig_exec(stmt, *a, **kw)

                    sess.execute = spy_exec
                    yield sess

        # remaining after checkout = 130.0 - 117.4321 = 12.5679s -> rounded down to 12567ms.
        ticks_order = iter([100.0, 117.0, 117.1, 117.4321, 118.0])

        class OkSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def rset(self): return (250, b'OK')
            def data(self, raw): return (250, b'OK')
            def quit(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', OkSmtp):
            outcome = auto_apply.execute_email_application(
                id_order, session_factory=BatchRecordingFactory(), monotonic_fn=lambda: next(ticks_order),
            )
        self.assertEqual(outcome, 'sent')
        # Phase 3 is the second transaction (index 1).
        auth_sqls = tx_batches[1]
        self.assertEqual(auth_sqls[0], "SET LOCAL transaction_timeout = '12567ms'")
        self.assertEqual(auth_sqls[1], "SET LOCAL lock_timeout = '12567ms'")
        self.assertEqual(auth_sqls[2], "SET LOCAL statement_timeout = '12567ms'")
        self.assertEqual(auth_sqls[3], 'SET LOCAL synchronous_commit = on')

        # 2. Real PostgreSQL 17 transaction_timeout (SQLSTATE 25P04):
        #    Two statements each shorter than statement_timeout (220ms < 350ms) cumulatively
        #    exceed transaction_timeout (440ms > 350ms). PG17 aborts with 25P04, which maps to
        #    smtp:timeout, closes SMTP without DATA, and retries with send_attempted=False.
        id_pg17 = make_ready_email('pg17txto')
        pg17_events: list[str] = []
        tx_call = [0]
        caught_sqlstates: list[str | None] = []

        class SlowMultiStmtFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                tx_call[0] += 1
                n = tx_call[0]
                try:
                    with base_factory.begin() as sess:
                        if n == 2:  # Phase 3 authorising transaction
                            orig_exec = sess.execute
                            injected = [False]

                            def spy_exec(stmt, *a, **kw):
                                res = orig_exec(stmt, *a, **kw)
                                if not injected[0] and 'synchronous_commit' in str(stmt):
                                    injected[0] = True
                                    # Each pg_sleep(0.22) is below 350ms statement_timeout,
                                    # but together (~440ms) they trip PG17 transaction_timeout (25P04).
                                    orig_exec(sa_text('SELECT pg_sleep(0.22)'))
                                    orig_exec(sa_text('SELECT pg_sleep(0.22)'))
                                return res

                            sess.execute = spy_exec
                        yield sess
                except Exception as exc:
                    orig = getattr(exc, 'orig', exc)
                    caught_sqlstates.append(getattr(orig, 'sqlstate', None) or getattr(orig, 'pgcode', None))
                    raise

        class Pg17Smtp(OkSmtp):
            def rcpt(self, recip): pg17_events.append('rcpt'); return (250, b'OK')
            def noop(self): pg17_events.append('noop'); return (250, b'OK')
            def rset(self): pg17_events.append('rset'); return (250, b'OK')
            def data(self, raw): pg17_events.append('data'); return (250, b'OK')
            def quit(self): pg17_events.append('quit')

        # rcpt_deadline = 100.0 + 0.45 = 100.45; pre-noop=100.05; post-noop=100.08; post-checkout=100.10 (0.35s -> 350ms).
        ticks_pg17 = iter([100.0, 100.05, 100.08, 100.10, 100.20])
        with patch.dict(os.environ, env, clear=False), \
                patch.object(smtplib, 'SMTP', Pg17Smtp), \
                patch.object(auto_apply, 'SMTP_RCPT_TO_COMMIT_MAX_SECONDS', 0.45), \
                patch.object(auto_apply, 'SMTP_RCPT_MIN_REMAINING_SECONDS', 0.05):
            outcome_pg17 = auto_apply.execute_email_application(
                id_pg17, session_factory=SlowMultiStmtFactory(), monotonic_fn=lambda: next(ticks_pg17),
            )
        self.assertEqual(caught_sqlstates, ['25P04'])
        self.assertEqual(outcome_pg17, 'ready')
        self.assertEqual(pg17_events, ['rcpt', 'noop', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_pg17)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

        # 3. Post-commit deadline expiry with tampered claim_token -> DATA not called, claim fence protects row.
        id_post_fence = make_ready_email('postfence')
        other_token = '22222222-2222-4222-8222-222222222222'
        fence_events: list[str] = []
        fence_tx_n = [0]

        class TamperAfterCommitFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                fence_tx_n[0] += 1
                n = fence_tx_n[0]
                with base_factory.begin() as sess:
                    yield sess
                if n == 2:
                    with base_factory.begin() as tamper:
                        row = tamper.get(AutoApplication, id_post_fence)
                        row.claim_token = other_token

        class FenceSmtp(OkSmtp):
            def rset(self): fence_events.append('rset'); return (250, b'OK')
            def data(self, raw): fence_events.append('data'); return (250, b'OK')
            def quit(self): fence_events.append('quit')

        ticks_fence = iter([100.0, 102.0, 103.0, 105.0, 131.0])
        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', FenceSmtp):
            outcome_f = auto_apply.execute_email_application(
                id_post_fence, session_factory=TamperAfterCommitFactory(), monotonic_fn=lambda: next(ticks_fence),
            )
        self.assertEqual(outcome_f, 'noop')
        self.assertEqual(fence_events, ['rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_post_fence)
            self.assertEqual((r.state, r.send_attempted, r.claim_token), ('sending', True, other_token))

    def test_r10_e2_noop_outside_lock_absolute_deadline_and_disconnected_timeout_classification(self):
        from contextlib import contextmanager
        import socket
        from sqlalchemy import text as sa_text

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        def make_ready_email(slug: str) -> int:
            job_id = self._add_job(
                company_name=f'{slug.title()} Labs',
                title='Reliability Engineer',
                url=f'https://{slug}.example.org/jobs/1',
                score=75,
                application_email=f'jobs@{slug}.invalid',
            )
            docs = self._add_ready_docs(job_id, language='de')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=[f'{slug} labs'], channel='email', target=f'jobs@{slug}.invalid',
                    mode='live', state='ready', documents=docs,
                )
                session.add(row)
                session.flush()
                return row.id

        # 1. NOOP runs BEFORE opening the authorising transaction and OUTSIDE the advisory lock.
        id_nolock = make_ready_email('noopnolock')
        lock_free_during_noop: list[bool] = []
        auth_tx_started_before_noop: list[bool] = []
        tx_count = [0]
        base_factory = self.factory

        class CountingFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                tx_count[0] += 1
                with base_factory.begin() as sess:
                    yield sess

        class ProbeLockSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): return (250, b'OK')
            def noop(self):
                # Phase 1 committed (tx_count == 1); Phase 3 has NOT opened yet.
                auth_tx_started_before_noop.append(tx_count[0] > 1)
                with base_factory.begin() as probe:
                    got = bool(probe.scalar(
                        sa_text('SELECT pg_try_advisory_xact_lock(:ns, :key)'),
                        {'ns': auto_apply.AUTO_APPLY_LOCK_NAMESPACE, 'key': auto_apply.AUTO_APPLY_AUTHORISE_LOCK_KEY},
                    ))
                    lock_free_during_noop.append(got)
                return (250, b'OK')
            def rset(self): return (250, b'OK')
            def data(self, raw): return (250, b'OK')
            def quit(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', ProbeLockSmtp):
            outcome = auto_apply.execute_email_application(id_nolock, session_factory=CountingFactory())
        self.assertEqual(outcome, 'sent')
        self.assertEqual(auth_tx_started_before_noop, [False])
        self.assertEqual(lock_free_during_noop, [True])

        # 2. Absolute deadline on NOOP: even if server.noop() returns (250, b'OK') without a socket
        #    timeout (trickle bytes), monotonic() > deadline makes it a timeout (RSET, close, retry,
        #    authorising tx never started).
        id_trickle = make_ready_email('nooptrickle')
        trickle_events: list[str] = []
        tx_count[0] = 0
        # 1: rcpt_deadline=100+30=130, 2: pre-noop=125.0 (5.0s left), 3: post-noop=130.5 (>130.0!)
        ticks_trickle = iter([100.0, 125.0, 130.5])

        class TrickleNoopSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): trickle_events.append('rcpt'); return (250, b'OK')
            def noop(self): trickle_events.append('noop'); return (250, b'OK')
            def rset(self): trickle_events.append('rset'); return (250, b'OK')
            def data(self, raw): trickle_events.append('data'); return (250, b'OK')
            def quit(self): trickle_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', TrickleNoopSmtp):
            outcome_t = auto_apply.execute_email_application(
                id_trickle, session_factory=CountingFactory(), monotonic_fn=lambda: next(ticks_trickle),
            )
        self.assertEqual(outcome_t, 'ready')
        self.assertEqual(trickle_events, ['rcpt', 'noop', 'rset', 'quit'])
        # Only Phase 1 (tx 1) and pre-auth retry write (tx 2) ran; Phase 3 never started.
        self.assertEqual(tx_count[0], 2)
        with self.factory() as session:
            r = session.get(AutoApplication, id_trickle)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

        # Direct _smtp_noop_check deadline check:
        direct_ticks = iter([100.0, 105.5])
        with self.assertRaises(auto_apply._PreSendSmtpError) as ctx:
            auto_apply._smtp_noop_check(
                ProbeLockSmtp(), deadline=105.0, monotonic_fn=lambda: next(direct_ticks),
            )
        self.assertEqual(ctx.exception.category, 'timeout')

        # 3. SMTPServerDisconnected with TimeoutError __context__ or __cause__ classifies as 'timeout',
        #    while plain SMTPServerDisconnected does NOT.
        try:
            try:
                raise TimeoutError('timed out')
            except OSError:
                raise smtplib.SMTPServerDisconnected('Connection unexpectedly closed: timed out')
        except smtplib.SMTPServerDisconnected as ctx_err:
            self.assertEqual(auto_apply.classify_smtp_error(ctx_err), ('timeout', None))

        cause_err = smtplib.SMTPServerDisconnected('closed')
        cause_err.__cause__ = socket.timeout('timed out')
        self.assertEqual(auto_apply.classify_smtp_error(cause_err), ('timeout', None))

        plain_disc = smtplib.SMTPServerDisconnected('server closed connection')
        self.assertNotEqual(auto_apply.classify_smtp_error(plain_disc)[0], 'timeout')

        # End-to-end: NOOP raising SMTPServerDisconnected with TimeoutError __context__ -> smtp:timeout, send_attempted=False.
        id_disc = make_ready_email('noopdisc')
        disc_events: list[str] = []

        class DisconnectedTimeoutNoopSmtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): disc_events.append('rcpt'); return (250, b'OK')
            def noop(self):
                disc_events.append('noop')
                try:
                    raise TimeoutError('read timed out')
                except OSError:
                    raise smtplib.SMTPServerDisconnected('Connection unexpectedly closed: read timed out')
            def rset(self): disc_events.append('rset'); return (250, b'OK')
            def data(self, raw): disc_events.append('data'); return (250, b'OK')
            def quit(self): disc_events.append('quit')

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', DisconnectedTimeoutNoopSmtp):
            outcome_d = auto_apply.execute_email_application(id_disc, session_factory=self.factory)
        self.assertEqual(outcome_d, 'ready')
        self.assertEqual(disc_events, ['rcpt', 'noop', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_disc)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

    def test_r11_e1_budget_computed_after_connection_checkout_and_under_1s_rolls_back(self):
        from contextlib import contextmanager

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        def make_ready_email(slug: str) -> int:
            job_id = self._add_job(
                company_name=f'{slug.title()} GmbH',
                title='Systems Engineer',
                url=f'https://{slug}.example.org/jobs/1',
                score=75,
                application_email=f'jobs@{slug}.invalid',
            )
            docs = self._add_ready_docs(job_id, language='de')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                    company_keys=[f'{slug}'], channel='email', target=f'jobs@{slug}.invalid',
                    mode='live', state='ready', documents=docs,
                )
                session.add(row)
                session.flush()
                return row.id

        class OkSmtp:
            events: list[str] = []
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): self.events.append('rcpt'); return (250, b'OK')
            def noop(self): self.events.append('noop'); return (250, b'OK')
            def rset(self): self.events.append('rset'); return (250, b'OK')
            def data(self, raw): self.events.append('data'); return (250, b'OK')
            def quit(self): self.events.append('quit')

        base_factory = self.factory

        # 1. Slow DB connection checkout (advances clock by 22.5s inside session.connection()):
        #    SET LOCAL MUST use the post-checkout remaining time (7.5s -> 7500ms), NOT pre-checkout (30s).
        id_slow_checkout = make_ready_email('slowcheckout')
        clock_now = [100.0]
        tx_n = [0]
        phase3_sqls: list[str] = []
        OkSmtp.events = []

        class SlowCheckoutFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                tx_n[0] += 1
                n = tx_n[0]
                with base_factory.begin() as sess:
                    if n == 2:
                        orig_conn = sess.connection
                        orig_exec = sess.execute

                        def slow_conn(*a, **kw):
                            conn = orig_conn(*a, **kw)
                            clock_now[0] += 22.5  # Pool checkout took 22.5s!
                            return conn

                        def spy_exec(stmt, *a, **kw):
                            phase3_sqls.append(str(stmt))
                            return orig_exec(stmt, *a, **kw)

                        sess.connection = slow_conn
                        sess.execute = spy_exec
                    yield sess

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', OkSmtp):
            outcome1 = auto_apply.execute_email_application(
                id_slow_checkout, session_factory=SlowCheckoutFactory(), monotonic_fn=lambda: clock_now[0],
            )
        self.assertEqual(outcome1, 'sent')
        self.assertEqual(phase3_sqls[0], "SET LOCAL transaction_timeout = '7500ms'")
        self.assertEqual(phase3_sqls[1], "SET LOCAL lock_timeout = '7500ms'")
        self.assertEqual(phase3_sqls[2], "SET LOCAL statement_timeout = '7500ms'")
        self.assertEqual(phase3_sqls[3], 'SET LOCAL synchronous_commit = on')

        # 2. Checkout consumes 29.4s leaving 0.6s (< 1s): MUST roll back BEFORE any SET LOCAL,
        #    never call DATA, send RSET + quit, retry with send_attempted=False.
        id_checkout_expired = make_ready_email('checkoutexp')
        clock_now2 = [200.0]
        tx_n2 = [0]
        phase3_sqls2: list[str] = []
        rolled_back = [False]
        OkSmtp.events = []

        class ExhaustingCheckoutFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                tx_n2[0] += 1
                n = tx_n2[0]
                try:
                    with base_factory.begin() as sess:
                        if n == 2:
                            orig_conn = sess.connection
                            orig_exec = sess.execute

                            def slow_conn(*a, **kw):
                                conn = orig_conn(*a, **kw)
                                clock_now2[0] += 29.4  # Only 0.6s left after checkout!
                                return conn

                            def spy_exec(stmt, *a, **kw):
                                phase3_sqls2.append(str(stmt))
                                return orig_exec(stmt, *a, **kw)

                            sess.connection = slow_conn
                            sess.execute = spy_exec
                        yield sess
                except Exception:
                    if n == 2:
                        rolled_back[0] = True
                    raise

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', OkSmtp):
            outcome2 = auto_apply.execute_email_application(
                id_checkout_expired, session_factory=ExhaustingCheckoutFactory(), monotonic_fn=lambda: clock_now2[0],
            )
        self.assertTrue(rolled_back[0])
        self.assertEqual(phase3_sqls2, [])
        self.assertEqual(outcome2, 'ready')
        self.assertEqual(OkSmtp.events, ['rcpt', 'noop', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, id_checkout_expired)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))

    def test_r11_e2_noop_helper_checks_deadline_first_on_non_250_reply_and_exception(self):
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.fictional-mail.invalid',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'apply@fictional-mail.invalid',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=20)

        class ReplySmtp:
            def __init__(self, reply=None, exc=None):
                self._reply = reply
                self._exc = exc
            def noop(self):
                if self._exc is not None:
                    raise self._exc
                return self._reply

        # 1. Non-250 reply (421) AFTER deadline passed -> MUST be 'timeout', NOT 'connect_failed'.
        ticks_421_late = iter([100.0, 106.0])
        with self.assertRaises(auto_apply._PreSendSmtpError) as ctx1:
            auto_apply._smtp_noop_check(
                ReplySmtp(reply=(421, b'Service closing')), deadline=105.0, monotonic_fn=lambda: next(ticks_421_late),
            )
        self.assertEqual((ctx1.exception.category, ctx1.exception.code), ('timeout', None))

        # 2. Plain SMTPServerDisconnected (no TimeoutError cause) AFTER deadline passed -> MUST be 'timeout'.
        ticks_exc_late = iter([100.0, 105.5])
        with self.assertRaises(auto_apply._PreSendSmtpError) as ctx2:
            auto_apply._smtp_noop_check(
                ReplySmtp(exc=smtplib.SMTPServerDisconnected('server closed')),
                deadline=105.0, monotonic_fn=lambda: next(ticks_exc_late),
            )
        self.assertEqual((ctx2.exception.category, ctx2.exception.code), ('timeout', None))

        # 3. Control: non-250 reply (421) WITHIN deadline -> still 'connect_failed' (421).
        ticks_421_ok = iter([100.0, 102.0])
        with self.assertRaises(auto_apply._PreSendSmtpError) as ctx3:
            auto_apply._smtp_noop_check(
                ReplySmtp(reply=(421, b'Service busy')), deadline=105.0, monotonic_fn=lambda: next(ticks_421_ok),
            )
        self.assertEqual((ctx3.exception.category, ctx3.exception.code), ('connect_failed', 421))

        # 4. End-to-end execute_email_application: NOOP returns 421 after rcpt_deadline -> smtp:timeout, send_attempted=False.
        job_id = self._add_job(
            company_name='NoopLate GmbH', title='Backend Engineer',
            url='https://nooplate.example.org/jobs/1', score=75, application_email='jobs@nooplate.invalid',
        )
        docs = self._add_ready_docs(job_id, language='de')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['nooplate'], channel='email', target='jobs@nooplate.invalid',
                mode='live', state='ready', documents=docs,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        events: list[str] = []

        class Late421Smtp:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject): return (235, b'OK')
            def mail(self, sender): return (250, b'OK')
            def rcpt(self, recip): events.append('rcpt'); return (250, b'OK')
            def noop(self): events.append('noop'); return (421, b'Idle timeout')
            def rset(self): events.append('rset'); return (250, b'OK')
            def data(self, raw): events.append('data'); return (250, b'OK')
            def quit(self): events.append('quit')

        # 1: rcpt_deadline=130, 2: pre-noop=125.0, 3: post-noop=131.0 (passed!)
        ticks_e2e = iter([100.0, 125.0, 131.0])
        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', Late421Smtp):
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=self.factory, monotonic_fn=lambda: next(ticks_e2e),
            )
        self.assertEqual(outcome, 'ready')
        self.assertEqual(events, ['rcpt', 'noop', 'rset', 'quit'])
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual((r.state, r.send_attempted, r.reason, r.attempts), ('ready', False, 'smtp:timeout', 1))


    # --- Round 17 / 18: no browser preparation in v1; fenced digest notifications ----

    def test_r18_form_channel_goes_straight_to_form_ready_in_both_modes_without_browser(self):
        self._enable_settings(enabled=True, mode='live', channels=['form'], min_score=60, manual_score=85)
        with patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            with self.factory() as session:
                payload = auto_apply_api._status_payload(session)
                self.assertNotIn('live_forms_allowed', payload)
                self.assertIn('notify', payload)
                self.assertNotIn('from_address', payload['smtp'])

            # 1. Form in live mode -> needs_manual (form_ready), never sending, never send_attempted, no browser.
            _j1, id1 = self._r5_live_form_row('Kestrel Solar')
            with patch.object(apply_session, 'create', side_effect=AssertionError('browser must not start')):
                out1 = self._r5_execute(id1)
            self.assertEqual(out1, 'needs_manual')
            with self.factory() as session:
                r1 = session.get(AutoApplication, id1)
                self.assertEqual((r1.state, r1.reason), ('needs_manual', 'form_ready'))
                self.assertFalse(r1.send_attempted)
                self.assertIsNone(r1.sent_at)
                self.assertIsNone(r1.sending_started_at)

            # 2. Form in dry_run mode ALSO goes straight to needs_manual (form_ready) — no dry-run distinction.
            _j2, id2 = self._r5_live_form_row('Alder Grid')
            with self.factory.begin() as session:
                session.get(AutoApplication, id2).mode = 'dry_run'
            with patch.object(apply_session, 'create', side_effect=AssertionError('browser must not start')):
                out2 = self._r5_execute(id2)
            self.assertEqual(out2, 'needs_manual')
            with self.factory() as session:
                r2 = session.get(AutoApplication, id2)
                self.assertEqual((r2.state, r2.reason), ('needs_manual', 'form_ready'))
                self.assertFalse(r2.send_attempted)
                self.assertIsNone(r2.sent_at)

    def test_r17_digest_notification_sent_once_with_batching_at_20_and_api_never_leaks_notify_to(self):
        # Populate 25 form_ready rows plus a sheet note and CV text that must NEVER appear in the email.
        self._enable_settings(enabled=False, mode='dry_run', channels=['form'])
        ids: list[int] = []
        base_time = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        for idx in range(25):
            company = f'Nordlicht {idx:02d} GmbH'
            url = f'https://nordlicht-{idx:02d}.example.org/apply/{idx}'
            job_id = self._add_job(
                company_name=company,
                title=f'Product Manager {idx:02d}',
                url=url,
                score=65 + (idx % 15),
                description='Apply online.',
                external_id=f'r17-batch-{idx}',
            )
            self._add_ready_docs(job_id, language='en')
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id,
                    job_id=job_id,
                    vacancy_key=f'job:{job_id}',
                    company_keys=company_keys(company),
                    channel='form',
                    target=url,
                    mode='live',
                    state='needs_manual',
                    reason='form_ready',
                    planned_score=65 + (idx % 15),
                    created_at=base_time + timedelta(seconds=idx),
                    updated_at=base_time + timedelta(seconds=idx),
                )
                session.add(row)
                session.flush()
                ids.append(row.id)

        sent_messages = []
        notify_addr = 'applicant@alerts.example.org'
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '0',  # Must NOT depend on RADIUS_AUTO_APPLY_LIVE.
            'RADIUS_AUTO_APPLY_NOTIFY_TO': notify_addr,
            'RADIUS_APPLY_ADDRESS_ALIASES': notify_addr,  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-smtp-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }

        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        with patch.dict(os.environ, env, clear=False):
            # Before sending: API reports configured=True, never exposes notify_addr, rows are pending.
            status_resp = client.get('/api/v1/auto-apply')
            self.assertEqual(status_resp.status_code, 200)
            self.assertNotIn(notify_addr, status_resp.text)
            self.assertTrue(status_resp.json()['notify']['configured'])
            apps_before = client.get('/api/v1/auto-apply/applications?state=needs_manual&limit=5')
            self.assertEqual(apps_before.status_code, 200)
            self.assertNotIn(notify_addr, apps_before.text)
            self.assertEqual(apps_before.json()['items'][0]['notification_status'], 'pending')

            # Round 19 (item 3): with enabled=False, run_cycle MUST NOT send any digest!
            state = {'reconciled': True, 'next_send_at': 0.0}
            auto_apply_worker.run_cycle(
                state,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent_messages.append(msg),
            )
            self.assertEqual(sent_messages, [])

            # Turn on master switch in dry_run mode (LIVE=0): reminders now send and batch at 20.
            self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
            auto_apply_worker.run_cycle(
                state,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent_messages.append(msg),
            )
            self.assertEqual(len(sent_messages), 1)
            msg1 = sent_messages[0]
            self.assertEqual(msg1['To'], notify_addr)
            self.assertEqual(msg1['Subject'], 'Radius: 20 applications to complete')
            self.assertRegex(msg1['Message-ID'], r'^<radius-notify\.[0-9a-f-]{36}@mail\.example\.org>$')
            self.assertEqual(msg1['Auto-Submitted'], 'auto-generated')
            self.assertEqual(msg1['X-Radius-Notification'], 'form-ready-digest')
            plain1 = msg1.get_body(preferencelist=('plain',)).get_content()
            html1 = msg1.get_body(preferencelist=('html',)).get_content()
            self.assertIn('Product Manager 00', plain1)
            self.assertIn('Nordlicht 00 GmbH', plain1)
            self.assertIn('https://nordlicht-00.example.org/apply/0', plain1)
            self.assertIn('Product Manager 19', plain1)
            self.assertNotIn('Product Manager 20', plain1)
            self.assertIn('https://nordlicht-00.example.org/apply/0', html1)
            # Never leaks CV text or sheet notes.
            self.assertNotIn('Ada Lovelace', plain1)
            self.assertNotIn('INVENTED_SALARY_NOTE', plain1)
            self.assertNotIn('Ada Lovelace', html1)

            with self.factory() as session:
                notified_count = sum(1 for lid in ids if session.get(AutoApplication, lid).notified_at is not None)
                self.assertEqual(notified_count, 20)

            # Cycle 2: sends the remaining 5 in one digest.
            auto_apply_worker.run_cycle(
                state,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent_messages.append(msg),
            )
            self.assertEqual(len(sent_messages), 2)
            self.assertEqual(sent_messages[1]['Subject'], 'Radius: 5 applications to complete')
            with self.factory() as session:
                recorded = session.scalars(
                    select(AutoApplyNotification).order_by(AutoApplyNotification.id.asc())
                ).all()
                self.assertEqual(
                    [(n.message_id, n.row_count) for n in recorded],
                    [(sent_messages[0]['Message-ID'], 20), (sent_messages[1]['Message-ID'], 5)],
                )
            plain2 = sent_messages[1].get_body(preferencelist=('plain',)).get_content()
            self.assertIn('Product Manager 20', plain2)
            self.assertIn('Product Manager 24', plain2)

            # Cycle 3: nothing more sent (exactly once per row).
            auto_apply_worker.run_cycle(
                state,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent_messages.append(msg),
            )
            self.assertEqual(len(sent_messages), 2)

            apps_after = client.get('/api/v1/auto-apply/applications?state=needs_manual&limit=5')
            self.assertEqual(apps_after.json()['items'][0]['notification_status'], 'sent')
            self.assertIsNotNone(apps_after.json()['items'][0]['notified_at'])

    def test_r17_digest_retry_backoff_and_failure_never_affects_row_state(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        job_id = self._add_job(
            company_name='Walder Energy',
            title='Grid Engineer',
            url='https://walder.example.org/apply/1',
            score=76,
            description='Apply online.',
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['walder energy'],
                channel='form',
                target='https://walder.example.org/apply/1',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                planned_score=76,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '0',
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-smtp-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        calls: list[int] = []

        def always_fail(_cfg, _msg):
            calls.append(1)
            raise smtplib.SMTPConnectError(421, b'SECRET_SERVER_DETAIL')

        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        expected_delays = [
            timedelta(minutes=5),
            timedelta(minutes=15),
            timedelta(hours=1),
            timedelta(hours=4),
        ]
        now = t0
        with patch.dict(os.environ, env, clear=False), self.assertLogs(auto_apply.LOG, level='WARNING') as logs:
            for attempt_idx, delay in enumerate(expected_delays, start=1):
                sent = auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=always_fail, now=now,
                )
                self.assertEqual(sent, 0)
                with self.factory() as session:
                    r = session.get(AutoApplication, ledger_id)
                    self.assertEqual((r.state, r.reason, r.attempts), ('needs_manual', 'form_ready', 0))
                    self.assertIsNone(r.notified_at)
                    self.assertEqual(r.notify_attempts, attempt_idx)
                    self.assertEqual(r.notify_next_attempt_at, now + delay)
                # Calling before backoff elapses must NOT retry.
                before = now + delay - timedelta(seconds=1)
                self.assertEqual(
                    auto_apply.send_form_ready_notifications_once(
                        session_factory=self.factory, smtp_send_fn=always_fail, now=before,
                    ),
                    0,
                )
                self.assertEqual(len(calls), attempt_idx)
                now = now + delay

            # 5th failure gives up and logs a fixed code without secrets.
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=always_fail, now=now,
                ),
                0,
            )
            self.assertEqual(len(calls), 5)
            with self.factory() as session:
                r = session.get(AutoApplication, ledger_id)
                self.assertEqual((r.state, r.reason, r.attempts), ('needs_manual', 'form_ready', 0))
                self.assertIsNone(r.notified_at)
                self.assertEqual(r.notify_attempts, 5)
                self.assertIsNone(r.notify_next_attempt_at)
                self.assertEqual(auto_apply.form_ready_notification_status(r), 'failed')

            # 6th call after max attempts does not send again.
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory,
                    smtp_send_fn=always_fail,
                    now=now + timedelta(days=1),
                ),
                0,
            )
            self.assertEqual(len(calls), 5)

        joined_logs = '\n'.join(logs.output)
        self.assertIn('form_ready_notify_gave_up', joined_logs)
        self.assertNotIn('SECRET_SERVER_DETAIL', joined_logs)
        self.assertNotIn('secret-smtp-password', joined_logs)
        self.assertNotIn('applicant@alerts.example.org', joined_logs)

    def test_r17_notify_to_unset_or_malformed_sends_nothing_and_never_logs_value(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        job_id = self._add_job(
            company_name='SilentCo',
            title='Platform Lead',
            url='https://silentco.example.org/apply/1',
            score=74,
            description='Apply online.',
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['silentco'],
                channel='form',
                target='https://silentco.example.org/apply/1',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                planned_score=74,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        sent_calls = []
        base_env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }

        # 1. Unset -> nothing sent, notification_status is not_configured.
        with patch.dict(os.environ, {**base_env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': ''}, clear=False):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=lambda *a: sent_calls.append(a),
                ),
                0,
            )
            with self.factory() as session:
                r = session.get(AutoApplication, ledger_id)
                self.assertIsNone(r.notified_at)
                self.assertEqual(auto_apply.form_ready_notification_status(r), 'not_configured')
        self.assertEqual(sent_calls, [])

        # 2. Malformed values -> rejected, nothing sent, logs fixed code only (never the value).
        malformed_values = (
            'not-an-address-SECRET1',
            'one@mail.example.org, two@mail.example.org',
            'user@mail.example.org\r\nBcc: evil@mail.example.org',
            'User <user@mail.example.org>',
        )
        for bad in malformed_values:
            with self.subTest(bad=bad), \
                    patch.dict(os.environ, {**base_env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': bad}, clear=False), \
                    self.assertLogs(auto_apply.LOG, level='WARNING') as logs:
                self.assertEqual(
                    auto_apply.send_form_ready_notifications_once(
                        session_factory=self.factory, smtp_send_fn=lambda *a: sent_calls.append(a),
                    ),
                    0,
                )
            joined = '\n'.join(logs.output)
            self.assertIn('notify_to_invalid', joined)
            self.assertNotIn(bad.strip(), joined)
            self.assertNotIn('SECRET1', joined)
            self.assertNotIn('evil@mail.example.org', joined)
        self.assertEqual(sent_calls, [])

    def test_r17_digest_recipient_is_never_an_employer(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        employer_email = 'jobs@employer-alpha.example.org'
        notify_addr = 'applicant@alerts.example.org'
        job_id = self._add_job(
            company_name='Employer Alpha',
            title='Staff Engineer',
            url='https://employer-alpha.example.org/apply/42',
            score=78,
            description=f'Send your application to {employer_email} or use our online form.',
            application_email=employer_email,
        )
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['employer alpha'],
                channel='form',
                target='https://employer-alpha.example.org/apply/42',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                planned_score=78,
            ))

        captured: list[dict[str, object]] = []

        class SpySmtp:
            def __init__(self, *a, **kw):
                self._from = None
                self._rcpts: list[str] = []
                self.sock = None
            def ehlo(self):
                return (250, b'ok')
            def starttls(self, context=None):
                return (220, b'ok')
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject):
                return (235, b'ok')
            def mail(self, sender):
                self._from = sender
                return (250, b'ok')
            def rcpt(self, recip):
                self._rcpts.append(recip)
                return (250, b'ok')
            def data(self, raw_bytes):
                from email import policy as email_policy
                from email.parser import BytesParser
                parsed_msg = BytesParser(policy=email_policy.default).parsebytes(raw_bytes)
                captured.append({
                    'from_addr': self._from,
                    'to_addrs': list(self._rcpts),
                    'to_header': parsed_msg.get_all('To', []),
                    'cc_header': parsed_msg.get_all('Cc', []),
                    'bcc_header': parsed_msg.get_all('Bcc', []),
                    'raw': raw_bytes.decode('utf-8', errors='replace'),
                })
                return (250, b'ok')
            def quit(self):
                return (221, b'bye')
            def close(self):
                pass

        env = {
            'RADIUS_AUTO_APPLY_NOTIFY_TO': notify_addr,
            'RADIUS_APPLY_ADDRESS_ALIASES': notify_addr,  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', SpySmtp):
            count = auto_apply.send_form_ready_notifications_once(session_factory=self.factory)
        self.assertEqual(count, 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]['to_addrs'], [notify_addr])
        self.assertEqual(captured[0]['to_header'], [notify_addr])
        self.assertEqual(captured[0]['cc_header'], [])
        self.assertEqual(captured[0]['bcc_header'], [])
        self.assertNotIn(employer_email, str(captured[0]['raw']))

    def test_r17_inbox_ignores_form_ready_notification_with_no_effect_on_any_row(self):
        from hiring_scraper.app import auto_apply_inbox
        from hiring_scraper.app.models import ApplicationEmail
        from hiring_scraper.auto_apply_inbox import parse_email_bytes

        # Create an active sent application + Journey row + form_ready row at the same company.
        job_sent = self._add_job(
            company_name='AuWerk Energy',
            title='Platform Lead',
            url='https://auwerk.example.org/jobs/1',
            score=75,
            description='Apply online.',
            external_id='r17-inbox-1',
        )
        job_ready = self._add_job(
            company_name='AuWerk Energy',
            title='Product Manager',
            url='https://auwerk.example.org/apply/2',
            score=77,
            description='Apply online.',
            external_id='r17-inbox-2',
        )
        with self.factory.begin() as session:
            sent_row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_sent,
                vacancy_key=f'job:{job_sent}',
                company_keys=['auwerk energy'],
                channel='email',
                target='jobs@auwerk.example.org',
                mode='live',
                state='sent',
                send_attempted=True,
                sent_at=utcnow(),
                message_id='<app-sent-1@mail.example.org>',
            )
            ready_row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_ready,
                vacancy_key=f'job:{job_ready}',
                company_keys=['auwerk energy'],
                channel='form',
                target='https://auwerk.example.org/apply/2',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                planned_score=77,
            )
            journey_row = JobApplication(
                profile_id=self.profile_id,
                job_id=job_sent,
                status='waiting_for_reply',
                auto_created=True,
            )
            session.add_all([sent_row, ready_row, journey_row])
            session.flush()
            sent_id, ready_id = sent_row.id, ready_row.id

        msg = auto_apply.build_form_ready_notification_email(
            from_address='radius@mail.example.org',
            to_address='applicant@alerts.example.org',
            items=[{
                'job_id': job_ready,
                'title': 'Product Manager',
                'company': 'AuWerk Energy',
                'score': 77,
                'apply_url': 'https://auwerk.example.org/apply/2',
            }],
        )
        raw_with_header = msg.as_bytes()
        # Also test if an intermediate relay strips X-Radius-Notification.
        del msg['X-Radius-Notification']
        raw_stripped = msg.as_bytes()

        # Record the digest's Message-ID in auto_apply_notifications (exact match only).
        with self.factory.begin() as session:
            session.add(AutoApplyNotification(
                message_id=msg['Message-ID'],
                sent_at=utcnow(),
                row_count=1,
            ))

        own_env = {'RADIUS_APPLY_FROM': 'radius@mail.example.org'}
        with patch.dict(os.environ, own_env, clear=False):
            for idx, raw in enumerate((raw_with_header, raw_stripped), start=1):
                parsed = parse_email_bytes(raw, uid=idx, folder='INBOX', uidvalidity=1)
                with self.factory.begin() as session:
                    match = auto_apply_inbox.match_email_to_application(
                        session, self.profile_id, parsed, kind='other',
                    )
                    self.assertFalse(match.matched)
                    self.assertEqual(match.match_strength, 'none')
                    stored = auto_apply_inbox.ingest_parsed_emails(session, [parsed])
                    self.assertEqual(stored, [])

        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(ApplicationEmail)), 0)
            self.assertEqual(session.get(AutoApplication, sent_id).state, 'sent')
            self.assertEqual(
                (session.get(AutoApplication, ready_id).state, session.get(AutoApplication, ready_id).reason),
                ('needs_manual', 'form_ready'),
            )
            journey = session.scalar(select(JobApplication).where(JobApplication.job_id == job_sent))
            self.assertEqual(journey.status, 'waiting_for_reply')

    # --- Round 18: exact digest filter, fenced notification claims, quota, strict NOTIFY_TO ---

    def test_r18_item2_inbox_stores_and_processes_mail_with_marker_headers_and_unknown_msgid(self):
        from email.message import EmailMessage
        from hiring_scraper.app import auto_apply_inbox
        from hiring_scraper.app.models import ApplicationEmail
        from hiring_scraper.auto_apply_inbox import parse_email_bytes

        # 1. Mail with marker headers AND user's own From, but an UNKNOWN Message-ID (even <radius-notify.…>)
        #    MUST NOT be dropped; it is stored and processed normally.
        spoofed = EmailMessage()
        spoofed['From'] = 'radius@mail.example.org'
        spoofed['To'] = 'radius@mail.example.org'
        spoofed['Subject'] = 'Radius: 1 application to complete'
        spoofed['Message-ID'] = f'<radius-notify.{uuid.uuid4()}@mail.example.org>'
        spoofed['Auto-Submitted'] = 'auto-generated'
        spoofed['X-Radius-Notification'] = 'form-ready-digest'
        spoofed.set_content('Copied marker headers with an unrecorded Message-ID.')

        # 2. Employer interview reply that also carries X-Radius-Notification header and unknown Message-ID
        #    MUST be stored and processed normally (copying marker headers has no effect).
        employer = EmailMessage()
        employer['From'] = 'hr@nordstern-grid.example.org'
        employer['To'] = 'radius@mail.example.org'
        employer['Subject'] = 'Interview invitation'
        employer['Message-ID'] = f'<emp-{uuid.uuid4()}@nordstern-grid.example.org>'
        employer['X-Radius-Notification'] = 'form-ready-digest'
        employer.set_content('We would like to invite you to an interview next week.')

        own_env = {'RADIUS_APPLY_FROM': 'radius@mail.example.org'}
        with patch.dict(os.environ, own_env, clear=False):
            parsed1 = parse_email_bytes(spoofed.as_bytes(), uid=101, folder='INBOX', uidvalidity=1)
            parsed2 = parse_email_bytes(employer.as_bytes(), uid=102, folder='INBOX', uidvalidity=1)
            with self.factory.begin() as session:
                stored = auto_apply_inbox.ingest_parsed_emails(session, [parsed1, parsed2])
                self.assertEqual(len(stored), 2)

        with self.factory() as session:
            rows = session.scalars(select(ApplicationEmail).order_by(ApplicationEmail.uid.asc())).all()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].message_id, spoofed['Message-ID'])
            self.assertEqual(rows[1].message_id, employer['Message-ID'])
            self.assertEqual(rows[1].kind, 'interview')

    def test_r18_item3_expired_lease_reclaimed_and_late_finalisation_changes_nothing(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        job_id = self._add_job(
            company_name='LeaseCo',
            title='Backend Engineer',
            url='https://leaseco.example.org/apply/1',
            score=75,
            description='Apply online.',
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['leaseco'],
                channel='form',
                target='https://leaseco.example.org/apply/1',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                planned_score=75,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        env = {
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        t_still_leased = t0 + timedelta(minutes=14, seconds=59)
        t_expired = t0 + timedelta(minutes=15)
        t_w2_done = t0 + timedelta(minutes=15, seconds=5)
        t_w1_late = t0 + timedelta(minutes=16)

        w2_sent: list[object] = []

        # Case A: worker 1 stalls past the 15-min lease, worker 2 reclaims and succeeds,
        # then worker 1's late failure MUST NOT alter notified_at, notify_attempts, or notify_next_attempt_at.
        def slow_worker1_then_fail(_cfg, _msg):
            with self.factory() as probe:
                r = probe.get(AutoApplication, ledger_id)
                self.assertIsNotNone(r.notify_claim_token)
                self.assertEqual(r.notify_claimed_at, t0)
                w1_token = r.notify_claim_token

            # Before 15 minutes expire, worker 2 cannot reclaim the row.
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory,
                    smtp_send_fn=lambda _c, m: w2_sent.append(m),
                    now=t_still_leased,
                ),
                0,
            )
            self.assertEqual(w2_sent, [])

            # At 15 minutes, lease is expired -> worker 2 reclaims with a new token and succeeds!
            w2_clock = iter([t_expired, t_w2_done])
            reclaimed = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory,
                smtp_send_fn=lambda _c, m: w2_sent.append(m),
                now_fn=lambda: next(w2_clock),
            )
            self.assertEqual(reclaimed, 1)
            self.assertEqual(len(w2_sent), 1)
            with self.factory() as probe:
                r = probe.get(AutoApplication, ledger_id)
                self.assertEqual(r.notified_at, t_w2_done)
                self.assertIsNone(r.notify_claim_token)
                self.assertIsNone(r.notify_claimed_at)
                self.assertNotEqual(r.notify_claim_token, w1_token)

            # Now worker 1 fails late.
            raise TimeoutError('worker 1 timed out after lease expiry')

        w1_clock = iter([t0, t_w1_late])
        with patch.dict(os.environ, env, clear=False), self.assertLogs(auto_apply.LOG, level='WARNING'):
            res1 = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory,
                smtp_send_fn=slow_worker1_then_fail,
                now_fn=lambda: next(w1_clock),
            )
        self.assertEqual(res1, 0)
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual(r.notified_at, t_w2_done)
            self.assertEqual(r.notify_attempts, 0)
            self.assertIsNone(r.notify_next_attempt_at)
            self.assertIsNone(r.notify_claim_token)
            self.assertIsNone(r.notify_claimed_at)

        # Case B: worker 1 stalls past the 15-min lease, worker 2 reclaims and FAILS (setting backoff),
        # then worker 1 returns late SUCCESS -> worker 1 MUST NOT set notified_at or overwrite worker 2's backoff!
        job_id2 = self._add_job(
            company_name='LeaseCoTwo',
            title='Data Engineer',
            url='https://leasecotwo.example.org/apply/2',
            score=76,
            description='Apply online.',
        )
        with self.factory.begin() as session:
            row2 = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id2,
                vacancy_key=f'job:{job_id2}',
                company_keys=['leasecotwo'],
                channel='form',
                target='https://leasecotwo.example.org/apply/2',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                planned_score=76,
            )
            session.add(row2)
            session.flush()
            ledger_id2 = row2.id

        t_w2_fail = t_expired + timedelta(seconds=45)

        def slow_worker1_then_succeed(_cfg, _msg):
            # Worker 2 reclaims at t_expired and fails 45 seconds later -> backoff measured from t_w2_fail!
            w2_times = iter([t_expired, t_w2_fail])
            with self.assertLogs(auto_apply.LOG, level='WARNING'):
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory,
                    smtp_send_fn=lambda _c, _m: (_ for _ in ()).throw(smtplib.SMTPConnectError(421, b'busy')),
                    now_fn=lambda: next(w2_times),
                )
            # Worker 1 returns normally (late success).

        w1_times_b = iter([t0, t_w1_late])
        with patch.dict(os.environ, env, clear=False):
            res_b = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory,
                smtp_send_fn=slow_worker1_then_succeed,
                now_fn=lambda: next(w1_times_b),
            )
        self.assertEqual(res_b, 0)
        with self.factory() as session:
            r2 = session.get(AutoApplication, ledger_id2)
            self.assertIsNone(r2.notified_at)
            self.assertEqual(r2.notify_attempts, 1)
            # Backoff measured from time of failure (t_w2_fail), NOT claim time (t_expired).
            self.assertEqual(r2.notify_next_attempt_at, t_w2_fail + timedelta(minutes=5))
            self.assertIsNone(r2.notify_claim_token)
            self.assertIsNone(r2.notify_claimed_at)

    def test_r18_item3_notification_smtp_hard_60s_total_timeout(self):
        cfg = auto_apply.SmtpConfig(
            host='smtp.example.org',
            port=587,
            user='mailer',
            password='secret',
            from_address='radius@mail.example.org',
        )
        msg = auto_apply.build_form_ready_notification_email(
            from_address=cfg.from_address,
            to_address='applicant@alerts.example.org',
            items=[{
                'job_id': 1,
                'title': 'Engineer',
                'company': 'TimeoutCo',
                'score': 75,
                'apply_url': 'https://timeoutco.example.org/apply/1',
            }],
        )

        clock = [1000.0]
        socket_timeouts: list[float] = []

        class FakeSock:
            def settimeout(self, val):
                socket_timeouts.append(val)

        class SlowSmtp:
            def __init__(self, host, port, timeout=None):
                socket_timeouts.append(timeout)
                self.sock = FakeSock()
                self.timeout = timeout
                clock[0] += 25.0  # connect took 25s
            def ehlo(self):
                clock[0] += 20.0  # ehlo took 20s (45s elapsed)
                return (250, b'ok')
            def starttls(self, context=None):
                clock[0] += 20.0  # starttls took 20s (65s elapsed > 60s hard total timeout!)
                return (220, b'ok')
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject):
                raise AssertionError('must not reach auth after 60s total timeout')
            def mail(self, sender):
                raise AssertionError('must not reach mail after 60s total timeout')
            def rcpt(self, recip):
                raise AssertionError('must not reach rcpt after 60s total timeout')
            def data(self, raw):
                raise AssertionError('must not reach data after 60s total timeout')
            def quit(self):
                pass
            def close(self):
                pass

        with patch.object(smtplib, 'SMTP', SlowSmtp):
            with self.assertRaises(TimeoutError):
                auto_apply._smtp_send_notification(
                    cfg, msg, 'applicant@alerts.example.org', monotonic_fn=lambda: clock[0],
                )
        # Socket timeouts must shrink strictly with the remaining 60s budget.
        self.assertEqual(socket_timeouts[0], 60.0)
        self.assertEqual(socket_timeouts[1], 35.0)
        self.assertEqual(socket_timeouts[2], 15.0)

    def test_r18_item4_quota_counts_only_email_with_send_attempted(self):
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'], daily_limit=1)
        j_form = self._add_job(
            company_name='ManualFormCo',
            title='PM',
            url='https://manualform.example.org/apply/1',
            score=75,
            description='Apply online.',
        )
        j_email_next = self._add_job(
            company_name='NextEmailCo',
            title='PM',
            url='https://nextemail.example.org/jobs/1',
            score=75,
            application_email='jobs@nextemail.de',
        )
        with self.factory.begin() as session:
            form_row = AutoApplication(
                profile_id=self.profile_id,
                job_id=j_form,
                vacancy_key=f'job:{j_form}',
                company_keys=['manualformco'],
                channel='form',
                target='https://manualform.example.org/apply/1',
                mode='live',
                state='needs_manual',
                reason='form_ready',
                send_attempted=False,
            )
            session.add(form_row)
            session.flush()
            form_id = form_row.id

        # User completes the form manually and marks the form_ready row as sent.
        with self.factory.begin() as session:
            auto_apply.resolve_auto_application(session, form_id, resolution='sent')

        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'apply@my-domain.de',
        }
        with patch.dict(os.environ, smtp_env, clear=False), self.factory() as session:
            self.assertEqual(auto_apply.live_sends_today(session, self.profile_id), 0)
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, j_email_next)
            _ = job.employer_company, job.feed.company, job.locations
            # Daily limit is 1, and the completed form_ready row MUST NOT block a live email!
            res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertTrue(res.eligible, res.reason)

        # Also: an email row with state='sent' and send_attempted=False does NOT count,
        # while a live email row with send_attempted=True DOES count.
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=None, vacancy_key='email-no-attempt',
                company_keys=['noattempt'], channel='email', target='jobs@noattempt.de',
                mode='live', state='sent', send_attempted=False, sent_at=utcnow(),
            ))
        with self.factory() as session:
            self.assertEqual(auto_apply.live_sends_today(session, self.profile_id), 0)

        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=None, vacancy_key='email-attempted',
                company_keys=['attempted'], channel='email', target='jobs@attempted.de',
                mode='live', state='needs_manual', reason='bounced', send_attempted=True,
                sending_started_at=utcnow(),
            ))
        with self.factory() as session:
            self.assertEqual(auto_apply.live_sends_today(session, self.profile_id), 1)

    def test_r18_item5_strict_notify_to_validation_and_no_addresses_in_api(self):
        valid_addresses = (
            'applicant@alerts.example.org',
            "o'connor+radius@my-mail.de",
            'a@b.co',
            f'user@{"a" * 63}.example.org',
            'user@sub-1.my-domain.internal',
        )
        for addr in valid_addresses:
            with self.subTest(valid=addr), patch.dict(os.environ, {'RADIUS_AUTO_APPLY_NOTIFY_TO': addr}, clear=False):
                self.assertEqual(auto_apply.notify_to_address(log_invalid=True), addr)

        invalid_addresses = (
            'user@localhost',                         # fewer than 2 labels
            'user@-leading.example.org',              # label starts with '-'
            'user@trailing-.example.org',             # label ends with '-'
            'user@double..dot.example.org',           # empty label
            'user@.leadingdot.example.org',           # empty leading label
            'user@trailingdot.example.org.',          # empty trailing label
            f'user@{"a" * 64}.example.org',           # label > 63 chars
            'user@bad_underscore.example.org',        # invalid char in label
            'user@münchen.de',                        # non-ASCII domain label
            '.leadingdot@example.org',                # invalid local part
            'trailingdot.@example.org',               # invalid local part
            'a..b@example.org',                       # consecutive dots in local part
            f'{"a" * 65}@example.org',                # local part > 64 chars
            'two@a.de@b.de',                          # multiple '@'
        )
        for bad in invalid_addresses:
            with self.subTest(invalid=bad), \
                    patch.dict(os.environ, {'RADIUS_AUTO_APPLY_NOTIFY_TO': bad}, clear=False), \
                    self.assertLogs(auto_apply.LOG, level='WARNING') as logs:
                self.assertIsNone(auto_apply.notify_to_address(log_invalid=True))
                self.assertFalse(auto_apply.notify_configured())
            joined = '\n'.join(logs.output)
            self.assertIn('notify_to_invalid', joined)
            self.assertNotIn(bad, joined)

        # API never returns any address (neither smtp.from_address nor notify address).
        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)
        env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'sender-secret@my-domain.de',
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'notify-secret@my-domain.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'notify-secret@my-domain.example.org',  # Round 22 (item 2): owned recipient
        }
        with patch.dict(os.environ, env, clear=False):
            resp = client.get('/api/v1/auto-apply')
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body['smtp'], {'configured': True})
            self.assertEqual(body['notify'], {'configured': True, 'recipient_configured': True, 'recipient_owned': True})
            self.assertNotIn('sender-secret@my-domain.de', resp.text)
            self.assertNotIn('notify-secret@my-domain.example.org', resp.text)

            put_resp = client.put('/api/v1/auto-apply', json={'daily_limit': 4})
            self.assertEqual(put_resp.status_code, 200)
            self.assertEqual(put_resp.json()['smtp'], {'configured': True})
            self.assertNotIn('sender-secret@my-domain.de', put_resp.text)
            self.assertNotIn('notify-secret@my-domain.example.org', put_resp.text)

    # --- Round 19 regression tests ------------------------------------------------

    def test_r19_item1_send_receipts_survive_profile_replacement(self):
        self._enable_settings(enabled=True, mode='live', channels=['email'], daily_limit=5)
        job_id = self._add_job(
            company_name='ReceiptSolar GmbH',
            title='Platform Engineer',
            url='https://receiptsolar.example.org/jobs/1',
            score=76,
            description='Please send your application to jobs@receiptsolar.de.',
            application_email='jobs@receiptsolar.de',
        )
        self._add_ready_docs(job_id, language='en')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['receiptsolar'],
                channel='email',
                target='jobs@receiptsolar.de',
                mode='live',
                state='ready',
                planned_score=76,
                settings_version=1,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
        with self.factory.begin() as session:
            profile = session.get(UserProfile, self.profile_id)
            job = session.get(Job, job_id)
            row = session.get(AutoApplication, ledger_id)
            auto_apply.advance_documents(session, profile, job, row)

        sent = []
        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }
        with patch.dict(os.environ, smtp_env, clear=False):
            outcome = auto_apply.execute_email_application(
                ledger_id,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent.append(msg),
            )
        self.assertEqual(outcome, 'sent')
        self.assertEqual(len(sent), 1)

        # Receipt exists in auto_apply_send_receipts linked to ledger_id (one row per job_id).
        with self.factory() as session:
            receipt = session.scalar(
                select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_id)
            )
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt.vacancy_key, f'job:{job_id}')
            self.assertEqual(receipt.company_key, 'receiptsolar')
            self.assertEqual(receipt.channel, 'email')
            self.assertEqual(receipt.auto_application_id, ledger_id)
            self.assertIsNotNone(receipt.claim_token)
            self.assertIsNotNone(receipt.first_attempt_at)

        # Replace the profile completely (CASCADE deletes auto_applications, SET NULL preserves receipt!).
        with self.factory.begin() as session:
            old_profile = session.get(UserProfile, self.profile_id)
            session.delete(old_profile)
            session.flush()
            new_profile = UserProfile(
                name='Replacement Fictional Profile',
                preferences={'application_details': {'first_name': 'Grace', 'last_name': 'Hopper'}},
            )
            session.add(new_profile)
            session.flush()
            new_profile_id = new_profile.id
            session.add(ProfileCV(
                profile_id=new_profile_id,
                filename='cv.tex',
                content_type='text/plain',
                size_bytes=10,
                data=b'cv',
                variants={'en': {'document': _cv_doc('en')}, 'de': {'document': _cv_doc('de')}},
                extracted_text='Platform Engineer',
            ))
            session.flush()
            new_profile.match_index_version = job_search._profile_index_version(new_profile)
            session.add(ProfileJobMatch(
                profile_id=new_profile_id,
                job_id=job_id,
                match_score=76,
                match_tier='good',
                match_uncertain=False,
                explanation={},
                score_version=current_score_version(),
            ))
        self.profile_id = new_profile_id
        self._add_ready_docs(job_id, language='en')

        with self.factory() as session:
            # Old auto_application was cascaded away, but receipt survived with auto_application_id=NULL.
            self.assertIsNone(session.get(AutoApplication, ledger_id))
            receipt = session.scalar(
                select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_id)
            )
            self.assertIsNotNone(receipt)
            self.assertIsNone(receipt.auto_application_id)

            # Profile deletion disabled auto-apply; re-enable explicitly to verify receipt refusal.
            settings = session.get(AutoApplySettings, 1)
            self.assertFalse(settings.enabled)
            self.assertEqual(settings.mode, 'dry_run')
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        with self.factory() as session:
            # Eligibility refuses the vacancy for the replacement profile.
            profile = session.get(UserProfile, new_profile_id)
            settings = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            with patch.dict(os.environ, smtp_env, clear=False):
                res = auto_apply.check_eligibility(session, profile, job, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'already_sent_receipt')

        # Even if a ready live row is manually created for the new profile, final authorisation refuses it.
        with self.factory.begin() as session:
            row2 = AutoApplication(
                profile_id=new_profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['receiptsolar'],
                channel='email',
                target='jobs@receiptsolar.de',
                mode='live',
                state='ready',
                planned_score=76,
                settings_version=1,
            )
            session.add(row2)
            session.flush()
            ledger_id2 = row2.id
        with self.factory.begin() as session:
            profile = session.get(UserProfile, new_profile_id)
            job = session.get(Job, job_id)
            row2 = session.get(AutoApplication, ledger_id2)
            auto_apply.advance_documents(session, profile, job, row2)

        with patch.dict(os.environ, smtp_env, clear=False):
            outcome2 = auto_apply.execute_email_application(
                ledger_id2,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, _msg: self.fail('SMTP must not be called when a send receipt exists'),
            )
        self.assertEqual(outcome2, 'skipped')
        with self.factory() as session:
            r2 = session.get(AutoApplication, ledger_id2)
            self.assertEqual((r2.state, r2.reason), ('skipped', 'already_sent_receipt'))
            self.assertFalse(r2.send_attempted)

    def test_r19_item2_stale_or_failed_sheet_defers_live_email_inside_auth_tx(self):
        sheet_url = 'https://docs.google.com/spreadsheets/d/1StaleSheetTest/edit#gid=0'
        self._enable_settings(
            enabled=True, mode='live', channels=['email'], daily_limit=5,
            sheet_url=sheet_url, sheet_interval_minutes=30,
        )
        job_id = self._add_job(
            company_name='FreshSheetCo',
            title='Systems Engineer',
            url='https://freshsheet.example.org/jobs/1',
            score=76,
            description='Please send your application to jobs@freshsheet.de.',
            application_email='jobs@freshsheet.de',
        )
        self._add_ready_docs(job_id, language='en')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['freshsheetco'],
                channel='email',
                target='jobs@freshsheet.de',
                mode='live',
                state='ready',
                planned_score=76,
                settings_version=1,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
        with self.factory.begin() as session:
            profile = session.get(UserProfile, self.profile_id)
            job = session.get(Job, job_id)
            row = session.get(AutoApplication, ledger_id)
            auto_apply.advance_documents(session, profile, job, row)

        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }

        # Case 1: sheet configured, no import has ever succeeded -> deferred with sheet_stale.
        with patch.dict(os.environ, smtp_env, clear=False):
            out = auto_apply.execute_email_application(
                ledger_id,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, _msg: self.fail('must defer when sheet never imported'),
            )
        self.assertEqual(out, 'deferred')
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual((r.state, r.reason), ('ready', 'sheet_stale'))
            self.assertIsNotNone(r.next_attempt_at)
            self.assertGreater(r.next_attempt_at, r.updated_at + timedelta(minutes=14))
            self.assertFalse(r.send_attempted)

        # Import 9 good rows successfully.
        auto_apply.import_sheet_now(
            session_factory=self.factory,
            fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'),
        )
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(ExternalApplication)).all()), 9)

        # Case 2: latest import attempt fails -> last good 9 rows stay, live email deferred with sheet_stale.
        with self.assertRaises(RuntimeError):
            auto_apply.import_sheet_now(
                session_factory=self.factory,
                fetch_fn=lambda _u: (_ for _ in ()).throw(RuntimeError('temporary upstream 503')),
            )
        with self.factory() as session:
            self.assertEqual(len(session.scalars(select(ExternalApplication)).all()), 9)
        with patch.dict(os.environ, smtp_env, clear=False):
            out = auto_apply.execute_email_application(
                ledger_id,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, _msg: self.fail('must defer after failed sheet import'),
            )
        self.assertEqual(out, 'deferred')
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual((r.state, r.reason), ('ready', 'sheet_stale'))
            self.assertIsNotNone(r.next_attempt_at)
            self.assertGreater(r.next_attempt_at, r.updated_at + timedelta(minutes=14))

        # Case 3: last successful import older than max(2 * interval, 6 h) -> deferred with sheet_stale.
        # With interval=30m, threshold is 6h; 6h 1m old is stale.
        with self.factory.begin() as session:
            st = session.get(AutoApplySettings, 1)
            st.sheet_last_error = None
            st.sheet_interval_minutes = 30
            st.sheet_last_import_at = utcnow() - timedelta(hours=6, minutes=1)
            st.sheet_last_attempt_at = st.sheet_last_import_at
        with patch.dict(os.environ, smtp_env, clear=False):
            out = auto_apply.execute_email_application(
                ledger_id,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, _msg: self.fail('must defer when sheet > 6h old'),
            )
        self.assertEqual(out, 'deferred')
        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, ledger_id).reason, 'sheet_stale')

        # With interval=240m (4h), max(2*4h, 6h) = 8h -> 7h old is NOT stale; 8h 1m old IS stale.
        with self.factory.begin() as session:
            st = session.get(AutoApplySettings, 1)
            st.sheet_interval_minutes = 240
            st.sheet_last_import_at = utcnow() - timedelta(hours=7)
            st.sheet_last_attempt_at = st.sheet_last_import_at
        with patch.dict(os.environ, smtp_env, clear=False), self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            st = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            self.assertTrue(auto_apply.check_eligibility(session, profile, job, st, mode='live', ignore_ledger_id=ledger_id).eligible)
        with self.factory.begin() as session:
            st = session.get(AutoApplySettings, 1)
            st.sheet_last_import_at = utcnow() - timedelta(hours=8, minutes=1)
            st.sheet_last_attempt_at = st.sheet_last_import_at
        with patch.dict(os.environ, smtp_env, clear=False), self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            st = session.get(AutoApplySettings, 1)
            job = session.get(Job, job_id)
            _ = job.employer_company, job.feed.company, job.locations
            res = auto_apply.check_eligibility(session, profile, job, st, mode='live', ignore_ledger_id=ledger_id)
            self.assertEqual(res.reason, 'sheet_stale')

        # Case 4: check runs INSIDE the authorising transaction (sheet fails during SMTP connect -> deferred, no DATA!).
        with self.factory.begin() as session:
            st = session.get(AutoApplySettings, 1)
            st.sheet_interval_minutes = 30
            st.sheet_last_import_at = utcnow()
            st.sheet_last_attempt_at = st.sheet_last_import_at
            st.sheet_last_error = None

        rset_called = []
        data_called = []

        class FakeSmtpFailSheetDuringConnect:
            def __init__(self):
                self.sock = None
            def mail(self, _sender):
                return (250, b'ok')
            def rcpt(self, _recip):
                return (250, b'ok')
            def noop(self):
                return (250, b'ok')
            def data(self, _raw):
                data_called.append(True)
                return (250, b'ok')
            def rset(self):
                rset_called.append(True)
                return (250, b'ok')
            def quit(self):
                return (221, b'bye')
            def close(self):
                pass

        def connect_and_fail_sheet(_cfg):
            # Simulate a sheet import failing while SMTP was connecting, BEFORE Phase 3 authorises!
            with self.factory.begin() as s:
                st2 = s.get(AutoApplySettings, 1)
                st2.sheet_last_attempt_at = utcnow() + timedelta(seconds=1)
                st2.sheet_last_error = 'RuntimeError: failed mid-connect'
            return FakeSmtpFailSheetDuringConnect()

        with patch.dict(os.environ, smtp_env, clear=False):
            out_mid = auto_apply.execute_email_application(
                ledger_id,
                session_factory=self.factory,
                smtp_connect_fn=connect_and_fail_sheet,
            )
        self.assertEqual(out_mid, 'deferred')
        self.assertEqual(data_called, [])
        self.assertEqual(rset_called, [True])
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual((r.state, r.reason), ('ready', 'sheet_stale'))
            self.assertFalse(r.send_attempted)

        # Case 5: with no sheet URL configured, there is no deferral and the email sends!
        with self.factory.begin() as session:
            st = session.get(AutoApplySettings, 1)
            st.sheet_url = None
            st.sheet_last_error = None
        sent = []
        with patch.dict(os.environ, smtp_env, clear=False):
            out_ok = auto_apply.execute_email_application(
                ledger_id,
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent.append(msg),
            )
        self.assertEqual(out_ok, 'sent')
        self.assertEqual(len(sent), 1)

    def test_r19_item3_reminders_require_master_switch_not_live_mode(self):
        self._enable_settings(enabled=False, mode='dry_run', channels=['form'])
        job_id = self._add_job(
            company_name='SwitchCheckCo',
            title='Operations Lead',
            url='https://switchcheck.example.org/apply/1',
            score=74,
            description='Apply online.',
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_id,
                vacancy_key=f'job:{job_id}',
                company_keys=['switchcheckco'],
                channel='form',
                target='https://switchcheck.example.org/apply/1',
                mode='dry_run',
                state='needs_manual',
                reason='form_ready',
                planned_score=74,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '0',
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        sent = []
        with patch.dict(os.environ, env, clear=False):
            # Disabled -> direct call and worker cycle both send nothing.
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory,
                    smtp_send_fn=lambda _cfg, msg: sent.append(msg),
                ),
                0,
            )
            auto_apply_worker.run_cycle(
                {'reconciled': True, 'next_send_at': 0.0},
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent.append(msg),
            )
            self.assertEqual(sent, [])

            # Enabled in dry_run with RADIUS_AUTO_APPLY_LIVE=0 -> digest IS sent!
            self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
            auto_apply_worker.run_cycle(
                {'reconciled': True, 'next_send_at': 0.0},
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent.append(msg),
            )
        self.assertEqual(len(sent), 1)
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertIsNotNone(r.notified_at)
            self.assertFalse(r.notify_skipped)

    def test_r19_item4_claim_rechecks_journey_sheet_company_block_and_dedupes_vacancy_across_modes(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        base = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

        # 1. Job that now has a Journey application -> skipped at claim time.
        j_journey = self._add_job(
            company_name='JourneySkipCo', title='PM Journey', url='https://journeyskip.example.org/apply/1',
            score=72, description='Apply online.', external_id='r19-i4-journey',
        )
        # 2. Job that now has a sheet row -> skipped at claim time.
        j_sheet = self._add_job(
            company_name='SheetSkipCo', title='PM Sheet', url='https://sheetskip.example.org/apply/2',
            score=73, description='Apply online.', external_id='r19-i4-sheet',
        )
        # 3. Job at a company with an active company block -> skipped at claim time.
        j_co_other = self._add_job(
            company_name='BlockedOrg GmbH', title='Other Role', url='https://blockedorg.example.org/apply/other',
            score=75, description='Apply online.', external_id='r19-i4-co-other',
        )
        j_co_blocked = self._add_job(
            company_name='BlockedOrg GmbH', title='PM Blocked', url='https://blockedorg.example.org/apply/3',
            score=74, description='Apply online.', external_id='r19-i4-co-blocked',
        )
        # 4. Same vacancy across dry_run and live modes -> reminded once ever.
        j_dup = self._add_job(
            company_name='OnceOnlyCo', title='PM OnceOnly', url='https://onceonly.example.org/apply/4',
            score=75, description='Apply online.', external_id='r19-i4-dup',
        )
        # 5. Clean eligible job -> reminded.
        j_clean = self._add_job(
            company_name='CleanRemindCo', title='PM Clean', url='https://cleanremind.example.org/apply/5',
            score=76, description='Apply online.', external_id='r19-i4-clean',
        )

        with self.factory.begin() as session:
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j_journey, status='open', auto_created=False,
            ))
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j_co_other, status='waiting_for_reply', auto_created=False,
            ))
            session.add(ExternalApplication(
                row_key='r19-i4-sheet-row',
                title='PM Sheet',
                title_key=normalize_title('PM Sheet'),
                company='SheetSkipCo',
                company_keys=['sheetskipco'],
                status='applied',
                link='https://sheetskip.example.org/apply/2',
                normalized_url='https://sheetskip.example.org/apply/2',
                url_key='https://sheetskip.example.org/apply/2',
                matched_job_id=j_sheet,
            ))
            rows = [
                AutoApplication(
                    profile_id=self.profile_id, job_id=j_journey, vacancy_key=f'job:{j_journey}',
                    company_keys=['journeyskipco'], channel='form', target='https://journeyskip.example.org/apply/1',
                    mode='dry_run', state='needs_manual', reason='form_ready', planned_score=72,
                    created_at=base + timedelta(seconds=1),
                ),
                AutoApplication(
                    profile_id=self.profile_id, job_id=j_sheet, vacancy_key=f'job:{j_sheet}',
                    company_keys=['sheetskipco'], channel='form', target='https://sheetskip.example.org/apply/2',
                    mode='dry_run', state='needs_manual', reason='form_ready', planned_score=73,
                    created_at=base + timedelta(seconds=2),
                ),
                AutoApplication(
                    profile_id=self.profile_id, job_id=j_co_blocked, vacancy_key=f'job:{j_co_blocked}',
                    company_keys=['blockedorg'], channel='form', target='https://blockedorg.example.org/apply/3',
                    mode='dry_run', state='needs_manual', reason='form_ready', planned_score=74,
                    created_at=base + timedelta(seconds=3),
                ),
                AutoApplication(
                    profile_id=self.profile_id, job_id=j_dup, vacancy_key=f'job:{j_dup}',
                    company_keys=['onceonlyco'], channel='form', target='https://onceonly.example.org/apply/4',
                    mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
                    created_at=base + timedelta(seconds=4),
                ),
                AutoApplication(
                    profile_id=self.profile_id, job_id=j_dup, vacancy_key=f'job:{j_dup}',
                    company_keys=['onceonlyco'], channel='form', target='https://onceonly.example.org/apply/4',
                    mode='live', state='needs_manual', reason='form_ready', planned_score=75,
                    created_at=base + timedelta(seconds=5),
                ),
                AutoApplication(
                    profile_id=self.profile_id, job_id=j_clean, vacancy_key=f'job:{j_clean}',
                    company_keys=['cleanremindco'], channel='form', target='https://cleanremind.example.org/apply/5',
                    mode='live', state='needs_manual', reason='form_ready', planned_score=76,
                    created_at=base + timedelta(seconds=6),
                ),
            ]
            session.add_all(rows)
            session.flush()
            id_journey, id_sheet, id_co, id_dup_dry, id_dup_live, id_clean = [r.id for r in rows]

        env = {
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        sent = []
        with patch.dict(os.environ, env, clear=False):
            count = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent.append(msg),
                now=base + timedelta(minutes=1),
            )
        self.assertEqual(count, 2)
        self.assertEqual(len(sent), 1)
        plain = sent[0].get_body(preferencelist=('plain',)).get_content()
        self.assertIn('PM OnceOnly', plain)
        self.assertIn('PM Clean', plain)
        self.assertNotIn('PM Journey', plain)
        self.assertNotIn('PM Sheet', plain)
        self.assertNotIn('PM Blocked', plain)

        with self.factory() as session:
            for skipped_id in (id_journey, id_sheet, id_co, id_dup_live):
                r = session.get(AutoApplication, skipped_id)
                self.assertIsNotNone(r.notified_at)
                self.assertTrue(r.notify_skipped)
                self.assertEqual(auto_apply.form_ready_notification_status(r), 'skipped')
            for sent_id in (id_dup_dry, id_clean):
                r = session.get(AutoApplication, sent_id)
                self.assertIsNotNone(r.notified_at)
                self.assertFalse(r.notify_skipped)
                self.assertEqual(auto_apply.form_ready_notification_status(r), 'sent')
            self.assertEqual(session.get(AutoApplyNotifiedJob, j_dup).state, 'notified')
            self.assertEqual(session.get(AutoApplyNotifiedJob, j_clean).state, 'notified')

        # A brand-new form_ready row for the already-notified vacancy (e.g. later cycle) is ALSO skipped!
        with self.factory.begin() as session:
            later_dup = AutoApplication(
                profile_id=self.profile_id, job_id=j_dup, vacancy_key=f'job:{j_dup}',
                company_keys=['onceonlyco'], channel='form', target='https://onceonly.example.org/apply/4',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
                created_at=base + timedelta(hours=1),
            )
            session.add(later_dup)
            session.flush()
            later_dup_id = later_dup.id
        with patch.dict(os.environ, env, clear=False):
            count2 = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, msg: sent.append(msg),
                now=base + timedelta(hours=2),
            )
        self.assertEqual(count2, 0)
        self.assertEqual(len(sent), 1)
        with self.factory() as session:
            r = session.get(AutoApplication, later_dup_id)
            self.assertIsNotNone(r.notified_at)
            self.assertTrue(r.notify_skipped)

    def test_r19_item5_quota_applies_only_to_email_channel_not_form_ready(self):
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'], daily_limit=1)
        j_email = self._add_job(
            company_name='EmailQuotaCo',
            title='Email Role',
            url='https://emailquota.example.org/jobs/1',
            score=78,
            description='Please send your application to jobs@emailquota.de.',
            application_email='jobs@emailquota.de',
            external_id='r19-i5-email',
        )
        j_form = self._add_job(
            company_name='FormNoQuotaCo',
            title='Form Role',
            url='https://formnoquota.example.org/apply/1',
            score=76,
            description='Apply online.',
            external_id='r19-i5-form',
        )
        self._add_ready_docs(j_form, language='en')

        j_inflight = self._add_job(
            company_name='InflightEmailCo',
            title='Inflight Email Role',
            url='https://inflightemail.example.org/jobs/1',
            score=77,
            description='Please send your application to jobs@inflightemail.de.',
            application_email='jobs@inflightemail.de',
            external_id='r19-i5-inflight',
        )

        # Exhaust today's live email daily limit (1/1) AND keep 1 in-flight deferred email row.
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=None, vacancy_key='quota:used',
                company_keys=['otherco'], channel='email', target='jobs@otherco.de',
                mode='live', state='sent', send_attempted=True, sent_at=utcnow(),
            ))
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=j_inflight, vacancy_key=f'job:{j_inflight}',
                company_keys=['inflightemailco'], channel='email', target='jobs@inflightemail.de',
                mode='live', state='preparing', send_attempted=False,
            ))

        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }
        with patch.dict(os.environ, smtp_env, clear=False):
            # Email job is blocked by quota; form job is NOT blocked by quota.
            with self.factory() as session:
                profile = session.get(UserProfile, self.profile_id)
                settings = session.get(AutoApplySettings, 1)
                je = session.get(Job, j_email)
                jf = session.get(Job, j_form)
                _ = je.employer_company, je.feed.company, je.locations
                _ = jf.employer_company, jf.feed.company, jf.locations
                res_e = auto_apply.check_eligibility(session, profile, je, settings, mode='live')
                res_f = auto_apply.check_eligibility(session, profile, jf, settings, mode='live')
                self.assertEqual((res_e.eligible, res_e.reason), (False, 'daily_limit_reached'))
                self.assertEqual((res_f.eligible, res_f.channel), (True, 'form'))

            # Planner queues the form job despite full email quota and in-flight email, advances and marks form_ready.
            planned = auto_apply.plan_candidates_once(session_factory=self.factory)
            self.assertEqual(planned, 1)
            advanced = auto_apply.advance_preparing_once(session_factory=self.factory)
            self.assertEqual(advanced, 1)
            with self.factory() as session:
                form_row = session.scalar(select(AutoApplication).where(AutoApplication.job_id == j_form))
                self.assertIsNotNone(form_row)
                self.assertEqual(form_row.state, 'ready')
                form_id = form_row.id
            outcome = auto_apply.execute_form_application(form_id, session_factory=self.factory)
            self.assertEqual(outcome, 'needs_manual')
            with self.factory() as session:
                r = session.get(AutoApplication, form_id)
                self.assertEqual((r.state, r.reason), ('needs_manual', 'form_ready'))

    def test_r19_item6_reminder_smtp_deadline_late_250_and_ambiguous_post_data_vs_pre_data(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        env = {
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'mailer',
            'RADIUS_APPLY_SMTP_PASSWORD': 'secret-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

        def _make_form_ready(name: str, slug: str) -> int:
            jid = self._add_job(
                company_name=name, title=f'Role {slug}',
                url=f'https://{slug}.example.org/apply/1', score=75,
                description='Apply online.', external_id=f'r19-i6-{slug}',
            )
            with self.factory.begin() as session:
                row = AutoApplication(
                    profile_id=self.profile_id, job_id=jid, vacancy_key=f'job:{jid}',
                    company_keys=[slug], channel='form', target=f'https://{slug}.example.org/apply/1',
                    mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
                )
                session.add(row)
                session.flush()
                return row.id

        # 1. Late 250 reply to DATA -> DELIVERED (even though clock passed 60 s during DATA)!
        id_late = _make_form_ready('LateOkCo', 'lateok')
        clock_late = [2000.0]

        class Late250Smtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}

            def __init__(self, host, port, timeout=None):
                self.sock = type('S', (), {'settimeout': lambda _s, _v: None})()
                self.timeout = timeout
                clock_late[0] += 10.0
            def ehlo(self):
                clock_late[0] += 5.0
                return (250, b'ok')
            def starttls(self, context=None):
                clock_late[0] += 5.0
                return (220, b'ok')
            def auth(self, _mech, _authobj):
                clock_late[0] += 5.0
                return (235, b'ok')
            def mail(self, _sender):
                clock_late[0] += 5.0
                return (250, b'ok')
            def rcpt(self, _recip):
                clock_late[0] += 5.0
                return (250, b'ok')
            def data(self, _raw):
                # Arrives at 70 s (> 60 s budget), with 250 OK -> MUST count as delivered!
                clock_late[0] += 35.0
                return (250, b'2.0.0 OK')
            def quit(self):
                raise AssertionError('quit should not run when deadline has already elapsed')
            def close(self):
                pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', Late250Smtp):
            delivered = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory, now=t0, monotonic_fn=lambda: clock_late[0],
            )
        self.assertEqual(delivered, 1)
        with self.factory() as session:
            r = session.get(AutoApplication, id_late)
            self.assertEqual(r.notified_at, t0)
            self.assertEqual(r.notify_attempts, 0)
            self.assertEqual(session.get(AutoApplyNotifiedJob, r.job_id).state, 'notified')

        # 2. Error AFTER DATA started -> ambiguous: logs ambiguous, keeps AutoApplyNotification & reserved job, retries after lease!
        id_amb = _make_form_ready('AmbiguousCo', 'ambiguous')
        clock_amb = [3000.0]

        class PostDataErrorSmtp(Late250Smtp):
            def __init__(self, host, port, timeout=None):
                self.sock = type('S', (), {'settimeout': lambda _s, _v: None})()
                self.timeout = timeout
            def ehlo(self):
                return (250, b'ok')
            def starttls(self, context=None):
                return (220, b'ok')
            def auth(self, _mech, _authobj):
                return (235, b'ok')
            def mail(self, _sender):
                return (250, b'ok')
            def rcpt(self, _recip):
                return (250, b'ok')
            def data(self, _raw):
                clock_amb[0] += 65.0
                raise TimeoutError('socket timed out waiting for DATA 250')

        with patch.dict(os.environ, env, clear=False), \
                patch.object(smtplib, 'SMTP', PostDataErrorSmtp), \
                self.assertLogs(auto_apply.LOG, level='WARNING') as amb_logs:
            res_amb = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory, now=t0, monotonic_fn=lambda: clock_amb[0],
            )
        self.assertEqual(res_amb, 0)
        self.assertIn('form_ready_notify_ambiguous', '\n'.join(amb_logs.output))
        with self.factory() as session:
            r = session.get(AutoApplication, id_amb)
            self.assertIsNone(r.notified_at)
            self.assertEqual(r.notify_attempts, 1)
            self.assertEqual(r.notify_next_attempt_at, t0 + timedelta(minutes=15))
            self.assertEqual(session.get(AutoApplyNotifiedJob, r.job_id).state, 'reserved')
            # Digest Message-ID stays recorded in auto_apply_notifications (in case it arrives late!).
            self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyNotification)), 2)

        # Retry after lease expires succeeds (duplicate acceptable) and promotes reservation to notified.
        with patch.dict(os.environ, env, clear=False):
            res_retry = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory,
                smtp_send_fn=lambda _cfg, _msg: None,
                now=t0 + timedelta(minutes=15),
            )
        self.assertEqual(res_retry, 1)
        with self.factory() as session:
            r = session.get(AutoApplication, id_amb)
            self.assertEqual(r.notified_at, t0 + timedelta(minutes=15))
            self.assertEqual(session.get(AutoApplyNotifiedJob, r.job_id).state, 'notified')

        # 3. Error BEFORE DATA started -> definite failure with backoff, DATA never called, unused digest ID removed!
        id_pre = _make_form_ready('PreDataFailCo', 'predatafail')
        data_called_pre = []

        class PreDataFailSmtp(PostDataErrorSmtp):
            def rcpt(self, _recip):
                return (450, b'temporary mailbox unavailable')
            def data(self, _raw):
                data_called_pre.append(True)
                return (250, b'ok')

        with self.factory() as session:
            notif_before = session.scalar(select(func.count()).select_from(AutoApplyNotification))
        with patch.dict(os.environ, env, clear=False), \
                patch.object(smtplib, 'SMTP', PreDataFailSmtp), \
                self.assertLogs(auto_apply.LOG, level='WARNING') as pre_logs:
            res_pre = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory, now=t0,
            )
        self.assertEqual(res_pre, 0)
        self.assertEqual(data_called_pre, [])
        self.assertIn('form_ready_notify_failed', '\n'.join(pre_logs.output))
        with self.factory() as session:
            r = session.get(AutoApplication, id_pre)
            self.assertIsNone(r.notified_at)
            self.assertEqual(r.notify_attempts, 1)
            self.assertEqual(r.notify_next_attempt_at, t0 + timedelta(minutes=5))
            # Never-sent digest Message-ID was cleaned up.
            self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyNotification)), notif_before)

    def test_r19_item9_compose_passes_address_aliases_and_env_example_lists_it(self):
        from pathlib import Path
        import yaml

        root = Path(__file__).resolve().parents[1]
        compose_data = yaml.safe_load((root / 'compose.yaml').read_text(encoding='utf-8'))
        services = compose_data['services']
        for service_name in ('app', 'auto-apply-worker'):
            env_map = services[service_name]['environment']
            self.assertIn('RADIUS_APPLY_ADDRESS_ALIASES', env_map, service_name)
            self.assertEqual(env_map['RADIUS_APPLY_ADDRESS_ALIASES'], '${RADIUS_APPLY_ADDRESS_ALIASES:-}')

        env_example = (root / '.env.example').read_text(encoding='utf-8')
        self.assertIn('RADIUS_APPLY_ADDRESS_ALIASES', env_example)

    def test_r19_item10_screenshot_surface_removed(self):
        from pathlib import Path

        self.assertFalse(hasattr(AutoApplication, 'screenshot'))
        self.assertNotIn('screenshot', AutoApplication.__table__.c)

        job_id = self._add_job(
            company_name='NoShotCo', title='PM', url='https://noshot.example.org/apply/1',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['noshotco'], channel='form', target='https://noshot.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        apps_resp = client.get('/api/v1/auto-apply/applications')
        self.assertEqual(apps_resp.status_code, 200)
        items = apps_resp.json()['items']
        self.assertEqual(len(items), 1)
        self.assertNotIn('has_screenshot', items[0])

        shot_resp = client.get(f'/api/v1/auto-apply/applications/{ledger_id}/screenshot')
        self.assertEqual(shot_resp.status_code, 404)

        root = Path(__file__).resolve().parents[1]
        frontend_src = (root / 'frontend' / 'src' / 'AutoApplySettings.tsx').read_text(encoding='utf-8')
        self.assertNotIn('has_screenshot', frontend_src)
        self.assertNotIn('screenshot', frontend_src.lower())

    # --- Round 20 regression tests ------------------------------------------------

    def test_r20_item1_per_job_send_receipts_survive_vacancy_group_merge(self):
        from sqlalchemy import delete as sa_delete

        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
        }

        # 1. Send standalone job_a -> writes receipt for job_a.
        job_a = self._add_job(
            company_name='MergeSolar GmbH',
            title='Platform Engineer',
            url='https://mergesolar.example.org/jobs/1',
            score=75,
            description='Please send your application to jobs@mergesolar.de.',
            application_email='jobs@mergesolar.de',
        )
        self._add_ready_docs(job_a, language='en')
        with self.factory.begin() as session:
            row_a = AutoApplication(
                profile_id=self.profile_id, job_id=job_a, vacancy_key=f'job:{job_a}',
                company_keys=['mergesolar'], channel='email', target='jobs@mergesolar.de',
                mode='live', state='ready', planned_score=75, settings_version=1,
            )
            session.add(row_a)
            session.flush()
            ledger_a = row_a.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session, session.get(UserProfile, self.profile_id),
                session.get(Job, job_a), session.get(AutoApplication, ledger_a),
            )
        with patch.dict(os.environ, smtp_env, clear=False):
            self.assertEqual(
                auto_apply.execute_email_application(
                    ledger_a, session_factory=self.factory, smtp_send_fn=lambda _c, _m: None,
                ),
                'sent',
            )

        # 2. Later, job_b is scraped and merged with job_a into a new vacancy group (vg:<job_b>)!
        job_b = self._add_job(
            company_name='MergeSolar GmbH',
            title='Platform Engineer',
            url='https://mergesolar.example.org/jobs/2',
            score=76,
            description='Please send your application to jobs@mergesolar.de.',
            application_email='jobs@mergesolar.de',
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=job_a, vacancy_group_id=job_b),
                JobVacancyGroup(job_id=job_b, vacancy_group_id=job_b),
            ])
            # Also delete the old ledger row to prove eligibility relies purely on the per-job receipt.
            session.delete(session.get(AutoApplication, ledger_a))
            session.execute(sa_delete(JobApplication).where(JobApplication.profile_id == self.profile_id))

        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            jb = session.get(Job, job_b)
            _ = jb.employer_company, jb.feed.company, jb.locations
            with patch.dict(os.environ, smtp_env, clear=False):
                res = auto_apply.check_eligibility(session, profile, jb, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'already_sent_receipt')

        # Reminders also refuse a form_ready row for job_b when job_a in its group has a receipt.
        with self.factory.begin() as session:
            form_row_b = AutoApplication(
                profile_id=self.profile_id, job_id=job_b, vacancy_key=f'vg:{job_b}',
                company_keys=['mergesolar'], channel='form', target='https://mergesolar.example.org/jobs/2',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=76,
            )
            session.add(form_row_b)
            session.flush()
            form_row_b_id = form_row_b.id
        sent_digests = []
        with patch.dict(os.environ, smtp_env, clear=False):
            reminded = auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory, smtp_send_fn=lambda _c, m: sent_digests.append(m),
            )
        self.assertEqual(reminded, 0)
        self.assertEqual(sent_digests, [])
        with self.factory() as session:
            rb = session.get(AutoApplication, form_row_b_id)
            self.assertIsNotNone(rb.notified_at)
            self.assertTrue(rb.notify_skipped)

        # 3. Sending a job that already has a sibling in its group writes one receipt per job_id.
        job_c = self._add_job(
            company_name='TwinReceipt AG', title='Data PM',
            url='https://twinreceipt.example.org/jobs/1', score=74,
            description='Please send your application to jobs@twinreceipt.de.',
            application_email='jobs@twinreceipt.de',
        )
        job_d = self._add_job(
            company_name='TwinReceipt AG', title='Data PM',
            url='https://twinreceipt.example.org/jobs/2', score=74,
            description='Please send your application to jobs@twinreceipt.de.',
            application_email='jobs@twinreceipt.de',
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=job_c, vacancy_group_id=job_c),
                JobVacancyGroup(job_id=job_d, vacancy_group_id=job_c),
            ])
        self._add_ready_docs(job_c, language='en')
        with self.factory.begin() as session:
            row_c = AutoApplication(
                profile_id=self.profile_id, job_id=job_c, vacancy_key=f'vg:{job_c}',
                company_keys=['twinreceipt'], channel='email', target='jobs@twinreceipt.de',
                mode='live', state='ready', planned_score=74, settings_version=1,
            )
            session.add(row_c)
            session.flush()
            ledger_c = row_c.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session, session.get(UserProfile, self.profile_id),
                session.get(Job, job_c), session.get(AutoApplication, ledger_c),
            )
        with patch.dict(os.environ, smtp_env, clear=False):
            self.assertEqual(
                auto_apply.execute_email_application(
                    ledger_c, session_factory=self.factory, smtp_send_fn=lambda _c, _m: None,
                ),
                'sent',
            )
        with self.factory() as session:
            receipts = session.scalars(
                select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id.in_([job_c, job_d]))
            ).all()
            self.assertEqual({r.job_id for r in receipts}, {job_c, job_d})
            self.assertEqual(len({r.claim_token for r in receipts}), 1)
            self.assertIsNotNone(receipts[0].claim_token)

    def test_r20_item2_resolving_form_ready_as_sent_writes_per_job_receipts(self):
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        job_a = self._add_job(
            company_name='FormReceipt GmbH', title='Backend Lead',
            url='https://formreceipt.example.org/apply/1', score=76,
            description='Apply via portal.',
        )
        job_b = self._add_job(
            company_name='FormReceipt GmbH', title='Backend Lead',
            url='https://formreceipt.example.org/apply/2', score=76,
            description='Apply via portal.',
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=job_a, vacancy_group_id=job_a),
                JobVacancyGroup(job_id=job_b, vacancy_group_id=job_a),
            ])
            form_row = AutoApplication(
                profile_id=self.profile_id, job_id=job_a, vacancy_key=f'vg:{job_a}',
                company_keys=['formreceipt'], channel='form', target='https://formreceipt.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=76,
            )
            session.add(form_row)
            session.flush()
            form_id = form_row.id

        # Resolving form_ready as sent inserts per-job receipts in the same transaction.
        with self.factory.begin() as session:
            resolved = auto_apply.resolve_auto_application(session, form_id, resolution='sent')
            self.assertEqual(resolved.state, 'sent')
            receipts_in_tx = session.scalars(
                select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id.in_([job_a, job_b]))
            ).all()
            self.assertEqual({r.job_id for r in receipts_in_tx}, {job_a, job_b})
            self.assertTrue(all(r.channel == 'form' and r.auto_application_id == form_id for r in receipts_in_tx))

        # After replacing the profile, receipts survive with auto_application_id=NULL and block both jobs.
        with self.factory.begin() as session:
            session.delete(session.get(UserProfile, self.profile_id))
            session.flush()
            new_profile = UserProfile(name='Replacement Form Applicant', preferences={})
            session.add(new_profile)
            session.flush()
            new_profile.match_index_version = job_search._profile_index_version(new_profile)
            for jid in (job_a, job_b):
                session.add(ProfileJobMatch(
                    profile_id=new_profile.id, job_id=jid, match_score=76,
                    match_tier='good', match_uncertain=False, explanation={},
                    score_version=current_score_version(),
                ))
            self.profile_id = new_profile.id
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            for jid in (job_a, job_b):
                r = session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == jid))
                self.assertIsNotNone(r)
                self.assertIsNone(r.auto_application_id)
                j = session.get(Job, jid)
                _ = j.employer_company, j.feed.company, j.locations
                res = auto_apply.check_eligibility(session, profile, j, settings, mode='live')
                self.assertFalse(res.eligible)
                self.assertEqual(res.reason, 'already_sent_receipt')

    def test_r20_item3_receipt_rollback_by_claim_token_pre_data_and_confirm_not_sent(self):
        from contextlib import contextmanager

        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }

        # 1. Pre-DATA abort deletes receipts by claim_token EVEN IF the profile/ledger row was deleted!
        job_a = self._add_job(
            company_name='RollbackToken GmbH', title='SRE',
            url='https://rollbacktoken.example.org/jobs/1', score=76,
            description='Please send your application to jobs@rollbacktoken.de.',
            application_email='jobs@rollbacktoken.de',
        )
        job_b = self._add_job(
            company_name='RollbackToken GmbH', title='SRE',
            url='https://rollbacktoken.example.org/jobs/2', score=76,
            description='Please send your application to jobs@rollbacktoken.de.',
            application_email='jobs@rollbacktoken.de',
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=job_a, vacancy_group_id=job_a),
                JobVacancyGroup(job_id=job_b, vacancy_group_id=job_a),
            ])
        self._add_ready_docs(job_a, language='en')
        with self.factory.begin() as session:
            row_a = AutoApplication(
                profile_id=self.profile_id, job_id=job_a, vacancy_key=f'vg:{job_a}',
                company_keys=['rollbacktoken'], channel='email', target='jobs@rollbacktoken.de',
                mode='live', state='ready', planned_score=76, settings_version=1,
            )
            session.add(row_a)
            session.flush()
            ledger_a = row_a.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session, session.get(UserProfile, self.profile_id),
                session.get(Job, job_a), session.get(AutoApplication, ledger_a),
            )

        base_factory = self.factory
        tx_n = [0]
        data_called = []
        profile_to_delete = self.profile_id

        class DeleteProfileAfterAuthFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                tx_n[0] += 1
                n = tx_n[0]
                with base_factory.begin() as sess:
                    yield sess
                if n == 2:
                    # Right after authorising commit (before DATA): delete profile so ledger row vanishes
                    # and receipts have auto_application_id=NULL!
                    with base_factory.begin() as deleter:
                        deleter.delete(deleter.get(UserProfile, profile_to_delete))

        class PreDataAbortSmtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self, context=None): pass
            def auth(self, _m, _ao): return (235, b'OK')
            def mail(self, _s): return (250, b'OK')
            def rcpt(self, _r): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def rset(self): return (250, b'OK')
            def data(self, _raw):
                data_called.append(True)
                return (250, b'OK')
            def quit(self): pass
            def close(self): pass

        # Post-commit tick (131.0 > 130.0) triggers proven pre-DATA timeout abort.
        ticks = iter([100.0, 102.0, 103.0, 105.0, 131.0])
        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', PreDataAbortSmtp):
            outcome = auto_apply.execute_email_application(
                ledger_a, session_factory=DeleteProfileAfterAuthFactory(), monotonic_fn=lambda: next(ticks),
            )
        self.assertEqual(outcome, 'noop')
        self.assertEqual(data_called, [])
        with self.factory() as session:
            # Ledger row is gone AND both receipts were rolled back by claim_token!
            self.assertIsNone(session.get(AutoApplication, ledger_a))
            remaining = session.scalars(
                select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id.in_([job_a, job_b]))
            ).all()
            self.assertEqual(remaining, [])

        # 2. confirm_not_sent deletes all receipts for an uncertain row's token without touching others.
        with self.factory.begin() as session:
            new_p = UserProfile(
                name='ConfirmNotSent Applicant',
                preferences={'application_details': {'first_name': 'Ada', 'last_name': 'Lovelace'}},
            )
            session.add(new_p)
            session.flush()
            self.profile_id = new_p.id
            session.add(ProfileCV(
                profile_id=self.profile_id, filename='cv.tex', content_type='text/plain',
                size_bytes=10, data=b'cv',
                variants={'en': {'document': _cv_doc('en')}, 'de': {'document': _cv_doc('de')}},
                extracted_text='SRE',
            ))
            session.flush()
            new_p.match_index_version = job_search._profile_index_version(new_p)
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        job_c = self._add_job(
            company_name='UncertainCo GmbH', title='Platform Lead',
            url='https://uncertainco.example.org/jobs/1', score=76,
            description='Please send your application to jobs@uncertainco.de.',
            application_email='jobs@uncertainco.de',
        )
        job_d = self._add_job(
            company_name='UncertainCo GmbH', title='Platform Lead',
            url='https://uncertainco.example.org/jobs/2', score=76,
            description='Please send your application to jobs@uncertainco.de.',
            application_email='jobs@uncertainco.de',
        )
        job_other = self._add_job(
            company_name='KeepReceiptCo GmbH', title='QA Lead',
            url='https://keepreceipt.example.org/jobs/1', score=76,
            description='Please send your application to jobs@keepreceipt.de.',
            application_email='jobs@keepreceipt.de',
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=job_c, vacancy_group_id=job_c),
                JobVacancyGroup(job_id=job_d, vacancy_group_id=job_c),
                AutoApplySendReceipt(
                    job_id=job_other, vacancy_key=f'job:{job_other}', company_key='keepreceiptco',
                    channel='email', first_attempt_at=utcnow(), claim_token=str(uuid.uuid4()),
                ),
            ])
        self._add_ready_docs(job_c, language='en')
        with self.factory.begin() as session:
            row_c = AutoApplication(
                profile_id=self.profile_id, job_id=job_c, vacancy_key=f'vg:{job_c}',
                company_keys=['uncertainco'], channel='email', target='jobs@uncertainco.de',
                mode='live', state='ready', planned_score=76, settings_version=1,
            )
            session.add(row_c)
            session.flush()
            ledger_c = row_c.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session, session.get(UserProfile, self.profile_id),
                session.get(Job, job_c), session.get(AutoApplication, ledger_c),
            )
        with patch.dict(os.environ, env, clear=False):
            out_unc = auto_apply.execute_email_application(
                ledger_c, session_factory=self.factory,
                smtp_send_fn=lambda _c, _m: (_ for _ in ()).throw(TimeoutError('mid-data timeout')),
            )
        self.assertEqual(out_unc, 'uncertain')
        with self.factory() as session:
            self.assertEqual(
                len(session.scalars(
                    select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id.in_([job_c, job_d]))
                ).all()),
                2,
            )
        with self.factory.begin() as session:
            auto_apply.resolve_auto_application(
                session, ledger_c, resolution='skipped', confirm_not_sent=True,
            )
        with self.factory() as session:
            self.assertEqual(
                session.scalars(
                    select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id.in_([job_c, job_d]))
                ).all(),
                [],
            )
            # Unrelated receipt is untouched.
            self.assertIsNotNone(
                session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_other))
            )

    def test_r20_item4_reminder_reservations_independent_of_ledger_and_group_merges(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['email', 'form'])
        env = {
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'applicant@alerts.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'applicant@alerts.example.org',  # Round 22 (item 2): owned recipient
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_SMTP_USER': 'applicant',
            'RADIUS_APPLY_SMTP_PASSWORD': 'test-password',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        t0 = utcnow()

        # 1. SMTP acceptance marks 'notified' by token even if the profile/ledger row is deleted mid-SMTP,
        #    and a newly merged sibling job_b is skipped with no stray reservation.
        job_a = self._add_job(
            company_name='NotifySurviveCo', title='PM', url='https://notifysurvive.example.org/apply/1',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=job_a, vacancy_key=f'job:{job_a}',
                company_keys=['notifysurviveco'], channel='form', target='https://notifysurvive.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
            ))

        seen_reserved_mid_flight = []
        old_profile_id = self.profile_id

        def accept_while_profile_deleted(_cfg, _msg):
            with self.factory.begin() as s:
                rec = s.get(AutoApplyNotifiedJob, job_a)
                self.assertIsNotNone(rec)
                self.assertEqual(rec.state, 'reserved')
                seen_reserved_mid_flight.append(rec.claim_token)
                # Delete profile while SMTP is in flight -> ledger row cascades away!
                s.delete(s.get(UserProfile, old_profile_id))

        with patch.dict(os.environ, env, clear=False):
            auto_apply.send_form_ready_notifications_once(
                session_factory=self.factory, smtp_send_fn=accept_while_profile_deleted, now=t0,
            )
        self.assertEqual(len(seen_reserved_mid_flight), 1)
        with self.factory() as session:
            rec = session.get(AutoApplyNotifiedJob, job_a)
            self.assertIsNotNone(rec)
            self.assertEqual(rec.state, 'notified')
            self.assertEqual(rec.claim_token, seen_reserved_mid_flight[0])

        # Create replacement profile, re-enable, merge job_b with job_a -> job_b MUST be skipped.
        with self.factory.begin() as session:
            p2 = UserProfile(name='Replacement Notify Profile', preferences={})
            session.add(p2)
            session.flush()
            self.profile_id = p2.id
        self._enable_settings(enabled=True, mode='dry_run', channels=['email', 'form'])
        job_b = self._add_job(
            company_name='NotifySurviveCo', title='PM', url='https://notifysurvive.example.org/apply/2',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            session.add_all([
                JobVacancyGroup(job_id=job_a, vacancy_group_id=job_b),
                JobVacancyGroup(job_id=job_b, vacancy_group_id=job_b),
            ])
            row_b = AutoApplication(
                profile_id=self.profile_id, job_id=job_b, vacancy_key=f'vg:{job_b}',
                company_keys=['notifysurviveco'], channel='form', target='https://notifysurvive.example.org/apply/2',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
            )
            session.add(row_b)
            session.flush()
            row_b_id = row_b.id
        sent_b = []
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=lambda _c, m: sent_b.append(m),
                    now=t0 + timedelta(minutes=1),
                ),
                0,
            )
        self.assertEqual(sent_b, [])
        with self.factory() as session:
            self.assertTrue(session.get(AutoApplication, row_b_id).notify_skipped)
            # Savepoint rolled back so no stray reserved row for job_b was left behind.
            self.assertIsNone(session.get(AutoApplyNotifiedJob, job_b))

        # 2. Definite pre-DATA failure deletes reservation by token even when ledger row vanishes.
        job_c = self._add_job(
            company_name='DefiniteDeleteCo', title='PM', url='https://defdel.example.org/apply/1',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            session.add(AutoApplication(
                profile_id=self.profile_id, job_id=job_c, vacancy_key=f'job:{job_c}',
                company_keys=['definitedeleteco'], channel='form', target='https://defdel.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
            ))
        cur_p = self.profile_id

        class DefiniteFailAfterProfileDeleteSmtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def __init__(self, *a, **kw):
                self.sock = type('S', (), {'settimeout': lambda _s, _v: None})()
            def ehlo(self): return (250, b'ok')
            def starttls(self, context=None): return (220, b'ok')
            def auth(self, _m, _ao): return (235, b'ok')
            def mail(self, _s): return (250, b'ok')
            def rcpt(self, _r):
                with self.factory.begin() as s:
                    s.delete(s.get(UserProfile, cur_p))
                return (450, b'temp fail')
            def quit(self): pass
            def close(self): pass

        DefiniteFailAfterProfileDeleteSmtp.factory = self.factory
        with patch.dict(os.environ, env, clear=False), \
                patch.object(smtplib, 'SMTP', DefiniteFailAfterProfileDeleteSmtp):
            auto_apply.send_form_ready_notifications_once(session_factory=self.factory, now=t0)
        with self.factory() as session:
            self.assertIsNone(session.get(AutoApplyNotifiedJob, job_c))

        # 3. Ambiguous failure keeps 'reserved'; a claim during lease skips without permanently skipping;
        #    a claim after the 15-minute lease reclaims and re-sends!
        with self.factory.begin() as session:
            p3 = UserProfile(name='Ambiguous Lease Profile', preferences={})
            session.add(p3)
            session.flush()
            self.profile_id = p3.id
        self._enable_settings(enabled=True, mode='dry_run', channels=['email', 'form'])
        job_d = self._add_job(
            company_name='AmbiguousLeaseCo', title='PM', url='https://amblease.example.org/apply/1',
            score=75, description='Apply online.',
        )
        with self.factory.begin() as session:
            row_d = AutoApplication(
                profile_id=self.profile_id, job_id=job_d, vacancy_key=f'job:{job_d}',
                company_keys=['ambiguousleaseco'], channel='form', target='https://amblease.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=75,
            )
            session.add(row_d)
            session.flush()
            row_d_id = row_d.id

        class AmbiguousDataSmtp:
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def __init__(self, *a, **kw):
                self.sock = type('S', (), {'settimeout': lambda _s, _v: None})()
            def ehlo(self): return (250, b'ok')
            def starttls(self, context=None): return (220, b'ok')
            def auth(self, _m, _ao): return (235, b'ok')
            def mail(self, _s): return (250, b'ok')
            def rcpt(self, _r): return (250, b'ok')
            def data(self, _raw): raise TimeoutError('post-DATA timeout')
            def quit(self): pass
            def close(self): pass

        with patch.dict(os.environ, env, clear=False), patch.object(smtplib, 'SMTP', AmbiguousDataSmtp):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(session_factory=self.factory, now=t0), 0,
            )
        with self.factory() as session:
            rec_d = session.get(AutoApplyNotifiedJob, job_d)
            self.assertEqual(rec_d.state, 'reserved')
            first_token = rec_d.claim_token

        # Even if a row is due before the 15-min lease expires, the active reservation blocks re-send!
        with self.factory.begin() as session:
            session.get(AutoApplication, row_d_id).notify_next_attempt_at = t0 + timedelta(minutes=5)
        sent_early = []
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=lambda _c, m: sent_early.append(m),
                    now=t0 + timedelta(minutes=5),
                ),
                0,
            )
        self.assertEqual(sent_early, [])
        with self.factory() as session:
            rd = session.get(AutoApplication, row_d_id)
            self.assertIsNone(rd.notified_at)
            self.assertFalse(rd.notify_skipped)
            self.assertEqual(session.get(AutoApplyNotifiedJob, job_d).state, 'reserved')

        # After the 15-min lease expires, a later claim reclaims and re-sends!
        sent_late = []
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=lambda _c, m: sent_late.append(m),
                    now=t0 + timedelta(minutes=15),
                ),
                1,
            )
        self.assertEqual(len(sent_late), 1)
        with self.factory() as session:
            rec_d2 = session.get(AutoApplyNotifiedJob, job_d)
            self.assertEqual(rec_d2.state, 'notified')
            self.assertNotEqual(rec_d2.claim_token, first_token)

    def test_r20_item5_profile_deletion_disables_auto_apply_and_keeps_receipts(self):
        from sqlalchemy import delete as sa_delete
        from hiring_scraper.app import profiles

        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        job_id = self._add_job(
            company_name='ProfileDelCo', title='PM', url='https://profdel.example.org/jobs/1', score=75,
        )
        with self.factory.begin() as session:
            session.add(AutoApplySendReceipt(
                job_id=job_id, vacancy_key=f'job:{job_id}', company_key='profiledelco',
                channel='email', first_attempt_at=utcnow(), claim_token=str(uuid.uuid4()),
            ))
            session.add(AutoApplyNotifiedJob(
                job_id=job_id, claim_token=str(uuid.uuid4()), state='notified', reserved_at=utcnow(),
            ))

        # 1. API profile deletion path disables auto-apply and resets mode to dry_run in same tx,
        #    while keeping receipts and reminder reservations.
        with self.factory() as session:
            profiles.delete_profile(self.profile_id, session)
        with self.factory() as session:
            st = session.get(AutoApplySettings, 1)
            self.assertFalse(st.enabled)
            self.assertEqual(st.mode, 'dry_run')
            self.assertIsNotNone(session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_id)))
            self.assertIsNotNone(session.get(AutoApplyNotifiedJob, job_id))

        # 2. Direct SQL/ORM deletion of user_profiles ALSO disables auto-apply via the DB trigger.
        with self.factory.begin() as session:
            p2 = UserProfile(name='Direct Delete Profile', preferences={})
            session.add(p2)
            session.flush()
            p2_id = p2.id
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        with self.factory.begin() as session:
            session.execute(sa_delete(UserProfile).where(UserProfile.id == p2_id))
            st_in_tx = session.scalar(select(AutoApplySettings).where(AutoApplySettings.id == 1))
            session.refresh(st_in_tx)
            self.assertFalse(st_in_tx.enabled)
            self.assertEqual(st_in_tx.mode, 'dry_run')
        with self.factory() as session:
            self.assertIsNotNone(session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_id)))
            self.assertIsNotNone(session.get(AutoApplyNotifiedJob, job_id))

    def test_r20_item6_sheet_import_records_failures_from_every_stage_without_overwriting_newer_success(self):
        sheet_url = 'https://docs.google.com/spreadsheets/d/1Round20StageFail/edit#gid=0'
        self._enable_settings(enabled=True, mode='live', sheet_url=sheet_url)

        # Initial good import -> generation 1, 9 good rows.
        res1 = auto_apply.import_sheet_now(
            session_factory=self.factory, fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'),
        )
        self.assertEqual(res1['imported'], 9)
        self.assertEqual(res1['generation'], 1)

        # 1. Failure during MATCH stage records sheet_last_error and keeps the 9 good rows.
        with patch.object(
            auto_apply, '_match_sheet_rows_in_batches', side_effect=RuntimeError('match stage exploded'),
        ):
            with self.assertRaises(RuntimeError):
                auto_apply.import_sheet_now(
                    session_factory=self.factory, fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'),
                )
        with self.factory() as session:
            st = session.get(AutoApplySettings, 1)
            self.assertEqual(st.sheet_generation, 1)
            self.assertIn('match stage exploded', st.sheet_last_error or '')
            self.assertTrue(auto_apply.sheet_is_stale(st))
            self.assertEqual(len(session.scalars(select(ExternalApplication)).all()), 9)

        # Fresh good import -> generation 2, clears error.
        res2 = auto_apply.import_sheet_now(
            session_factory=self.factory, fetch_fn=lambda _u: SAMPLE_CSV.encode('utf-8'),
        )
        self.assertEqual(res2['generation'], 2)

        # 2. Failure during PUBLISH stage rolls back mutations and records error in a new transaction.
        with patch.object(
            auto_apply, 'sync_sheet_row_momentum', side_effect=RuntimeError('publish stage exploded'),
        ):
            with self.assertRaises(RuntimeError):
                auto_apply.import_sheet_now(
                    session_factory=self.factory,
                    fetch_fn=lambda _u: b'Puesto,Empresa,Location,Estatus,Link\nOnlyOne,SoloCo,Berlin,TBD,\n',
                )
        with self.factory() as session:
            st = session.get(AutoApplySettings, 1)
            self.assertEqual(st.sheet_generation, 2)
            self.assertIn('publish stage exploded', st.sheet_last_error or '')
            self.assertTrue(auto_apply.sheet_is_stale(st))
            # Rolled back: all 9 previous good rows are still intact!
            self.assertEqual(len(session.scalars(select(ExternalApplication)).all()), 9)

        # 3. Failure of a stale import MUST NOT overwrite a newer success (generation bumped mid-flight).
        newer_ts = utcnow() + timedelta(seconds=5)

        def fail_after_newer_success(_u):
            with self.factory.begin() as s:
                st_cur = s.get(AutoApplySettings, 1)
                st_cur.sheet_generation = 3
                st_cur.sheet_last_import_at = newer_ts
                st_cur.sheet_last_attempt_at = newer_ts
                st_cur.sheet_last_error = None
            raise OSError('older fetch failed late')

        with self.assertRaises(RuntimeError):
            auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=fail_after_newer_success)
        with self.factory() as session:
            st = session.get(AutoApplySettings, 1)
            self.assertEqual(st.sheet_generation, 3)
            self.assertIsNone(st.sheet_last_error)
            self.assertEqual(st.sheet_last_attempt_at, newer_ts)
            self.assertFalse(auto_apply.sheet_is_stale(st, now=newer_ts))

        # 4. Failure after sheet_url changed MUST NOT write an error for the new URL.
        other_url = 'https://docs.google.com/spreadsheets/d/1OtherSheetUrl/edit#gid=0'

        def fail_after_url_change(_u):
            with self.factory.begin() as s:
                st_cur = s.get(AutoApplySettings, 1)
                st_cur.sheet_url = other_url
                st_cur.sheet_last_error = None
            raise OSError('old url fetch failed')

        with self.assertRaises(RuntimeError):
            auto_apply.import_sheet_now(session_factory=self.factory, fetch_fn=fail_after_url_change)
        with self.factory() as session:
            st = session.get(AutoApplySettings, 1)
            self.assertEqual(st.sheet_url, other_url)
            self.assertIsNone(st.sheet_last_error)

    def test_r20_item7_stale_sheet_deferral_sets_15min_backoff_and_worker_sleeps(self):
        import time

        sheet_url = 'https://docs.google.com/spreadsheets/d/1StaleWorkerLoop/edit#gid=0'
        self._enable_settings(enabled=True, mode='live', channels=['email'], sheet_url=sheet_url)
        # Mark sheet attempt as recent so import_sheet_if_due does not run during run_cycle.
        with self.factory.begin() as session:
            st = session.get(AutoApplySettings, 1)
            st.sheet_last_attempt_at = utcnow()
            st.sheet_last_error = 'OSError: upstream 503'

        job_id = self._add_job(
            company_name='StaleLoopCo', title='PM', url='https://staleloop.example.org/jobs/1',
            score=76,
            description='Please send your application to jobs@staleloop.de.',
            application_email='jobs@staleloop.de',
        )
        self._add_ready_docs(job_id, language='en')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['staleloopco'], channel='email', target='jobs@staleloop.de',
                mode='live', state='ready', planned_score=76, settings_version=1,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session, session.get(UserProfile, self.profile_id),
                session.get(Job, job_id), session.get(AutoApplication, ledger_id),
            )

        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }
        before = utcnow()
        with patch.dict(os.environ, smtp_env, clear=False):
            should_sleep = auto_apply_worker.run_cycle(
                {'reconciled': True, 'next_reconcile_at': time.monotonic() + 3600, 'next_send_at': 0.0},
                session_factory=self.factory,
                smtp_send_fn=lambda _c, _m: self.fail('must defer on stale sheet'),
            )
        # Deferral MUST NOT count as progress for the no-sleep loop (should_sleep=True).
        self.assertTrue(should_sleep)
        with self.factory() as session:
            r = session.get(AutoApplication, ledger_id)
            self.assertEqual((r.state, r.reason), ('ready', 'sheet_stale'))
            self.assertIsNotNone(r.next_attempt_at)
            self.assertGreaterEqual(r.next_attempt_at, before + timedelta(minutes=14, seconds=50))
            self.assertLessEqual(r.next_attempt_at, before + timedelta(minutes=16))

        # Immediate next send_next_ready_once skips the deferred row (returns None).
        with patch.dict(os.environ, smtp_env, clear=False):
            self.assertIsNone(auto_apply.send_next_ready_once(session_factory=self.factory))

    def test_r20_item8_planner_cursor_advances_past_email_capacity_skips(self):
        self._enable_settings(
            enabled=True, mode='dry_run', min_score=60, manual_score=95,
            daily_limit=1, channels=['email', 'form'],
        )
        # 1 email row already in-flight -> email_budget = 0, total_budget = 4.
        inflight_job = self._add_job(
            company_name='InFlightEmailCo', title='InFlight PM',
            url='https://inflightemail.example.org/jobs/0', score=84,
            application_email='jobs@inflightemail.de',
        )
        with self.factory.begin() as session:
            inflight_row = AutoApplication(
                profile_id=self.profile_id, job_id=inflight_job, vacancy_key=f'job:{inflight_job}',
                company_keys=['inflightemailco'], channel='email', target='jobs@inflightemail.de',
                mode='dry_run', state='queued', planned_score=84, settings_version=1,
            )
            session.add(inflight_row)
            session.flush()
            inflight_id = inflight_row.id

        # Fill an entire planner batch (PLAN_BATCH_LIMIT = 25) with high-scoring email jobs,
        # plus 2 lower-scoring form jobs behind them.
        email_job_ids = []
        for idx in range(auto_apply.PLAN_BATCH_LIMIT):
            jid = self._add_job(
                company_name=f'EmailCapCo{idx}', title=f'Email Role {idx}',
                url=f'https://emailcap{idx}.example.org/jobs/1',
                score=80,
                application_email=f'jobs@emailcap{idx}.de',
            )
            email_job_ids.append(jid)
        form_job_1 = self._add_job(
            company_name='FormBehindCo1', title='Form Role 1',
            url='https://formbehind1.example.org/apply/1', score=65,
            description='Apply via online form.',
        )
        form_job_2 = self._add_job(
            company_name='FormBehindCo2', title='Form Role 2',
            url='https://formbehind2.example.org/apply/1', score=64,
            description='Apply via online form.',
        )

        # Pass 1: all 25 candidates are skipped only for email capacity, YET the cursor advances!
        planned_1 = auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(planned_1, 0)
        with self.factory() as session:
            st = session.get(AutoApplySettings, 1)
            self.assertEqual(st.planner_cursor_score, 80)
            self.assertEqual(st.planner_cursor_job_id, min(email_job_ids))

        # Pass 2: past the cursor, the planner finds and queues both form jobs, then wraps cursor to None!
        planned_2 = auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(planned_2, 2)
        with self.factory() as session:
            queued_form_ids = set(session.scalars(
                select(AutoApplication.job_id).where(AutoApplication.channel == 'form')
            ).all())
            self.assertEqual(queued_form_ids, {form_job_1, form_job_2})
            st = session.get(AutoApplySettings, 1)
            self.assertIsNone(st.planner_cursor_score)
            self.assertIsNone(st.planner_cursor_job_id)

        # Pass 3: once email capacity opens up, the wrapped cursor revisits and queues an email job!
        with self.factory.begin() as session:
            session.get(AutoApplication, inflight_id).state = 'dry_run_done'
        planned_3 = auto_apply.plan_candidates_once(session_factory=self.factory)
        self.assertEqual(planned_3, 1)

    def test_r20_item9_single_smtp_auth_attempt_plain_login_and_unsupported(self):
        cfg = auto_apply.SmtpConfig(
            host='smtp.example.org', port=587, user='applicant', password='test-password',
            from_address='radius@mail.example.org',
        )
        msg = auto_apply.build_form_ready_notification_email(
            from_address=cfg.from_address,
            to_address='applicant@alerts.example.org',
            items=[{'id': 1, 'job_id': 1, 'title': 'PM', 'company': 'Acme', 'score': 75, 'apply_url': 'https://acme.example.org/apply'}],
        )

        # 1. Both PLAIN and LOGIN advertised -> picks PLAIN, calls auth() ONCE, never calls login(),
        #    and bounds socket timeout to remaining budget!
        plain_calls = []
        plain_timeouts = []
        clock_plain = [1000.0]

        class PlainPreferredSmtp:
            esmtp_features = {'auth': 'CRAM-MD5 LOGIN PLAIN'}
            def __init__(self, host, port, timeout=None):
                self.timeout = timeout
                self.sock = type('S', (), {'settimeout': lambda _s, v: plain_timeouts.append(v)})()
                clock_plain[0] += 10.0
            def ehlo(self): clock_plain[0] += 5.0; return (250, b'ok')
            def starttls(self, context=None): clock_plain[0] += 5.0; return (220, b'ok')
            def login(self, _u, _p): raise AssertionError('SMTP.login() must never be called')
            def auth(self, mechanism, authobject):
                plain_calls.append((mechanism, authobject(), plain_timeouts[-1] if plain_timeouts else None))
                return (235, b'ok')
            def mail(self, _s): return (250, b'ok')
            def rcpt(self, _r): return (250, b'ok')
            def data(self, _raw): return (250, b'ok')
            def quit(self): pass
            def close(self): pass

        with patch.object(smtplib, 'SMTP', PlainPreferredSmtp):
            auto_apply._smtp_send_notification(
                cfg, msg, 'applicant@alerts.example.org', monotonic_fn=lambda: clock_plain[0],
            )
        self.assertEqual(len(plain_calls), 1)
        self.assertEqual(plain_calls[0][0], 'PLAIN')
        self.assertEqual(plain_calls[0][1], '\0applicant\0test-password')
        # Remaining budget at auth time: 60 - (10 connect + 5 ehlo + 5 starttls + 5 ehlo) = 35s.
        self.assertEqual(plain_calls[0][2], 35.0)

        # Application email path (_smtp_connect) uses the same helper and picks PLAIN without login().
        plain_calls.clear()
        with patch.object(smtplib, 'SMTP', PlainPreferredSmtp):
            srv = auto_apply._smtp_connect(cfg)
            auto_apply._smtp_close(srv)
        self.assertEqual(len(plain_calls), 1)
        self.assertEqual(plain_calls[0][0], 'PLAIN')

        # 2. Only LOGIN advertised -> picks LOGIN once, authobject yields user then password.
        login_calls = []

        class LoginOnlySmtp(PlainPreferredSmtp):
            esmtp_features = {'auth': 'CRAM-MD5 LOGIN'}
            def auth(self, mechanism, authobject):
                first = authobject()
                second = authobject(b'Password:')
                login_calls.append((mechanism, first, second))
                return (235, b'ok')

        with patch.object(smtplib, 'SMTP', LoginOnlySmtp):
            auto_apply._smtp_send_notification(cfg, msg, 'applicant@alerts.example.org')
        self.assertEqual(login_calls, [('LOGIN', 'applicant', 'test-password')])

        # 3. PLAIN fails even when LOGIN is also advertised -> ONLY ONE auth() attempt, definite failure!
        fail_attempts = []

        class FailOnceSmtp(PlainPreferredSmtp):
            esmtp_features = {'auth': 'PLAIN LOGIN'}
            def auth(self, mechanism, authobject):
                fail_attempts.append(mechanism)
                raise smtplib.SMTPAuthenticationError(535, b'5.7.8 bad credentials')

        with patch.object(smtplib, 'SMTP', FailOnceSmtp):
            with self.assertRaises(auto_apply._NotificationSmtpError) as ctx:
                auto_apply._smtp_send_notification(cfg, msg, 'applicant@alerts.example.org')
        self.assertEqual(fail_attempts, ['PLAIN'])
        self.assertFalse(ctx.exception.ambiguous)
        self.assertEqual(ctx.exception.category, 'auth_failed')

        # 4. Neither PLAIN nor LOGIN advertised -> definite failure without calling auth() or login().
        unsupported_auth_calls = []

        class UnsupportedAuthSmtp(PlainPreferredSmtp):
            esmtp_features = {'auth': 'CRAM-MD5 XOAUTH2'}
            def auth(self, mechanism, authobject):
                unsupported_auth_calls.append(mechanism)
                return (235, b'ok')

        with patch.object(smtplib, 'SMTP', UnsupportedAuthSmtp):
            with self.assertRaises(auto_apply._NotificationSmtpError) as ctx_n:
                auto_apply._smtp_send_notification(cfg, msg, 'applicant@alerts.example.org')
            self.assertFalse(ctx_n.exception.ambiguous)
            self.assertEqual(ctx_n.exception.category, 'auth_failed')
            with self.assertRaises(auto_apply._PreSendSmtpError) as ctx_e:
                auto_apply._smtp_connect(cfg)
            self.assertEqual(ctx_e.exception.category, 'auth_failed')
        self.assertEqual(unsupported_auth_calls, [])

    def test_r21_item1_pruning_keeps_receipted_job_and_blocks_reingested_listing(self):
        from hiring_scraper.app import application_preparation_queue as prep_queue, cleanup, profiles
        from hiring_scraper.app.application_deduplication import index_vacancy_identities
        from hiring_scraper.app.models import JobVacancyIdentity

        now = utcnow()
        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        listing_url = 'https://prunereceipt.example.org/jobs/42'
        job_orig = self._add_job(
            company_name='PruneReceipt GmbH',
            title='Senior Backend Engineer',
            url=listing_url,
            score=76,
            description='Please send your application to jobs@prunereceipt.de.',
            application_email='jobs@prunereceipt.de',
            external_id='prune-orig-42',
        )
        with self.factory.begin() as session:
            index_vacancy_identities(session, [job_orig])

        self._add_ready_docs(job_orig, language='en')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_orig,
                vacancy_key=f'vg:{job_orig}',
                company_keys=['prunereceipt'],
                channel='email',
                target='jobs@prunereceipt.de',
                mode='live',
                state='ready',
                planned_score=76,
                settings_version=1,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session,
                session.get(UserProfile, self.profile_id),
                session.get(Job, job_orig),
                session.get(AutoApplication, ledger_id),
            )

        sent_msgs = []
        with patch.dict(os.environ, smtp_env, clear=False):
            self.assertEqual(
                auto_apply.execute_email_application(
                    ledger_id,
                    session_factory=self.factory,
                    smtp_send_fn=lambda _c, m: sent_msgs.append(m),
                ),
                'sent',
            )
        self.assertEqual(len(sent_msgs), 1)

        # Delete the profile (cascading auto_applications and job_applications), then close & age the job.
        with self.factory() as session:
            profiles.delete_profile(self.profile_id, session)
        with self.factory.begin() as session:
            orig = session.get(Job, job_orig)
            orig.is_active = False
            orig.closed_at = now - timedelta(days=45)

        # Prune closed jobs: receipted job and its vacancy identity rows MUST survive!
        cleanup.reset_cursors()
        with patch.object(cleanup, 'SessionLocal', self.factory), \
                patch.object(prep_queue, 'SessionLocal', self.factory):
            counts = cleanup.cleanup_once(now=now)
        self.assertEqual(counts['jobs'], 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, job_orig))
            self.assertIsNotNone(session.get(JobVacancyGroup, job_orig))
            self.assertGreater(
                session.scalar(
                    select(func.count()).select_from(JobVacancyIdentity)
                    .where(JobVacancyIdentity.vacancy_group_id == job_orig)
                ),
                0,
            )
            self.assertIsNotNone(
                session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_orig))
            )

        # Create a new profile and re-ingest the same listing under a new job_id -> NOT eligible!
        with self.factory.begin() as session:
            new_profile = UserProfile(name='Replacement Profile', preferences={})
            session.add(new_profile)
            session.flush()
            new_profile.match_index_version = job_search._profile_index_version(new_profile)
            self.profile_id = new_profile.id
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        job_reingested = self._add_job(
            company_name='PruneReceipt GmbH',
            title='Senior Backend Engineer',
            url=listing_url,
            score=76,
            description='Please send your application to jobs@prunereceipt.de.',
            application_email='jobs@prunereceipt.de',
            external_id='prune-reingested-42',
        )
        self.assertNotEqual(job_reingested, job_orig)
        with self.factory() as session:
            profile = session.get(UserProfile, self.profile_id)
            settings = session.get(AutoApplySettings, 1)
            jb = session.get(Job, job_reingested)
            _ = jb.employer_company, jb.feed.company, jb.locations
            with patch.dict(os.environ, smtp_env, clear=False):
                res = auto_apply.check_eligibility(session, profile, jb, settings, mode='live')
            self.assertFalse(res.eligible)
            self.assertEqual(res.reason, 'already_sent_receipt')

    def test_r21_item2_vacancy_writer_lock_held_through_authorisation(self):
        import threading
        from sqlalchemy import create_engine
        from hiring_scraper.app.application_deduplication import (
            index_vacancy_identities,
            reserve_vacancy_identity_writer,
        )

        smtp_env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_FROM': 'applicant@my-domain.de',
        }
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])

        # --- Part 1: busy vacancy writer lock defers authorisation ('vacancy_index_busy', 1 min) ---
        url_1 = 'https://lockmerge.example.org/jobs/7'
        job_a = self._add_job(
            company_name='LockMerge GmbH',
            title='Data Engineer',
            url=url_1,
            score=75,
            description='Please send your application to jobs@lockmerge.de.',
            application_email='jobs@lockmerge.de',
            external_id='lock-merge-a',
        )
        job_b = self._add_job(
            company_name='LockMerge GmbH',
            title='Data Engineer',
            url=url_1,
            score=75,
            description='Please send your application to jobs@lockmerge.de.',
            application_email='jobs@lockmerge.de',
            external_id='lock-merge-b',
        )
        with self.factory.begin() as session:
            session.add(AutoApplySendReceipt(
                job_id=job_b,
                vacancy_key=f'job:{job_b}',
                company_key='lockmerge',
                channel='email',
                first_attempt_at=utcnow() - timedelta(hours=1),
            ))
        self._add_ready_docs(job_a, language='en')
        with self.factory.begin() as session:
            row_a = AutoApplication(
                profile_id=self.profile_id,
                job_id=job_a,
                vacancy_key=f'job:{job_a}',
                company_keys=['lockmerge'],
                channel='email',
                target='jobs@lockmerge.de',
                mode='live',
                state='ready',
                planned_score=75,
                settings_version=1,
            )
            session.add(row_a)
            session.flush()
            ledger_a = row_a.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session,
                session.get(UserProfile, self.profile_id),
                session.get(Job, job_a),
                session.get(AutoApplication, ledger_a),
            )

        other_engine = create_engine(pg.url())
        self.addCleanup(other_engine.dispose)
        other_factory = sessionmaker(bind=other_engine, autoflush=False, expire_on_commit=False)

        sent_a = []
        # Hold the vacancy identity writer lock with an uncommitted merge of job_a and job_b.
        merge_session = other_factory()
        try:
            index_vacancy_identities(merge_session, [job_a, job_b])
            with patch.dict(os.environ, smtp_env, clear=False):
                outcome = auto_apply.execute_email_application(
                    ledger_a,
                    session_factory=self.factory,
                    smtp_send_fn=lambda _c, m: sent_a.append(m),
                )
            self.assertEqual(outcome, 'deferred')
            self.assertEqual(sent_a, [])
            with self.factory() as session:
                ra = session.get(AutoApplication, ledger_a)
                self.assertEqual(ra.state, 'ready')
                self.assertEqual(ra.reason, 'vacancy_index_busy')
                self.assertFalse(ra.send_attempted)
                self.assertIsNotNone(ra.next_attempt_at)
                delay = (ra.next_attempt_at - ra.updated_at).total_seconds()
                self.assertGreaterEqual(delay, 55.0)
                self.assertLessEqual(delay, 65.0)
                self.assertIsNone(
                    session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_a))
                )
            merge_session.commit()
        finally:
            merge_session.close()

        # After the merge commits, retrying job_a sees job_b's receipt -> skipped, duplicate NOT sent!
        with self.factory.begin() as session:
            session.get(AutoApplication, ledger_a).next_attempt_at = None
        with patch.dict(os.environ, smtp_env, clear=False):
            outcome_after = auto_apply.execute_email_application(
                ledger_a,
                session_factory=self.factory,
                smtp_send_fn=lambda _c, m: sent_a.append(m),
            )
        self.assertEqual(outcome_after, 'skipped')
        self.assertEqual(sent_a, [])
        with self.factory() as session:
            self.assertEqual(session.get(AutoApplication, ledger_a).reason, 'already_sent_receipt')

        # --- Part 2: merge attempted DURING authorisation waits until receipt commit; duplicate not sent ---
        url_2 = 'https://lockwait.example.org/jobs/8'
        job_c = self._add_job(
            company_name='LockWait AG',
            title='Platform Architect',
            url=url_2,
            score=77,
            description='Please send your application to jobs@lockwait.de.',
            application_email='jobs@lockwait.de',
            external_id='lock-wait-c',
        )
        job_d = self._add_job(
            company_name='LW Recruiting Partners',
            title='Platform Architect',
            url=url_2,
            score=77,
            description='Please send your application to jobs@lw-recruiting.de.',
            application_email='jobs@lw-recruiting.de',
            external_id='lock-wait-d',
        )
        for jid in (job_c, job_d):
            self._add_ready_docs(jid, language='en')
        with self.factory.begin() as session:
            row_c = AutoApplication(
                profile_id=self.profile_id, job_id=job_c, vacancy_key=f'job:{job_c}',
                company_keys=['lockwait'], channel='email', target='jobs@lockwait.de',
                mode='live', state='ready', planned_score=77, settings_version=1,
            )
            row_d = AutoApplication(
                profile_id=self.profile_id, job_id=job_d, vacancy_key=f'job:{job_d}',
                company_keys=['lw recruiting partners'], channel='email', target='jobs@lw-recruiting.de',
                mode='live', state='ready', planned_score=77, settings_version=1,
            )
            session.add_all([row_c, row_d])
            session.flush()
            ledger_c, ledger_d = row_c.id, row_d.id
        with self.factory.begin() as session:
            prof = session.get(UserProfile, self.profile_id)
            for jid, lid in ((job_c, ledger_c), (job_d, ledger_d)):
                auto_apply.advance_documents(session, prof, session.get(Job, jid), session.get(AutoApplication, lid))

        events: list[str] = []
        try_busy_during_auth: list[bool] = []
        merge_started = threading.Event()
        merge_done = threading.Event()
        merge_errors: list[BaseException] = []

        def run_concurrent_merge():
            try:
                with other_factory.begin() as ms:
                    try_busy_during_auth.append(reserve_vacancy_identity_writer(ms, wait=False))
                with other_factory.begin() as ms:
                    merge_started.set()
                    index_vacancy_identities(ms, [job_c, job_d])
                    events.append('merge_done')
            except BaseException as exc:  # noqa: BLE001
                merge_errors.append(exc)
            finally:
                merge_done.set()

        orig_insert_receipts = auto_apply._insert_send_receipts
        merge_thread_holder: list[threading.Thread] = []

        def hooked_insert_receipts(*args, **kwargs):
            orig_insert_receipts(*args, **kwargs)
            t = threading.Thread(target=run_concurrent_merge, daemon=True)
            merge_thread_holder.append(t)
            t.start()
            self.assertTrue(merge_started.wait(timeout=5.0))
            # While the authorising tx holds (85793011, 6), the blocking merge MUST wait!
            self.assertFalse(merge_done.wait(timeout=0.15))
            events.append('auth_committing')

        sent_cd = []
        with patch.dict(os.environ, smtp_env, clear=False), \
                patch.object(auto_apply, '_insert_send_receipts', side_effect=hooked_insert_receipts):
            self.assertEqual(
                auto_apply.execute_email_application(
                    ledger_c,
                    session_factory=self.factory,
                    smtp_send_fn=lambda _c, m: sent_cd.append(('c', m)),
                ),
                'sent',
            )
        self.assertEqual(len(merge_thread_holder), 1)
        merge_thread_holder[0].join(timeout=5.0)
        self.assertEqual(merge_errors, [])
        self.assertEqual(try_busy_during_auth, [False])
        self.assertEqual(events, ['auth_committing', 'merge_done'])

        # Duplicate job_d now sees job_c's merged vacancy group -> NOT sent!
        with patch.dict(os.environ, smtp_env, clear=False):
            self.assertEqual(
                auto_apply.execute_email_application(
                    ledger_d,
                    session_factory=self.factory,
                    smtp_send_fn=lambda _c, m: sent_cd.append(('d', m)),
                ),
                'skipped',
            )
        self.assertEqual(len(sent_cd), 1)
        self.assertEqual(sent_cd[0][0], 'c')
        with self.factory() as session:
            self.assertIn(
                session.get(AutoApplication, ledger_d).reason,
                ('already_tracked', 'already_sent_receipt'),
            )
            self.assertEqual(
                session.get(JobVacancyGroup, job_d).vacancy_group_id,
                session.get(JobVacancyGroup, job_c).vacancy_group_id,
            )
            self.assertIsNotNone(
                session.scalar(select(AutoApplySendReceipt).where(AutoApplySendReceipt.job_id == job_c))
            )


    # --- Round 22 regression tests ------------------------------------------------

    def _r22_live_ready_row(self, slug: str) -> tuple[int, int]:
        target = f'jobs@{slug}.example.org'
        job_id = self._add_job(
            company_name=f'{slug.title()} GmbH', title='Platform Engineer',
            url=f'https://{slug}.example.org/jobs/1', score=76,
            description=f'Please send your application to {target}.',
            application_email=target,
        )
        self._add_ready_docs(job_id, language='en')
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=[slug], channel='email', target=target,
                mode='live', state='ready', planned_score=76, settings_version=1,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id
        with self.factory.begin() as session:
            auto_apply.advance_documents(
                session, session.get(UserProfile, self.profile_id),
                session.get(Job, job_id), session.get(AutoApplication, ledger_id),
            )
        return job_id, ledger_id

    def test_r22_item1_live_gates_rechecked_immediately_before_data(self):
        from contextlib import contextmanager

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
        }
        base_factory = self.factory

        def switch_settings(**values):
            def apply(_ledger_id):
                with base_factory.begin() as s:
                    st = s.get(AutoApplySettings, 1)
                    for key, value in values.items():
                        setattr(st, key, value)
            return apply

        def switch_env_off(_ledger_id):
            os.environ['RADIUS_AUTO_APPLY_LIVE'] = '0'

        other_token = str(uuid.uuid4())

        def steal_claim(ledger_id):
            with base_factory.begin() as s:
                s.get(AutoApplication, ledger_id).claim_token = other_token

        cases = (
            ('master-off', switch_settings(enabled=False), 'deferred'),
            ('dry-run-mode', switch_settings(mode='dry_run'), 'deferred'),
            ('env-off', switch_env_off, 'deferred'),
            ('claim-lost', steal_claim, 'noop'),
            ('control', None, 'sent'),
        )
        for slug_suffix, switch, expected in cases:
            with self.subTest(case=slug_suffix):
                self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
                job_id, ledger_id = self._r22_live_ready_row(f'gate{slug_suffix.replace("-", "")}')
                tx_n = [0]
                receipts_at_switch = []
                data_called = []

                class SwitchAfterAuthFactory:
                    def __call__(self):
                        return base_factory()

                    @contextmanager
                    def begin(self):
                        tx_n[0] += 1
                        n = tx_n[0]
                        with base_factory.begin() as sess:
                            yield sess
                        if n == 2 and switch is not None:
                            # The authorising commit has happened (receipts exist); flip a gate before DATA.
                            with base_factory() as reader:
                                receipts_at_switch.append(reader.scalar(
                                    select(func.count()).select_from(AutoApplySendReceipt)
                                    .where(AutoApplySendReceipt.job_id == job_id)
                                ))
                            switch(ledger_id)

                class FakeSmtp:
                    def mail(self, _s): return (250, b'OK')
                    def rcpt(self, _r): return (250, b'OK')
                    def noop(self): return (250, b'OK')
                    def rset(self): return (250, b'OK')
                    def data(self, _raw):
                        data_called.append(True)
                        return (250, b'OK')
                    def quit(self): return (221, b'bye')
                    def close(self): pass

                with patch.dict(os.environ, env, clear=False):
                    outcome = auto_apply.execute_email_application(
                        ledger_id, session_factory=SwitchAfterAuthFactory(),
                        smtp_connect_fn=lambda _cfg: FakeSmtp(),
                    )
                self.assertEqual(outcome, expected)
                with self.factory() as session:
                    row = session.get(AutoApplication, ledger_id)
                    receipts = session.scalar(
                        select(func.count()).select_from(AutoApplySendReceipt)
                        .where(AutoApplySendReceipt.job_id == job_id)
                    )
                    if switch is None:
                        self.assertEqual(data_called, [True])
                        self.assertEqual(row.state, 'sent')
                        self.assertEqual(receipts, 1)
                        continue
                    self.assertEqual(receipts_at_switch, [1])
                    self.assertEqual(data_called, [])
                    self.assertEqual(receipts, 0)
                    if expected == 'deferred':
                        self.assertEqual(row.state, 'ready')
                        self.assertFalse(row.send_attempted)
                        self.assertIsNone(row.claim_token)
                        self.assertIsNone(row.sending_started_at)
                        self.assertEqual(int(row.attempts or 0), 0)
                        self.assertIsNotNone(row.next_attempt_at)
                    else:
                        # Someone else owns the row now: it is left alone.
                        self.assertEqual(str(row.claim_token), other_token)
                        with self.factory.begin() as cleanup:
                            cleanup.delete(cleanup.get(AutoApplication, ledger_id))

    def test_r22_item2_reminder_recipient_must_be_applicant_owned(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        job_id = self._add_job(
            company_name='OwnedRecipientCo', title='Operations Lead',
            url='https://ownedrecipient.example.org/apply/1', score=74,
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['ownedrecipientco'], channel='form',
                target='https://ownedrecipient.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=74,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        base_env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'alias@mail.example.org, other-alias@mail.example.org',
        }
        foreign = 'stranger@elsewhere.example.org'

        def override_session():
            with self.factory() as session:
                yield session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        # A valid but foreign recipient disables reminders (fixed log code, never the value).
        sent = []
        with patch.dict(os.environ, {**base_env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': foreign}, clear=False):
            with self.assertLogs(auto_apply.LOG, level='WARNING') as logs:
                self.assertEqual(
                    auto_apply.send_form_ready_notifications_once(
                        session_factory=self.factory, smtp_send_fn=lambda _c, m: sent.append(m),
                    ),
                    0,
                )
            self.assertEqual(sent, [])
            joined = '\n'.join(logs.output)
            self.assertIn('notify_to_not_owned', joined)
            self.assertNotIn(foreign, joined)
            resp = client.get('/api/v1/auto-apply')
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(
                resp.json()['notify'],
                {'configured': False, 'recipient_configured': True, 'recipient_owned': False},
            )
            self.assertNotIn(foreign, resp.text)
            with self.factory() as session:
                r = session.get(AutoApplication, ledger_id)
                self.assertIsNone(r.notified_at)
                self.assertEqual(int(r.notify_attempts or 0), 0)
                self.assertEqual(auto_apply.form_ready_notification_status(r), 'not_configured')

        # RADIUS_APPLY_FROM, any alias, or the profile's own email (case-insensitive) are owned.
        with self.factory() as session:
            for owned in ('RADIUS@mail.example.org', 'Other-Alias@Mail.Example.org', 'PERSONAL@example.org'):
                with self.subTest(owned=owned), \
                        patch.dict(os.environ, {**base_env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': owned}, clear=False):
                    self.assertEqual(auto_apply.owned_notify_to_address(session), owned)
                    self.assertEqual(
                        auto_apply.notify_status(session),
                        {'configured': True, 'recipient_configured': True, 'recipient_owned': True},
                    )
            # SMTP/IMAP login names are not owned recipients.
            with patch.dict(os.environ, {
                **base_env, 'RADIUS_APPLY_ADDRESS_ALIASES': '',
                'RADIUS_APPLY_SMTP_USER': 'login@mail.example.org', 'RADIUS_APPLY_SMTP_PASSWORD': 'pw',
                'RADIUS_AUTO_APPLY_NOTIFY_TO': 'login@mail.example.org',
            }, clear=False):
                self.assertIsNone(auto_apply.owned_notify_to_address(session))

        # The profile's own email (no alias) is enough to send the digest there.
        with patch.dict(os.environ, {
            **base_env, 'RADIUS_APPLY_ADDRESS_ALIASES': '', 'RADIUS_AUTO_APPLY_NOTIFY_TO': 'Personal@Example.org',
        }, clear=False):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=lambda _c, m: sent.append(m),
                ),
                1,
            )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['To'], 'Personal@Example.org')


    # --- Round 23 regression tests ------------------------------------------------

    def _r23_run_with_switch_after_auth(self, ledger_id: int, switch, *, env_extra=None):
        """Run a live send whose authorising commit is followed by ``switch`` before DATA."""
        from contextlib import contextmanager

        env = {
            'RADIUS_AUTO_APPLY_LIVE': '1',
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
            **(env_extra or {}),
        }
        base_factory = self.factory
        tx_n = [0]
        data_called: list[bool] = []

        class SwitchAfterAuthFactory:
            def __call__(self):
                return base_factory()

            @contextmanager
            def begin(self):
                tx_n[0] += 1
                n = tx_n[0]
                with base_factory.begin() as sess:
                    yield sess
                if n == 2 and switch is not None:
                    switch(ledger_id)

        class FakeSmtp:
            def mail(self, _s): return (250, b'OK')
            def rcpt(self, _r): return (250, b'OK')
            def noop(self): return (250, b'OK')
            def rset(self): return (250, b'OK')
            def data(self, _raw):
                data_called.append(True)
                return (250, b'OK')
            def quit(self): return (221, b'bye')
            def close(self): pass

        with patch.dict(os.environ, env, clear=False):
            outcome = auto_apply.execute_email_application(
                ledger_id, session_factory=SwitchAfterAuthFactory(),
                smtp_connect_fn=lambda _cfg: FakeSmtp(),
            )
        return outcome, data_called

    def test_r23_item1_2_pre_data_recheck_covers_channel_and_manual_blockers(self):
        base_factory = self.factory

        def journey_waiting(job_id):
            def apply(_ledger_id):
                with base_factory.begin() as s:
                    s.add(JobApplication(
                        profile_id=self.profile_id, job_id=job_id,
                        status='waiting_for_reply', auto_created=False,
                    ))
            return apply

        def channel_off(_job_id):
            def apply(_ledger_id):
                with base_factory.begin() as s:
                    s.get(AutoApplySettings, 1).channels = ['form']
            return apply

        def sheet_row(job_id):
            def apply(_ledger_id):
                with base_factory.begin() as s:
                    s.add(ExternalApplication(
                        row_key=f'r23-sheet-{job_id}', title='Platform Engineer',
                        title_key=normalize_title('Platform Engineer'), company='Sheet Co',
                        company_keys=['r23-unrelated-sheet-co'], status='applied',
                        link=None, normalized_url=None, url_key=None, matched_job_id=job_id,
                    ))
            return apply

        def company_block(slug):
            def factory(_job_id):
                other_job = self._add_job(
                    company_name=f'{slug.title()} GmbH', title='Data Engineer',
                    url=f'https://{slug}.example.org/jobs/2', score=None,
                )

                def apply(_ledger_id):
                    with base_factory.begin() as s:
                        s.add(JobApplication(
                            profile_id=self.profile_id, job_id=other_job,
                            status='interview', auto_created=False,
                        ))
                return apply
            return factory

        cases = (
            ('journey', journey_waiting, 'already_tracked'),
            ('channel', channel_off, 'channel_disabled'),
            ('sheet', sheet_row, 'in_sheet'),
            ('company', company_block('r23companyblk'), 'company_active_radius'),
            # Control: the row's own reservation and receipt never block it.
            ('control', None, None),
        )
        for name, make_switch, reason in cases:
            with self.subTest(case=name):
                self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
                slug = 'r23companyblk' if name == 'company' else f'r23pre{name}'
                job_id, ledger_id = self._r22_live_ready_row(slug)
                switch = make_switch(job_id) if make_switch is not None else None
                outcome, data_called = self._r23_run_with_switch_after_auth(ledger_id, switch)
                with self.factory() as session:
                    row = session.get(AutoApplication, ledger_id)
                    receipts = session.scalar(
                        select(func.count()).select_from(AutoApplySendReceipt)
                        .where(AutoApplySendReceipt.job_id == job_id)
                    )
                    if reason is None:
                        self.assertEqual(outcome, 'sent')
                        self.assertEqual(data_called, [True])
                        self.assertEqual(row.state, 'sent')
                        self.assertEqual(receipts, 1)
                        continue
                    self.assertEqual(outcome, 'deferred')
                    self.assertEqual(data_called, [])
                    self.assertEqual(receipts, 0)
                    self.assertEqual(row.state, 'ready')
                    self.assertFalse(row.send_attempted)
                    self.assertIsNone(row.claim_token)
                    self.assertIsNone(row.sending_started_at)
                    self.assertEqual(int(row.attempts or 0), 0)
                    self.assertIn(f'({reason})', row.log[-1]['text'])
                # Park the deferred row so it cannot block later cases' company or daily checks.
                with self.factory.begin() as cleanup:
                    cleanup.get(AutoApplication, ledger_id).state = 'skipped'

    def test_r23_item3_reminder_recipient_rechecked_before_data(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        job_id = self._add_job(
            company_name='RecheckReminderCo', title='Operations Lead',
            url='https://recheckreminder.example.org/apply/1', score=74,
        )
        with self.factory.begin() as session:
            row = AutoApplication(
                profile_id=self.profile_id, job_id=job_id, vacancy_key=f'job:{job_id}',
                company_keys=['recheckreminderco'], channel='form',
                target='https://recheckreminder.example.org/apply/1',
                mode='dry_run', state='needs_manual', reason='form_ready', planned_score=74,
            )
            session.add(row)
            session.flush()
            ledger_id = row.id

        from contextlib import contextmanager

        base_factory = self.factory
        env = {
            'RADIUS_APPLY_SMTP_HOST': 'smtp.example.org',
            'RADIUS_APPLY_SMTP_PORT': '587',
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': 'alias@mail.example.org',
        }

        def master_off():
            with base_factory.begin() as s:
                s.get(AutoApplySettings, 1).enabled = False

        def master_on():
            with base_factory.begin() as s:
                s.get(AutoApplySettings, 1).enabled = True

        def drop_alias():
            os.environ['RADIUS_APPLY_ADDRESS_ALIASES'] = ''

        def restore_alias():
            os.environ['RADIUS_APPLY_ADDRESS_ALIASES'] = 'alias@mail.example.org'

        def set_profile_email(value):
            def apply():
                with base_factory.begin() as s:
                    profile = s.get(UserProfile, self.profile_id)
                    prefs = dict(profile.preferences or {})
                    prefs['application_details'] = {**prefs.get('application_details', {}), 'email': value}
                    profile.preferences = prefs
            return apply

        cases = (
            ('master-off', 'alias@mail.example.org', master_off, master_on),
            ('alias-removed', 'alias@mail.example.org', drop_alias, restore_alias),
            ('profile-email-changed', 'personal@example.org',
             set_profile_email('changed@example.org'), set_profile_email('personal@example.org')),
        )
        for name, recipient, switch, restore in cases:
            with self.subTest(case=name):
                sent: list = []
                begin_n = [0]

                class SwitchAfterClaimFactory:
                    def __call__(self):
                        return base_factory()

                    @contextmanager
                    def begin(self):
                        begin_n[0] += 1
                        n = begin_n[0]
                        with base_factory.begin() as sess:
                            yield sess
                        if n == 1:
                            switch()

                with patch.dict(os.environ, {**env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': recipient}, clear=False):
                    with self.assertLogs(auto_apply.LOG, level='WARNING') as logs:
                        self.assertEqual(
                            auto_apply.send_form_ready_notifications_once(
                                session_factory=SwitchAfterClaimFactory(),
                                smtp_send_fn=lambda _c, m: sent.append(m),
                            ),
                            0,
                        )
                    self.assertIn('form_ready_notify_recipient_changed', '\n'.join(logs.output))
                    self.assertNotIn(recipient, '\n'.join(logs.output))
                    self.assertEqual(sent, [])
                    with self.factory() as session:
                        r = session.get(AutoApplication, ledger_id)
                        self.assertIsNone(r.notified_at)
                        self.assertIsNone(r.notify_claim_token)
                        self.assertIsNone(r.notify_claimed_at)
                        # A definite failure without backoff penalty.
                        self.assertEqual(int(r.notify_attempts or 0), 0)
                        self.assertIsNone(r.notify_next_attempt_at)
                        self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyNotifiedJob)), 0)
                        self.assertEqual(session.scalar(select(func.count()).select_from(AutoApplyNotification)), 0)
                    restore()
        # Once the configuration is valid again, the reminder is re-claimed and sent.
        sent_final: list = []
        with patch.dict(os.environ, {**env, 'RADIUS_AUTO_APPLY_NOTIFY_TO': 'alias@mail.example.org'}, clear=False):
            self.assertEqual(
                auto_apply.send_form_ready_notifications_once(
                    session_factory=self.factory, smtp_send_fn=lambda _c, m: sent_final.append(m),
                ),
                1,
            )
        self.assertEqual(len(sent_final), 1)

    def test_r23_item3_smtp_notification_skips_data_when_recheck_fails(self):
        events: list[str] = []

        class FakeSmtp:
            def __init__(self, *_a, **_k):
                self.sock = None
            def ehlo(self): events.append('ehlo')
            def starttls(self, context=None): events.append('starttls')
            def mail(self, _s):
                events.append('mail')
                return (250, b'OK')
            def rcpt(self, _r):
                events.append('rcpt')
                return (250, b'OK')
            def rset(self):
                events.append('rset')
                return (250, b'OK')
            def data(self, _raw):
                events.append('data')
                return (250, b'OK')
            def quit(self):
                events.append('quit')
                return (221, b'bye')
            def close(self): events.append('close')

        cfg = auto_apply.SmtpConfig(
            host='smtp.example.org', port=587, user=None, password=None,
            from_address='radius@mail.example.org',
        )
        message = auto_apply.build_form_ready_notification_email(
            from_address=cfg.from_address, to_address='alias@mail.example.org',
            items=[{'id': 1, 'job_id': 1, 'title': 'Role', 'company': 'Co', 'score': 70, 'apply_url': ''}],
            message_id='<radius-notify.r23@mail.example.org>',
        )
        with patch.object(smtplib, 'SMTP', FakeSmtp):
            with self.assertRaises(auto_apply._NotificationRecheckFailed):
                auto_apply._smtp_send_notification(
                    cfg, message, 'alias@mail.example.org', before_data_fn=lambda: False,
                )
        self.assertNotIn('data', events)
        self.assertIn('rset', events)
        self.assertTrue({'quit', 'close'} & set(events))


    # --- Round 24 regression tests ------------------------------------------------

    def _r24_commit_after_query(self, pattern: str, commit_fn):
        """Context manager: right after the first statement matching ``pattern`` runs on this engine,
        commit ``commit_fn`` from a separate connection (once)."""
        import re as _re
        from contextlib import contextmanager
        from sqlalchemy import event

        regex = _re.compile(pattern, _re.I)
        fired: list[str] = []

        def listener(_conn, _cursor, statement, _params, _context, _executemany):
            if fired or not regex.search(statement):
                return
            fired.append(statement)
            commit_fn()

        @contextmanager
        def ctx():
            event.listen(self.engine, 'after_cursor_execute', listener)
            try:
                yield fired
            finally:
                event.remove(self.engine, 'after_cursor_execute', listener)
        return ctx()

    def _r24_claimed_live_row(self, slug: str) -> tuple[int, int, str]:
        job_id, ledger_id = self._r22_live_ready_row(slug)
        token = str(uuid.uuid4())
        with self.factory.begin() as session:
            session.get(AutoApplication, ledger_id).claim_token = token
        return job_id, ledger_id, token

    def test_r24_item1_pre_data_recheck_reads_one_snapshot(self):
        base_factory = self.factory
        env = {'RADIUS_AUTO_APPLY_LIVE': '1'}

        def journey_and_channel_off(job_id):
            def commit():
                with base_factory.begin() as s:
                    s.get(AutoApplySettings, 1).channels = ['form']
                    s.add(JobApplication(
                        profile_id=self.profile_id, job_id=job_id,
                        status='waiting_for_reply', auto_created=False,
                    ))
            return commit

        def company_block_and_channel_off(slug):
            other_job = self._add_job(
                company_name=f'{slug.title()} GmbH', title='Data Engineer',
                url=f'https://{slug}.example.org/jobs/2', score=None,
            )

            def commit():
                with base_factory.begin() as s:
                    s.get(AutoApplySettings, 1).channels = ['form']
                    s.add(JobApplication(
                        profile_id=self.profile_id, job_id=other_job,
                        status='interview', auto_created=False,
                    ))
            return commit

        # sol's reproduction: commits injected during the job lookup and during the sheet lookup.
        cases = (
            ('job-lookup', r'\bFROM jobs\b', 'r24snapjob', journey_and_channel_off),
            ('sheet-lookup', r'\bFROM external_applications\b', 'r24snapsheet',
             lambda _job_id: company_block_and_channel_off('r24snapsheet')),
        )
        for name, pattern, slug, make_commit in cases:
            with self.subTest(case=name):
                self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
                job_id, ledger_id, token = self._r24_claimed_live_row(slug)
                with patch.dict(os.environ, env, clear=False):
                    with self._r24_commit_after_query(pattern, make_commit(job_id)) as fired:
                        first = auto_apply._email_send_block_reason_before_data(self.factory, ledger_id, token)
                    self.assertEqual(len(fired), 1)
                    # The commit landed after the snapshot: it is fully unseen (no partial blocker).
                    self.assertIsNone(first)
                    # A fresh snapshot sees all of it (the channel change is read first).
                    self.assertEqual(
                        auto_apply._email_send_block_reason_before_data(self.factory, ledger_id, token),
                        'channel_disabled',
                    )
                with self.factory.begin() as cleanup:
                    cleanup.get(AutoApplication, ledger_id).state = 'skipped'

    def test_r24_item1_pre_data_recheck_statement_timeout_aborts(self):
        import threading

        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        _job_id, ledger_id, token = self._r24_claimed_live_row('r24timeout')
        locker = self.engine.connect()
        trans = locker.begin()
        locker.execute(text('LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE'))
        # Release the lock eventually so a missing timeout fails the test instead of hanging it.
        release = threading.Timer(3.0, trans.rollback)
        release.start()
        try:
            with patch.object(auto_apply, 'PRE_DATA_RECHECK_STATEMENT_TIMEOUT_MS', 200), \
                    patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
                with self.assertLogs(auto_apply.LOG, level='WARNING') as logs:
                    reason = auto_apply._email_send_block_reason_before_data(self.factory, ledger_id, token)
        finally:
            release.join()
            locker.close()
        self.assertEqual(reason, 'recheck_timeout')
        self.assertIn('timed out', '\n'.join(logs.output))

    def test_r24_item1_pre_data_recheck_is_repeatable_read_read_only(self):
        seen: list = []
        self._enable_settings(enabled=True, mode='live', channels=['email', 'form'])
        _job_id, ledger_id, token = self._r24_claimed_live_row('r24isolation')
        real_role = auto_apply._role_blocker_reason

        def spy(session, *args, **kwargs):
            seen.append((
                session.scalar(text('SHOW transaction_isolation')),
                session.scalar(text('SHOW transaction_read_only')),
                session.scalar(text('SHOW statement_timeout')),
            ))
            return real_role(session, *args, **kwargs)

        with patch.object(auto_apply, '_role_blocker_reason', spy), \
                patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'}, clear=False):
            self.assertIsNone(auto_apply._email_send_block_reason_before_data(self.factory, ledger_id, token))
        self.assertEqual(seen, [('repeatable read', 'on', '5s')])

    def test_r24_item2_reminder_recheck_reads_one_snapshot(self):
        self._enable_settings(enabled=True, mode='dry_run', channels=['form'])
        base_factory = self.factory

        def master_off_and_profile_email_changed():
            with base_factory.begin() as s:
                s.get(AutoApplySettings, 1).enabled = False
                profile = s.get(UserProfile, self.profile_id)
                prefs = dict(profile.preferences or {})
                prefs['application_details'] = {**prefs.get('application_details', {}), 'email': 'changed@example.org'}
                profile.preferences = prefs

        env = {
            'RADIUS_APPLY_FROM': 'radius@mail.example.org',
            'RADIUS_APPLY_ADDRESS_ALIASES': '',
            'RADIUS_AUTO_APPLY_NOTIFY_TO': 'personal@example.org',
        }
        with patch.dict(os.environ, env, clear=False):
            with self._r24_commit_after_query(
                r'\bFROM auto_apply_settings\b', master_off_and_profile_email_changed,
            ) as fired:
                first = auto_apply._notification_allowed_before_data(self.factory, 'personal@example.org')
            self.assertEqual(len(fired), 1)
            # Master switch and profile email come from one snapshot: the commit is fully unseen.
            self.assertTrue(first)
            self.assertFalse(auto_apply._notification_allowed_before_data(self.factory, 'personal@example.org'))


if __name__ == '__main__':
    unittest.main()
