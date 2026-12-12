"""Additional profile documents (Arbeitszeugnisse, certificates, portfolio, other)."""
import asyncio
import base64
import json
import unittest

from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette.requests import Request

from hiring_scraper.app import apply_mcp, apply_session, auto_apply, models, profiles
from tests import pg

PDF_FIXTURE = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'


class ProfileAttachmentUnitTests(unittest.TestCase):
    def test_pdf_and_filename_validation(self):
        profiles.validate_pdf(PDF_FIXTURE)
        self.assertEqual(profiles._clean_attachment_filename('Arbeitszeugnis_2025.pdf'), 'Arbeitszeugnis_2025.pdf')
        self.assertEqual(profiles._clean_attachment_filename('../folder/CSWA.PDF'), 'CSWA.PDF')
        for bad_bytes in (b'', b'not a pdf', b'x' * (profiles.MAX_ATTACHMENT_BYTES + 1)):
            with self.subTest(size=len(bad_bytes)), self.assertRaises(ValueError):
                profiles.validate_pdf(bad_bytes)
        for bad_name in ('', 'resume.docx', 'script.exe', 'photo.png'):
            with self.subTest(name=bad_name), self.assertRaises(ValueError):
                profiles._clean_attachment_filename(bad_name)

    def test_build_application_email_attaches_additional_pdfs_and_deduplicates_names(self):
        msg = auto_apply.build_application_email(
            from_address='applicant@example.test',
            to_address='hr@company.example',
            job_title='Product Manager',
            language='de',
            letter_body={'paragraphs': [{'text': 'Kurze Nachricht.'}]},
            applicant_name='Alex Example',
            files={
                'cv': ('Lebenslauf_Alex_Example.pdf', PDF_FIXTURE),
                'cover_letter': ('Anschreiben_Alex_Example.pdf', PDF_FIXTURE),
                'attachment_1': ('Arbeitszeugnis.pdf', PDF_FIXTURE),
                'attachment_2': ('Arbeitszeugnis.pdf', PDF_FIXTURE),
            },
            message_id='<msg-1@example.test>',
        )
        names = [part.get_filename() for part in msg.iter_attachments()]
        self.assertEqual(names, [
            'Lebenslauf_Alex_Example.pdf',
            'Anschreiben_Alex_Example.pdf',
            'Arbeitszeugnis.pdf',
            'Arbeitszeugnis_2.pdf',
        ])

    def test_apply_prompt_and_mcp_expose_additional_attachments(self):
        upload_tool = next(t for t in apply_mcp.TOOLS if t['name'] == 'upload_file')
        doc_prop = upload_tool['inputSchema']['properties']['document']
        self.assertEqual(doc_prop['type'], 'string')
        self.assertNotIn('enum', doc_prop)

        prompt = apply_session.build_prompt(
            context={'job': {'title': 'Product Manager'}},
            documents=['cv', 'cover_letter', 'attachment_7'],
            document_labels={'attachment_7': 'Arbeitszeugnis / Work reference: Zeugnis Acme (Zeugnis.pdf)'},
        )
        self.assertIn('"attachment_7" (Arbeitszeugnis / Work reference: Zeugnis Acme (Zeugnis.pdf))', prompt)
        self.assertIn('Arbeitszeugnisse', prompt)


class ProfileAttachmentPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        models.Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.profile_id = profiles.create_profile(profiles.ProfileRequest(name='Alex'), self.session)['id']

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def upload(self, data=PDF_FIXTURE, filename='Arbeitszeugnis.pdf', category='work_reference',
               label='Arbeitszeugnis Acme GmbH', include_by_default=True, profile_id=None):
        async def receive():
            return {'type': 'http.request', 'body': data}
        request = Request({'type': 'http', 'method': 'POST', 'headers': []}, receive)
        return asyncio.run(profiles.upload_attachment(
            profile_id or self.profile_id,
            request,
            filename=filename,
            category=category,
            label=label,
            include_by_default=include_by_default,
            session=self.session,
        ))

    def test_upload_list_update_download_delete_and_cascade(self):
        created = self.upload()
        self.assertEqual(created['category'], 'work_reference')
        self.assertEqual(created['label'], 'Arbeitszeugnis Acme GmbH')
        self.assertEqual(created['filename'], 'Arbeitszeugnis.pdf')
        self.assertTrue(created['include_by_default'])

        listed = profiles.list_profiles(self.session)['items'][0]
        self.assertEqual(listed['attachments'], [created])
        self.assertNotIn(base64.b64encode(PDF_FIXTURE).decode(), json.dumps(listed))

        updated = profiles.update_attachment(
            self.profile_id,
            created['id'],
            profiles.AttachmentUpdateRequest(label='ZAB Bewertung', category='certificate', include_by_default=False),
            self.session,
        )
        self.assertEqual(updated['label'], 'ZAB Bewertung')
        self.assertEqual(updated['category'], 'certificate')
        self.assertFalse(updated['include_by_default'])

        response = profiles.download_attachment(self.profile_id, created['id'], self.session)
        self.assertEqual(response.body, PDF_FIXTURE)
        self.assertEqual(response.headers['content-type'], 'application/pdf')
        self.assertEqual(response.headers['cache-control'], 'no-store')

        # Profile update keeps saved attachments intact
        profiles.update_profile(self.profile_id, profiles.ProfileRequest(name='Renamed'), self.session)
        self.assertEqual(len(profiles.list_attachments(self.profile_id, self.session)['items']), 1)

        # Delete removes attachment
        self.assertEqual(profiles.delete_attachment(self.profile_id, created['id'], self.session).status_code, 204)
        self.assertEqual(profiles.list_attachments(self.profile_id, self.session)['items'], [])

        # Cascade on profile deletion
        second = self.upload(filename='Zertifikat.pdf', category='certificate', label='CSWA')
        profiles.delete_profile(self.profile_id, self.session)
        self.assertIsNone(self.session.get(models.ProfileAttachment, second['id']))

    def test_rejects_non_pdf_and_default_attachments_helper_filters_by_flag(self):
        with self.assertRaises(HTTPException) as error:
            self.upload(data=b'not pdf', filename='bad.pdf')
        self.assertEqual(error.exception.status_code, 422)

        included = self.upload(filename='Zeugnis.pdf', category='work_reference', label='Zeugnis', include_by_default=True)
        self.upload(filename='Optional.pdf', category='other', label='Optional', include_by_default=False)
        files, labels = auto_apply._default_profile_attachments(self.session, self.profile_id)
        self.assertEqual(list(files), [f"attachment_{included['id']}"])
        self.assertIn('Arbeitszeugnis', labels[f"attachment_{included['id']}"])


if __name__ == '__main__':
    unittest.main()
