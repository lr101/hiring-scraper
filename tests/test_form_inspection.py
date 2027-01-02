import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hiring_scraper.app import form_inspection


SAMPLE_FORM_HTML = """<!doctype html>
<html lang="de">
<body>
  <header>
    <form role="search" action="/search">
      <input type="search" name="q" placeholder="Suchen" />
    </form>
  </header>
  <main>
    <h1>Portfolio Innovation Manager (m/w/d)</h1>
    <form action="/apply" method="post" enctype="multipart/form-data">
      <label for="first_name">Vorname *</label>
      <input id="first_name" name="first_name" type="text" required />

      <label for="last_name">Nachname *</label>
      <input id="last_name" name="last_name" type="text" required />

      <label for="email">E-Mail *</label>
      <input id="email" name="email" type="email" required />

      <label for="cv_file">Lebenslauf &amp; Anschreiben (PDF)</label>
      <input id="cv_file" name="documents" type="file" />

      <label for="message">Deine Nachricht *</label>
      <p>Erzähl uns bitte etwas von dir.</p>
      <textarea id="message" name="message" maxlength="1500" required></textarea>

      <label for="salary">Gehaltsvorstellung</label>
      <input id="salary" name="salary_expectation" type="text" placeholder="z. B. 55.000 €" />

      <label for="source">Wie bist du auf uns aufmerksam geworden?</label>
      <select id="source" name="referral_source">
        <option value="">Bitte wählen</option>
        <option value="ba">Arbeitsagentur</option>
        <option value="web">Unternehmenswebsite</option>
      </select>

      <label><input type="checkbox" name="privacy" required /> Ich stimme der Datenschutzerklärung zu</label>
      <button type="submit">Bewerbung absenden</button>
    </form>
  </main>
</body>
</html>
"""


class FormInspectionUnitTests(unittest.TestCase):
    def test_extracts_custom_questions_filters_standard_contact_and_detects_du_tone(self):
        inspected = form_inspection.extract_custom_form_questions(
            SAMPLE_FORM_HTML.encode('utf-8'),
            'https://nordlicht.example/jobs/innovation-manager',
            default_language='de',
        )
        self.assertIsNotNone(inspected)
        assert inspected is not None
        self.assertEqual(inspected.tone, 'du')
        self.assertTrue(inspected.has_cover_letter_upload)
        ids = [q['id'] for q in inspected.questions]
        self.assertEqual(ids, ['message', 'salary', 'source'])
        self.assertEqual(inspected.questions[0]['max_length'], 1500)
        self.assertIn('Erzähl uns bitte etwas von dir.', inspected.questions[0]['help_text'])
        self.assertEqual(inspected.questions[2]['options'], ['Arbeitsagentur', 'Unternehmenswebsite'])

    def test_skips_arbeitsagentur_linkedin_and_private_hosts(self):
        with patch('hiring_scraper.app.apply_session._public_host', side_effect=lambda h: h != '127.0.0.1'):
            self.assertFalse(form_inspection.is_inspectable_url('https://www.arbeitsagentur.de/jobsuche/jobdetail/123'))
            self.assertFalse(form_inspection.is_inspectable_url('https://www.linkedin.com/jobs/view/123'))
            self.assertFalse(form_inspection.is_inspectable_url('http://127.0.0.1/apply'))
            self.assertTrue(form_inspection.is_inspectable_url('https://nordlicht.example/jobs/innovation-manager'))

    def test_fails_open_on_bot_challenge_and_login_wall(self):
        captcha_html = b'<html><body><div class="cf-turnstile">Verify you are human</div><form><textarea name="m"></textarea></form></body></html>'
        self.assertIsNone(form_inspection.extract_custom_form_questions(captcha_html, 'https://example.org/apply'))

        login_html = b'<html><body><p>Please log in to apply</p><form><input type="email"/><input type="password"/></form></body></html>'
        self.assertIsNone(form_inspection.extract_custom_form_questions(login_html, 'https://example.org/apply'))

    def test_bounds_extracted_questions_to_max_limit(self):
        fields = '\n'.join(
            f'<label for="q{i}">Custom question {i}</label><input id="q{i}" name="q{i}" type="text" />'
            for i in range(15)
        )
        html = f'<html><body><form><input type="file" name="cv" />{fields}</form></body></html>'.encode('utf-8')
        inspected = form_inspection.extract_custom_form_questions(html, 'https://example.org/apply')
        self.assertIsNotNone(inspected)
        assert inspected is not None
        self.assertEqual(len(inspected.questions), form_inspection.MAX_INSPECTED_QUESTIONS)

    def test_pregenerate_runs_fetch_and_ai_outside_db_and_saves_answers(self):
        class FakeClient:
            def get(self, url):
                return {'state': 'ok', 'final_url': url, 'content_type': 'text/html'}, SAMPLE_FORM_HTML.encode('utf-8')

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.__exit__.return_value = False
        fake_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        fake_profile = SimpleNamespace(id=1, name='Mara', preferences={}, cv=None)
        fake_job = SimpleNamespace(
            id=42,
            title='Portfolio Innovation Manager',
            url='https://nordlicht.example/jobs/innovation-manager',
            location_text='Kiel',
            description='Wir suchen eine Verstärkung.',
            raw_metadata={},
            employer_company=SimpleNamespace(name='Nordlicht'),
            feed=None,
        )
        fake_session.get.side_effect = [fake_profile, fake_job, None]

        def fake_generate(_prompt, _schema):
            return {
                'answers': [
                    {'id': 'message', 'status': 'answered', 'value': 'Hallo liebes Nordlicht-Team!', 'reason': ''},
                    {'id': 'salary', 'status': 'needs_user', 'value': '', 'reason': 'No salary saved.'},
                    {'id': 'source', 'status': 'answered', 'value': 'Arbeitsagentur', 'reason': ''},
                ],
            }

        with patch('hiring_scraper.app.apply_session._public_host', return_value=True), \
                patch('hiring_scraper.app.apply_sessions._document_inventory', return_value={'language': 'de', 'letter': 'Anschreiben'}), \
                patch('hiring_scraper.app.apply_sessions._tailored_cv_text', return_value='CV'), \
                patch('hiring_scraper.app.form_questions.build_form_answer_context', return_value={'language': 'de', 'job': {}, 'applicant': {}}):
            outcome = form_inspection.pregenerate_for_prepared_job(
                1,
                42,
                source_url='https://nordlicht.example/jobs/innovation-manager',
                language='de',
                input_digest='abc123',
                generate=fake_generate,
                client_factory=FakeClient,
                session_factory=lambda: fake_session,
            )

        self.assertTrue(outcome['attempted'])
        self.assertEqual(outcome['questions_found'], 3)
        self.assertEqual(outcome['answers_ready'], 2)
        self.assertEqual(len(outcome['record']['answers']), 3)
        fake_session.commit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
