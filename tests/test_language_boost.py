import unittest
from types import SimpleNamespace
from unittest import mock

from hiring_scraper.app import analysis_gate
from hiring_scraper.app.match_compute import build_explanation
from hiring_scraper.gates.language_boost import boosted_language_request
from hiring_scraper.matching_v3 import match_job_v3
from hiring_scraper.matching_v3.score import LANGUAGE_BOOST_SIGNAL
from test_matching_v3 import ANALYSIS, JOB, PROFILE, evidence

BOOSTED = {**PROFILE, 'languages': ['German', 'English', 'Spanish'],
           'language_levels': {**PROFILE['language_levels'], 'Spanish': 'native'}, 'boosted_languages': ['Spanish']}
SPANISH_JOB = {**JOB, 'description': JOB['description'] + ' Fließende Spanischkenntnisse erforderlich.'}


def asks(description='', title='Customer Success Manager', languages=('Spanish',)):
    return boosted_language_request({'title': title, 'description': description}, languages) is not None


class RequestedLanguageTests(unittest.TestCase):
    def test_required_or_welcome_language_is_found(self):
        for text in (
            'Fluent Spanish required.',
            'Your profile\n- Fluent in German and Spanish',
            'Ihr Profil\n- Verhandlungssichere Spanischkenntnisse',
            'Ihr Profil\n- Deutsch oder Spanisch auf C1 Niveau',
            'Spanish is a plus.',
            'Spanish would be a big plus.',
            'Spanisch von Vorteil.',
            'Gute Englischkenntnisse, Spanisch wünschenswert.',
            'Weitere Sprachen wie Spanisch oder Französisch sind von Vorteil.',
            'Nice to have\n- Spanish language skills',
            'Wir suchen spanischsprachige Mitarbeitende für den Support.',
        ):
            with self.subTest(text):
                self.assertTrue(asks(text))

    def test_title_counts_as_a_request(self):
        for title in ('Customer Support Agent - Spanish', 'Spanish speaking Sales Manager',
                      'Spanischsprachiger Kundenberater (m/w/d)'):
            with self.subTest(title):
                self.assertTrue(asks(title=title))

    def test_other_mentions_do_not_count(self):
        for text in (
            'Fluent German required.',
            'Spanish is not required.',
            'Spanisch ist nicht erforderlich.',
            'You will grow our Spanish market.',
            'Experience with the Spanish market is a plus.',
            'Our team speaks Spanish and English.',
            'We offer\n- Spanish lessons and a gym',
            '',
        ):
            with self.subTest(text):
                self.assertFalse(asks(text))
        self.assertFalse(asks(title='Country Manager Spanish Market'))

    def test_german_spelling_in_the_profile_matches_english_postings(self):
        self.assertTrue(asks('Fluent Spanish required.', languages=['Spanisch']))
        self.assertFalse(asks('Fluent Spanish required.', languages=[]))


class BoostedScoreTests(unittest.TestCase):
    def score(self, job=SPANISH_JOB, profile=BOOSTED, **support):
        return match_job_v3(job, profile, analysis=ANALYSIS, evidence=evidence(**support))

    def test_weak_and_strong_fits_reach_eighty_and_keep_their_order(self):
        weak, strong = self.score(), self.score(duty=0.99, req=0.99, role=0.99, domain=0.99)
        self.assertGreaterEqual(weak['score'], 80)
        self.assertGreater(strong['score'], weak['score'])
        self.assertLessEqual(strong['score'], 100)
        self.assertLess(weak['fit_score'], 30)
        self.assertEqual(weak['fit_tier'], 'possible')
        row = next(row for row in weak['explanation'] if row['signal'] == LANGUAGE_BOOST_SIGNAL)
        self.assertEqual(weak['fit_score'] + row['contribution'], weak['score'])
        self.assertIn('Spanischkenntnisse', row['job_quote'])
        self.assertEqual(build_explanation(weak)['fit_score'], weak['fit_score'])
        self.assertEqual(build_explanation(weak, max_bytes=300)['fit_score'], weak['fit_score'])

    def test_nothing_changes_without_the_toggle_or_the_language(self):
        plain = {**BOOSTED, 'boosted_languages': []}
        for job, profile in ((SPANISH_JOB, plain), (JOB, BOOSTED)):
            result = self.score(job, profile)
            self.assertLess(result['score'], 30)
            self.assertNotIn('fit_score', result)
        self.assertEqual(self.score(JOB, BOOSTED), self.score(JOB, plain))

    def test_excluded_job_is_not_lifted(self):
        result = self.score(profile={**BOOSTED, 'excluded_terms': ['Sachbearbeiter']})
        self.assertFalse(result['eligible'])
        self.assertLess(result['score'], 30)


class AnalysisOrderTests(unittest.TestCase):
    def test_boosted_language_moves_a_posting_up_the_analysis_queue(self):
        from hiring_scraper.app import job_analysis_worker as worker
        jobs = [SimpleNamespace(id=1, title='Agent', description='Fluent Spanish required.', raw_metadata={}),
                SimpleNamespace(id=2, title='Agent', description='Fluent German required.', raw_metadata={})]
        session = mock.Mock()
        session.scalars.return_value.all.return_value = jobs
        inputs = {'title_roles': [], 'preferences': {'boosted_languages': ['Spanish']}}
        with mock.patch.object(worker, '_profiles', return_value=[SimpleNamespace(id=7)]), \
                mock.patch.object(worker, '_profile_inputs', return_value=inputs), \
                mock.patch.object(worker, 'analysis_rule_out', return_value=None), \
                mock.patch.object(worker, '_feedback_centroids', return_value={}):
            scores = worker._prerank_scores(session, {1: 0.82, 2: 0.82})
        self.assertAlmostEqual(scores[1], 0.82 + analysis_gate.LANGUAGE_BOOST)
        self.assertEqual(scores[2], 0.82)

    def test_only_a_used_boost_changes_the_queue_fingerprint(self):
        def inputs(**extra):
            return analysis_gate.profile_prerank_inputs(SimpleNamespace(matching_preferences={**PROFILE, **extra}))
        self.assertEqual(inputs(), inputs(boosted_languages=[]))
        self.assertNotEqual(inputs(), inputs(boosted_languages=['Spanish']))


class ProfileSaveTests(unittest.TestCase):
    def save(self, profile, **fields):
        from hiring_scraper.app import profiles
        with mock.patch.object(profiles, 'profile_json', side_effect=lambda row: row.preferences):
            return profiles._save(profile, profiles.ProfileRequest(name='Alex', **fields), mock.Mock())

    def test_boost_reaches_matching_and_survives_older_clients(self):
        from hiring_scraper.app.models import UserProfile
        profile = UserProfile(low_afd_vote_share_weight=0)
        self.save(profile, languages=['Spanish'], boosted_languages=['Spanish'])
        self.assertEqual(profile.matching_preferences['boosted_languages'], ['Spanish'])
        self.save(profile, languages=['Spanish'])
        self.assertEqual(profile.matching_preferences['boosted_languages'], ['Spanish'])
        self.save(profile, languages=['Spanish'], boosted_languages=[])
        self.assertNotIn('boosted_languages', profile.matching_preferences)


if __name__ == '__main__':
    unittest.main()
