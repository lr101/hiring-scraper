import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hiring_scraper.app import form_inspection
from hiring_scraper.app.models import ApplicationFormAnswers, Company, Job, JobFeed, UserProfile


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
      <input id="cv_file" name="documents" type="file" accept=".pdf,application/pdf" />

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
        outcome = form_inspection.extract_custom_form_questions_with_status(
            SAMPLE_FORM_HTML.encode('utf-8'),
            'https://nordlicht-werk.de/jobs/innovation-manager?token=secret#section',
            default_language='de',
        )
        self.assertEqual(outcome.outcome, 'ok')
        inspected = outcome.form
        self.assertIsNotNone(inspected)
        assert inspected is not None
        self.assertEqual(inspected.source_url, 'https://nordlicht-werk.de/jobs/innovation-manager')
        self.assertEqual(inspected.tone, 'du')
        self.assertTrue(inspected.has_cover_letter_upload)
        ids = [q['id'] for q in inspected.questions]
        self.assertEqual(ids, ['message', 'salary', 'source'])

    def test_rejects_newsletter_feedback_and_password_forms_with_textareas(self):
        newsletter = b"""<html><body>
          <form class="newsletter-form" action="/newsletter">
            <label for="em">Newsletter abonnieren</label>
            <input id="em" type="email" />
            <label for="fb">Feedback zur Website</label>
            <textarea id="fb" name="feedback"></textarea>
          </form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(newsletter, 'https://nordlicht-werk.de/jobs').outcome,
            'no_custom_fields',
        )

        password_form = b"""<html><body>
          <form action="/reset">
            <input type="email" name="email" />
            <input type="password" name="password" />
            <label for="note">Support note</label>
            <textarea id="note" name="note"></textarea>
          </form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(password_form, 'https://nordlicht-werk.de/jobs').outcome,
            'no_custom_fields',
        )

    def test_photo_only_file_input_does_not_claim_cover_letter_upload(self):
        html = b"""<html><body><form action="/apply">
          <label for="photo">Bewerbungsfoto</label>
          <input id="photo" type="file" accept="image/*" />
          <label for="cv">Lebenslauf</label>
          <input id="cv" type="file" accept="application/pdf" />
          <label for="msg">Deine Nachricht</label>
          <textarea id="msg" name="msg"></textarea>
        </form></body></html>"""
        inspected = form_inspection.extract_custom_form_questions(html, 'https://nordlicht-werk.de/apply')
        self.assertIsNotNone(inspected)
        assert inspected is not None
        self.assertFalse(inspected.has_cover_letter_upload)

    def test_blocks_redirect_into_disallowed_domain_before_contacting_it(self):
        visited: list[str] = []

        class RedirectingClient:
            def _raw(self, url):
                visited.append(url)
                if 'nordlicht-werk.de' in url:
                    return {'state': 'ok', 'status': 302, 'location': 'https://www.linkedin.com/jobs/view/123'}, b''
                return {'state': 'ok', 'status': 200, 'content_type': 'text/html'}, SAMPLE_FORM_HTML.encode('utf-8')

        with patch('hiring_scraper.app.apply_session._public_host', return_value=True):
            outcome = form_inspection.inspect_public_form_with_status(
                'https://nordlicht-werk.de/apply',
                client_factory=RedirectingClient,
            )
        self.assertEqual(outcome.outcome, 'uninspectable_url')
        self.assertEqual(visited, ['https://nordlicht-werk.de/apply'])

    def test_fails_open_with_explicit_outcomes_on_bot_challenge_and_login_wall(self):
        captcha_html = b'<html><body><div class="cf-turnstile">Verify you are human</div><form><textarea name="m"></textarea></form></body></html>'
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(captcha_html, 'https://nordlicht-werk.de/apply').outcome,
            'bot_challenge',
        )

        login_html = b'<html><body><p>Please log in to apply</p><form><input type="email"/><input type="password"/></form></body></html>'
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(login_html, 'https://nordlicht-werk.de/apply').outcome,
            'login_wall',
        )

    def test_fenced_save_refuses_stale_overwrite_and_freshness_rejects_outdated_answers(self):
        newer_ts = datetime(2027, 1, 2, 12, 5, tzinfo=timezone.utc)
        older_started = newer_ts - timedelta(minutes=2)
        existing = ApplicationFormAnswers(
            profile_id=1,
            job_id=42,
            source_url='https://nordlicht-werk.de/apply',
            tone='du',
            has_cover_letter_upload=True,
            input_digest='old-digest',
            questions=[],
            answers=[{'id': 'm', 'label': 'Message', 'value': 'Old', 'status': 'answered'}],
            updated_at=newer_ts,
        )
        session = MagicMock()
        session.get.return_value = existing

        written = form_inspection.save_form_answers(
            session,
            profile_id=1,
            job_id=42,
            source_url='https://nordlicht-werk.de/apply',
            tone='du',
            has_cover_letter_upload=True,
            input_digest='stale',
            questions=[],
            answers=[],
            started_at=older_started,
        )
        self.assertIsNone(written)

        profile = UserProfile(id=1, name='Mara', preferences={'application_details': {'first_name': 'Mara'}})
        job = Job(id=42, feed_id=1, external_id='42', title='PM', url='https://nordlicht-werk.de/apply', raw_metadata={})
        loaded_stale = form_inspection.load_saved_form_answers(
            session,
            1,
            42,
            profile=profile,
            job=job,
            expected_source_url='https://nordlicht-werk.de/apply',
        )
        self.assertIsNone(loaded_stale)

    def test_pregenerate_uses_real_context_builder_and_commits_cleanly(self):
        class FakeClient:
            def _raw(self, url):
                return {'state': 'ok', 'status': 200, 'content_type': 'text/html'}, SAMPLE_FORM_HTML.encode('utf-8')

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.__exit__.return_value = False
        fake_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        fake_profile = UserProfile(
            id=1,
            name='Mara',
            preferences={'application_personalization': {'personal_story': 'Kreativ und analytisch.'}},
        )
        company = Company(id=1, source='manual', source_id='c1', name='Nordlicht')
        feed = JobFeed(id=1, company_id=1, provider='external_html', feed_url='https://nordlicht-werk.de/jobs')
        feed.company = company
        fake_job = Job(
            id=42,
            feed_id=1,
            external_id='42',
            title='Portfolio Innovation Manager',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            location_text='Kiel',
            description='Wir suchen eine Verstärkung.',
            raw_metadata={},
        )
        fake_job.feed = feed
        fake_job.employer_company = company
        fake_session.get.side_effect = [fake_profile, fake_job, None, None]

        def fake_generate(_prompt, _schema):
            return {
                'answers': [
                    {'id': 'message', 'status': 'answered', 'value': 'Hallo liebes Nordlicht-Team!', 'reason': ''},
                    {'id': 'source', 'status': 'answered', 'value': 'Arbeitsagentur', 'reason': ''},
                ],
            }

        with patch('hiring_scraper.app.apply_session._public_host', return_value=True), \
                patch('hiring_scraper.app.apply_sessions._document_inventory', return_value={'language': 'de', 'letter': 'Anschreiben', 'files': {'cover_letter': ('a.pdf', b'%PDF')}}), \
                patch('hiring_scraper.app.apply_sessions._tailored_cv_text', return_value='CV'):
            outcome = form_inspection.pregenerate_for_prepared_job(
                1,
                42,
                source_url='https://nordlicht-werk.de/jobs/innovation-manager',
                language='de',
                generate=fake_generate,
                client_factory=FakeClient,
                session_factory=lambda: fake_session,
            )

        self.assertTrue(outcome['attempted'])
        self.assertEqual(outcome['outcome'], 'ok')
        self.assertEqual(outcome['questions_found'], 3)
        self.assertEqual(outcome['answers_ready'], 2)
        by_id = {item['id']: item for item in outcome['record']['answers']}
        self.assertEqual(by_id['salary']['status'], 'needs_user')
        fake_session.commit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
