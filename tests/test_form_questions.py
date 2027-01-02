import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from hiring_scraper.app import api, database, form_questions


class FormQuestionsUnitTests(unittest.TestCase):
    def test_sanitize_questions_enforces_bounds_and_limits(self):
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
                'max_length': 99999,
            }
            for i in range(form_questions.MAX_QUESTIONS)
        ])
        self.assertEqual(len(at_limit), form_questions.MAX_QUESTIONS)
        self.assertEqual(len(at_limit[0].options), form_questions.MAX_OPTIONS)
        self.assertEqual(at_limit[0].max_length, form_questions.MAX_ANSWER_CHARS)

    def test_detect_form_tone_distinguishes_german_du_sie_and_english(self):
        self.assertEqual(
            form_questions.detect_form_tone(['Deine Nachricht * Erzähl uns bitte etwas von dir.']),
            'du',
        )
        self.assertEqual(
            form_questions.detect_form_tone(['Ihre Nachricht', 'Bitte teilen Sie uns Ihren frühesten Eintrittstermin mit.']),
            'sie',
        )
        self.assertEqual(
            form_questions.detect_form_tone(['Tell us about yourself and why you want to join our team.'], default_language='en'),
            'en',
        )
        self.assertEqual(
            form_questions.detect_form_tone(['Message'], explicit_tone='du'),
            'du',
        )

    def test_restricted_consent_and_sensitive_fields_never_call_model(self):
        called = False

        def fail_generate(_prompt, _schema):
            nonlocal called
            called = True
            return {'answers': []}

        result = form_questions.answer_form_questions(
            {'language': 'de', 'job': {'title': 'PM'}, 'applicant': {}},
            [
                {'id': 'privacy', 'label': 'Ich stimme der Datenschutzerklärung zu', 'field_type': 'checkbox'},
                {'id': 'pw', 'label': 'Passwort für Ihr Bewerberkonto', 'field_type': 'text'},
            ],
            generate=fail_generate,
        )
        self.assertFalse(called)
        self.assertEqual([item['status'] for item in result['answers']], ['needs_user', 'needs_user'])
        self.assertEqual([item['value'] for item in result['answers']], ['', ''])

    def test_validates_options_max_length_and_missing_facts(self):
        captured = {}

        def fake_generate(prompt, schema):
            captured['prompt'] = prompt
            captured['schema'] = schema
            return {
                'answers': [
                    {
                        'id': 'intro',
                        'status': 'answered',
                        'value': 'Hallo liebes Team,\n\nich bin Mara und wohne in Beispielstadt.',
                        'reason': '',
                    },
                    {
                        'id': 'relocate',
                        'status': 'answered',
                        'value': 'ja, gerne',
                        'reason': '',
                    },
                    {
                        'id': 'source',
                        'status': 'answered',
                        'value': 'Invented Option',
                        'reason': '',
                    },
                    {
                        'id': 'salary',
                        'status': 'needs_user',
                        'value': '70000',
                        'reason': 'No salary expectation saved in profile.',
                    },
                ],
            }

        context = {
            'language': 'de',
            'job': {'title': 'Portfolio Innovation Manager', 'company': 'Nordlicht', 'description': 'Wir duzen uns.'},
            'applicant': {'personal_story': 'Beispielstadt, Hintergrund in Produktentwicklung.'},
        }
        result = form_questions.answer_form_questions(
            context,
            [
                {
                    'id': 'intro',
                    'label': 'Deine Nachricht * Erzähl uns bitte etwas von dir.',
                    'field_type': 'textarea',
                    'max_length': 50,
                },
                {
                    'id': 'relocate',
                    'label': 'Bist du umzugsbereit?',
                    'field_type': 'select',
                    'options': ['Ja, gerne', 'Nein'],
                },
                {
                    'id': 'source',
                    'label': 'Wie hast du von uns erfahren?',
                    'field_type': 'select',
                    'options': ['LinkedIn', 'Empfehlung'],
                },
                {
                    'id': 'salary',
                    'label': 'Gehaltsvorstellung',
                    'field_type': 'text',
                },
            ],
            has_cover_letter_upload=True,
            generate=fake_generate,
        )
        self.assertEqual(result['tone'], 'du')
        self.assertIn('personal_story', captured['prompt'])
        self.assertIn('"has_cover_letter_upload": true', captured['prompt'])
        by_id = {item['id']: item for item in result['answers']}
        self.assertEqual(by_id['intro']['status'], 'answered')
        self.assertLessEqual(len(by_id['intro']['value']), 50)
        self.assertEqual(by_id['relocate']['status'], 'answered')
        self.assertEqual(by_id['relocate']['value'], 'Ja, gerne')
        self.assertEqual(by_id['source']['status'], 'needs_user')
        self.assertEqual(by_id['source']['value'], '')
        self.assertEqual(by_id['salary']['status'], 'needs_user')
        self.assertEqual(by_id['salary']['value'], '')

    def test_endpoint_rolls_back_session_before_ai_call_and_returns_answers(self):
        fake_session = MagicMock()
        fake_profile = SimpleNamespace(id=1, name='Mara', preferences={}, cv=None)
        fake_job = SimpleNamespace(
            id=42,
            title='Portfolio Innovation Manager',
            url='https://nordlicht.example/jobs/innovation-manager',
            location_text='Kiel',
            description='Erzähl uns von dir.',
            raw_metadata={},
            employer_company=SimpleNamespace(name='Nordlicht'),
            feed=None,
        )
        events: list[str] = []

        def track_rollback():
            events.append('rollback')

        fake_session.rollback.side_effect = track_rollback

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
                patch('hiring_scraper.app.auto_apply._load_job', return_value=fake_job), \
                patch('hiring_scraper.app.apply_sessions._document_inventory', return_value={'language': 'de', 'letter': 'Anschreiben'}), \
                patch('hiring_scraper.app.apply_sessions._tailored_cv_text', return_value='CV text'), \
                patch('hiring_scraper.app.form_questions.build_form_answer_context', return_value={'language': 'de', 'job': {}, 'applicant': {}}), \
                patch('hiring_scraper.app.codex_runtime.status', return_value={'enabled': True, 'provider': 'claude', 'model': 'sonnet'}), \
                patch('hiring_scraper.app.form_questions.answer_form_questions', side_effect=fake_answer):
            response = client.post(
                '/api/v1/profiles/1/jobs/42/form-answers',
                json={
                    'questions': [{'id': 'q1', 'label': 'Erzähl uns bitte etwas von dir'}],
                    'has_cover_letter_upload': True,
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(events, ['rollback', 'answer'])
        payload = response.json()
        self.assertEqual(payload['job_id'], 42)
        self.assertEqual(payload['tone'], 'du')
        self.assertEqual(payload['answers'][0]['value'], 'Hallo liebes Nordlicht-Team!')


if __name__ == '__main__':
    unittest.main()
