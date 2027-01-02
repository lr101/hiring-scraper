import unittest
from pathlib import Path

from hiring_scraper.documents import (
    CvDocument,
    LetterDocument,
    Sender,
    Unit,
    apply_patch,
    build_evidence,
    check_document,
    import_marked_tex,
)

from hiring_scraper.documents.schema import DocumentLanguage

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'documents'


def _base_profile() -> dict:
    return {
        'skills': ['Tableau', 'Power BI', 'SQL', 'Jira', 'Kanban', 'RFID', 'Six Sigma'],
        'language_levels': {'German': 'native', 'English': 'C1', 'Dutch': 'B1'},
        'experience_years': 5,
        'application_personalization': {
            'career_evidence': 'Optimized dock scheduling across 1,200 shipments with 35% faster turnaround.',
        },
        'application_details': {
            'preferences': {
                'salary_amount': '65000',
                'salary_currency': 'EUR',
                'salary_period': 'year',
                'notice_period': '3 months',
                'available_from': '2026-09-01',
                'authorized_to_work': False,
                'sponsorship_required': True,
            },
        },
    }


def _make_letter(language: DocumentLanguage, paragraphs: list[Unit]) -> LetterDocument:
    return LetterDocument(
        language=language,
        sender=Sender(name='Maren Lindner', lines=['Bremen, DE']),
        recipient_lines=['HarborTech AG'],
        place_date='Bremen, 2026-05-01',
        subject=Unit(id='u-subject', text='Bewerbung als Operations Analyst' if language == 'de' else 'Application for Operations Analyst'),
        salutation=Unit(id='u-salutation', text='Sehr geehrtes Team,' if language == 'de' else 'Dear Hiring Team,'),
        paragraphs=paragraphs,
        closing=Unit(id='u-closing', text='Mit freundlichen Grüßen' if language == 'de' else 'Kind regards,'),
        signature='Maren Lindner',
    )


