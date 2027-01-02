from __future__ import annotations

from datetime import date, timedelta
import email
from email import policy
import os
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from hiring_scraper.app import apply_session, apply_sessions, auto_apply, auto_apply_browser, contact_discovery
from hiring_scraper.app.models import AutoApplication, Company, Job, JobLocation, ProfileAttachment, UserProfile
from tests.test_auto_apply import (
    APPLY_FROM, AutoApplyPostgresTestCase, FakeSmtp, LIVE_ENV, POSTING_BODY, SMTP_ENV, _letter_doc,
)

PDF = b'%PDF-1.4\n%%EOF\n'


def _job(description: str, *, url: str = 'https://karriere.orbit-werke.de/jobs/1', **metadata) -> Job:
    return Job(
        id=7, title='Produktmanager', url=url, description=description,
        raw_metadata={'company_name': 'Orbit Werke GmbH', **metadata},
    )


def _profile(**preferences) -> UserProfile:
    return UserProfile(id=1, name='Ada Example', preferences={'application_details': {
        'first_name': 'Ada', 'last_name': 'Example', 'preferences': preferences,
    }})


def _letter(salutation: str = 'Sehr geehrte Damen und Herren,', **changes) -> dict:
    return {**_letter_doc('de'), 'salutation': {'id': 'salutation', 'text': salutation}, **changes}


