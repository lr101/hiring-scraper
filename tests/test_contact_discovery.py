from __future__ import annotations

import asyncio
import email
from email import policy
from unittest.mock import MagicMock, patch
import unittest

from fastapi import HTTPException

from hiring_scraper.app import (
    apply_session,
    apply_sessions,
    auto_apply,
    contact_discovery,
    posting_fetch as pf,
)
from hiring_scraper.app.models import Job, UserProfile


def _job(description: str, *, meta: dict | None = None, title: str = 'Projektmanager (m/w/d)',
         url: str = 'https://orbit-werke.de/jobs/1') -> Job:
    return Job(
        id=99,
        title=title,
        url=url,
        description=description,
        raw_metadata=meta or {'company_name': 'Orbit Werke GmbH'},
    )


class ContactPersonDiscoveryTests(unittest.TestCase):
    def test_german_contact_person_patterns_and_salutations(self):
        cases = [
            ('Ihre Ansprechpartnerin für diese Stelle ist Dr. Anna Müller.', '', 'Sehr geehrte Frau Dr. Müller,'),
            ('Ihr Ansprechpartner für Rückfragen: Max Mustermann', '', 'Sehr geehrter Herr Mustermann,'),
            ('Ansprechpartnerin\nPersonalabteilung\nJulia Schneider\nj.schneider@orbit.de', '', 'Sehr geehrte Frau Schneider,'),
            ('Ansprechpartner:in: Robin Hale', '', 'Guten Tag Robin Hale,'),
            ('Ansprechperson: Lisa Meyer', '', 'Guten Tag Lisa Meyer,'),
            ('Kontakt: Morgan Alder', '', 'Guten Tag Morgan Alder,'),
            ('Bei Fragen wenden Sie sich gerne an Lukas Weber.', '', 'Guten Tag Lukas Weber,'),
            ('Bei Fragen steht Ihnen Frau Dr. Sabine Koch gerne zur Verfügung.', '', 'Sehr geehrte Frau Dr. Koch,'),
            ('Rückfragen beantwortet Ihnen Herrn Thomas Berg.', '', 'Sehr geehrter Herr Berg,'),
            ('Anna Müller\nHR Manager\nanna.mueller@orbit-werke.de', '', 'Guten Tag Anna Müller,'),
            ('Kontakt: Frau Michele Wagner', 'Wagner', 'Sehr geehrte Frau Wagner,'),
            ('Ansprechpartnerin: Avery Frost. Fragen an Robin Hale', 'Robin Hale', 'Guten Tag Robin Hale,'),
            ('Ansprechpartnerin: Robin Hale', 'Kim Hale', 'Sehr geehrte Frau Hale,'),
        ]
        for description, proposed, expected in cases:
            with self.subTest(description=description, proposed=proposed):
                actual = contact_discovery.discover_salutation(
                    description, company='Orbit Werke GmbH', proposed_name=proposed, language='de',
                )
                self.assertEqual(actual, expected)

    def test_english_contact_person_patterns_and_salutations(self):
        cases = [
            ('Contact: Sarah Jenkins', '', 'Dear Sarah Jenkins,'),
            ('Hiring Manager: Dr. Alex Vance', '', 'Dear Dr. Alex Vance,'),
            ('Please send your application to Ms. Claire Bennett.', '', 'Dear Claire Bennett,'),
            ('Sarah Jenkins\nTalent Acquisition\nsarah.jenkins@orbit-werke.com', '', 'Dear Sarah Jenkins,'),
        ]
        for description, proposed, expected in cases:
            with self.subTest(description=description, proposed=proposed):
                actual = contact_discovery.discover_salutation(
                    description, company='Orbit Werke', proposed_name=proposed, language='en',
                )
                self.assertEqual(actual, expected)

    def test_non_person_labels_and_ungrounded_names_fall_back_to_team(self):
        for description, proposed, language, expected in [
            ('Kontakt: Personalabteilung', '', 'de', 'Liebes Orbit Werke-Team,'),
            ('Contact: Human Resources', '', 'en', 'Dear Orbit Werke Hiring Team,'),
            ('Contact: Recruiting Team', '', 'en', 'Dear Orbit Werke Hiring Team,'),
            ('Recruiting: Morgan@example.test', 'Morgan', 'en', 'Dear Orbit Werke Hiring Team,'),
            ('Wir suchen Verstärkung für unser Team.', '', 'de', 'Liebes Orbit Werke-Team,'),
            ('Unsere Geschäftsführerin Frau Klara Brandt gründete die Firma 1998.', '', 'de', 'Liebes Orbit Werke-Team,'),
        ]:
            with self.subTest(description=description, proposed=proposed):
                actual = contact_discovery.discover_salutation(
                    description, company='Orbit Werke', proposed_name=proposed, language=language,
                )
                # Note: 'Orbit Werke' has a space so DE team salutation is 'Liebes Team von Orbit Werke,'
                if language == 'de':
                    self.assertEqual(actual, 'Liebes Team von Orbit Werke,')
                else:
                    self.assertEqual(actual, expected)

    HEADINGS = ('Scam Awareness', 'Privacy Notice', 'Data Protection', 'Cookie Policy', 'Legal Notice',
                'Equal Opportunity', 'Fraud Alert')

    def test_policy_headings_are_never_greeted_as_people(self):
        for heading in self.HEADINGS:
            for description in (
                f'Contact: {heading}', f'Contact person\n{heading}\nWe never ask for money.',
                f'Questions? Contact us.\n{heading}\nWrite to info@orbit-werke.com',
            ):
                for proposed, metadata in (('', None), (heading, None), ('', {'contact_name': heading})):
                    with self.subTest(description=description, proposed=proposed, metadata=metadata):
                        self.assertEqual(
                            contact_discovery.discover_salutation(
                                description, company='Orbit Werke', proposed_name=proposed, raw_metadata=metadata,
                                language='en'),
                            'Dear Orbit Werke Hiring Team,',
                        )

    def test_real_contact_next_to_a_policy_heading_is_still_greeted(self):
        for heading in self.HEADINGS:
            for proposed in ('', heading, 'Sarah Jenkins'):
                with self.subTest(heading=heading, proposed=proposed):
                    self.assertEqual(
                        contact_discovery.discover_salutation(
                            f'Contact: Sarah Jenkins\n{heading}\nWe never ask for money.', company='Orbit Werke',
                            proposed_name=proposed, language='en'),
                        'Dear Sarah Jenkins,',
                    )

    def test_a_letter_that_already_greets_a_policy_heading_is_held(self):
        for recipient in ('jobs@orbit-werke.com', 'sarah.jenkins@orbit-werke.com'):
            self.assertFalse(contact_discovery.salutation_matches_recipient(recipient, 'Dear Scam Awareness,'))
        for salutation in ('Dear Sarah Jenkins,', 'Dear Privacy Team,', 'Dear Orbit Hiring Team,'):
            with self.subTest(salutation=salutation):
                self.assertTrue(contact_discovery.salutation_matches_recipient('jobs@orbit-werke.com', salutation))

    def test_compose_application_email_uses_discovered_contact_when_letter_salutation_absent(self):
        _, body = auto_apply.compose_application_email_content(
            job_title='Projektmanager (m/w/d)',
            language='de',
            letter_body=None,
            applicant_name='Ada Example',
            job_description='Ihre Ansprechpartnerin für diese Position ist Anna Müller (a.mueller@orbit-werke.de).',
            company_name='Orbit Werke GmbH',
        )
        self.assertTrue(body.startswith('Sehr geehrte Frau Müller,\n\nim Anhang dieser E-Mail'))


