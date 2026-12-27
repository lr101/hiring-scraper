from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from hiring_scraper.app import apply_sessions, profiles
from hiring_scraper.app.models import Job, UserProfile, utcnow


def _profile(details: dict | None = None, **preferences) -> UserProfile:
    return UserProfile(id=1, name='Search', preferences={
        'application_details': {'first_name': 'Ada', **(details or {}), 'preferences': preferences},
    })


def _applicant(profile: UserProfile, language: str | None = 'de') -> dict:
    job = Job(id=2, title='Produktmanager', url='https://orbit-werke.de/jobs/2', raw_metadata={}, description='')
    return apply_sessions._context(profile, job, '', language=language)['applicant']


class HouseNumberTests(unittest.TestCase):
    def _save(self, profile: UserProfile, details: dict) -> tuple[dict, MagicMock]:
        request = profiles.ProfileRequest(name='Search', application_details=details)
        with patch.object(profiles, 'source_changes'), \
                patch.object(profiles, 'clear_profile_match_scores'), \
                patch.object(profiles, 'reevaluate_profile_new_applications'), \
                patch('hiring_scraper.app.application_documents_v2.mark_stale') as mark_stale:
            return profiles._save(profile, request, MagicMock()), mark_stale

    def test_saved_house_number_reaches_the_form_context(self):
        profile = UserProfile(id=1, name='Search', preferences={}, updated_at=utcnow())
        saved, _ = self._save(profile, {'street': 'Lindenallee', 'house_number': ' 12a '})
        self.assertEqual(saved['application_details']['house_number'], '12a')
        contact = _applicant(profile)['contact']
        self.assertEqual((contact['street'], contact['house_number']), ('Lindenallee', '12a'))

    def test_missing_house_number_is_never_split_from_the_street(self):
        for details in ({'street': 'Lindenallee 12'}, {'street': 'Lindenallee 12', 'house_number': ''}):
            with self.subTest(details=details):
                contact = _applicant(_profile(details))['contact']
                self.assertEqual(contact['street'], 'Lindenallee 12')
                self.assertNotIn('house_number', contact)

    def test_resaving_an_older_profile_keeps_documents_current(self):
        profile = UserProfile(id=1, name='Search', preferences={}, updated_at=utcnow())
        self._save(profile, {'street': 'Lindenallee 12'})
        profile.preferences['application_details'].pop('house_number', None)
        saved, mark_stale = self._save(profile, {'street': 'Lindenallee 12', 'house_number': ''})
        self.assertNotIn('house_number', saved['application_details'])
        mark_stale.assert_not_called()

        _, mark_stale = self._save(profile, {'street': 'Lindenallee', 'house_number': '12'})
        mark_stale.assert_called_once()

    def test_house_number_length_is_bounded(self):
        self.assertEqual(profiles.ApplicationDetails(house_number='1' * 300).house_number, '1' * 300)
        with self.assertRaises(ValidationError):
            profiles.ApplicationDetails(house_number='1' * 301)


class StartDateContextTests(unittest.TestCase):
    def test_start_date_is_phrased_without_inventing_a_notice_period(self):
        start = date.today() + timedelta(days=60)
        sentences = {
            'de': f'Mein frühestmöglicher Eintrittstermin ist der {start:%d.%m.%Y}.',
            'en': f'My earliest possible start date is {start.day} {start:%B %Y}.',
        }
        for language, sentence in sentences.items():
            for empty in ({}, {'notice_period': ''}):
                with self.subTest(language=language, empty=empty):
                    answers = _applicant(_profile(available_from=start.isoformat(), **empty), language)[
                        'application_preferences']
                    self.assertEqual(answers, {
                        'available_from': start.isoformat(), 'start_date_sentence': sentence,
                    })

    def test_saved_notice_period_stays_separate_from_the_start_date(self):
        start = (date.today() + timedelta(days=60)).isoformat()
        answers = _applicant(_profile(available_from=start, notice_period='3 Monate'))['application_preferences']
        self.assertEqual(answers['notice_period'], '3 Monate')
        self.assertEqual(answers['available_from'], start)
        self.assertNotIn('3 Monate', answers['start_date_sentence'])

    def test_elapsed_start_date_does_not_contradict_a_saved_notice_period(self):
        elapsed = (date.today() - timedelta(days=30)).isoformat()
        without_notice = _applicant(_profile(available_from=elapsed))['application_preferences']
        self.assertEqual(without_notice['start_date_sentence'], 'Ich bin ab sofort verfügbar.')
        self.assertNotIn('notice_period', without_notice)
        with_notice = _applicant(_profile(available_from=elapsed, notice_period='3 Monate'))['application_preferences']
        self.assertEqual(with_notice['start_date_sentence'], 'Meine Kündigungsfrist beträgt 3 Monate.')

    def test_unknown_start_date_adds_no_sentence(self):
        self.assertNotIn('application_preferences', _applicant(_profile(available_from='', notice_period='')))
        self.assertEqual(
            _applicant(_profile(notice_period='3 Monate'))['application_preferences'], {'notice_period': '3 Monate'})

    def test_notice_period_saved_only_in_german_reaches_german_forms(self):
        profile = _profile(notice_period='')
        profile.preferences['localized_content'] = {'de': {'application_preferences': {'notice_period': 'Drei Monate'}}}
        self.assertEqual(_applicant(profile, 'de')['application_preferences'], {'notice_period': 'Drei Monate'})
        self.assertNotIn('application_preferences', _applicant(profile, 'en'))


if __name__ == '__main__':
    unittest.main()
