import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from hiring_scraper.app import api, apply_urls, auto_apply, database
from hiring_scraper.app.employer_leads import employer_leads
from hiring_scraper.app.models import (
    ApplicationApplyUrl, AutoApplySettings, Base, Company, Job, JobFeed, JobVacancyGroup, UserProfile,
)
from hiring_scraper.regional import normalize_job
from tests import pg


class ArbeitsagenturUrlAndContactExtractionTests(unittest.TestCase):
    def test_normalize_job_reads_camel_and_upper_external_urls_and_bewerbung_contact(self):
        camel = normalize_job({
            'referenznummer': '10000-111-S',
            'titel': 'Innovation Manager (m/w/d)',
            'firma': 'Nordlicht GmbH',
            'externeUrl': 'https://nordlicht-werk.de/jobs/innovation-manager',
            'arbeitgeberdarstellungUrl': 'https://nordlicht-werk.de',
            'bewerbung': {
                'eMail': 'karriere@nordlicht-werk.de',
                'kontakt': {
                    'anrede': 'Frau',
                    'vorname': 'Lena',
                    'nachname': 'Keller',
                },
            },
        })
        meta = camel['raw_metadata']
        self.assertEqual(meta['external_source_url'], 'https://nordlicht-werk.de/jobs/innovation-manager')
        self.assertNotIn('apply_url', meta)
        self.assertEqual(meta['employer_website_url'], 'https://nordlicht-werk.de')
        self.assertEqual(meta['application_email'], 'karriere@nordlicht-werk.de')
        self.assertEqual(meta['contact_person'], 'Frau Lena Keller')

        upper = normalize_job({
            'referenznummer': '10000-222-S',
            'titel': 'Product Manager',
            'firma': 'Nordwerk AG',
            'externeURL': 'https://nordwerk.jobs.personio.de/job/99',
        })
        self.assertEqual(upper['raw_metadata']['external_source_url'], 'https://nordwerk.jobs.personio.de/job/99')
        self.assertEqual(upper['raw_metadata']['apply_url'], 'https://nordwerk.jobs.personio.de/job/99')

    def test_normalize_job_rejects_self_referential_ba_and_unsafe_urls(self):
        row = normalize_job({
            'referenznummer': '10000-333-S',
            'titel': 'Product Analyst',
            'firma': 'Example GmbH',
            'externeUrl': 'https://www.arbeitsagentur.de/jobsuche/jobdetail/10000-333-S',
            'bewerbungsurl': 'javascript:alert(1)',
            'arbeitgeberdarstellungUrl': 'https://jobs.arbeitsagentur.de/company',
            'bewerbung': {'eMail': 'service@arbeitsagentur.de'},
        })
        meta = row['raw_metadata']
        self.assertIsNone(meta['external_source_url'])
        self.assertNotIn('apply_url', meta)
        self.assertNotIn('employer_website_url', meta)
        self.assertNotIn('application_email', meta)

        malformed_port = normalize_job({
            'referenznummer': '10000-334-S',
            'titel': 'Innovation Engineer',
            'firma': 'Nordlicht GmbH',
            'externeUrl': 'https://nordlicht-werk.de:99999/jobs/42',
            'arbeitgeberdarstellungUrl': 'http://127.0.0.1:8080/home',
        })
        self.assertEqual(malformed_port['title'], 'Innovation Engineer')
        self.assertIsNone(malformed_port['raw_metadata']['external_source_url'])
        self.assertNotIn('apply_url', malformed_port['raw_metadata'])
        self.assertNotIn('employer_website_url', malformed_port['raw_metadata'])

    def test_employer_leads_reads_structured_metadata_when_description_has_no_links(self):
        leads = employer_leads('Nordlicht GmbH', [{
            'description': 'Spannende Rolle im Bereich Portfolio-Innovation in Kiel.',
            'locations': [{'label': 'Kiel, 24103'}],
            'raw_metadata': {
                'employer_type': 'unverified_employer',
                'external_source_url': 'https://nordlicht-werk.de/jobs/innovation-manager',
                'source_record': {
                    'arbeitgeberdarstellungUrl': 'https://www.nordlicht-werk.de',
                    'bewerbung': {'eMail': 'jobs@nordlicht-werk.de'},
                },
            },
        }])
        self.assertEqual(leads.urls, (('posting_email', 'https://nordlicht-werk.de/'),))
        self.assertEqual(leads.emails, ('jobs@nordlicht-werk.de',))

    def test_employer_leads_ignores_ats_external_url_but_uses_arbeitgeber_site(self):
        leads = employer_leads('Nordwerk GmbH', [{
            'description': 'Ohne Link im Text.',
            'locations': [],
            'raw_metadata': {
                'employer_type': 'unverified_employer',
                'external_source_url': 'https://nordwerk.jobs.personio.de/job/42',
                'source_record': {'arbeitgeberdarstellungUrl': 'https://nordwerk.de'},
            },
        }])
        self.assertEqual(leads.urls, (('posting_link', 'https://nordwerk.de/'),))


