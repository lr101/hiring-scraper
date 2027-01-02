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
            feed=SimpleNamespace(provider=provider, company_id=employer_company_id),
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
            raw_metadata={'source': 'arbeitsagentur', 'external_source_url': 'https://nordlicht-werk.de/jobs/12345'},
        )
        urls = auto_apply._job_dedicated_urls(ba_job, extra_url='https://nordlicht.jobs.personio.de/job/999')
        self.assertIn('nordlicht-werk.de/jobs/12345', urls)
        self.assertIn('nordlicht.jobs.personio.de/job/999', urls)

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
