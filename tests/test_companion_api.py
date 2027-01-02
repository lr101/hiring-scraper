import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from fastapi.testclient import TestClient

from hiring_scraper.app import api, companion, database
from scripts import build_extension


class CompanionPackagingAndUrlMatchTests(unittest.TestCase):
    def test_build_extension_creates_reproducible_archive_and_sha256(self):
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first_zip = build_extension.build(Path(first_dir))
            second_zip = build_extension.build(Path(second_dir))
            first_bytes = first_zip.read_bytes()
            second_bytes = second_zip.read_bytes()
            self.assertEqual(first_bytes, second_bytes)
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

    def test_normalize_match_url_strips_tracking_parameters(self):
        full_a, hp_a = companion.normalize_match_url(
            'https://www.nordlicht.example/jobs/innovation-manager/?utm_source=ba&utm_medium=cpc&lang=de',
        )
        full_b, hp_b = companion.normalize_match_url(
            'https://nordlicht.example/jobs/innovation-manager?lang=de',
        )
        self.assertEqual(full_a, full_b)
        self.assertEqual(hp_a, hp_b)

    def test_download_endpoints_serve_zip_and_matching_checksum(self):
        client = TestClient(api.app)
        zip_res = client.get('/downloads/radius-application-companion.zip')
        self.assertEqual(zip_res.status_code, 200)
        self.assertEqual(zip_res.headers['content-type'], 'application/zip')
        sha_res = client.get('/downloads/radius-application-companion.zip.sha256')
        self.assertEqual(sha_res.status_code, 200)
        expected = hashlib.sha256(zip_res.content).hexdigest()
        self.assertIn(expected, sha_res.text)

    def test_companion_context_matches_resolved_apply_url_and_returns_pregenerated_answers(self):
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
            raw_metadata={'apply_url': 'https://nordlicht.example/jobs/innovation-manager'},
            description='Wir suchen Verstärkung.',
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
            'files': {'cv': ('Lebenslauf_Nordlicht_Mara.pdf', b'%PDF-1.4'), 'cover_letter': ('Anschreiben_Nordlicht_Mara.pdf', b'%PDF-1.4')},
            'filenames': {'cv': 'Lebenslauf_Nordlicht_Mara.pdf', 'cover_letter': 'Anschreiben_Nordlicht_Mara.pdf'},
            'labels': {},
            'default_keys': ['cv', 'cover_letter'],
            'optional_keys': [],
            'all_keys': ['cv', 'cover_letter'],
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
                patch('hiring_scraper.app.companion.apply_urls.resolve_apply_url', return_value='https://nordlicht.example/jobs/innovation-manager'), \
                patch('hiring_scraper.app.companion.apply_sessions._document_inventory', return_value=fake_inv), \
                patch('hiring_scraper.app.companion.form_inspection.load_saved_form_answers', return_value=fake_pre):
            res = client.get(
                '/api/v1/profiles/1/companion/context',
                params={'url': 'https://nordlicht.example/jobs/innovation-manager?utm_source=test'},
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['matched_job_id'], 99)
        self.assertEqual(body['selected_job']['job_id'], 99)
        self.assertEqual(len(body['selected_job']['documents']), 2)
        self.assertEqual(body['selected_job']['pregenerated_answers'][0]['value'], 'Hallo Nordlicht!')
        self.assertEqual(body['profile_facts']['contact']['house_number'], '12')


if __name__ == '__main__':
    unittest.main()