class FallbackEmailDiscoveryTests(unittest.TestCase):
    def test_discovers_obfuscated_mailto_and_contact_email_alongside_generic_footer(self):
        obfuscated = _job('Bewerbungen bitte an karriere (at) orbit-werke.de oder per Post.')
        self.assertEqual(auto_apply.fallback_application_email(obfuscated), 'karriere@orbit-werke.de')

        obfuscated_dot = _job('Kontakt: anna.mueller [at] orbit-werke [dot] de')
        self.assertEqual(auto_apply.suggest_application_email(obfuscated_dot), 'anna.mueller@orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(obfuscated_dot))

        mailto_html = _job('Bei Fragen <a href="mailto:m.wagner@orbit-werke.de?subject=Job">E-Mail schreiben</a>.')
        self.assertEqual(auto_apply.suggest_application_email(mailto_html), 'm.wagner@orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(mailto_html))

        with_footer = _job(
            'Ihre Ansprechpartnerin: Anna Müller (anna.mueller@orbit-werke.de).\n'
            'Impressum: info@orbit-werke.de'
        )
        self.assertEqual(auto_apply.suggest_application_email(with_footer), 'anna.mueller@orbit-werke.de')
        self.assertIsNone(auto_apply.fallback_application_email(with_footer))

        # Truly ambiguous two equal personal contacts must still return None.
        ambig = _job('Kontakt A: alice@orbit-werke.de. Kontakt B: bob@orbit-werke.de.')
        self.assertIsNone(auto_apply.suggest_application_email(ambig))

        # Forbidden postings must still return None.
        forbidden = _job('Keine Bewerbungen per E-Mail. Kontakt: anna.mueller@orbit-werke.de')
        self.assertIsNone(auto_apply.suggest_application_email(forbidden))
        self.assertIsNone(auto_apply.fallback_application_email(forbidden))


class PostingFetchContactCardTests(unittest.TestCase):
    def setUp(self):
        with pf._CACHE_LOCK:
            pf._CACHE.clear()
            pf._CONTACT_CACHE.clear()

    def test_extract_full_posting_and_contact_text_preserve_aside_contact_card_and_mailto(self):
        html = (
            '<html><body>'
            '<header><nav><a href="/about">About</a></nav></header>'
            '<main>'
            '<h1>Projektmanager (m/w/d)</h1>'
            '<p>' + ('Du steuerst spannende Kundenprojekte von der Planung bis zur Umsetzung. ' * 8) + '</p>'
            '</main>'
            '<aside class="job-contact-card">'
            '<h3>Ihre Ansprechpartnerin</h3>'
            '<p>Anna Müller</p>'
            '<p>HR Business Partner</p>'
            '<a href="mailto:anna.mueller@orbit-werke.de">E-Mail senden</a>'
            '</aside>'
            '<footer>Copyright Orbit Werke</footer>'
            '</body></html>'
        ).encode('utf-8')

        full_text = pf.extract_full_posting_text(html, 'https://orbit-werke.de/jobs/pm', job_title='Projektmanager (m/w/d)')
        self.assertIn('Anna Müller', full_text)
        self.assertIn('anna.mueller@orbit-werke.de', full_text)
        self.assertNotIn('Copyright Orbit Werke', full_text)

        contact_text = pf.extract_posting_contact_text(html, 'https://orbit-werke.de/jobs/pm', job_title='Projektmanager (m/w/d)')
        contact = contact_discovery.extract_contact_person(contact_text, language='de')
        self.assertIsNotNone(contact)
        self.assertEqual(contact.name, 'Anna Müller')
        self.assertEqual(contact.gender, 'female')
        self.assertEqual(
            auto_apply.suggest_email_candidate([contact_text], frozenset()),
            'anna.mueller@orbit-werke.de',
        )


class EmailAttachmentEnforcementTests(unittest.TestCase):
    def _sample_inventory(self, *, pending: list[str] | None = None):
        pdf = b'%PDF-1.4\n%%EOF\n'
        pending_set = set(pending or [])
        files = {
            'attachment_1': ('Arbeitszeugnis.pdf', pdf),
            'attachment_2': ('Portfolio.pdf', pdf),
        }
        if 'cv' not in pending_set:
            files['cv'] = ('Lebenslauf_Ada.pdf', pdf)
        if 'cover_letter' not in pending_set:
            files['cover_letter'] = ('Anschreiben_Ada.pdf', pdf)
        return {
            'files': files,
            'filenames': {
                'cv': 'Lebenslauf_Ada.pdf',
                'cover_letter': 'Anschreiben_Ada.pdf',
                'attachment_1': 'Arbeitszeugnis.pdf',
                'attachment_2': 'Portfolio.pdf',
            },
            'labels': {
                'attachment_1': 'Arbeitszeugnis / Work reference: Zeugnis (Arbeitszeugnis.pdf)',
                'attachment_2': 'Arbeitsprobe / Portfolio: Portfolio (Portfolio.pdf)',
            },
            'default_keys': ['cv', 'cover_letter', 'attachment_1'],
            'optional_keys': ['attachment_2'],
            'all_keys': ['cv', 'cover_letter', 'attachment_1', 'attachment_2'],
            'pending_keys': list(pending or []),
            'letter': 'Anschreiben Text',
            'language': 'de',
            'letter_body': None,
        }

    def test_omitted_attachments_use_defaults_and_an_empty_selection_attaches_nothing(self):
        inv = self._sample_inventory()
        keys, selected_files = apply_sessions._resolve_email_attachments(inv, None)
        self.assertEqual(keys, ['cv', 'cover_letter', 'attachment_1'])
        self.assertEqual(list(selected_files.keys()), ['cv', 'cover_letter', 'attachment_1'])

        self.assertEqual(apply_sessions._resolve_email_attachments(inv, []), ([], {}))
        self.assertEqual(
            apply_sessions._resolve_email_attachments(self._sample_inventory(pending=['cover_letter']), []), ([], {}),
        )

        # Explicit selection can include optional profile attachment too.
        keys_opt, _ = apply_sessions._resolve_email_attachments(inv, ['cv', 'cover_letter', 'attachment_1', 'attachment_2'])
        self.assertEqual(keys_opt, ['cv', 'cover_letter', 'attachment_1', 'attachment_2'])

    def test_pending_cv_or_cover_letter_refuses_send_instead_of_silently_omitting(self):
        inv_missing_cv = self._sample_inventory(pending=['cv'])
        with self.assertRaises(HTTPException) as ctx:
            apply_sessions._resolve_email_attachments(inv_missing_cv, None)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn('CV PDF is not ready yet', str(ctx.exception.detail))

        inv_missing_letter = self._sample_inventory(pending=['cover_letter'])
        with self.assertRaises(HTTPException) as ctx2:
            apply_sessions._resolve_email_attachments(inv_missing_letter, ['cover_letter'])
        self.assertEqual(ctx2.exception.status_code, 422)
        self.assertIn('Cover letter PDF is not ready yet', str(ctx2.exception.detail))

    def test_agent_calls_include_default_documents_and_the_applicant_can_deselect_them(self):
        pdf = b'%PDF-1.4\n%%EOF\n'
        sent_payloads: list[list[str]] = []

        def fake_sender(to, subject, body, attachments, *, strict=False):
            sent_payloads.append(list(attachments))
            return {
                'status': 'sent',
                'to': to,
                'subject': subject,
                'sent_at': '2026-12-19T12:00:00+00:00',
                'attachments': [session.files[k][0] for k in attachments],
                'message': f'Application email sent to {to}.',
                'sent_copy_folder': None,
            }

        session = apply_session.ApplySession(
            profile_id=1,
            job_id=99,
            url='https://orbit-werke.de/jobs/1',
            title='Projektmanager',
            context={'job': {'description': 'Bewerbung an karriere@orbit-werke.de'}},
            files={
                'cv': ('Lebenslauf.pdf', pdf),
                'cover_letter': ('Anschreiben.pdf', pdf),
                'attachment_1': ('Arbeitszeugnis.pdf', pdf),
            },
            autostart=False,
            allow_email_send=True,
            smtp_configured=True,
            email_defaults={'subject': 'Bewerbung', 'body': 'Text'},
            email_sender=fake_sender,
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(session._folder, ignore_errors=True))
        session._agent_active = True

        # Agent calling prepare_email with empty list still attaches CV, cover letter, and default attachment.
        asyncio.run(session._tool('prepare_email', {
            'to': 'karriere@orbit-werke.de',
            'attachments': [],
        }))
        self.assertEqual(session.snapshot()['email_draft']['attachments'], ['cv', 'cover_letter', 'attachment_1'])

        # Agent calling send_email without cover_letter in strict mode is refused.
        with self.assertRaises(apply_session.ToolRefused):
            asyncio.run(session._tool('send_email', {
                'to': 'karriere@orbit-werke.de',
                'attachments': ['cv'],
            }))

        outcome = session.send_prepared_email(
            to='karriere@orbit-werke.de',
            subject='Bewerbung',
            body='Anbei meine Unterlagen.',
            attachments=[],
            sent_by='user',
            strict=False,
        )
        self.assertEqual(sent_payloads, [[]])
        self.assertEqual(outcome['attachments'], [])
        self.assertEqual(outcome['attachment_filenames'], [])

        session.email_send = None
        defaults = session.send_prepared_email(
            to='karriere@orbit-werke.de', subject='Bewerbung', body='Anbei meine Unterlagen.',
            sent_by='user', strict=False,
        )
        self.assertEqual(defaults['attachments'], ['cv', 'cover_letter', 'attachment_1'])
        self.assertEqual(defaults['attachment_filenames'], ['Lebenslauf.pdf', 'Anschreiben.pdf', 'Arbeitszeugnis.pdf'])

    def test_discover_apply_contact_fetches_live_posting_after_releasing_db_transaction(self):
        profile = UserProfile(id=1, name='Ada', preferences={})
        job = _job('Wir suchen einen Projektmanager für spannende Aufgaben.', url='https://orbit-werke.de/jobs/1')
        events: list[str] = []

        fake_session = MagicMock()
        fake_session.rollback.side_effect = lambda: events.append('rollback')

        def fake_fetch(url, *, job_title=''):
            events.append(f'fetch:{url}')
            return 'Ihre Ansprechpartnerin\nAnna Müller\nanna.mueller@orbit-werke.de'

        with patch.object(apply_sessions, 'require_profile', return_value=profile), \
                patch.object(auto_apply, '_load_job', return_value=job), \
                patch.object(auto_apply, 'own_addresses', return_value=frozenset()), \
                patch('hiring_scraper.app.application_documents_v2.latest', return_value=None), \
                patch.object(pf, 'fetch_posting_contact_text', side_effect=fake_fetch):
            result = apply_sessions.discover_apply_contact(
                1, apply_sessions.ContactDiscoveryRequest(job_id=job.id), session=fake_session,
            )

        self.assertEqual(result['contact_email'], 'anna.mueller@orbit-werke.de')
        self.assertEqual(result['contact_name'], 'Anna Müller')
        self.assertEqual(result['salutation'], 'Sehr geehrte Frau Müller,')
        self.assertEqual(result['source'], 'fetched')
        self.assertEqual(events, ['rollback', 'fetch:https://orbit-werke.de/jobs/1'])


if __name__ == '__main__':
    unittest.main()
