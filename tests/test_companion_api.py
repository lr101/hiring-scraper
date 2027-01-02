import hashlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from fastapi.testclient import TestClient

from hiring_scraper.app import api, companion, database
from scripts import build_extension


class CompanionPackagingAndUrlMatchTests(unittest.TestCase):
    def test_build_extension_creates_reproducible_archive_matching_runtime_builder(self):
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first_zip = build_extension.build(Path(first_dir))
            second_zip = build_extension.build(Path(second_dir))
            first_bytes = first_zip.read_bytes()
            second_bytes = second_zip.read_bytes()
            self.assertEqual(first_bytes, second_bytes)
            self.assertEqual(first_bytes, companion.build_extension_archive_bytes())
            digest = hashlib.sha256(first_bytes).hexdigest()
            sha_text = first_zip.with_suffix('.zip.sha256').read_text(encoding='utf-8').strip()
            self.assertEqual(sha_text, f'{digest}  radius-application-companion.zip')

            with ZipFile(io.BytesIO(first_bytes)) as archive:
                names = set(archive.namelist())
                self.assertIn('extension/manifest.json', names)
                self.assertIn('extension/autofill.js', names)
                self.assertIn('extension/popup.js', names)
                self.assertIn('INSTALL.md', names)
                manifest = json.loads(archive.read('extension/manifest.json').decode('utf-8'))
                self.assertEqual(manifest['manifest_version'], 3)
                self.assertNotIn('externally_connectable', manifest)
                self.assertNotIn('tabs', manifest['permissions'])

    def test_normalize_match_url_preserves_identity_params_and_refuses_collapsed_or_generic_urls(self):
        a = companion.normalize_match_url(
            'https://www.nordlicht-werk.de/jobs/apply?jobID=1&utm_source=ba#section',
        )
        b = companion.normalize_match_url(
            'https://nordlicht-werk.de/jobs/apply/?jobID=1',
        )
        c = companion.normalize_match_url(
            'https://nordlicht-werk.de/jobs/apply?jobID=2',
        )
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/jobs'), '')
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/apply'), '')
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/apply?code=123'), '')
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/apply?code=123&source=organic'), '')
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/apply?source=organic'), '')
        self.assertEqual(
            companion.normalize_match_url('https://nordlicht-werk.de/jobs/42/apply'),
            'https://nordlicht-werk.de/jobs/42/apply',
        )
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/jobs/dev?accessToken=secret'), '')
        self.assertEqual(companion.normalize_match_url('https://nordlicht-werk.de/jobs/dev?X-Amz-Signature=deadbeef'), '')
        routed = companion.normalize_match_url('https://nordlicht-werk.de/portal/#/apply/42?utm_medium=cpc')
        self.assertIn('#/apply/42', routed)

    def test_match_job_for_url_rejects_query_mismatch_and_ambiguous_duplicates(self):
        job_a = SimpleNamespace(id=1, url='https://nordlicht-werk.de/jobs/apply?jobID=1')
        job_b = SimpleNamespace(id=2, url='https://nordlicht-werk.de/jobs/apply?jobID=2')
        matched = companion._match_job_for_url(
            'https://nordlicht-werk.de/jobs/apply?jobID=1&utm_source=ba',
            [(job_a, job_a.url), (job_b, job_b.url)],
        )
        self.assertIs(matched, job_a)

        unmatched = companion._match_job_for_url(
            'https://nordlicht-werk.de/jobs/apply?jobID=3',
            [(job_a, job_a.url), (job_b, job_b.url)],
        )
        self.assertIsNone(unmatched)

        dup_a = SimpleNamespace(id=10, url='https://nordlicht-werk.de/jobs/innovation')
        dup_b = SimpleNamespace(id=11, url='https://nordlicht-werk.de/jobs/innovation')
        ambiguous = companion._match_job_for_url(
            'https://nordlicht-werk.de/jobs/innovation',
            [(dup_a, dup_a.url), (dup_b, dup_b.url)],
        )
        self.assertIsNone(ambiguous)

    def test_download_endpoints_serve_zip_and_matching_checksum(self):
        client = TestClient(api.app)
        for zip_path, sha_path in (
            ('/api/v1/companion/download', '/api/v1/companion/download.sha256'),
            ('/downloads/radius-application-companion.zip', '/downloads/radius-application-companion.zip.sha256'),
        ):
            zip_res = client.get(zip_path)
            self.assertEqual(zip_res.status_code, 200)
            self.assertEqual(zip_res.headers['content-type'], 'application/zip')
            self.assertEqual(zip_res.headers.get('cache-control'), 'no-store')
            sha_res = client.get(sha_path)
            self.assertEqual(sha_res.status_code, 200)
            expected = hashlib.sha256(zip_res.content).hexdigest()
            self.assertIn(expected, sha_res.text)

    def test_companion_context_post_batches_urls_marks_default_attach_and_sets_no_store(self):
        fake_session = MagicMock()
        fake_profile = SimpleNamespace(
            id=1,
            name='Mara',
            preferences={
                'application_details': {
                    'first_name': 'Mara',
                    'last_name': 'Beispiel',
                    'email': 'mara@example.test',
                    'street': 'Hauptstraße',
                    'house_number': '12',
                    'postal_code': '69115',
                    'city': 'Beispielstadt',
                },
                'application_preferences': {'notice_period': 'immediately'},
            },
        )
        fake_job = SimpleNamespace(
            id=99,
            title='Portfolio Innovation Manager',
            url='https://www.arbeitsagentur.de/jobsuche/jobdetail/10000-99-S',
            raw_metadata={'apply_url': 'https://nordlicht-werk.de/jobs/innovation-manager'},
            description='Wir suchen Verstärkung.',
            is_active=True,
            closed_at=None,
            expires_at=None,
            employer_company=SimpleNamespace(name='Nordlicht GmbH'),
            feed=None,
        )
        fake_app = SimpleNamespace(status='open')
        fake_session.execute.return_value.all.return_value = [(fake_app, fake_job)]

        def override_session():
            yield fake_session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        fake_inv = {
            'files': {
                'cv': ('Lebenslauf_Nordlicht_Mara.pdf', b'%PDF-1.4'),
                'cover_letter': ('Anschreiben_Nordlicht_Mara.pdf', b'%PDF-1.4'),
                'attachment_1': ('Zeugnis_Mara.pdf', b'%PDF-1.4'),
            },
            'filenames': {
                'cv': 'Lebenslauf_Nordlicht_Mara.pdf',
                'cover_letter': 'Anschreiben_Nordlicht_Mara.pdf',
                'attachment_1': 'Zeugnis_Mara.pdf',
            },
            'labels': {'attachment_1': 'Zeugnis'},
            'default_keys': ['cv', 'cover_letter'],
            'optional_keys': ['attachment_1'],
            'all_keys': ['cv', 'cover_letter', 'attachment_1'],
            'pending_keys': [],
            'letter': 'Sehr geehrtes Team...',
            'language': 'de',
            'letter_body': None,
        }
        fake_pre = {
            'answers': [{'id': 'message', 'label': 'Deine Nachricht', 'value': 'Hallo Nordlicht!', 'status': 'answered', 'reason': ''}],
        }

        with patch('hiring_scraper.app.companion.require_profile', return_value=fake_profile), \
                patch('hiring_scraper.app.companion.codex_runtime.status', return_value={'enabled': True}), \
                patch(
                    'hiring_scraper.app.companion.apply_urls.resolve_apply_urls_batch',
                    return_value={99: ('https://nordlicht-werk.de/jobs/innovation-manager', 'apply_url')},
                ) as batch_mock, \
                patch('hiring_scraper.app.companion.apply_urls.resolve_apply_url') as single_mock, \
                patch('hiring_scraper.app.companion.apply_sessions._document_inventory', return_value=fake_inv), \
                patch('hiring_scraper.app.companion.form_inspection.load_saved_form_answers', return_value=fake_pre):
            res = client.post(
                '/api/v1/profiles/1/companion/context',
                json={'url': 'https://nordlicht-werk.de/jobs/innovation-manager?utm_source=test'},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get('cache-control'), 'no-store')
        batch_mock.assert_called_once()
        single_mock.assert_not_called()
        body = res.json()
        self.assertEqual(body['matched_job_id'], 99)
        self.assertEqual(body['selected_job']['job_id'], 99)
        docs = {doc['key']: doc for doc in body['selected_job']['documents']}
        self.assertTrue(docs['cv']['default_attach'])
        self.assertTrue(docs['cover_letter']['default_attach'])
        self.assertFalse(docs['attachment_1']['default_attach'])
        self.assertEqual(body['selected_job']['pregenerated_answers'][0]['value'], 'Hallo Nordlicht!')
        self.assertEqual(body['profile_facts']['contact']['house_number'], '12')

    def test_companion_context_rejects_closed_explicit_job_with_409_and_allows_active(self):
        fake_session = MagicMock()
        fake_session.execute.return_value.all.return_value = []
        fake_session.scalar.return_value = None
        fake_profile = SimpleNamespace(id=1, name='Mara', preferences={})
        closed_job = SimpleNamespace(
            id=55,
            title='Closed Role',
            url='https://nordlicht-werk.de/jobs/closed',
            raw_metadata={},
            description='Geschlossen.',
            is_active=False,
            closed_at=datetime.now(timezone.utc),
            expires_at=None,
            employer_company=None,
            feed=None,
        )
        active_job = SimpleNamespace(
            id=56,
            title='Active Role',
            url='https://nordlicht-werk.de/jobs/active',
            raw_metadata={},
            description='Offen.',
            is_active=True,
            closed_at=None,
            expires_at=None,
            employer_company=None,
            feed=None,
        )

        def override_session():
            yield fake_session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        fake_inv = {
            'files': {}, 'filenames': {}, 'labels': {}, 'default_keys': [],
            'optional_keys': [], 'all_keys': [], 'pending_keys': [],
            'letter': None, 'language': 'de', 'letter_body': None,
        }

        with patch('hiring_scraper.app.companion.require_profile', return_value=fake_profile), \
                patch('hiring_scraper.app.companion.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.companion.apply_urls.resolve_apply_urls_batch', return_value={}), \
                patch('hiring_scraper.app.companion.auto_apply._load_job', return_value=closed_job):
            closed_res = client.post('/api/v1/profiles/1/companion/context', json={'job_id': 55})
        self.assertEqual(closed_res.status_code, 409)

        with patch('hiring_scraper.app.companion.require_profile', return_value=fake_profile), \
                patch('hiring_scraper.app.companion.codex_runtime.status', return_value={'enabled': True}), \
                patch('hiring_scraper.app.companion.apply_urls.resolve_apply_urls_batch', return_value={}), \
                patch('hiring_scraper.app.companion.auto_apply._load_job', return_value=active_job), \
                patch('hiring_scraper.app.companion.apply_urls.resolve_apply_url', return_value=active_job.url), \
                patch('hiring_scraper.app.companion.apply_sessions._document_inventory', return_value=fake_inv), \
                patch('hiring_scraper.app.companion.form_inspection.load_saved_form_answers', return_value=None):
            active_res = client.post('/api/v1/profiles/1/companion/context', json={'job_id': 56})
        self.assertEqual(active_res.status_code, 200)
        self.assertEqual(active_res.json()['selected_job']['job_id'], 56)

    def test_download_profile_apply_document_serves_optional_attachment_without_active_session(self):
        fake_session = MagicMock()
        fake_profile = SimpleNamespace(id=1, name='Mara', preferences={})
        fake_job = SimpleNamespace(id=99, title='Innovation Manager')
        fake_inv = {
            'files': {
                'cv': ('Lebenslauf_Nordlicht_Mara.pdf', b'%PDF-1.4 cv'),
                'attachment_1': ('Zeugnis_Mara.pdf', b'%PDF-1.4 cert'),
            },
            'labels': {'attachment_1': 'Zeugnis'},
            'default_keys': ['cv'],
        }

        def override_session():
            yield fake_session

        api.app.dependency_overrides[database.get_session] = override_session
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)

        with patch('hiring_scraper.app.apply_sessions.require_profile', return_value=fake_profile), \
                patch('hiring_scraper.app.auto_apply._load_job', return_value=fake_job), \
                patch('hiring_scraper.app.apply_sessions._document_inventory', return_value=fake_inv), \
                patch('hiring_scraper.app.apply_sessions.apply_session.find', return_value=None):
            cv_res = client.get('/api/v1/profiles/1/apply-documents/cv?job_id=99')
            opt_res = client.get('/api/v1/profiles/1/apply-documents/attachment_1?job_id=99')
            missing_res = client.get('/api/v1/profiles/1/apply-documents/unknown?job_id=99')

        self.assertEqual(cv_res.status_code, 200)
        self.assertEqual(cv_res.content, b'%PDF-1.4 cv')
        self.assertEqual(cv_res.headers.get('cache-control'), 'no-store')
        self.assertEqual(opt_res.status_code, 200)
        self.assertEqual(opt_res.content, b'%PDF-1.4 cert')
        self.assertEqual(missing_res.status_code, 404)


if __name__ == '__main__':
    unittest.main()