class RecipientVerificationTests(unittest.TestCase):
    def test_addresses_without_application_intent_are_only_suggested(self):
        for description, address in (
            ('Pressekontakt: presse@orbit-werke.de', 'presse@orbit-werke.de'),
            ('Technical issues? support@greenhouse.io', 'support@greenhouse.io'),
            ('Anzeige erstellt von jobs@agentur-nord.de', 'jobs@agentur-nord.de'),
            ('Fachliche Fragen beantwortet m.wagner@orbit-werke.de', 'm.wagner@orbit-werke.de'),
        ):
            with self.subTest(address=address):
                job = _job(description)
                self.assertIsNone(auto_apply.fallback_application_email(job))
                self.assertEqual(auto_apply.suggest_application_email(job), address)

    def test_application_addresses_stay_available_for_unattended_sending(self):
        for description, address in (
            ('Bewerbungen bitte an m.wagner@orbit-werke.de senden.', 'm.wagner@orbit-werke.de'),
            ('Kontakt: karriere@orbit-werke.de', 'karriere@orbit-werke.de'),
            ('Presse: presse@orbit-werke.de. Kontakt: jobs@orbit-werke.de', 'jobs@orbit-werke.de'),
        ):
            with self.subTest(address=address):
                self.assertEqual(auto_apply.fallback_application_email(_job(description)), address)

    def test_scraped_metadata_address_needs_the_same_evidence(self):
        self.assertIsNone(auto_apply.fallback_application_email(_job('', application_email='presse@orbit-werke.de')))
        self.assertEqual(
            auto_apply.fallback_application_email(_job('', application_email='bewerbung@orbit-werke.de')),
            'bewerbung@orbit-werke.de',
        )

    def test_portal_only_postings_are_never_emailed_unattended(self):
        job = _job('Bewerben Sie sich ausschließlich online über unser Karriereportal. Kontakt: hr@orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(job))
        self.assertEqual(auto_apply.suggest_application_email(job), 'hr@orbit-werke.de')

    def test_job_board_host_does_not_count_as_employer_domain(self):
        hosted = _job('Kontakt: jobs@greenhouse.io', url='https://boards.greenhouse.io/orbit/jobs/1')
        self.assertIsNone(auto_apply.fallback_application_email(hosted))
        self.assertFalse(auto_apply.employer_identity(hosted).owns('jobs@greenhouse.io'))
        self.assertTrue(auto_apply.employer_identity(hosted).owns('jobs@orbit-werke.de'))


class EmailProhibitionTests(unittest.TestCase):
    def test_a_general_email_ban_wins_over_a_listed_application_address(self):
        for ban in (
            'Applications sent by e-mail or post cannot be considered.',
            'We do not accept applications by post or email.',
            'Bewerbungen per E-Mail oder Post können nicht berücksichtigt werden.',
            'Bewerbungen, die per E-Mail eingehen, werden nicht berücksichtigt.',
            'Wir akzeptieren keine Bewerbungen per E-Mail.',
            'Bitte bewerben Sie sich nicht per E-Mail.',
        ):
            with self.subTest(ban=ban):
                job = _job(f'Bewerbungen bitte an jobs@orbit-werke.de senden. {ban}')
                self.assertEqual(auto_apply.application_emails(job), [])
                self.assertIsNone(auto_apply.fallback_application_email(
                    job, browser_texts=['Send your application to hr@orbit-werke.de']))
                self.assertIsNone(auto_apply.suggest_application_email(job))
                resolved = auto_apply._resolve_channel_for_allowed(job, {'email', 'form'}, True)
                self.assertEqual((resolved.channel, resolved.target), ('form', job.url))
                self.assertFalse(auto_apply.extract_posting_requirements(job.description).email_allowed)

    def test_email_stays_allowed_when_only_something_else_is_ruled_out(self):
        for note in (
            'Fragen per E-Mail beantworten wir gerne.',
            'Bewerbungen per Post können nicht berücksichtigt werden.',
            'Keine Bewerbungen per Post, sondern per E-Mail.',
            'Bitte bewerben Sie sich per E-Mail, da Bewerbungen per Post nicht bearbeitet werden.',
            'Applications sent by email after the deadline will not be considered.',
            'Please do not send original documents with your application.',
        ):
            with self.subTest(note=note):
                job = _job(f'Bewerbungen bitte an jobs@orbit-werke.de senden. {note}')
                self.assertEqual(auto_apply.application_emails(job), ['jobs@orbit-werke.de'])
                self.assertEqual(auto_apply.fallback_application_email(job), 'jobs@orbit-werke.de')
                self.assertTrue(auto_apply.extract_posting_requirements(job.description).email_allowed)


class PostingReadinessTests(unittest.TestCase):
    def _posting(self, place: str | None = 'Berlin', *, code: str | None = None, coordinates=(None, None),
                 description: str = POSTING_BODY['en'], employer: str | None = None, **values) -> Job:
        job = _job(description)
        job.location_text = place
        if place:
            job.locations = [JobLocation(label=place, country_code=code, latitude=coordinates[0], longitude=coordinates[1])]
        if employer:
            job.employer_company = Company(name='Orbit', country_code=employer)
        for key, value in values.items():
            setattr(job, key, value)
        return job

    def test_expired_postings_are_rejected_and_open_ones_are_not(self):
        for text in ('This vacancy has now expired.', 'Diese Stelle ist leider nicht mehr verfügbar.'):
            with self.subTest(text=text):
                job = self._posting(description=f'{text}\n{POSTING_BODY["en"]}')
                self.assertEqual(auto_apply.posting_readiness(job), ('reject', 'posting_unavailable'))
        job = self._posting(description=f'We accept applications until the position is filled.\n{POSTING_BODY["en"]}')
        self.assertEqual(auto_apply.posting_readiness(job), ('ready', None))

    def test_confirmed_foreign_workplaces_are_held_for_review(self):
        for job in (
            self._posting('Milano', code='IT', coordinates=(45.46, 9.19)),
            self._posting('Milan, Italy'),
            self._posting('New York, NY, USA'),
            self._posting('Amsterdam, Netherlands'),
            self._posting('Salzburg', code='AT', coordinates=(47.8, 13.04), employer='AT'),
            self._posting('Remote', is_remote=True, raw_metadata={'remote_country_codes': ['US']}),
        ):
            with self.subTest(place=job.location_text):
                self.assertEqual(auto_apply.posting_readiness(job), ('review', auto_apply.POSTING_ABROAD))

    def test_german_towns_and_unknown_places_are_not_treated_as_foreign(self):
        for job in (
            self._posting('Gilching'),
            self._posting('Gilching', code='IN', coordinates=(20.0, 77.0)),
            self._posting('Lorch', code='AT', coordinates=(48.2, 14.4)),
            self._posting('Lorch', coordinates=(48.2, 14.4)),
            self._posting('Salzhausen', code='US', coordinates=(40.0, -80.0)),
            self._posting('Amsterdam, Netherlands; Berlin'),
            self._posting(None),
        ):
            with self.subTest(place=job.location_text):
                self.assertEqual(auto_apply.posting_readiness(job), ('ready', None))

    def test_authorised_country_widens_but_never_narrows_the_search_country(self):
        italian = self._posting('Milan, Italy')
        self.assertEqual(auto_apply.posting_readiness(italian, authorized_country='Italy'), ('ready', None))
        self.assertEqual(auto_apply.posting_readiness(self._posting('Berlin'), authorized_country='Italy'), ('ready', None))

    def test_length_limit_counts_visible_text_only(self):
        limit = auto_apply.MIN_POSTING_CHARS
        self.assertEqual(auto_apply.posting_readiness(self._posting(description='x' * limit)), ('ready', None))
        for description in ('x' * (limit - 1), f'<div class="{"x" * limit}">Kurz</div>', '', None):
            with self.subTest(length=len(description or '')):
                self.assertEqual(auto_apply.posting_readiness(self._posting(description=description)),
                                 ('review', auto_apply.POSTING_TOO_SHORT))


class ContactRankingTests(unittest.TestCase):
    def test_english_name_needs_a_contact_cue(self):
        for description in ('Founded by Sarah Jenkins', 'Founded by Sarah Jenkins in 2010. Questions? Email jobs@orbit.com'):
            with self.subTest(description=description):
                self.assertEqual(
                    contact_discovery.discover_salutation(
                        description, company='Orbit', proposed_name='Sarah Jenkins', language='en'),
                    'Dear Orbit Hiring Team,',
                )
        self.assertEqual(
            contact_discovery.discover_salutation(
                'Questions? Contact Sarah Jenkins.', company='Orbit', proposed_name='Sarah Jenkins', language='en'),
            'Dear Sarah Jenkins,',
        )

    def test_application_contact_outranks_technical_contact(self):
        posting = 'Fachliche Fragen: Frau Schmidt\nBewerbung an Herrn Klein, peter.klein@orbit-werke.de'
        for proposed in ('', 'Schmidt'):
            with self.subTest(proposed=proposed):
                self.assertEqual(
                    contact_discovery.discover_salutation(posting, proposed_name=proposed), 'Sehr geehrter Herr Klein,')
        self.assertEqual(contact_discovery.discover_salutation('Fachliche Fragen: Frau Schmidt'), 'Sehr geehrte Frau Schmidt,')

    def test_owner_of_the_recipient_mailbox_is_greeted(self):
        posting = 'Ansprechpartnerin: Anna Schmidt\nKontakt: Herr Peter Klein'
        self.assertEqual(contact_discovery.discover_salutation(posting), 'Sehr geehrte Frau Schmidt,')
        self.assertEqual(
            contact_discovery.discover_salutation(posting, recipient_email='peter.klein@orbit-werke.de'),
            'Sehr geehrter Herr Klein,',
        )

    def test_unmatched_proposed_name_keeps_the_real_contact(self):
        contact = contact_discovery.resolve_contact_person(
            '', proposed_name='Kim Hale', raw_metadata={'contact_name': 'Frau Lena Vogt'})
        self.assertEqual((contact.name, contact.gender), ('Lena Vogt', 'female'))
        self.assertIsNone(contact_discovery.resolve_contact_person('Wir suchen dich.', proposed_name='Kim Hale'))

    def test_german_founder_mention_is_not_a_contact(self):
        self.assertIsNone(contact_discovery.resolve_contact_person(
            'Gegründet von Sarah Jenkins. Bewerbung an jobs@orbit-werke.de', proposed_name='Sarah Jenkins'))
        card = 'Geschäftsführung: Max Orbit\nAnna Müller\nPersonal\nanna.mueller@orbit-werke.de'
        self.assertEqual(contact_discovery.resolve_contact_person(card, proposed_name='Anna Müller').name, 'Anna Müller')


class SalutationConsistencyTests(unittest.TestCase):
    def test_personal_mailbox_must_match_the_person_greeted(self):
        for recipient, salutation in (
            ('peter.klein@orbit-werke.de', 'Sehr geehrte Frau Schmidt,'),
            ('p.klein@orbit-werke.de', 'Dear Sarah Jenkins,'),
            ('anna.klein@klein-orbit.de', 'Sehr geehrte Frau Schmidt,'),
        ):
            with self.subTest(recipient=recipient):
                self.assertEqual(
                    auto_apply.check_recipient_salutation_consistency(recipient, salutation),
                    'salutation_recipient_mismatch',
                )

    def test_shared_mailboxes_teams_and_spelling_variants_are_accepted(self):
        for recipient, salutation in (
            ('karriere@orbit-werke.de', 'Sehr geehrte Frau Schmidt,'),
            ('hr.berlin@orbit-werke.de', 'Sehr geehrte Frau Schmidt,'),
            ('orbit.werke@orbit-werke.de', 'Sehr geehrte Frau Schmidt,'),
            ('peter.klein@orbit-werke.de', 'Sehr geehrter Herr Klein,'),
            ('peter.klein@orbit-werke.de', 'Sehr geehrte Damen und Herren,'),
            ('peter.klein@orbit-werke.de', 'Liebes Orbit-Team,'),
            ('anna.mueller@orbit-werke.de', 'Sehr geehrte Frau Dr. Müller,'),
            ('mueller.anna@orbit-werke.de', 'Sehr geehrte Frau Müller,'),
            ('a.mueller-lenz@orbit-werke.de', 'Sehr geehrte Frau Müller-Lenz,'),
        ):
            with self.subTest(recipient=recipient, salutation=salutation):
                self.assertIsNone(auto_apply.check_recipient_salutation_consistency(recipient, salutation))

    def test_surname_mailbox_named_in_the_posting_is_checked(self):
        posting = 'Bewerbung an Herrn Klein, klein@orbit-werke.de'
        self.assertEqual(
            auto_apply.check_recipient_salutation_consistency(
                'klein@orbit-werke.de', 'Sehr geehrte Frau Schmidt,', job_description=posting),
            'salutation_recipient_mismatch',
        )
        self.assertIsNone(auto_apply.check_recipient_salutation_consistency('klein@orbit-werke.de', 'Sehr geehrte Frau Schmidt,'))

    def test_built_email_greets_the_company_or_metadata_contact(self):
        def build(**extra) -> str:
            return auto_apply.build_application_email(
                from_address=APPLY_FROM, to_address='karriere@orbit-werke.de', job_title='Produktmanager',
                language='de', letter_body=None, applicant_name='Ada Example',
                files={'cv': ('Lebenslauf.pdf', PDF)}, message_id='<trust@fictional-mailbox.invalid>',
                company_name='Orbit GmbH', **extra,
            ).get_body().get_content()

        self.assertTrue(build().startswith('Liebes Orbit-Team,'))
        self.assertTrue(build(raw_metadata={'contact_name': 'Frau Lena Vogt'}).startswith('Sehr geehrte Frau Vogt,'))


class PostingRequirementsTests(unittest.TestCase):
    def test_salary_and_start_date_asks(self):
        for posting, salary, start in (
            ('Bitte nennen Sie Ihr Wunschgehalt.', True, False),
            ('Bewerbung mit Gehaltserwartung und Startdatum an uns.', True, True),
            ('Bitte teilen Sie uns Ihr Eintrittsdatum mit.', False, True),
            ('Bitte senden Sie uns:\n- Lebenslauf\n- Gehaltsvorstellung\n- Eintrittstermin', True, True),
            ('<ul><li>Lebenslauf</li><li>Startdatum</li></ul>', False, True),
            ('Please include your salary expectations and notice period.', True, True),
        ):
            with self.subTest(posting=posting):
                found = auto_apply.extract_posting_requirements(posting)
                self.assertEqual((found.asks_salary, found.asks_start_date), (salary, start))

    def test_employer_statements_are_not_asks(self):
        for posting in (
            'Wir bieten ein attraktives Gehalt und die Verfügbarkeit unserer Kantine.',
            'Verfügbarkeit unserer Kantine',
            'Startdatum: ab sofort',
            'Eintrittsdatum: 01.03.2027',
            'Startdatum\nab sofort\nVollzeit',
            'Wir suchen zum frühestmöglichen Zeitpunkt Verstärkung.',
            'Sie sichern die Verfügbarkeit der Systeme.',
            'Eine Gehaltsvorstellung ist nicht erforderlich.',
            'Expected salary: €55,000 to €65,000',
        ):
            with self.subTest(posting=posting):
                found = auto_apply.extract_posting_requirements(posting)
                self.assertEqual((found.asks_salary, found.asks_start_date), (False, False))

    def test_reference_codes(self):
        for posting, code in (
            ('Referenz: ABC-123', 'ABC-123'),
            ('Referenzcode 2026/77', '2026/77'),
            ('Kennziffer: FB 12/2026', 'FB 12/2026'),
            ('Kennziffer 4711. Job-ID: 9988', '4711'),
            ('Referenz: ABC-123 oder Referenz: ABC-124', None),
            ('Unsere Referenzen: 30 Kunden', None),
        ):
            with self.subTest(posting=posting):
                self.assertEqual(auto_apply.extract_posting_requirements(posting).reference_code, code)

    def test_attachment_and_format_requests(self):
        found = auto_apply.extract_posting_requirements(
            'Bitte senden Sie Arbeitszeugnisse und Arbeitsproben in einer PDF-Datei. '
            'Bitte geben Sie Ihren gewünschten Stundenumfang an.')
        self.assertEqual(found.requested_attachments, ('work_reference', 'portfolio'))
        self.assertTrue(found.single_pdf_only)
        self.assertTrue(found.asks_weekly_hours)
        plain = auto_apply.extract_posting_requirements('Du prüfst Zertifikate und pflegst das Portfolio.')
        self.assertEqual(plain, auto_apply.PostingApplicationRequirements())


class RequestedItemsTests(unittest.TestCase):
    ASK = 'Bitte nennen Sie Ihre Gehaltsvorstellung und Ihren Eintrittstermin.'

    def _issues(self, profile: UserProfile, posting: str, letter: dict | None = None) -> list[str]:
        return auto_apply.application_email_issues(
            profile, _job(posting), recipient_email='karriere@orbit-werke.de', language='de',
            letter_body=letter or _letter(),
        )

    def _body(self, profile: UserProfile, posting: str, letter: dict | None = None) -> str:
        return auto_apply.job_email_content(
            profile, _job(posting), recipient_email='karriere@orbit-werke.de', language='de',
            letter_body=letter or _letter(),
        )[1]

    def test_saved_facts_are_stated_when_the_posting_asks(self):
        start = date.today() + timedelta(days=60)
        profile = _profile(salary_amount='52000', salary_currency='EUR', salary_period='year', available_from=start.isoformat())
        body = self._body(profile, self.ASK)
        self.assertIn('Meine Gehaltsvorstellung liegt bei 52.000 EUR pro Jahr.', body)
        self.assertIn(f'Mein frühestmöglicher Eintrittstermin ist der {start:%d.%m.%Y}.', body)
        self.assertEqual(self._issues(profile, self.ASK), [])
        self.assertNotIn('52.000', self._body(profile, 'Wir bieten ein attraktives Gehalt.'))

    def test_missing_facts_hold_the_email_only_when_asked(self):
        self.assertEqual(
            self._issues(_profile(), self.ASK), ['missing_requested_salary', 'missing_requested_start_date'])
        self.assertEqual(self._issues(_profile(notice_period='3 Monate'), self.ASK), ['missing_requested_salary'])
        self.assertEqual(self._issues(_profile(), 'Startdatum: ab sofort. Wir bieten ein attraktives Gehalt.'), [])

    def test_an_answer_in_the_letter_is_enough_but_a_promise_is_not(self):
        answered = _letter(paragraphs=[{'id': 'p1', 'text': (
            'Meine Gehaltsvorstellung liegt bei 60.000 EUR. Ich kann ab dem 01.03.2027 beginnen.')}])
        self.assertEqual(self._issues(_profile(), self.ASK, answered), [])
        self.assertNotIn('48.000', self._body(_profile(salary_amount='48000'), self.ASK, answered))
        promised = _letter(paragraphs=[{'id': 'p1', 'text': 'Meine Gehaltsvorstellung nenne ich gerne im Gespräch.'}])
        self.assertIn('missing_requested_salary', self._issues(_profile(notice_period='3 Monate'), self.ASK, promised))

    def test_requested_reference_must_be_quoted(self):
        self.assertEqual(
            self._issues(_profile(), 'Bitte geben Sie die Kennziffer an. Kennziffer: A-10 und Kennziffer: A-11'),
            ['missing_posting_reference'],
        )
        self.assertEqual(self._issues(_profile(), 'Bitte geben Sie die Kennziffer 4711 im Betreff an.'), [])
        self.assertEqual(self._issues(_profile(), 'Kennziffer: A-10 und Kennziffer: A-11'), [])
        chosen = _letter(subject={'id': 'subject', 'text': 'Bewerbung als Produktmanager (Kennziffer A-10)'})
        self.assertEqual(
            self._issues(_profile(), 'Bitte geben Sie die Kennziffer an. Kennziffer: A-10 und Kennziffer: A-11', chosen), [])


class PostingContextTests(unittest.TestCase):
    def test_long_posting_keeps_application_instructions_and_flags(self):
        closing = 'Bewerbung mit Gehaltsvorstellung an Frau Lena Vogt. Referenz: ABC-123'
        context = apply_sessions._context(
            _profile(), _job('Einleitung. ' + 'Aufgaben und Profil. ' * 400 + closing), '', language='de')['job']
        self.assertTrue(context['description'].startswith('Einleitung.'))
        self.assertTrue(context['description'].endswith(closing))
        self.assertLessEqual(len(context['description']), apply_sessions.MAX_CONTEXT_DESCRIPTION)
        self.assertEqual(
            (context['reference_code'], context['asks_salary'], context['asks_start_date'], context['contact_person']),
            ('ABC-123', True, False, 'Lena Vogt'),
        )

    def test_posting_within_the_budget_is_unchanged(self):
        text = 'x' * apply_sessions.MAX_CONTEXT_DESCRIPTION
        self.assertEqual(apply_sessions._context(_profile(), _job(text), '', language='de')['job']['description'], text)


class PreSubmitGuardTests(unittest.TestCase):
    def setUp(self):
        self.session = auto_apply_browser.AutonomousApplySession(
            authorise=lambda: None, profile_id=1, job_id=2, url='https://orbit-werke.de/apply', title='PM', context={},
            files={'cv': ('Lebenslauf.pdf', PDF), 'cover_letter': ('Anschreiben.pdf', PDF)}, autostart=False,
        )
        self.addCleanup(shutil.rmtree, self.session._folder, ignore_errors=True)

    def _refused(self, fields: list[dict]) -> str:
        with self.assertRaises(apply_session.ToolRefused) as caught:
            self.session._check_documents_attached(fields)
        return str(caught.exception)

    def test_cv_must_reach_the_form(self):
        upload = {'kind': 'file', 'label': 'Datei', 'files': []}
        self.assertIn('Upload the CV', self._refused([upload]))
        self.assertIn('No CV was uploaded', self._refused([]))
        self.assertIn('Upload the CV', self._refused([{**upload, 'files': ['Anschreiben.pdf']}]))
        self.session._check_documents_attached([{**upload, 'files': ['Lebenslauf.pdf']}])

    def test_cv_from_an_earlier_step_is_enough(self):
        self.session._uploaded_documents.add('cv')
        self.session._check_documents_attached([])
        self.session._check_documents_attached([{'kind': 'file', 'label': 'Foto', 'files': []}])

    def test_visible_cover_letter_upload_must_not_be_empty(self):
        self.session._uploaded_documents.add('cv')
        letter = {'kind': 'file', 'label': 'Anschreiben', 'files': []}
        self.assertIn('cover letter field "Anschreiben"', self._refused([letter]))
        self.session._check_documents_attached([{**letter, 'files': ['Anschreiben.pdf']}])
        self.session._check_documents_attached([{**letter, 'label': 'Lebenslauf und Anschreiben'}])
        self.session._uploaded_documents.add('cover_letter')
        self.session._check_documents_attached([letter])
        del self.session.files['cover_letter']
        self.session._uploaded_documents.discard('cover_letter')
        self.session._check_documents_attached([letter])

    def test_empty_required_fields_include_read_only_dates(self):
        readonly = {'kind': 'text', 'label': 'Eintrittsdatum', 'required': True, 'readonly': True, 'value': ''}
        self.assertEqual(auto_apply_browser._empty_required_fields([readonly]), ['Eintrittsdatum'])
        self.assertEqual(auto_apply_browser._empty_required_fields([
            {**readonly, 'value': '01.03.2027'},
            {**readonly, 'disabled': True},
            {**readonly, 'required': False},
            {'kind': 'radio', 'name': 'salutation', 'label': 'Frau', 'required': True, 'checked': True},
            {'kind': 'radio', 'name': 'salutation', 'label': 'Herr', 'required': True, 'checked': False},
        ]), [])

    def test_audit_lists_answers_without_secrets(self):
        self.session._passwords.add('fixture-account-value')
        self.session.record_filled_field('f1', 'Gehaltsvorstellung', '52000')
        self.session.record_filled_field('f2', 'IBAN', 'DE00 0000')
        self.session.record_filled_field('f3', 'Login', 'fixture-account-value')
        self.session.record_filled_field('f4', 'Motivation', 'x' * 900)
        self.session._uploaded_documents.add('cv')
        audit = auto_apply._sanitize_form_audit(self.session.audit_summary())
        values = {entry['label']: entry['value'] for entry in audit['filled_fields']}
        self.assertEqual(values['Gehaltsvorstellung'], '52000')
        self.assertEqual((values['IBAN'], values['Login']), ('[redacted]', '[redacted]'))
        self.assertEqual(len(values['Motivation']), 300)
        self.assertEqual(audit['uploaded_documents'], ['cv'])
        self.assertEqual(auto_apply._sanitize_form_audit({})['filled_fields'], [])


class EmailAttachmentLimitTests(unittest.TestCase):
    def test_only_documents_beyond_the_limit_are_skipped(self):
        half = auto_apply.MAX_EMAIL_EXTRA_ATTACHMENT_BYTES // 2
        rows = [ProfileAttachment(id=index, filename=f'{index}.pdf', size_bytes=size, include_by_default=True)
                for index, size in enumerate((half, half, 1), start=1)]
        profile = SimpleNamespace(attachments=rows)
        self.assertEqual(auto_apply.oversized_default_attachments(profile), ['3.pdf'])
        rows[2].include_by_default = False
        self.assertEqual(auto_apply.oversized_default_attachments(profile), [])


class LivePassRegressionTests(unittest.TestCase):
    def test_generated_account_password_fits_strict_ats_limits(self):
        for _ in range(10):
            pw = auto_apply_browser._generate_account_password()
            self.assertEqual(len(pw), 16)
            self.assertTrue(any(c.isupper() for c in pw))
            self.assertTrue(any(c.islower() for c in pw))
            self.assertTrue(any(c.isdigit() for c in pw))
            self.assertTrue(any(c in '!@#$%' for c in pw))

    def test_confirmation_regex_matches_versendet_and_rejects_unrelated_text(self):
        self.assertIsNotNone(auto_apply_browser._CONFIRMATION.search('Ihre Bewerbung wurde erfolgreich versendet!'))
        self.assertIsNone(auto_apply_browser._CONFIRMATION.search('Bitte prüfen Sie Ihre Angaben vor dem Absenden.'))

    def test_starred_required_label_blocks_when_empty_and_passes_when_filled(self):
        starred = {'kind': 'text', 'label': 'Welche Kündigungsfrist hast du? *', 'required': False, 'value': ''}
        optional = {'kind': 'text', 'label': 'Website (optional)', 'required': False, 'value': ''}
        self.assertEqual(auto_apply_browser._empty_required_fields([starred, optional]), ['Welche Kündigungsfrist hast du? *'])
        self.assertEqual(auto_apply_browser._empty_required_fields([{**starred, 'value': '4 Wochen'}, optional]), [])

    def test_captcha_detection_and_blocker_classification(self):
        self.assertTrue(apply_session.is_captcha_text('Anti-Roboter-Verifizierung'))
        self.assertTrue(apply_session.is_captcha_text('JOIN Sicherheitsprüfung'))
        self.assertTrue(apply_session.is_captcha_text('Bestätigen Sie, dass Sie ein Mensch sind'))
        self.assertTrue(apply_session.is_captcha_text('', frame_url='https://api.friendlycaptcha.eu/v1/widget'))
        self.assertFalse(apply_session.is_captcha_text('Bewerbung absenden'))

        cloudflare_row = SimpleNamespace(
            state='needs_manual',
            send_attempted=True,
            reason='Complete the Cloudflare "Verify you are human" check on https://example.jobs.personio.com/apply',
        )
        normal_website_row = SimpleNamespace(
            state='needs_manual',
            send_attempted=True,
            reason='Notice period is missing from profile.',
        )
        self.assertEqual(auto_apply._row_blocker_python(cloudflare_row), 'captcha')
        self.assertEqual(auto_apply._row_blocker_python(normal_website_row), 'website')

    def test_obfuscated_at_symbol_email_is_decoded_for_explicit_application_intent(self):
        with_intent = _job(
            'Bitte senden Sie Ihre Bewerbung per E-Mail an personal[@]orbit-werke.de.',
        )
        self.assertEqual(auto_apply.fallback_application_email(with_intent), 'personal@orbit-werke.de')
        no_intent = _job('Presseanfragen an presse[@]orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(no_intent))


class TrustedSendingTests(AutoApplyPostgresTestCase):
    def _prepare(self, slug: str, description: str, *, letter: dict | None = None, company: str = 'Solstice GmbH',
                 full_posting: bool = True, **settings) -> int:
        job_id = self._add_job(slug, company=company, description=description, full_posting=full_posting)
        with patch('tests.test_auto_apply._letter_doc', return_value=letter or _letter()):
            self._add_ready_docs(job_id)
        self._settings(enabled=True, mode='live', **settings)
        with patch.dict(os.environ, LIVE_ENV):
            self._plan_and_prepare()
        return job_id

    def _send(self, smtp: FakeSmtp) -> str | None:
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}):
            return auto_apply.send_next_ready_once(session_factory=self.factory, smtp_connect=smtp)

    def _run_form(self, smtp: FakeSmtp, **result) -> str | None:
        outcome = {'submitted': False, 'attempted': False, 'reason': 'No usable form.',
                   'form_outcome': {'kind': 'form_unavailable', 'submit_clicked': False}, **result}
        with patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.auto_apply_browser.run_application', return_value=outcome):
            return self._send(smtp)

    def _add_attachment(self, filename: str, *, size: int | None = None) -> int:
        with self.factory.begin() as session:
            row = ProfileAttachment(
                profile_id=self.profile_id, category='certificate', label=filename, filename=filename,
                size_bytes=size if size is not None else len(PDF), data=PDF, include_by_default=True,
            )
            session.add(row)
            session.flush()
            return row.id

    def _detail(self, row: AutoApplication) -> dict:
        with self.factory() as session:
            return auto_apply.auto_application_detail_json(session, session.get(AutoApplication, row.id))

    def test_form_fallback_ignores_press_address_and_assistant_wording(self):
        job_id = self._prepare('press', 'Wir suchen dich. Presse: presse@solstice-werke.de', form_automation=True)
        smtp = FakeSmtp()
        outcome = self._run_form(
            smtp, reason='Bitte Bewerbung an karriere@solstice-werke.de senden.',
            audit={'actions': [{'kind': 'agent', 'text': 'Send your application to hr@solstice-werke.de'}]},
        )
        row = self._rows(job_id)[0]
        self.assertEqual((outcome, row.state, row.channel, smtp.messages), ('needs_manual', 'needs_manual', 'form', []))
        self.assertIn('Possible contact: presse@solstice-werke.de', row.reason)

    def test_form_fallback_uses_an_address_the_employer_page_names_for_applications(self):
        job_id = self._prepare('quoted', 'Wir suchen dich für unser Team.', form_automation=True)
        smtp = FakeSmtp()
        self.assertEqual(self._run_form(
            smtp, page_emails=['l.vogt@solstice-werke.de'],
            page_email_texts=['Bitte senden Sie Ihre Bewerbung an l.vogt@solstice-werke.de'],
        ), 'sent')
        self.assertEqual(smtp.recipients, ['l.vogt@solstice-werke.de'])
        self.assertEqual(self._rows(job_id)[0].channel, 'email')

    def _form_attempt(self, slug: str, **result) -> tuple[str | None, AutoApplication, FakeSmtp]:
        job_id = self._prepare(slug, f'Wir suchen dich für unser Team. Kontakt: karriere@{slug}-werke.de', company=f'{slug.title()} Werke GmbH',
                               form_automation=True)
        smtp = FakeSmtp()
        outcome = self._run_form(smtp, **result)
        return outcome, self._rows(job_id)[0], smtp

    def test_only_a_missing_form_falls_back_to_email(self):
        outcome, row, smtp = self._form_attempt('noform')
        self.assertEqual((outcome, row.state, row.channel), ('sent', 'sent', 'email'))
        self.assertEqual(smtp.recipients, ['karriere@noform-werke.de'])
        for kind in ('captcha', 'account_or_otp', 'missing_fact', None):
            with self.subTest(kind=kind):
                slug = (kind or 'untyped').replace('_', '')
                outcome, row, smtp = self._form_attempt(slug, form_outcome={'kind': kind, 'submit_clicked': False})
                self.assertEqual((outcome, row.state, row.channel, smtp.messages),
                                 ('needs_manual', 'needs_manual', 'form', []))
                self.assertIsNone(row.sent_at)

    def test_wrong_job_outcomes_never_email_and_suggest_no_contact(self):
        for kind in ('posting_unclear', 'not_eligible', 'completed'):
            with self.subTest(kind=kind):
                slug = kind.replace('_', '')
                outcome, row, smtp = self._form_attempt(
                    slug, reason='Only another role is listed.', fallback_email=f'karriere@{slug}-werke.de',
                    form_outcome={'kind': kind, 'submit_clicked': False, 'evidence': 'Other role',
                                  'url': 'https://example.org/jobs'})
                self.assertEqual((outcome, row.state, row.channel, smtp.messages), ('needs_manual', 'needs_manual', 'form', []))
                self.assertEqual(row.reason, 'Only another role is listed.')
                self.assertEqual(row.documents['form_outcome'], {
                    'kind': kind, 'submit_clicked': False, 'evidence': 'Other role', 'url': 'https://example.org/jobs'})

    def test_gone_posting_is_skipped_without_an_email(self):
        outcome, row, smtp = self._form_attempt(
            'gone', posting_unavailable=True, unavailable_evidence='HTTP 404',
            form_outcome={'kind': 'posting_gone', 'submit_clicked': False, 'evidence': 'HTTP 404', 'url': ''})
        self.assertEqual((outcome, row.reason, smtp.messages), ('skipped', 'posting_unavailable', []))
        self.assertEqual(row.documents['form_outcome']['kind'], 'posting_gone')

    def test_ambiguous_submission_keeps_receipts_and_never_emails(self):
        outcome, row, smtp = self._form_attempt(
            'unsure', attempted=True, reason='Outcome unknown.', fallback_email='karriere@unsure-werke.de',
            form_outcome={'kind': 'captcha', 'submit_clicked': 'uncertain', 'evidence': '', 'url': ''})
        self.assertEqual((outcome, row.state, smtp.messages), ('uncertain', 'uncertain', []))
        self.assertEqual(row.documents['form_outcome']['submit_clicked'], 'uncertain')
        self.assertEqual({receipt.job_id for receipt in self._receipts()}, {row.job_id})

    def test_email_ban_sends_the_application_through_the_website_instead(self):
        job_id = self._prepare(
            'ban', 'Bewerbung an jobs@solstice-werke.de. Applications sent by e-mail or post cannot be considered.',
            form_automation=True)
        row = self._rows(job_id)[0]
        self.assertEqual((row.state, row.channel), ('ready', 'form'))
        smtp = FakeSmtp()
        self.assertEqual(self._run_form(smtp, form_outcome={'kind': 'captcha', 'submit_clicked': False}), 'needs_manual')
        self.assertEqual(smtp.messages, [])

    def test_thin_posting_waits_for_the_applicant_unless_they_approve_every_application(self):
        thin = 'Wir suchen dich für unser Team. Bitte senden Sie Ihre Bewerbung an jobs@solstice-werke.de.'
        held = self._rows(self._prepare('thin', thin, full_posting=False))[0]
        self.assertEqual((held.state, held.reason),
                         ('needs_manual', f'{auto_apply.POSTING_TOO_SHORT} {auto_apply.REVIEW_POSTING}'))
        self.assertIsNone(self._send(FakeSmtp()))

        job_id = self._prepare('thinapproved', thin, full_posting=False, company='Vesper GmbH', require_approval=True)
        row = self._rows(job_id)[0]
        self.assertEqual((row.state, row.reason),
                         ('awaiting_approval', f'Review before approving: {auto_apply.POSTING_TOO_SHORT}'))
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}), self.factory.begin() as session:
            auto_apply.approve_auto_application(session, row.id)
        self.assertEqual(self._send(FakeSmtp()), 'sent')

    def test_posting_is_checked_again_right_before_sending(self):
        full = 'Bitte senden Sie Ihre Bewerbung an jobs@solstice-werke.de.'
        for slug, change, expected in (
            ('moved', {'location_text': 'Milan, Italy'}, ('needs_manual', f'{auto_apply.POSTING_ABROAD} {auto_apply.REVIEW_POSTING}')),
            ('closed', {'description': f'This vacancy has now expired. {full}\n{POSTING_BODY["de"]}'}, ('skipped', 'posting_unavailable')),
        ):
            with self.subTest(slug=slug):
                job_id = self._prepare(slug, full, company=f'{slug.title()} GmbH')
                self.assertEqual(self._rows(job_id)[0].state, 'ready')
                with self.factory.begin() as session:
                    for key, value in change.items():
                        setattr(session.get(Job, job_id), key, value)
                smtp = FakeSmtp()
                self._send(smtp)
                row = self._rows(job_id)[0]
                self.assertEqual((row.state, row.reason, smtp.messages), (*expected, []))

    def test_changed_recipient_needs_a_new_approval(self):
        job_id = self._prepare('approved', 'Kontakt: karriere@solstice-werke.de', form_automation=True, require_approval=True)
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}), self.factory.begin() as session:
            auto_apply.approve_auto_application(session, self._rows(job_id)[0].id)
        self._settings(require_approval=False)
        smtp = FakeSmtp()
        self.assertEqual(self._run_form(smtp), 'awaiting_approval')
        row = self._rows(job_id)[0]
        self.assertEqual((row.target, row.state, smtp.messages), ('karriere@solstice-werke.de', 'awaiting_approval', []))
        self.assertNotIn('approval', row.documents)

    def test_email_only_job_is_sent_after_approval_without_reopening_the_website(self):
        for change in (None, 'preparing'):
            with self.subTest(change=change):
                slug = change or 'direct'
                job_id = self._prepare(slug, f'Bitte senden Sie Ihre Bewerbung an jobs@{slug}-werke.de.',
                                       company=f'{slug.title()} Werke GmbH', form_automation=True, require_approval=True)
                ledger_id, env = self._rows(job_id)[0].id, {**LIVE_ENV, **SMTP_ENV}
                smtp = FakeSmtp()
                with patch.dict(os.environ, env), self.factory.begin() as session:
                    auto_apply.approve_auto_application(session, ledger_id)
                self.assertEqual(self._run_form(smtp), 'awaiting_approval')
                if change:
                    with self.factory.begin() as session:
                        session.get(AutoApplication, ledger_id).state = change
                    with patch.dict(os.environ, env):
                        auto_apply.advance_preparing_once(session_factory=self.factory)
                with patch.dict(os.environ, env), self.factory.begin() as session:
                    row = auto_apply.approve_auto_application(session, ledger_id)
                    self.assertEqual((row.state, row.channel), ('ready', 'email'))
                with patch('hiring_scraper.app.auto_apply_browser.run_application',
                           side_effect=AssertionError('browser opened')):
                    self.assertEqual(self._send(smtp), 'sent')
                self.assertEqual(smtp.recipients, [f'jobs@{slug}-werke.de'])

    def test_greeting_someone_else_holds_the_email(self):
        posting = 'Bitte senden Sie Ihre Bewerbung an Herrn Klein, peter.klein@solstice-werke.de.'
        job_id = self._prepare('mismatch', posting, letter=_letter('Sehr geehrte Frau Schmidt,'))
        smtp = FakeSmtp()
        row = self._rows(job_id)[0]
        self.assertEqual((row.state, row.reason), ('needs_manual', 'salutation_recipient_mismatch'))
        self.assertIsNone(self._send(smtp))
        self.assertEqual(smtp.messages, [])
        detail = self._detail(row)
        self.assertEqual((detail['blocker'], detail['can_recheck'], detail['can_rerender']), ('documents', True, False))
        self.assertEqual(detail['issue']['title'], 'Greeting and recipient do not match')
        self.assertIn('Correct the salutation', auto_apply._digest_reason(row.reason))
        with self.factory() as session:
            category = session.scalar(auto_apply.select(auto_apply.manual_blocker()).where(AutoApplication.id == row.id))
        self.assertEqual(category, 'documents')

    def test_shared_mailbox_with_a_named_contact_is_sent(self):
        posting = 'Ansprechpartnerin: Frau Schmidt. Bitte senden Sie Ihre Bewerbung an karriere@solstice-werke.de.'
        self._prepare('shared', posting, letter=_letter('Sehr geehrte Frau Schmidt,'))
        smtp = FakeSmtp()
        self.assertEqual(self._send(smtp), 'sent')
        self.assertEqual(smtp.recipients, ['karriere@solstice-werke.de'])

    def test_unanswered_salary_ask_holds_only_that_application(self):
        asked = 'Bitte senden Sie Ihre Bewerbung mit Wunschgehalt an jobs@solstice-werke.de.'
        job_id = self._prepare('salary', asked)
        row = self._rows(job_id)[0]
        self.assertEqual((row.state, row.reason), ('needs_manual', 'missing_requested_salary'))
        self.assertTrue(self._detail(row)['application_requirements']['asks_salary'])

    def test_unrequested_salary_does_not_hold_the_email(self):
        self._prepare('offer', 'Wir bieten attraktives Gehalt. Bitte senden Sie Ihre Bewerbung an jobs@solstice-werke.de.')
        self.assertEqual(self._send(FakeSmtp()), 'sent')

    def test_snapshot_lists_every_attached_file_under_its_sent_name(self):
        first, second = self._add_attachment('Zeugnis.pdf'), self._add_attachment('Zeugnis.pdf')
        job_id = self._prepare('manifest', 'Bitte senden Sie Ihre Bewerbung an jobs@solstice-werke.de.')
        planned = self._detail(self._rows(job_id)[0])['attachments']
        self.assertEqual([item['key'] for item in planned], ['cv', 'letter', f'attachment_{first}', f'attachment_{second}'])
        smtp = FakeSmtp()
        self.assertEqual(self._send(smtp), 'sent')
        row = self._rows(job_id)[0]
        sent = [part.get_filename() for part in email.message_from_bytes(smtp.messages[0], policy=policy.default).iter_attachments()]
        recorded = row.documents['email_snapshot']['attachments']
        self.assertCountEqual(recorded, ['cv', 'letter', f'attachment_{first}', f'attachment_{second}'])
        self.assertCountEqual(recorded.values(), sent)
        self.assertEqual(recorded[f'attachment_{second}'], 'Zeugnis_2.pdf')
        self.assertCountEqual([item['filename'] for item in self._detail(row)['attachments']], sent)

    def test_document_added_during_sending_that_exceeds_the_limit_stops_before_data(self):
        job_id = self._prepare('oversized', 'Bitte senden Sie Ihre Bewerbung an jobs@solstice-werke.de.')
        too_large = auto_apply.MAX_EMAIL_EXTRA_ATTACHMENT_BYTES + 1
        added: list[int] = []
        smtp = FakeSmtp(hooks={'mail': lambda: added.append(self._add_attachment('Portfolio.pdf', size=too_large))})
        self.assertEqual(self._send(smtp), 'needs_manual')
        row = self._rows(job_id)[0]
        self.assertEqual((row.reason, smtp.messages, self._receipts()), ('attachments_too_large', [], []))
        self.assertIn('Portfolio.pdf', row.log[-1]['text'])
        self.assertEqual(self._detail(row)['skipped_attachments'], ['Portfolio.pdf'])

        with self.factory.begin() as session:
            session.get(ProfileAttachment, added[0]).include_by_default = False
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}):
            with self.factory.begin() as session:
                auto_apply.recheck_single_application(session, row.id)
            auto_apply.advance_preparing_once(session_factory=self.factory)
        resumed = FakeSmtp()
        self.assertEqual(self._send(resumed), 'sent')
        self.assertIsNone(self._send(resumed))
        self.assertEqual(len(resumed.messages), 1)

    def test_approval_is_refused_while_an_issue_remains(self):
        job_id = self._prepare('approve', 'Bitte senden Sie Ihre Bewerbung an jobs@solstice-werke.de.', require_approval=True)
        attachment = self._add_attachment('Portfolio.pdf', size=auto_apply.MAX_EMAIL_EXTRA_ATTACHMENT_BYTES + 1)
        ledger_id = self._rows(job_id)[0].id
        with patch.dict(os.environ, {**LIVE_ENV, **SMTP_ENV}):
            with self.assertRaises(HTTPException) as caught, self.factory.begin() as session:
                auto_apply.approve_auto_application(session, ledger_id)
            self.assertEqual(caught.exception.status_code, 422)
            self.assertIn('exceed the email limit', caught.exception.detail)
            with self.factory.begin() as session:
                session.delete(session.get(ProfileAttachment, attachment))
            with self.factory.begin() as session:
                self.assertEqual(auto_apply.approve_auto_application(session, ledger_id).state, 'ready')

    def test_form_audit_answers_reach_the_detail_view(self):
        job_id = self._prepare('audit', 'Wir suchen dich für unser Team.', form_automation=True)
        self.assertEqual(self._run_form(FakeSmtp(), submitted=True, attempted=True, reason='Bewerbung eingegangen', audit={
            'uploaded_documents': ['cv'], 'filled_fields': [{'label': 'Eintrittsdatum', 'value': '01.03.2027'}],
        }), 'sent')
        audit = self._detail(self._rows(job_id)[0])['form_audit']
        self.assertEqual(audit['filled_fields'], [{'label': 'Eintrittsdatum', 'value': '01.03.2027'}])
        self.assertEqual(audit['uploaded_documents'], ['cv'])


if __name__ == '__main__':
    unittest.main()
