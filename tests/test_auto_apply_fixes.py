import asyncio
from types import SimpleNamespace
import unittest

from hiring_scraper.app import apply_session, auto_apply, auto_apply_browser, auto_apply_reasons


class AutoApplyErrorReductionUnitTests(unittest.TestCase):
    def test_resolve_channel_distinguishes_channel_disabled_from_ambiguous(self):
        web_job = SimpleNamespace(
            url='https://job-boards.eu.greenhouse.io/unframe/jobs/5030332101',
            description='Join our engineering team.',
            raw_metadata={},
        )
        email_only_settings = SimpleNamespace(channels=['email'], form_automation=False)
        both_settings = SimpleNamespace(channels=['email', 'form'], form_automation=False)
        form_only_settings = SimpleNamespace(channels=['form'], form_automation=False)

        self.assertEqual(
            auto_apply.resolve_channel(web_job, email_only_settings, smtp_configured=True).reason,
            'channel_disabled',
        )
        self.assertEqual(
            auto_apply.resolve_channel(web_job, both_settings, smtp_configured=True),
            auto_apply.ChannelResolution('form', web_job.url, None),
        )

        email_job = SimpleNamespace(
            url='not-a-public-url',
            description='Bitte senden Sie Ihre Bewerbung per E-Mail an jobs@example.de.',
            raw_metadata={},
        )
        self.assertEqual(
            auto_apply.resolve_channel(email_job, form_only_settings, smtp_configured=True).reason,
            'channel_disabled',
        )
        self.assertEqual(
            auto_apply.resolve_channel(email_job, both_settings, smtp_configured=True),
            auto_apply.ChannelResolution('email', 'jobs@example.de', None),
        )

        ambiguous_job = SimpleNamespace(
            url='https://company.example.de/jobs/1',
            description=(
                'Bewerbungen an jobs-nord@example.de. '
                'Oder senden Sie Ihre Bewerbung an jobs-sued@example.de.'
            ),
            raw_metadata={},
        )
        self.assertEqual(
            auto_apply.resolve_channel(ambiguous_job, both_settings, smtp_configured=True).reason,
            'ambiguous_channel',
        )

    def test_document_finding_issues_ignores_stale_pdf_findings_when_render_clean(self):
        doc = SimpleNamespace(findings=[
            {
                'code': 'review_format',
                'severity': 'high',
                'unit_id': None,
                'message': 'PDF check failed: pdfium_control_chars.',
            },
            {
                'code': 'review_format',
                'severity': 'high',
                'unit_id': None,
                'message': 'The PDFium text extraction check reports one control or replacement character in the letter PDF.',
            },
        ])
        clean_render = SimpleNamespace(checks=[
            {'code': 'pdfium_control_chars', 'status': 'passed'},
        ])
        self.assertEqual(auto_apply._document_finding_issues('letter', doc, render=clean_render), [])

        grounding_doc = SimpleNamespace(findings=[
            {
                'code': 'review_grounding',
                'severity': 'high',
                'unit_id': 'u-letter-p1',
                'message': 'Unverified qualification claim.',
            },
        ])
        issues = auto_apply._document_finding_issues('letter', grounding_doc, render=clean_render)
        self.assertEqual(len(issues), 1)
        self.assertIn('review_grounding', issues[0])

    def test_confirmation_regex_keeps_generic_thank_you_rejected(self):
        self.assertIsNone(auto_apply_browser._CONFIRMATION.search('Thank you for your interest!'))
        self.assertIsNotNone(auto_apply_browser._CONFIRMATION.search('Thank you for your application.'))
        self.assertIsNotNone(auto_apply_browser._CONFIRMATION.search('Vielen Dank für Ihre Bewerbung!'))

    def test_posting_unavailable_regex_matches_closed_postings_only(self):
        self.assertIsNotNone(auto_apply_browser._POSTING_UNAVAILABLE.search('Seite nicht gefunden'))
        self.assertIsNotNone(auto_apply_browser._POSTING_UNAVAILABLE.search('This job is no longer open.'))
        self.assertIsNotNone(auto_apply_browser._POSTING_UNAVAILABLE.search('This vacancy has now expired.'))
        self.assertIsNone(auto_apply_browser._POSTING_UNAVAILABLE.search('Apply now for Senior Product Manager'))

    def test_reason_formatting_hides_raw_internal_codes(self):
        for code in ('match_ineligible', 'score_below_min', 'job_filtered', 'posting_unavailable',
                     'channel_disabled', 'posting_language_unsupported:fr'):
            issue = auto_apply_reasons.issue_summary(state='skipped', channel='form', reason=code)
            self.assertNotIn('_', issue['title'])
            self.assertTrue(issue['title'])
        french_issue = auto_apply_reasons.issue_summary(
            state='skipped', channel='form', reason='posting_language_unsupported:fr',
        )
        self.assertEqual(french_issue['title'], 'Posting is in French')

    def test_finish_prioritizes_needs_user_and_avoids_untouched_required_noise(self):
        session = apply_session.ApplySession(
            profile_id=1, job_id=1, url='https://example.com', title='Role',
            context={}, files={}, autostart=False,
        )
        session._agent_active = True

        async def fake_observe(_offset):
            return {
                'url': 'https://example.com',
                'title': 'Apply',
                'tabs': [],
                'text': 'Application form',
                'text_offset': 0,
                'text_total': 16,
                'frames': [{
                    'frame': 0,
                    'url': 'https://example.com',
                    'fields': [
                        {'ref': 'f0e1', 'label': 'Vorname', 'error': 'Required answer is missing.'},
                        {'ref': 'f0e2', 'label': 'Nachname', 'error': 'Required answer is missing.'},
                        {'ref': 'f0e3', 'label': 'E-Mail', 'error': 'Invalid email', 'touched': True, 'native_error': 'Invalid email'},
                    ],
                    'buttons': [],
                    'links': [],
                }],
            }

        session._observe = fake_observe
        asyncio.run(session._tool('finish', {
            'summary': 'Stopped due to missing facts.',
            'needs_user': ['Geburtsdatum und Postleitzahl fehlen.'],
        }))
        self.assertEqual(session.needs_user[0], 'Geburtsdatum und Postleitzahl fehlen.')
        self.assertIn('E-Mail: Invalid email', session.needs_user)
        self.assertFalse(any('Vorname' in item for item in session.needs_user))

        asyncio.run(session._tool('finish', {
            'summary': 'Ready for review.',
            'needs_user': [],
        }))
        joined = '\n'.join(session.needs_user)
        self.assertIn('E-Mail: Invalid email', joined)
        self.assertIn('Vorname', joined)
        self.assertIn('Nachname', joined)

    def test_autonomous_finish_verifies_posting_unavailable_and_blocks_after_submit(self):
        session = auto_apply_browser.AutonomousApplySession(
            profile_id=1, job_id=1, url='https://example.com/jobs/1', title='Role',
            context={}, files={}, autostart=False, authorise=lambda: None,
        )
        session._agent_active = True

        async def observe_open(_offset):
            return {
                'url': 'https://example.com/jobs/1',
                'title': 'Open role',
                'tabs': [],
                'text': 'Apply now for Product Manager',
                'text_offset': 0,
                'text_total': 29,
                'frames': [{'frame': 0, 'url': 'https://example.com/jobs/1', 'fields': [], 'buttons': [], 'links': []}],
            }

        session._observe = observe_open
        asyncio.run(session._tool('finish', {
            'summary': 'Claimed closed',
            'needs_user': [],
            'posting_unavailable': True,
            'unavailable_evidence': 'Seite nicht gefunden',
        }))
        self.assertFalse(session.posting_unavailable)

        async def observe_closed(_offset):
            return {
                'url': 'https://example.com/jobs/1',
                'title': 'Not found',
                'tabs': [],
                'text': 'Diese Stellenanzeige ist leider Seite nicht gefunden.',
                'text_offset': 0,
                'text_total': 52,
                'frames': [{'frame': 0, 'url': 'https://example.com/jobs/1', 'fields': [], 'buttons': [], 'links': []}],
            }

        session._observe = observe_closed
        asyncio.run(session._tool('finish', {
            'summary': 'Posting 404',
            'needs_user': [],
            'posting_unavailable': True,
            'unavailable_evidence': 'Seite nicht gefunden',
        }))
        self.assertTrue(session.posting_unavailable)
        self.assertEqual(session.unavailable_evidence, 'Seite nicht gefunden')

        # Never mark posting_unavailable once submission was attempted
        session.posting_unavailable = False
        session.submission_attempted = True
        session._last_http_status = 404
        asyncio.run(session._tool('finish', {
            'summary': 'After submit',
            'needs_user': [],
            'posting_unavailable': True,
            'unavailable_evidence': 'Seite nicht gefunden',
        }))
        self.assertFalse(session.posting_unavailable)

