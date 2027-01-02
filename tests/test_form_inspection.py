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
            <label for="em">Career Newsletter abonnieren</label>
            <input id="em" type="email" />
            <input id="nm" type="text" placeholder="Name" />
            <label for="fb">Feedback zur Karriere-Website</label>
            <textarea id="fb" name="feedback"></textarea>
          </form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(newsletter, 'https://nordlicht-werk.de/jobs').outcome,
            'no_static_form',
        )

        newsletter_with_attach = b"""<html><body>
          <form class="newsletter-form" action="/newsletter">
            <label for="em">Newsletter abonnieren</label>
            <input id="em" type="email" />
            <input type="file" name="attachments" />
            <label for="fb">Feedback</label>
            <textarea id="fb" name="feedback"></textarea>
          </form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(newsletter_with_attach, 'https://nordlicht-werk.de/jobs').outcome,
            'no_static_form',
        )

        password_with_file = b"""<html><body>
          <form action="/register">
            <input type="email" name="email" />
            <input type="password" name="password" />
            <input type="file" name="cv" accept=".pdf" />
            <label for="note">Support note</label>
            <textarea id="note" name="note"></textarea>
          </form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(password_with_file, 'https://nordlicht-werk.de/jobs').outcome,
            'no_static_form',
        )

        js_shell = b'<html><body><div id="root"></div><noscript>Please enable JavaScript</noscript></body></html>'
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(js_shell, 'https://nordlicht-werk.de/jobs/1').outcome,
            'no_static_form',
        )
        unavailable = b'<html><body><h1>Service temporarily unavailable</h1></body></html>'
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(unavailable, 'https://nordlicht-werk.de/jobs/1').outcome,
            'fetch_failed',
        )
        unavailable_with_cv = b"""<html><body>
          <h1>Service temporarily unavailable</h1>
          <form action="/apply"><input type="file" name="cv" accept=".pdf" /></form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(unavailable_with_cv, 'https://nordlicht-werk.de/jobs/1').outcome,
            'fetch_failed',
        )
        js_required_with_cv = b"""<html><body>
          <noscript>Please enable JavaScript</noscript>
          <form action="/apply"><input type="file" name="cv" accept=".pdf" /></form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(js_required_with_cv, 'https://nordlicht-werk.de/jobs/1').outcome,
            'fetch_failed',
        )

        standard_only_app = b"""<html><body>
          <form action="/apply">
            <label for="fn">Vorname</label><input id="fn" type="text" />
            <label for="em">E-Mail</label><input id="em" type="email" />
            <label for="cv">Lebenslauf</label><input id="cv" type="file" accept=".pdf" />
          </form>
        </body></html>"""
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(standard_only_app, 'https://nordlicht-werk.de/jobs/1').outcome,
            'no_custom_fields',
        )

    def test_rejects_consent_fieldset_select_and_handles_malformed_maxlength_and_partial_scan(self):
        html = """<html><body><form action="/apply">
          <input id="cv" name="cv_upload" type="file" accept="application/pdf" multiple />
          <fieldset>
            <legend>CV and attachments</legend>
            <label for="photo">Bewerbungsfoto</label>
            <input id="photo" name="bewerbungsfoto_upload" type="file" multiple />
          </fieldset>
          <fieldset>
            <legend>Privacy consent</legend>
            <label for="keep">Choice</label>
            <select id="keep" name="keep">
              <option value="yes">Yes</option>
              <option value="no">No</option>
            </select>
          </fieldset>
          <label for="msg">Deine Nachricht</label>
          <textarea id="msg" name="msg" maxlength="²"></textarea>
        </form></body></html>""".encode('utf-8')
        outcome = form_inspection.extract_custom_form_questions_with_status(html, 'https://nordlicht-werk.de/apply')
        self.assertEqual(outcome.outcome, 'ok')
        assert outcome.form is not None
        self.assertFalse(outcome.form.has_cover_letter_upload)
        self.assertEqual([q['id'] for q in outcome.form.questions], ['msg'])
        self.assertNotIn('max_length', outcome.form.questions[0])

        many_inputs = ''.join(f'<input type="hidden" name="h{i}" />' for i in range(form_inspection.MAX_FORM_CONTROLS))
        partial_html = (
            '<html><body><form action="/apply">'
            + '<label for="cv">Lebenslauf</label><input id="cv" type="file" accept=".pdf" />'
            + '<label for="early">Erzähl uns etwas von dir</label><textarea id="early" name="early"></textarea>'
            + many_inputs
            + '</form></body></html>'
        ).encode('utf-8')
        partial_outcome = form_inspection.extract_custom_form_questions_with_status(
            partial_html, 'https://nordlicht-werk.de/apply',
        )
        self.assertEqual(partial_outcome.outcome, 'partial_scan')

        oversized_html = (
            '<html><body>'
            + ('<div>' + ('a' * 1000) + '</div>') * 1502
            + '<form action="/apply"><input type="file" name="cv" /><textarea name="msg" placeholder="Deine Nachricht"></textarea></form>'
            + '</body></html>'
        ).encode('utf-8')
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(oversized_html, 'https://nordlicht-werk.de/apply').outcome,
            'partial_scan',
        )

        many_nodes_html = ('<html><body>' + '<span></span>' * 60050 + '</body></html>').encode('utf-8')
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(many_nodes_html, 'https://nordlicht-werk.de/apply').outcome,
            'partial_scan',
        )

        two_forms_html = (
            '<html><body>'
            '<form action="/apply"><input type="file" name="cv" />'
            + ''.join(f'<textarea name="q{i}" placeholder="Question {i}"></textarea>' for i in range(9))
            + '</form>'
            '<form action="/apply2">'
            + ''.join(f'<input type="hidden" name="h{i}" />' for i in range(form_inspection.MAX_FORM_CONTROLS + 5))
            + '</form></body></html>'
        ).encode('utf-8')
        self.assertEqual(
            form_inspection.extract_custom_form_questions_with_status(two_forms_html, 'https://nordlicht-werk.de/apply').outcome,
            'partial_scan',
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
        from sqlalchemy.dialects import postgresql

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
            status='ok',
            generation=2,
            updated_at=newer_ts,
        )
        session = MagicMock()
        session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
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

        pg_upsert = str(
            form_inspection._build_fenced_save_statement(
                profile_id=1,
                job_id=42,
                clean_url='https://nordlicht-werk.de/apply',
                tone='du',
                has_cover_letter_upload=True,
                input_digest='d1',
                questions=[],
                answers=[],
                status='ok',
                now=newer_ts,
                started_at=older_started,
                expected_generation=None,
                expected_lease_token=None,
            ).compile(dialect=postgresql.dialect()),
        )
        self.assertIn('WHERE application_form_answers.updated_at <=', pg_upsert)

        pg_gen_update = str(
            form_inspection._build_fenced_save_statement(
                profile_id=1,
                job_id=42,
                clean_url='https://nordlicht-werk.de/apply',
                tone='du',
                has_cover_letter_upload=True,
                input_digest='d1',
                questions=[],
                answers=[],
                status='ok',
                now=newer_ts,
                started_at=None,
                expected_generation=2,
                expected_lease_token='tok-1',
            ).compile(dialect=postgresql.dialect()),
        )
        self.assertIn('application_form_answers.generation =', pg_gen_update)
        self.assertIn('application_form_answers.lease_token =', pg_gen_update)
        self.assertIn('application_form_answers.available_at >', pg_gen_update)

        lock_stmts = [
            str(stmt.compile(dialect=postgresql.dialect()))
            for stmt in form_inspection._publish_lock_statements(1, 42)
        ]
        self.assertIn('FOR SHARE', lock_stmts[0])
        self.assertNotIn('KEY SHARE', lock_stmts[0])
        self.assertIn('FOR SHARE', lock_stmts[1])
        self.assertNotIn('KEY SHARE', lock_stmts[1])
        self.assertIn('FOR UPDATE', lock_stmts[2])

        patched_factory = MagicMock()
        patched_session = MagicMock()
        patched_session.__enter__.return_value = patched_session
        patched_session.__exit__.return_value = False
        patched_session.scalars.return_value.first.return_value = None
        patched_factory.return_value = patched_session
        with patch.object(form_inspection, 'SessionLocal', patched_factory):
            self.assertFalse(form_inspection.process_form_inspection_once())
        patched_factory.assert_called_once()

        expired_row = ApplicationFormAnswers(
            profile_id=1,
            job_id=42,
            source_url='https://www.nordlicht-werk.de/apply/',
            tone='du',
            has_cover_letter_upload=True,
            input_digest='d0',
            questions=[],
            answers=[],
            status='running',
            generation=2,
            lease_token='tok-expired',
            available_at=datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc),
            updated_at=older_started,
        )
        exp_session = MagicMock()
        exp_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        exp_session.get.return_value = expired_row
        self.assertIsNone(
            form_inspection.save_form_answers(
                exp_session,
                profile_id=1,
                job_id=42,
                source_url='https://www.nordlicht-werk.de/apply/',
                tone='du',
                has_cover_letter_upload=True,
                input_digest='d1',
                questions=[],
                answers=[],
                expected_generation=2,
                expected_lease_token='tok-expired',
            ),
        )

        enqueue_session = MagicMock()
        enqueue_session.__enter__.return_value = enqueue_session
        enqueue_session.__exit__.return_value = False
        enqueue_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        enqueue_session.get.return_value = None
        form_inspection.enqueue_form_inspection(
            1, 42, source_url='https://www.nordlicht-werk.de/job/42/?utm_source=ba',
            session_factory=lambda: enqueue_session,
        )
        enqueued_row = enqueue_session.add.call_args.args[0]
        self.assertEqual(enqueued_row.source_url, 'https://www.nordlicht-werk.de/job/42/')

        profile = UserProfile(
            id=1,
            name='Mara',
            preferences={
                'application_details': {'first_name': 'Mara', 'preferences': {'notice_period': '3 months'}},
                'application_preferences': {'salary_amount': 60000},
            },
        )
        company_a = Company(id=1, source='manual', source_id='ca', name='Nordlicht GmbH')
        company_b = Company(id=2, source='manual', source_id='cb', name='Kuestenwerk AG')
        job = Job(
            id=42,
            feed_id=1,
            external_id='42',
            title='PM',
            location_text='Kiel',
            url='https://nordlicht-werk.de/apply',
            description='Original description',
            raw_metadata={},
        )
        job.employer_company = company_a
        d_base = form_inspection.compute_freshness_digest(profile, job, source_url='https://nordlicht-werk.de/apply')
        d_slash = form_inspection.compute_freshness_digest(profile, job, source_url='https://www.nordlicht-werk.de/apply/')
        self.assertEqual(d_base, d_slash)

        job_diff_loc = Job(
            id=42, feed_id=1, external_id='42', title='PM', location_text='Hamburg',
            url='https://nordlicht-werk.de/apply', description='Original description', raw_metadata={},
        )
        job_diff_loc.employer_company = company_a
        self.assertNotEqual(d_base, form_inspection.compute_freshness_digest(profile, job_diff_loc, source_url='https://nordlicht-werk.de/apply'))

        job_diff_employer = Job(
            id=42, feed_id=1, external_id='42', title='PM', location_text='Kiel',
            url='https://nordlicht-werk.de/apply', description='Original description', raw_metadata={},
        )
        job_diff_employer.employer_company = company_b
        self.assertNotEqual(d_base, form_inspection.compute_freshness_digest(profile, job_diff_employer, source_url='https://nordlicht-werk.de/apply'))

        profile_diff_notice = UserProfile(
            id=1,
            name='Mara',
            preferences={
                'application_details': {'first_name': 'Mara', 'preferences': {'notice_period': '1 month'}},
                'application_preferences': {'salary_amount': 60000},
            },
        )
        self.assertNotEqual(d_base, form_inspection.compute_freshness_digest(profile_diff_notice, job, source_url='https://nordlicht-werk.de/apply'))

        d_motiv = form_inspection.compute_freshness_digest(
            profile, job, source_url='https://nordlicht-werk.de/apply', motivation_text='Strong mission fit.',
        )
        self.assertNotEqual(d_base, d_motiv)

        job_changed = Job(
            id=42,
            feed_id=1,
            external_id='42',
            title='PM',
            url='https://nordlicht-werk.de/apply',
            description='Updated description',
            raw_metadata={},
        )
        self.assertNotEqual(
            d_base,
            form_inspection.compute_freshness_digest(profile, job_changed, source_url='https://nordlicht-werk.de/apply'),
        )

        existing.input_digest = d_base
        loaded_after_redirect = form_inspection.load_saved_form_answers(
            session,
            1,
            42,
            profile=profile,
            job=job,
            expected_source_url='https://www.nordlicht-werk.de/apply/',
        )
        self.assertIsNotNone(loaded_after_redirect)

        existing.status = 'no_custom_fields'
        self.assertIsNone(form_inspection.load_saved_form_answers(session, 1, 42))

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
        fake_session.get.side_effect = [fake_profile, fake_job, None, fake_profile, fake_job, None]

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

    def test_pregenerate_refuses_publish_when_job_changes_mid_flight(self):
        class FakeClient:
            def _raw(self, url):
                return {'state': 'ok', 'status': 200, 'content_type': 'text/html'}, SAMPLE_FORM_HTML.encode('utf-8')

        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.__exit__.return_value = False
        fake_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        fake_profile = UserProfile(id=1, name='Mara', preferences={})
        company = Company(id=1, source='manual', source_id='c1', name='Nordlicht')
        feed = JobFeed(id=1, company_id=1, provider='external_html', feed_url='https://nordlicht-werk.de/jobs')
        feed.company = company
        job_before = Job(
            id=42, feed_id=1, external_id='42', title='PM',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            description='Original description', raw_metadata={},
        )
        job_before.feed = feed
        job_before.employer_company = company
        job_after = Job(
            id=42, feed_id=1, external_id='42', title='PM',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            description='Changed while AI ran', raw_metadata={},
        )
        fake_session.get.side_effect = [fake_profile, job_before, None, fake_profile, job_after]

        with patch('hiring_scraper.app.apply_session._public_host', return_value=True), \
                patch('hiring_scraper.app.apply_sessions._document_inventory', return_value={'language': 'de', 'letter': 'Anschreiben', 'files': {'cover_letter': ('a.pdf', b'%PDF')}}), \
                patch('hiring_scraper.app.apply_sessions._tailored_cv_text', return_value='CV'):
            outcome = form_inspection.pregenerate_for_prepared_job(
                1,
                42,
                source_url='https://nordlicht-werk.de/jobs/innovation-manager',
                language='de',
                generate=lambda _p, _s: {'answers': [{'id': 'message', 'status': 'answered', 'value': 'Hallo!', 'reason': ''}]},
                client_factory=FakeClient,
                session_factory=lambda: fake_session,
            )
        self.assertEqual(outcome['outcome'], 'stale_inputs')
        fake_session.add.assert_not_called()


if __name__ == '__main__':
    unittest.main()