class GroundingChecksTests(unittest.TestCase):
    def setUp(self):
        self.base_cv: CvDocument = import_marked_tex((FIXTURES / 'marked_de_cv.tex').read_text(encoding='utf-8'))
        self.profile = _base_profile()
        self.evidence = build_evidence(self.base_cv, self.profile)

    def test_source_and_user_units_are_never_flagged(self):
        doc = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            '[TODO] Increased revenue by 999% with Kubernetes.',
            'user',
        )
        findings = check_document(doc, self.evidence, language='de', profile=self.profile)
        self.assertEqual(findings, [])

    def test_job_terms_are_allowed_in_job_context_and_legal_suffixes_are_exempt(self):
        doc = _make_letter('en', [
            Unit(id='u-motivation', text='I am interested in LuminaCore SaaS at Wren AG.',
                 role='motivation', origin='ai'),
            Unit(id='u-experience', text='Wren GmbH used SQL and Kubernetes.',
                 role='experience', origin='ai', sources=['job']),
            Unit(id='u-other', text='Used SaaS at an earlier employer.',
                 role='experience', origin='ai'),
            Unit(id='u-close', text='I would welcome a conversation about LuminaCore.',
                 role='close', origin='ai'),
        ])
        findings = check_document(doc, {}, job={
            'title': 'SaaS Analytics', 'company_name': 'Wren AG',
            'description': 'Support SQL reporting for LuminaCore.',
        })
        terms = [f.unit_id for f in findings if f.code == 'unsupported_term']
        self.assertEqual(terms, ['u-experience', 'u-other'])

    def test_unknown_source_id_flagged(self):
        doc = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Koordinierte Abläufe und standardisierte Prozesse im Lager.',
            'ai',
            sources=['cv:work-1:b99'],
        )
        findings = check_document(doc, self.evidence, language='de', profile=self.profile)
        self.assertTrue(any(f.code == 'review_grounding' and f.severity == 'high' and f.unit_id == 'u-work-1-b1' for f in findings))

    def test_number_normalization_accepts_format_variants_and_flags_hallucinations(self):
        valid_doc = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Reduzierte Durchlaufzeiten seit 2022 um 35 % bei 1,200 monatlichen Lieferungen.',
            'ai',
            sources=['cv:work-1:b1', 'cv:work-1:b2'],
        )
        findings = check_document(valid_doc, self.evidence, language='de', profile=self.profile)
        self.assertEqual([f for f in findings if f.code == 'unsupported_number'], [])

        bad_doc = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Reduzierte Durchlaufzeiten um 82% durch neue Prozesse.',
            'ai',
            sources=['cv:work-1:b1'],
        )
        bad_findings = check_document(bad_doc, self.evidence, language='de', profile=self.profile)
        self.assertTrue(any(f.code == 'unsupported_number' and f.severity == 'high' and '82%' in f.message for f in bad_findings))

    def test_technical_terms_allow_cited_and_skills_avoid_german_fps_and_downgrade_letter_roles(self):
        clean_cv = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Entwickelte Qualitätsmanagement und Stakeholder-Koordination mit Tableau, SQL und KPI-Berichten.',
            'ai',
            sources=['cv:work-1:b1'],
        )
        self.assertEqual(check_document(clean_cv, self.evidence, language='de', profile=self.profile), [])

        bad_cv = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Entwickelte Dashboards in GraphQL und Kubernetes mit ERP-Anbindung.',
            'ai',
            sources=['cv:work-1:b1'],
        )
        cv_findings = [f for f in check_document(bad_cv, self.evidence, language='de', profile=self.profile) if f.code == 'unsupported_term']
        self.assertGreaterEqual(len(cv_findings), 3)
        self.assertTrue(all(f.severity == 'medium' for f in cv_findings))

        letter = _make_letter(
            'en',
            [
                Unit(
                    id='u-p1',
                    text='I am excited to deepen my experience with Kubernetes and GraphQL in your team.',
                    role='motivation',
                    origin='ai',
                    sources=['job'],
                ),
                Unit(
                    id='u-p2',
                    text='I want to bring structured analysis and learn Snowflake workflows.',
                    role='bring',
                    origin='ai',
                    sources=['job'],
                ),
                Unit(
                    id='u-p3',
                    text='Previously I deployed Kubernetes clusters in production.',
                    role='experience',
                    origin='ai',
                    sources=['cv:work-1:b1'],
                ),
            ],
        )
        letter_findings = [
            f for f in check_document(letter, self.evidence, language='en', profile=self.profile, base_cv=self.base_cv)
            if f.code == 'unsupported_term'
        ]
        by_unit = {f.unit_id: f.severity for f in letter_findings}
        self.assertEqual(by_unit['u-p1'], 'info')
        self.assertEqual(by_unit['u-p2'], 'info')
        self.assertEqual(by_unit['u-p3'], 'medium')

    def test_employer_attribution_checks_cv_and_letter(self):
        wrong_company = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Erstellte Auswertungen bei Hafenwerk Systems für die Logistik.',
            'ai',
            sources=['cv:work-1:b1'],
        )
        findings = check_document(wrong_company, self.evidence, language='de', profile=self.profile)
        self.assertTrue(any(f.code == 'misattributed' and f.severity == 'high' for f in findings))

        wrong_citation = apply_patch(
            self.base_cv,
            'u-work-1-b1',
            'Erstellte SQL-Auswertungen für Budgetberichte.',
            'ai',
            sources=['cv:work-2:b1'],
        )
        findings2 = check_document(wrong_citation, self.evidence, language='de', profile=self.profile)
        self.assertTrue(any(f.code == 'misattributed' and f.severity == 'high' for f in findings2))

        letter_bad = _make_letter(
            'de',
            [Unit(id='u-p1', text='Bei Nordwind Logistics GmbH verbesserte ich die Abläufe.', role='experience', origin='ai', sources=['cv:work-2:b1'])],
        )
        lf_bad = check_document(letter_bad, self.evidence, language='de', profile=self.profile, base_cv=self.base_cv)
        self.assertTrue(any(f.code == 'misattributed' for f in lf_bad))

        letter_ok = _make_letter(
            'de',
            [Unit(id='u-p1', text='Bei Nordwind Logistics GmbH verbesserte ich die Abläufe.', role='experience', origin='ai', sources=['cv:work-1:b1'])],
        )
        lf_ok = check_document(letter_ok, self.evidence, language='de', profile=self.profile, base_cv=self.base_cv)
        self.assertEqual([f for f in lf_ok if f.code == 'misattributed'], [])

    def test_language_claim_needs_the_applicants_actual_level_in_both_languages(self):
        for language, phrase in (('en', 'I speak English'), ('de', 'Ich spreche Englisch')):
            for level in ('C1', 'C2'):
                with self.subTest(language=language, level=level):
                    unit = Unit(id='u-level', text=f'{phrase} ({level}).', role='bring', origin='ai',
                                sources=['profile:language_levels'])
                    findings = check_document(_make_letter(language, [unit]), self.evidence,
                                              language=language, profile=self.profile)
                    flagged = any(f.unit_id == unit.id and f.code == 'sensitive_fact' and f.severity == 'high'
                                  for f in findings)
                    self.assertEqual(flagged, level == 'C2')

    def test_sensitive_facts_languages_visa_salary_and_notice_period(self):
        ok_profile = {
            **self.profile,
            'application_details': {
                'preferences': {
                    **self.profile['application_details']['preferences'],
                    'authorized_to_work': True,
                    'sponsorship_required': False,
                },
            },
        }
        ok_ev = build_evidence(self.base_cv, ok_profile)
        ok_letter = _make_letter(
            'en',
            [
                Unit(
                    id='u-p1',
                    text='I speak English (C1) and German as a native speaker, hold an unrestricted work permit, have a 3 months notice period and expect 65,000 EUR.',
                    role='close',
                    origin='ai',
                    sources=['profile:language_levels', 'profile:notice_period', 'profile:salary'],
                ),
            ],
        )
        self.assertEqual(
            [f for f in check_document(ok_letter, ok_ev, language='en', profile=ok_profile) if f.code == 'sensitive_fact'],
            [],
        )

        bad_letter = _make_letter(
            'en',
            [
                Unit(id='u-p1', text='I speak Dutch (C2) fluently.', role='bring', origin='ai', sources=['profile:language_levels']),
                Unit(id='u-p2', text='I hold an unrestricted work permit and need no visa sponsorship.', role='close', origin='ai', sources=['job']),
                Unit(id='u-p3', text='My salary expectation is 85,000 EUR per year.', role='close', origin='ai', sources=['profile:salary']),
                Unit(id='u-p4', text='My notice period is 2 weeks.', role='close', origin='ai', sources=['profile:notice_period']),
            ],
        )
        bad_findings = [
            f for f in check_document(bad_letter, self.evidence, language='en', profile=self.profile)
            if f.code == 'sensitive_fact'
        ]
        self.assertEqual({f.unit_id for f in bad_findings}, {'u-p1', 'u-p2', 'u-p3', 'u-p4'})
        self.assertTrue(all(f.severity == 'high' for f in bad_findings))

    def test_visa_status_grounded_in_cv_or_additional_info_is_accepted_unless_contradicting_profile(self):
        profile_with_info = {
            'language_levels': {'German': 'B2', 'English': 'C1'},
            'application_details': {
                'additional_information': 'Aufenthaltserlaubnis mit Arbeitserlaubnis in Deutschland. Aktuell im Deutschkurs auf Niveau C1.',
                'preferences': {},
            },
        }
        ev = build_evidence(self.base_cv, profile_with_info)
        grounded_letter = _make_letter(
            'de',
            [
                Unit(
                    id='u-p1',
                    text='Ich besitze eine Aufenthaltserlaubnis mit Arbeitserlaubnis in Deutschland. Mein Deutsch liegt aktuell auf Niveau B2 und ich besuche derzeit einen Deutschkurs auf Niveau C1.',
                    role='bring',
                    origin='ai',
                    sources=['profile:additional_information', 'profile:language_levels'],
                ),
            ],
        )
        self.assertEqual(
            [f for f in check_document(grounded_letter, ev, language='de', profile=profile_with_info) if f.code == 'sensitive_fact'],
            [],
        )

        conflicting_profile = {
            'language_levels': {'German': 'B2'},
            'application_details': {
                'additional_information': 'Aufenthaltserlaubnis in Deutschland.',
                'preferences': {'authorized_to_work': False, 'sponsorship_required': True},
            },
        }
        ev2 = build_evidence(self.base_cv, conflicting_profile)
        contradicting_letter = _make_letter(
            'de',
            [
                Unit(
                    id='u-p1',
                    text='Ich habe eine unbefristete Arbeitserlaubnis und benötige kein Visum.',
                    role='bring',
                    origin='ai',
                    sources=['profile:additional_information'],
                ),
            ],
        )
        findings = [f for f in check_document(contradicting_letter, ev2, language='de', profile=conflicting_profile) if f.code == 'sensitive_fact']
        self.assertTrue(any(f.severity == 'high' and f.unit_id == 'u-p1' for f in findings))

    def test_named_permits_and_natural_language_start_dates_are_grounded(self):
        bare_profile = {'language_levels': {'German': 'B2'}, 'application_details': {'preferences': {}}}
        bare_ev = build_evidence(self.base_cv, bare_profile)
        unsupported_permit = _make_letter(
            'de',
            [
                Unit(
                    id='u-permit',
                    text='Ich habe eine deutsche Chancenkarte und ab dem 15. Januar 2027 kann ich starten.',
                    role='bring',
                    origin='ai',
                    sources=['job'],
                ),
            ],
        )
        findings = [
            f for f in check_document(unsupported_permit, bare_ev, language='de', profile=bare_profile)
            if f.code == 'sensitive_fact' and f.severity == 'high'
        ]
        self.assertGreaterEqual(len(findings), 2)

        grounded_profile = {
            'language_levels': {'German': 'B2', 'English': 'C2'},
            'application_details': {
                'additional_information': 'Ich habe eine deutsche Chancenkarte.',
                'preferences': {'available_from': '2027-01-15'},
            },
        }
        grounded_ev = build_evidence(self.base_cv, grounded_profile)
        ok_de = _make_letter(
            'de',
            [
                Unit(
                    id='u-ok-de',
                    text='Ich habe eine deutsche Chancenkarte. Ab dem 15. Januar 2027 kann ich starten.',
                    role='bring',
                    origin='ai',
                    sources=['profile:additional_information', 'profile:available_from'],
                ),
            ],
        )
        self.assertEqual(
            [f for f in check_document(ok_de, grounded_ev, language='de', profile=grounded_profile) if f.code == 'sensitive_fact'],
            [],
        )

        wrong_month_de = _make_letter(
            'de',
            [
                Unit(
                    id='u-bad-month-de',
                    text='Ich habe eine deutsche Chancenkarte. Ab dem 15. Februar 2027 kann ich starten.',
                    role='bring',
                    origin='ai',
                    sources=['profile:additional_information', 'profile:available_from'],
                ),
            ],
        )
        month_findings = [
            f for f in check_document(wrong_month_de, grounded_ev, language='de', profile=grounded_profile)
            if f.code == 'sensitive_fact' and f.severity == 'high'
        ]
        self.assertEqual([f.unit_id for f in month_findings], ['u-bad-month-de'])

        ok_en = _make_letter(
            'en',
            [
                Unit(
                    id='u-ok-en',
                    text='I can start on January 15, 2027.',
                    role='bring',
                    origin='ai',
                    sources=['profile:available_from'],
                ),
            ],
        )
        self.assertEqual(
            [f for f in check_document(ok_en, grounded_ev, language='en', profile=grounded_profile) if f.code == 'sensitive_fact'],
            [],
        )
        wrong_month_en = _make_letter(
            'en',
            [
                Unit(
                    id='u-bad-month-en',
                    text='I can start on February 15, 2027.',
                    role='bring',
                    origin='ai',
                    sources=['profile:available_from'],
                ),
            ],
        )
        self.assertTrue(any(
            f.unit_id == 'u-bad-month-en' and f.code == 'sensitive_fact' and f.severity == 'high'
            for f in check_document(wrong_month_en, grounded_ev, language='en', profile=grounded_profile)
        ))

    def test_numeric_german_date_matches_the_same_profile_date_only(self):
        profile = {'application_details': {'preferences': {'available_from': '2027-01-15'}}}
        evidence = build_evidence(self.base_cv, profile)

        def number_codes(date):
            letter = _make_letter('de', [Unit(
                id='u-date', text=f'Mein frühester Eintrittstermin ist der {date}.',
                role='bring', origin='ai', sources=['profile:available_from'],
            )])
            return [
                f.code for f in check_document(letter, evidence, language='de', profile=profile)
                if f.code == 'unsupported_number'
            ]

        for date in ('15.01.2027', '15.1.2027', '15. 1. 2027'):
            with self.subTest(date=date):
                self.assertEqual(number_codes(date), [])
        for date in ('16.01.2027', '15.02.2027', '15.01.2028'):
            with self.subTest(date=date):
                self.assertTrue(number_codes(date))

    def test_placeholders_language_mix_and_repetition(self):
        letter = _make_letter(
            'de',
            [
                Unit(id='u-p1', text='Ich bewerbe mich bei [Company] für die ausgeschriebene Stelle.', role='motivation', origin='ai', sources=['job']),
                Unit(
                    id='u-p2',
                    text='I developed and managed the weekly reporting dashboard across the entire operations department.',
                    role='experience',
                    origin='ai',
                    sources=['cv:work-1:b1'],
                ),
                Unit(
                    id='u-p3',
                    text='Koordinierte rund 1.200 Lieferungen pro Monat mit Disponenten, Lagerleitung und externen Dienstleistern.',
                    role='experience',
                    origin='ai',
                    sources=['cv:work-1:b2'],
                ),
                Unit(
                    id='u-p4',
                    text='Koordinierte rund 1.200 Lieferungen pro Monat mit Disponenten, Lagerleitung und externen Dienstleistern.',
                    role='bring',
                    origin='ai',
                    sources=['cv:work-1:b2'],
                ),
            ],
        )
        findings = check_document(letter, self.evidence, language='de', profile=self.profile, base_cv=self.base_cv)
        codes_by_unit = {(f.unit_id, f.code) for f in findings}
        self.assertIn(('u-p1', 'placeholder'), codes_by_unit)
        self.assertIn(('u-p2', 'language_mix'), codes_by_unit)
        self.assertIn(('u-p4', 'repetition'), codes_by_unit)

        loanword_letter = _make_letter(
            'de',
            [
                Unit(
                    id='u-p1',
                    text='Koordinierte Stakeholder, Onboarding und KPI-Reporting im Team für nachhaltige Verbesserungen.',
                    role='experience',
                    origin='ai',
                    sources=['cv:work-1:b1'],
                ),
            ],
        )
        lf = check_document(loanword_letter, self.evidence, language='de', profile=self.profile, base_cv=self.base_cv)
        self.assertEqual([f for f in lf if f.code == 'language_mix'], [])

    def test_job_only_units_allow_posting_numbers_while_experience_units_stay_strict(self):
        job = {
            'title': 'Operations Analyst (Ref. 4821)',
            'company_name': 'HarborTech AG',
            'url': 'https://jobs.example.test/operations-analyst-j9999.html',
            'description': 'Support 14 regional warehouses. Requires 5 years of team leadership.',
        }
        letter = _make_letter(
            'en',
            [
                Unit(
                    id='u-p1',
                    text='Supporting 14 regional warehouses appeals to me because reliable scheduling matters daily.',
                    role='motivation',
                    origin='ai',
                    sources=['job'],
                ),
                Unit(
                    id='u-p2',
                    text='I led warehouse operations with 5 years of team leadership.',
                    role='experience',
                    origin='ai',
                    sources=['cv:work-1:b1', 'job'],
                ),
            ],
        )
        letter.subject = Unit(
            id='u-subject',
            text='Application for Operations Analyst – Ref. 4821',
            origin='ai',
            sources=['job'],
        )
        findings = [
            f for f in check_document(letter, self.evidence, language='en', profile=self.profile, base_cv=self.base_cv, job=job)
            if f.code == 'unsupported_number'
        ]
        self.assertEqual([(f.unit_id, f.severity) for f in findings], [('u-p2', 'high')])

        letter.subject = Unit(
            id='u-subject',
            text='Application for Operations Analyst – Ref. 9999',
            origin='ai',
            sources=['job'],
        )
        url_findings = [
            f for f in check_document(letter, self.evidence, language='en', profile=self.profile, base_cv=self.base_cv, job=job)
            if f.code == 'unsupported_number' and f.unit_id == 'u-subject'
        ]
        self.assertEqual(len(url_findings), 1)
        self.assertEqual(url_findings[0].severity, 'high')

    def test_ongoing_language_course_cefr_is_allowed_when_backed_by_evidence_while_claimed_level_stays_flagged(self):
        profile = {
            **self.profile,
            'language_levels': {'Spanish': 'native', 'English': 'C2', 'German': 'B2', 'French': 'A2'},
        }
        evidence = {
            **self.evidence,
            'profile:language_levels': 'Spanish: native, English: C2, German: B2, French: A2',
            'cv:s-sprachen:u3': '• Deutsch – B2 (C1-Kurs laufend)',
        }
        good_letter = _make_letter(
            'de',
            [
                Unit(
                    id='u-p4',
                    text='Im Arbeitsalltag kommuniziere ich auf Englisch (C2) und Deutsch (B2, laufender C1-Kurs).',
                    origin='ai',
                    sources=['profile:language_levels'],
                ),
            ],
        )
        good_findings = [
            f for f in check_document(good_letter, evidence, language='de', profile=profile)
            if f.code == 'sensitive_fact'
        ]
        self.assertEqual(good_findings, [])

        bad_letter = _make_letter(
            'de',
            [
                Unit(
                    id='u-p4',
                    text='Ich beherrsche Deutsch auf C1-Niveau und Englisch auf C2-Niveau.',
                    origin='ai',
                    sources=['profile:language_levels'],
                ),
            ],
        )
        bad_findings = [
            f for f in check_document(bad_letter, evidence, language='de', profile=profile)
            if f.code == 'sensitive_fact'
        ]
        self.assertEqual(len(bad_findings), 1)
        self.assertEqual(bad_findings[0].severity, 'high')


if __name__ == '__main__':
    unittest.main()
