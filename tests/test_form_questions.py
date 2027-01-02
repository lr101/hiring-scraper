import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from hiring_scraper.app import api, database, form_questions
from hiring_scraper.app.models import Company, Job, JobFeed, UserProfile


class FormQuestionsUnitTests(unittest.TestCase):
    def test_build_form_answer_context_works_with_real_profile_and_job_models(self):
        profile = UserProfile(
            id=1,
            name='Mara',
            preferences={
                'application_details': {
                    'first_name': 'Mara',
                    'last_name': 'Beispiel',
                    'email': 'mara@example.test',
                    'preferences': {
                        'notice_period': 'immediately',
                        'willing_to_relocate': True,
                    },
                },
                'application_personalization': {
                    'personal_story': 'Hintergrund in Produktentwicklung.',
                    'career_goals': 'Innovation im Team vorantreiben.',
                },
            },
        )
        company = Company(id=3, source='manual', source_id='c3', name='Nordlicht GmbH')
        feed = JobFeed(id=4, company_id=3, provider='external_html', feed_url='https://nordlicht-werk.de/jobs')
        feed.company = company
        job = Job(
            id=42,
            feed_id=4,
            external_id='j42',
            title='Innovation Manager',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            location_text='Kiel',
            description='Wir suchen eine kreative Verstärkung.',
            raw_metadata={},
        )
        job.feed = feed
        job.employer_company = company
        session = MagicMock()
        session.get.return_value = None

        ctx = form_questions.build_form_answer_context(
            session,
            profile,
            job,
            language='de',
            cv_text='CV Text',
            letter_text='Anschreiben Text',
        )
        self.assertEqual(ctx['language'], 'de')
        self.assertEqual(ctx['job']['company'], 'Nordlicht GmbH')
        self.assertEqual(ctx['applicant']['contact']['first_name'], 'Mara')
        self.assertEqual(ctx['applicant']['personal_story'], 'Hintergrund in Produktentwicklung.')
        self.assertEqual(ctx['applicant']['application_preferences']['notice_period'], 'immediately')

    def test_sanitize_questions_enforces_bounds_and_clamps_high_max_length(self):
        with self.assertRaises(ValueError):
            form_questions.sanitize_questions([])
        with self.assertRaises(ValueError):
            form_questions.sanitize_questions([{'label': 'Q'}] * (form_questions.MAX_QUESTIONS + 1))
        with self.assertRaises(ValueError):
            form_questions.sanitize_questions([{'label': '   ', 'placeholder': ''}])

        at_limit = form_questions.sanitize_questions([
            {
                'id': f'f{i}',
                'label': f'Question {i}',
                'field_type': 'textarea',
                'options': [f'Opt {j}' for j in range(form_questions.MAX_OPTIONS + 5)],
                'max_length': 5000,
            }
            for i in range(form_questions.MAX_QUESTIONS)
        ])
        self.assertEqual(len(at_limit), form_questions.MAX_QUESTIONS)
        self.assertEqual(len(at_limit[0].options), form_questions.MAX_OPTIONS)
        self.assertEqual(at_limit[0].max_length, form_questions.MAX_ANSWER_CHARS)

    def test_detect_form_tone_prioritizes_explicit_formal_question_over_informal_posting(self):
        self.assertEqual(
            form_questions.detect_form_tone(
                ['Warum möchten Sie bei uns arbeiten?'],
                job_description='Wir duzen uns im Team. Erzähl uns von dir, dein Weg zu uns.',
            ),
            'sie',
        )
        self.assertEqual(
            form_questions.detect_form_tone(['Deine Nachricht * Erzähl uns bitte etwas von dir.']),
            'du',
        )
        self.assertEqual(
            form_questions.detect_form_tone(['Tell us about yourself and why you want to join our team.'], default_language='en'),
            'en',
        )
        self.assertEqual(
            form_questions.detect_form_tone(['Message'], explicit_tone='du'),
            'du',
        )

    def test_consent_radio_options_and_sensitive_fields_never_call_model(self):
        called = False

        def fail_generate(_prompt, _schema):
            nonlocal called
            called = True
            return {'answers': []}

        result = form_questions.answer_form_questions(
            {'language': 'de', 'job': {'title': 'PM'}, 'applicant': {}},
            [
                {'id': 'q1', 'label': 'Preference', 'field_type': 'radio', 'options': ['I agree to data retention', 'No thanks']},
                {'id': 'q2', 'label': 'May we store your personal data for future vacancies?', 'field_type': 'radio', 'options': ['Yes', 'No']},
                {'id': 'privacy', 'label': 'Ich stimme der Datenschutzerklärung zu', 'field_type': 'checkbox'},
                {'id': 'pw', 'label': 'Passwort für Ihr Bewerberkonto', 'field_type': 'text'},
            ],
            generate=fail_generate,
        )
        self.assertFalse(called)
        self.assertEqual([item['status'] for item in result['answers']], ['needs_user', 'needs_user', 'needs_user', 'needs_user'])
        self.assertEqual([item['value'] for item in result['answers']], ['', '', '', ''])

    def test_deterministic_answers_enforce_country_currency_semantics_types_and_real_dates(self):
        called = False

        def fail_generate(_prompt, _schema):
            nonlocal called
            called = True
            return {'answers': []}

        context = {
            'language': 'en',
            'job': {'title': 'Product Manager'},
            'applicant': {
                'application_preferences': {
                    'authorized_to_work': True,
                    'authorization_country': 'DE',
                    'sponsorship_required': False,
                    'salary_amount': 60000,
                    'salary_currency': 'EUR',
                    'salary_period': 'year',
                    'notice_period': '3 months',
                    'willing_to_relocate': True,
                    'willing_to_work_onsite': True,
                },
            },
        }
        batch_a = [
            {'id': 'verify_perm', 'label': 'Do you authorize us to verify your work authorization in Germany?', 'field_type': 'select', 'options': ['Yes', 'No']},
            {'id': 'acme_validate', 'label': 'Do you authorize Acme to validate your work authorization in Germany?', 'field_type': 'select', 'options': ['Yes', 'No']},
            {'id': 'confirm_decl', 'label': 'I confirm I am authorized to work in Germany', 'field_type': 'select', 'options': ['Yes', 'No']},
            {'id': 'certify_perm', 'label': 'I hereby certify I am authorized to work in Germany', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'company_check', 'label': 'Do you authorize the company to check your work authorization in Germany?', 'field_type': 'select', 'options': ['Yes', 'No']},
            {'id': 'perm_permit', 'label': 'Do you hold a permanent work permit in Germany?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_be', 'label': 'Work authorization (BE)', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_ca', 'label': 'Authorized to work in Canada?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_nl', 'label': 'Authorized to work in NL?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_neg', 'label': 'Are you not authorized to work in Germany?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_citizen_opt', 'label': 'Authorized to work in Germany?', 'field_type': 'select', 'options': ['Yes, I am a German citizen', 'No']},
            {'id': 'auth_us', 'label': 'Authorized to work in the US?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_u_s', 'label': 'Authorized to work in the U.S.?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'need_permit', 'label': 'Do you need a work permit in Germany?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'auth_de_no_spons', 'label': 'Authorized to work in Germany without sponsorship?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'work_no_spons', 'label': 'Can you work without sponsorship?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'req_spons', 'label': 'Do you require visa sponsorship?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'reloc_assist', 'label': 'Do you require relocation assistance?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'reloc_willing', 'label': 'Are you willing to relocate?', 'field_type': 'radio', 'options': ['Yes', 'No']},
        ]
        batch_b = [
            {'id': 'onsite_disab', 'label': 'Do you need on-site accommodations for a disability?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'onsite_willing', 'label': 'Are you willing to work on-site?', 'field_type': 'radio', 'options': ['Yes', 'No']},
            {'id': 'curr_sal', 'label': 'Current annual salary in USD', 'field_type': 'number'},
            {'id': 'exp_usd', 'label': 'Expected annual salary in USD', 'field_type': 'number'},
            {'id': 'exp_inr', 'label': 'Expected annual salary in INR', 'field_type': 'number'},
            {'id': 'exp_kes', 'label': 'Expected annual salary in KES', 'field_type': 'number'},
            {'id': 'exp_bdt', 'label': 'Expected annual salary in BDT', 'field_type': 'number'},
            {'id': 'exp_bhd', 'label': 'Expected annual salary in BHD', 'field_type': 'number'},
            {'id': 'exp_pln_sym', 'label': 'Expected annual salary (zł)', 'field_type': 'number'},
            {'id': 'exp_ngn_sym', 'label': 'Expected annual salary (₦)', 'field_type': 'number'},
            {'id': 'exp_eur_wk', 'label': 'Expected salary (EUR/week)', 'field_type': 'number'},
            {'id': 'exp_eur', 'label': 'Expected annual salary in EUR', 'field_type': 'number'},
            {'id': 'notice_wks', 'label': 'Notice period in weeks', 'field_type': 'number'},
            {'id': 'onsite_days', 'label': 'How many days on-site per week?', 'field_type': 'number'},
            {'id': 'licence_empty', 'label': 'Do you hold a driving licence?', 'field_type': 'text'},
            {'id': 'citizen_q', 'label': 'Are you a German citizen?', 'field_type': 'radio', 'options': ['Yes', 'No']},
        ]
        res_a = form_questions.answer_form_questions(context, batch_a, generate=fail_generate)
        res_b = form_questions.answer_form_questions(context, batch_b, generate=fail_generate)
        self.assertFalse(called)
        by_id = {item['id']: item for item in [*res_a['answers'], *res_b['answers']]}
        for must_need_user in (
            'verify_perm', 'acme_validate', 'confirm_decl', 'certify_perm', 'company_check',
            'perm_permit', 'auth_be', 'auth_ca', 'auth_nl', 'auth_neg',
            'auth_citizen_opt', 'auth_us', 'auth_u_s', 'need_permit', 'reloc_assist', 'onsite_disab',
            'curr_sal', 'exp_usd', 'exp_inr', 'exp_kes', 'exp_bdt', 'exp_bhd', 'exp_pln_sym',
            'exp_ngn_sym', 'exp_eur_wk', 'notice_wks', 'onsite_days', 'licence_empty', 'citizen_q',
        ):
            with self.subTest(qid=must_need_user):
                self.assertEqual(by_id[must_need_user]['status'], 'needs_user')
        self.assertEqual(by_id['auth_de_no_spons']['status'], 'answered')
        self.assertEqual(by_id['auth_de_no_spons']['value'], 'Yes')
        self.assertEqual(by_id['work_no_spons']['status'], 'answered')
        self.assertEqual(by_id['work_no_spons']['value'], 'Yes')
        self.assertEqual(by_id['req_spons']['status'], 'answered')
        self.assertEqual(by_id['req_spons']['value'], 'No')
        self.assertEqual(by_id['reloc_willing']['status'], 'answered')
        self.assertEqual(by_id['reloc_willing']['value'], 'Yes')
        self.assertEqual(by_id['onsite_willing']['status'], 'answered')
        self.assertEqual(by_id['onsite_willing']['value'], 'Yes')
        self.assertEqual(by_id['exp_eur']['status'], 'answered')
        self.assertEqual(by_id['exp_eur']['value'], '60000')

        date_res = form_questions.answer_form_questions(
            {'language': 'en', 'job': {'title': 'PM'}, 'applicant': {}},
            [
                {'id': 'bad_date', 'label': 'Graduation date', 'field_type': 'date'},
                {'id': 'good_date', 'label': 'Preferred interview date', 'field_type': 'date'},
            ],
            generate=lambda _p, _s: {
                'answers': [
                    {'id': 'bad_date', 'status': 'answered', 'value': '2026-02-31', 'reason': ''},
                    {'id': 'good_date', 'status': 'answered', 'value': '2026-02-28', 'reason': ''},
                ],
            },
        )
        date_by_id = {item['id']: item for item in date_res['answers']}
        self.assertEqual(date_by_id['bad_date']['status'], 'needs_user')
        self.assertEqual(date_by_id['good_date']['status'], 'answered')
        self.assertEqual(date_by_id['good_date']['value'], '2026-02-28')

    def test_missing_structured_facts_return_needs_user_without_model_hallucination(self):
        called = False

        def hallucinating_generate(_prompt, _schema):
            nonlocal called
            called = True
            return {'answers': [{'id': 'salary', 'status': 'answered', 'value': '70000', 'reason': ''}]}

        result = form_questions.answer_form_questions(
            {'language': 'de', 'job': {'title': 'PM'}, 'applicant': {'application_preferences': {}}},
            [
                {'id': 'salary', 'label': 'Gehaltsvorstellung', 'field_type': 'text', 'max_length': 4},
                {'id': 'notice', 'label': 'Kündigungsfrist', 'field_type': 'text'},
                {'id': 'reloc', 'label': 'Bist du umzugsbereit?', 'field_type': 'radio', 'options': ['Ja', 'Nein']},
            ],
            generate=hallucinating_generate,
        )
        self.assertFalse(called)
        self.assertEqual([item['status'] for item in result['answers']], ['needs_user', 'needs_user', 'needs_user'])
        self.assertEqual([item['value'] for item in result['answers']], ['', '', ''])

    def test_rejects_oversized_factual_and_invalid_numeric_answers_instead_of_truncating(self):
        def fake_generate(_prompt, _schema):
            return {
                'answers': [
                    {'id': 'years', 'status': 'answered', 'value': 'about five', 'reason': ''},
                    {'id': 'code', 'status': 'answered', 'value': 'ABCDE', 'reason': ''},
                    {'id': 'source', 'status': 'answered', 'value': 'LinkedIn Extended', 'reason': ''},
                ],
            }

        result = form_questions.answer_form_questions(
            {'language': 'en', 'job': {'title': 'PM'}, 'applicant': {}},
            [
                {'id': 'years', 'label': 'Years of CAD experience', 'field_type': 'number'},
                {'id': 'code', 'label': 'Referral code', 'field_type': 'text', 'max_length': 3},
                {'id': 'source', 'label': 'How did you hear about us?', 'field_type': 'select', 'options': ['LinkedIn', 'Website'], 'max_length': 8},
            ],
            generate=fake_generate,
        )
        by_id = {item['id']: item for item in result['answers']}
        self.assertEqual(by_id['years']['status'], 'needs_user')
        self.assertEqual(by_id['code']['status'], 'needs_user')
        self.assertEqual(by_id['source']['status'], 'needs_user')

    def test_endpoint_rejects_closed_job_rolls_back_before_ai_and_sets_no_store(self):
        fake_session = MagicMock()
        fake_session.get.return_value = None
        fake_profile = UserProfile(id=1, name='Mara', preferences={})
        closed_job = Job(
            id=42,
            feed_id=1,
            external_id='42',
            title='Innovation Manager',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            description='Erzähl uns von dir.',
            raw_metadata={},
            is_active=False,
        )
        open_job = Job(
            id=43,
            feed_id=1,
            external_id='43',
            title='Innovation Manager',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            description='Erzähl uns von dir.',
            raw_metadata={},
            is_active=True,
        )
        open_job.employer_company = Company(id=1, source='manual', source_id='c1', name='Nordlicht')

        events: list[str] = []
        fake_session.rollback.side_effect = lambda: events.append('rollback')

        def fake_answer(context, raw_questions, **kwargs):
            events.append('answer')
            return {
                'tone': 'du',
                'answers': [{
                    'id': raw_questions[0]['id'],
                    'label': raw_questions[0]['label'],
                    'value': 'Hallo liebes Nordlicht-Team!',
                    'status': 'answered',
                    'reason': '',
                    'tone': 'du',
                }],
                'provider': 'claude',
                'model': 'sonnet',
            }

        def override_session():
            yield fake_session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        with patch('hiring_scraper.app.apply_sessions.require_profile', return_value=fake_profile), \
                patch('hiring_scraper.app.auto_apply._load_job', return_value=closed_job):
            closed_res = client.post(
                '/api/v1/profiles/1/jobs/42/form-answers',
                json={'questions': [{'id': 'q1', 'label': 'Erzähl uns bitte etwas von dir'}]},
            )
        self.assertEqual(closed_res.status_code, 409)

        with patch('hiring_scraper.app.apply_sessions.require_profile', return_value=fake_profile), \
                patch('hiring_scraper.app.auto_apply._load_job', return_value=open_job), \
                patch('hiring_scraper.app.apply_sessions._document_inventory', return_value={'language': 'de', 'letter': 'Anschreiben', 'files': {'cover_letter': ('a.pdf', b'%PDF')}}), \
                patch('hiring_scraper.app.apply_sessions._tailored_cv_text', return_value='CV text'), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True, 'provider': 'claude', 'model': 'sonnet'}), \
                patch('hiring_scraper.app.form_questions.answer_form_questions', side_effect=fake_answer):
            response = client.post(
                '/api/v1/profiles/1/jobs/43/form-answers',
                json={
                    'questions': [{'id': 'q1', 'label': 'Erzähl uns bitte etwas von dir', 'max_length': 5000}],
                    'has_cover_letter_upload': True,
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get('cache-control'), 'no-store')
        self.assertEqual(events, ['rollback', 'answer'])
        self.assertEqual(response.json()['answers'][0]['value'], 'Hallo liebes Nordlicht-Team!')

        oversized_option = client.post(
            '/api/v1/profiles/1/jobs/43/form-answers',
            json={'questions': [{'id': 'q1', 'label': 'Quelle', 'options': ['x' * 300]}]},
        )
        self.assertEqual(oversized_option.status_code, 422)


if __name__ == '__main__':
    unittest.main()