class ApplyUrlResolutionUnitTests(unittest.TestCase):
    def _fake_job(self, *, job_id=1, url='https://www.arbeitsagentur.de/jobsuche/jobdetail/1',
                  raw_metadata=None, provider='arbeitsagentur', description='', last_seen_at=None,
                  vacancy_group_id=10, employer_company_id=7, is_active=True, closed_at=None):
        return SimpleNamespace(
            id=job_id,
            url=url,
            raw_metadata=raw_metadata if raw_metadata is not None else {},
            description=description,
            last_seen_at=last_seen_at or datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc),
            vacancy_group_id=vacancy_group_id,
            employer_company_id=employer_company_id,
            is_active=is_active,
            closed_at=closed_at,
            feed=SimpleNamespace(provider=provider, company_id=employer_company_id, company=None),
        )

    def test_extract_external_apply_url_checks_apply_url_external_and_source_record(self):
        self.assertEqual(
            apply_urls.extract_external_apply_url({'source_record': {'externeUrl': 'https://nordlicht-werk.de/jobs/1'}}),
            'https://nordlicht-werk.de/jobs/1',
        )
        self.assertEqual(
            apply_urls.extract_external_apply_url({'source_record': {'bewerbung': {'onlineBewerbungUrl': 'https://nordlicht-werk.de/apply'}}}),
            'https://nordlicht-werk.de/apply',
        )
        self.assertIsNone(
            apply_urls.extract_external_apply_url({'external_source_url': 'https://www.arbeitsagentur.de/jobsuche/jobdetail/1'}),
        )
        self.assertIsNone(
            apply_urls.extract_external_apply_url({'external_source_url': 'http://127.0.0.1:8080/apply'}),
        )

    def test_resolve_job_apply_url_skips_expired_siblings_and_ranks_ats_ahead_of_html(self):
        ba_job = self._fake_job(job_id=1)
        expired_ats = self._fake_job(
            job_id=2,
            url='https://nordlicht.jobs.personio.de/job/old',
            provider='personio',
            raw_metadata={'validThrough': '2020-01-01'},
        )
        html_sibling = self._fake_job(
            job_id=3,
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            provider='external_html',
            description='x' * 400,
        )
        ats_sibling = self._fake_job(
            job_id=4,
            url='https://nordlicht.jobs.personio.de/job/1234',
            provider='personio',
            description='x' * 400,
        )
        session = MagicMock()
        session.scalars.return_value.all.return_value = [expired_ats, html_sibling, ats_sibling]

        url, source = apply_urls.resolve_job_apply_url(ba_job, session)
        self.assertEqual(url, 'https://nordlicht.jobs.personio.de/job/1234')
        self.assertEqual(source, 'vacancy_sibling')

        session.scalars.return_value.all.return_value = [expired_ats, html_sibling]
        url_no_ats, _ = apply_urls.resolve_job_apply_url(ba_job, session)
        self.assertEqual(url_no_ats, 'https://nordlicht-werk.de/jobs/innovation-manager')

    def test_plain_external_posting_preserves_email_route_when_form_automation_is_off(self):
        ba_job = self._fake_job(
            description='Bitte senden Sie Ihre Bewerbung per E-Mail an jobs@nordlicht-werk.de.',
            raw_metadata={'source': 'arbeitsagentur', 'external_source_url': 'https://nordlicht-werk.de/jobs/1'},
        )
        settings_off = AutoApplySettings(channels=['form', 'email'], form_automation=False)
        resolved_email = auto_apply.resolve_channel(ba_job, settings_off, smtp_configured=True)
        self.assertEqual(resolved_email.channel, 'email')
        self.assertEqual(resolved_email.target, 'jobs@nordlicht-werk.de')

        settings_on = AutoApplySettings(channels=['form', 'email'], form_automation=True)
        resolved_web = auto_apply.resolve_channel(ba_job, settings_on, smtp_configured=True)
        self.assertEqual(resolved_web.channel, 'form')
        self.assertEqual(resolved_web.target, 'https://nordlicht-werk.de/jobs/1')

        ats_job = self._fake_job(
            description='Bitte senden Sie Ihre Bewerbung per E-Mail an jobs@nordlicht-werk.de.',
            raw_metadata={'source': 'arbeitsagentur', 'external_source_url': 'https://nordlicht.jobs.personio.de/job/1'},
        )
        resolved_ats = auto_apply.resolve_channel(ats_job, settings_off, smtp_configured=True)
        self.assertEqual(resolved_ats.channel, 'form')
        self.assertEqual(resolved_ats.target, 'https://nordlicht.jobs.personio.de/job/1')

    def test_job_dedicated_urls_includes_external_source_and_resolved_destination(self):
        ba_job = self._fake_job(
            raw_metadata={
                'source': 'arbeitsagentur',
                'apply_url': 'https://nordlicht.jobs.personio.de/job/888',
                'external_source_url': 'https://nordlicht-werk.de/jobs/12345',
            },
        )
        urls = auto_apply._job_dedicated_urls(ba_job, extra_url='https://nordlicht.jobs.personio.de/job/999')
        self.assertIn('nordlicht.jobs.personio.de/job/888', urls)
        self.assertIn('nordlicht-werk.de/jobs/12345', urls)
        self.assertIn('nordlicht.jobs.personio.de/job/999', urls)

    def test_check_eligibility_blocks_duplicate_via_previous_jobs_browser_apply_url(self):
        from sqlalchemy.dialects import postgresql

        prev_ba_job = self._fake_job(
            job_id=101,
            url='https://www.arbeitsagentur.de/jobsuche/jobdetail/10000-101-S',
            raw_metadata={'source': 'arbeitsagentur'},
            vacancy_group_id=10,
            employer_company_id=7,
        )
        prev_ba_job.title = 'Innovationsmanager'
        prev_ba_job.employer_company = SimpleNamespace(name='Nordlicht GmbH')

        candidate_job = self._fake_job(
            job_id=202,
            url='https://nordlicht-werk.de/jobs/role-999',
            raw_metadata={},
            vacancy_group_id=20,
            employer_company_id=8,
        )
        candidate_job.title = 'Portfolio Lead'
        candidate_job.employer_company = SimpleNamespace(name='Anders AG')
        candidate_job.description = 'Wir suchen eine erfahrene Person für Innovation und Produktentwicklung.' * 10

        profile = SimpleNamespace(id=1, name='Mara', preferences={}, match_index_version=1)
        settings = AutoApplySettings(min_score=50, manual_score=95, channels=['form', 'email'], form_automation=True)
        match = SimpleNamespace(match_tier='good', match_score=75, score_version='v-test', explanation={'fit_score': 75})
        tracked_app = SimpleNamespace(job_id=101, status='waiting_for_reply', job=prev_ba_job)

        session = MagicMock()
        session.get.side_effect = lambda model, key: match if model.__name__ == 'ProfileJobMatch' else None
        session.scalars.return_value.unique.return_value.all.return_value = [tracked_app]
        session.execute.return_value.all.return_value = [(101, 'https://nordlicht-werk.de/jobs/role-999')]

        with patch('hiring_scraper.app.auto_apply.profile_match_index_stale', return_value=False), \
                patch('hiring_scraper.app.auto_apply.current_score_version', return_value='v-test'), \
                patch('hiring_scraper.app.auto_apply.auto_preparation.posting_language_with_detail', return_value=('de', '')), \
                patch('hiring_scraper.app.auto_apply.posting_readiness', return_value=('ready', None)), \
                patch('hiring_scraper.app.auto_apply.vacancy_scope', return_value=('v:202', {202}, {'v:202'})), \
                patch('hiring_scraper.app.apply_urls.resolve_job_apply_url', return_value=(candidate_job.url, 'job_url')):
            eligibility = auto_apply.check_eligibility(session, profile, candidate_job, settings, mode='live')
        self.assertFalse(eligibility.eligible)
        self.assertEqual(eligibility.reason, 'already_tracked')

        compiled_sql: list[str] = []
        batch_session = MagicMock()

        def capture_exec(stmt):
            compiled_sql.append(str(stmt.compile(dialect=postgresql.dialect())))
            res = MagicMock()
            if 'vacancy_group_id' in compiled_sql[-1] and 'row_number' not in compiled_sql[-1]:
                res.all.return_value = [(101, 10)]
            else:
                res.all.return_value = []
            return res

        batch_session.execute.side_effect = capture_exec
        apply_urls.resolve_apply_urls_batch(batch_session, [prev_ba_job], profile_id=None)
        self.assertTrue(any('row_number() OVER' in sql for sql in compiled_sql))

    def test_sanitize_url_strips_camel_and_signed_credentials_and_flags_sensitive_removal(self):
        from hiring_scraper.app.models import ApplicationFormAnswers

        clean, stripped = apply_urls.sanitize_url_with_info(
            'https://nordlicht-werk.de/jobs/dev?jobID=7&accessToken=sec&sessionToken=s1&email=a@b.de&X-Amz-Signature=deadbeef&utm_source=ba',
        )
        self.assertEqual(clean, 'https://nordlicht-werk.de/jobs/dev?jobID=7')
        self.assertTrue(stripped)

        clean_tracking, stripped_tracking = apply_urls.sanitize_url_with_info(
            'https://nordlicht-werk.de/jobs/dev?jobID=7&utm_source=ba&gclid=123',
        )
        self.assertEqual(clean_tracking, 'https://nordlicht-werk.de/jobs/dev?jobID=7')
        self.assertFalse(stripped_tracking)

        self.assertEqual(
            auto_apply._dedicated_vacancy_url('https://nordlicht-werk.de/jobs/role-999?lang=en&sessionToken=xyz'),
            auto_apply._dedicated_vacancy_url('https://nordlicht-werk.de/jobs/role-999'),
        )

        ba_job = self._fake_job(
            job_id=1,
            raw_metadata={
                'apply_url': 'https://nordlicht.jobs.personio.de/job/888',
                'external_source_url': 'https://nordlicht-werk.de/jobs/12345',
            },
        )
        sheet_urls = auto_apply._job_sheet_urls(ba_job, extra_url='https://nordlicht.jobs.personio.de/job/888')
        self.assertIn('https://nordlicht-werk.de/jobs/12345', sheet_urls)
        self.assertIn('https://nordlicht.jobs.personio.de/job/888', sheet_urls)

        session = MagicMock()
        with patch('hiring_scraper.app.apply_session._public_host', return_value=True):
            for bad_generic in (
                'https://nordlicht-werk.de/apply?code=123',
                'https://nordlicht-werk.de/apply?code=123&lang=en',
                'https://nordlicht-werk.de/apply?code=123&source=organic',
                'https://nordlicht-werk.de/apply',
                'https://nordlicht-werk.de/apply?lang=de',
                'https://nordlicht-werk.de/jobs/apply',
            ):
                with self.subTest(bad_generic=bad_generic), self.assertRaises(ValueError):
                    apply_urls.save_user_apply_url(session, 1, ba_job, bad_generic)

            ok_session = MagicMock()
            ok_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
            ok_session.get.return_value = None
            saved_slug_apply = apply_urls.save_user_apply_url(
                ok_session, 1, ba_job, 'https://nordlicht-werk.de/jobs/42/apply',
            )
            self.assertEqual(saved_slug_apply, 'https://nordlicht-werk.de/jobs/42/apply')
            self.assertEqual(
                auto_apply._dedicated_vacancy_url('https://nordlicht-werk.de/jobs/42/apply'),
                'nordlicht-werk.de/jobs/42/apply',
            )
            self.assertIsNone(auto_apply._dedicated_vacancy_url('https://nordlicht-werk.de/apply?source=organic'))

        from sqlalchemy import create_engine, text

        sqlite_engine = create_engine('sqlite:///:memory:')
        self.addCleanup(sqlite_engine.dispose)
        with sqlite_engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE external_applications (
                    id INTEGER PRIMARY KEY,
                    row_key TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    title_key TEXT,
                    company TEXT NOT NULL,
                    company_keys TEXT NOT NULL DEFAULT '{}',
                    location TEXT,
                    status TEXT NOT NULL,
                    raw_status TEXT,
                    event_date DATE,
                    link TEXT,
                    url_key TEXT,
                    matched_job_id INTEGER,
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """))
            rows_payload = [
                {
                    'id': idx,
                    'row_key': f'r-{idx}',
                    'title': f'Role {idx}',
                    'title_key': f'role {idx}',
                    'company': 'Other GmbH',
                    'status': 'applied',
                    'url_key': f'https://ats.nordlicht-werk.de/apply?jobId={idx}',
                    'ts': '2027-01-01T00:00:00Z',
                }
                for idx in range(1, 505)
            ]
            rows_payload[200]['url_key'] = 'https://ats.nordlicht-werk.de/apply?jobId=target201&lang=de'
            rows_payload[502]['url_key'] = 'https://ats.nordlicht-werk.de/apply?jobId=target503&lang=de'
            conn.execute(
                text("""
                    INSERT INTO external_applications
                    (id, row_key, title, title_key, company, company_keys, status, url_key, first_seen_at, updated_at)
                    VALUES (:id, :row_key, :title, :title_key, :company, '{}', :status, :url_key, :ts, :ts)
                """),
                rows_payload,
            )
        with Session(sqlite_engine) as sql_session:
            for target_id in ('target201', 'target503'):
                target_job = self._fake_job(
                    job_id=900,
                    url=f'https://ats.nordlicht-werk.de/apply?jobId={target_id}',
                    raw_metadata={},
                )
                target_job.title = 'Unrelated Title'
                self.assertTrue(auto_apply._sheet_role_blocks(sql_session, target_job, {900}, ()))
                found = auto_apply._find_matching_sheet_application(
                    sql_session, target_job, {900}, (), statuses=('applied',),
                )
                self.assertIsNotNone(found)
            miss_job = self._fake_job(
                job_id=901,
                url='https://ats.nordlicht-werk.de/apply?jobId=nonexistent',
                raw_metadata={},
            )
            miss_job.title = 'Unrelated Title'
            self.assertFalse(auto_apply._sheet_role_blocks(sql_session, miss_job, {901}, ()))

        chunk_session = MagicMock()
        active_late = self._fake_job(job_id=601, url='https://nordlicht-werk.de/jobs/late-sibling', provider='external_html')
        chunk_session.scalars.return_value.all.side_effect = [[], [active_late]]
        late_url = apply_urls._resolve_vacancy_sibling_url(ba_job, chunk_session, group_job_ids=set(range(2, 605)))
        self.assertEqual(late_url, 'https://nordlicht-werk.de/jobs/late-sibling')

        index_names = {idx.name for idx in ApplicationFormAnswers.__table__.indexes}
        self.assertIn('ix_application_form_answers_queue', index_names)

    def test_save_job_apply_url_endpoint_rejects_non_public_before_opening_db_queries(self):
        fake_session = MagicMock()

        def override_session():
            yield fake_session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        with patch('hiring_scraper.app.apply_urls.is_public_employer_url', return_value=False) as check_mock:
            res = client.post('/api/v1/profiles/1/jobs/9/apply-url', json={'url': 'http://127.0.0.1/internal'})
        self.assertEqual(res.status_code, 422)
        check_mock.assert_called_once_with('http://127.0.0.1/internal', allow_dns_lookup=True)
        fake_session.get.assert_not_called()
        fake_session.execute.assert_not_called()

    def test_save_user_apply_url_uses_override_table_sanitizes_url_and_never_mutates_raw_metadata(self):
        ba_job = self._fake_job(job_id=1, employer_company_id=7, raw_metadata={'source': 'arbeitsagentur'})
        company = SimpleNamespace(id=7, website_url=None, posting_evidence_at=None, homepage_resolution_next_at=None)
        session = MagicMock()
        session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        session.get.side_effect = [None, company]

        with patch('hiring_scraper.app.apply_session._public_host', return_value=True):
            saved = apply_urls.save_user_apply_url(
                session,
                1,
                ba_job,
                'https://nordlicht-werk.de/jobs/innovation-manager?token=secret123&utm_source=ba&job_id=5#top',
            )
        self.assertEqual(saved, 'https://nordlicht-werk.de/jobs/innovation-manager?job_id=5')
        self.assertEqual(ba_job.raw_metadata, {'source': 'arbeitsagentur'})
        added = session.add.call_args.args[0]
        self.assertIsInstance(added, ApplicationApplyUrl)
        self.assertEqual(added.url, saved)
        self.assertIsNotNone(company.posting_evidence_at)
        session.flush.assert_called_once()

    def test_save_user_apply_url_rejects_ba_linkedin_private_and_malformed_ports(self):
        ba_job = self._fake_job(job_id=1)
        session = MagicMock()
        with patch('hiring_scraper.app.apply_session._public_host', side_effect=lambda h: h == 'nordlicht-werk.de'):
            for bad in (
                'https://www.arbeitsagentur.de/jobsuche/jobdetail/123',
                'https://www.linkedin.com/jobs/view/123',
                'http://localhost:8000/apply',
                'http://127.0.0.1/apply',
                'http://10.0.0.5/apply',
                'https://nordlicht-werk.de:99999/apply',
                'https://nordlicht-werk.de:badport/apply',
                'javascript:alert(1)',
                'https://nordlicht-werk.de/' + 'a' * 2001,
            ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    apply_urls.save_user_apply_url(session, 1, ba_job, bad)
        session.flush.assert_not_called()


class VacancySiblingAndUserApplyUrlTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        self.profile = UserProfile(name='Applicant', preferences={})
        self.company = Company(source='arbeitsagentur', source_id='c-1', name='Nordlicht GmbH')
        self.session.add_all([self.profile, self.company])
        self.session.flush()
        self.ba_feed = JobFeed(
            company_id=self.company.id,
            provider='arbeitsagentur',
            feed_url='https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs',
        )
        self.ats_feed = JobFeed(
            company_id=self.company.id,
            provider='personio',
            feed_url='https://nordlicht.jobs.personio.de/xml',
        )
        self.html_feed = JobFeed(
            company_id=self.company.id,
            provider='external_html',
            feed_url='https://nordlicht-werk.de/jobs',
        )
        self.session.add_all([self.ba_feed, self.ats_feed, self.html_feed])
        self.session.flush()
        self.ba_job = Job(
            feed_id=self.ba_feed.id,
            employer_company_id=self.company.id,
            external_id='10000-ba-1',
            title='Portfolio Innovation Manager',
            url='https://www.arbeitsagentur.de/jobsuche/jobdetail/10000-ba-1',
            description='Wir suchen eine Verstärkung.',
            raw_metadata={'source': 'arbeitsagentur', 'source_record': {}},
            first_seen_at=now,
            last_seen_at=now,
            is_active=True,
        )
        self.html_job = Job(
            feed_id=self.html_feed.id,
            employer_company_id=self.company.id,
            external_id='html-1',
            title='Portfolio Innovation Manager',
            url='https://nordlicht-werk.de/jobs/innovation-manager',
            description='Vollständige Stellenbeschreibung ' * 30,
            raw_metadata={},
            first_seen_at=now,
            last_seen_at=now,
            is_active=True,
        )
        self.ats_job = Job(
            feed_id=self.ats_feed.id,
            employer_company_id=self.company.id,
            external_id='ats-1',
            title='Portfolio Innovation Manager',
            url='https://nordlicht.jobs.personio.de/job/1234',
            description='Vollständige Stellenbeschreibung ' * 30,
            raw_metadata={},
            first_seen_at=now,
            last_seen_at=now,
            is_active=True,
        )
        self.session.add_all([self.ba_job, self.html_job, self.ats_job])
        self.session.flush()
        for row in (self.ba_job, self.html_job, self.ats_job):
            self.session.add(JobVacancyGroup(job_id=row.id, vacancy_group_id=self.ba_job.id))
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_prefers_direct_ats_sibling_over_arbeitsagentur_url(self):
        url, source = apply_urls.resolve_job_apply_url(self.ba_job, self.session)
        self.assertEqual(url, 'https://nordlicht.jobs.personio.de/job/1234')
        self.assertEqual(source, 'vacancy_sibling')

    def test_falls_back_to_html_sibling_when_ats_sibling_is_closed(self):
        self.ats_job.is_active = False
        self.session.commit()
        url, source = apply_urls.resolve_job_apply_url(self.ba_job, self.session)
        self.assertEqual(url, 'https://nordlicht-werk.de/jobs/innovation-manager')
        self.assertEqual(source, 'vacancy_sibling')

    def test_save_user_apply_url_commits_cleanly_under_strict_source_tracking_and_survives_reimport(self):
        with patch('hiring_scraper.app.apply_session._public_host', return_value=True):
            saved = apply_urls.save_user_apply_url(
                self.session,
                self.profile.id,
                self.ba_job,
                'https://nordlicht-werk.de/jobs/innovation-manager',
            )
            self.session.commit()
        self.assertEqual(saved, 'https://nordlicht-werk.de/jobs/innovation-manager')
        with Session(self.engine) as fresh:
            reloaded = fresh.get(Job, self.ba_job.id)
            url, source = apply_urls.resolve_job_apply_url(reloaded, fresh, profile_id=self.profile.id)
            self.assertEqual(url, saved)
            self.assertEqual(source, 'user_browser')
            shared_url, shared_source = apply_urls.resolve_job_apply_url(reloaded, fresh)
            self.assertNotEqual(shared_source, 'user_browser')

    def test_api_exposes_resolved_apply_url_and_saves_browser_captured_url(self):
        def override_session():
            with Session(self.engine) as db:
                yield db

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        job_res = client.get(f'/api/v1/jobs/{self.ba_job.id}?include_analysis=false')
        self.assertEqual(job_res.status_code, 200)
        self.assertEqual(job_res.json()['apply_url'], 'https://nordlicht.jobs.personio.de/job/1234')

        sess_res = client.get(f'/api/v1/profiles/{self.profile.id}/apply-session?job_id={self.ba_job.id}')
        self.assertEqual(sess_res.status_code, 200)
        self.assertEqual(sess_res.headers.get('cache-control'), 'no-store')
        self.assertEqual(sess_res.json()['apply_url'], 'https://nordlicht.jobs.personio.de/job/1234')

        bad_res = client.post(
            f'/api/v1/profiles/{self.profile.id}/jobs/{self.ba_job.id}/apply-url',
            json={'url': 'https://www.arbeitsagentur.de/jobsuche/jobdetail/10000-ba-1'},
        )
        self.assertEqual(bad_res.status_code, 422)

        with patch('hiring_scraper.app.apply_session._public_host', return_value=True):
            save_res = client.post(
                f'/api/v1/profiles/{self.profile.id}/jobs/{self.ba_job.id}/apply-url',
                json={'url': 'https://nordlicht-werk.de/jobs/innovation-manager'},
            )
        self.assertEqual(save_res.status_code, 200)
        self.assertEqual(save_res.json()['apply_url'], 'https://nordlicht-werk.de/jobs/innovation-manager')

        job_after = client.get(f'/api/v1/jobs/{self.ba_job.id}?profile_id={self.profile.id}&include_analysis=false')
        self.assertEqual(job_after.json()['apply_url'], 'https://nordlicht-werk.de/jobs/innovation-manager')


if __name__ == '__main__':
    unittest.main()
