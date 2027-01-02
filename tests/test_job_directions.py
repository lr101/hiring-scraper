import types
import unittest
from datetime import date
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from hiring_scraper.app import analysis_gate, application_documents_v2 as documents, application_pipeline as pipeline
from hiring_scraper.app import profiles, worker
from hiring_scraper.app.match_compute import build_explanation
from hiring_scraper.app.models import ApplicationDirection, Job, UserProfile
from hiring_scraper.job_directions import direction_for_title, direction_search_terms, resolve_direction
from hiring_scraper.matching_v3 import match_job_v3
from hiring_scraper.matching_v3.score import DIRECTION_BOOST_SIGNAL
from test_matching_v3 import ANALYSIS, JOB, PROFILE, evidence

SECURITY = {'id': 'security', 'name': 'Cyber security', 'titles': ['Informationssicherheit', 'Cyber Security', 'IT-Sicherheit', 'GRC'],
            'excluded_titles': ['Engineer', 'Entwickler'], 'motivation': 'I like rules that protect people.',
            'letter_instructions': 'Mention that I learn technical topics quickly.'}
TEACHING = {**SECURITY, 'id': 'teaching', 'name': 'Teaching', 'titles': ['Lehrkraft'], 'excluded_titles': []}


class TitleTests(unittest.TestCase):
    def test_titles_and_compounds_belong_to_the_direction(self):
        for title in ('Informationssicherheitsbeauftragter (m/w/d)', 'Junior Cybersecurity Manager',
                      'Projektmanager Cyber Security', 'IT-Sicherheitsbeauftragte:r', 'Governance Manager GRC (m/w/d)'):
            with self.subTest(title):
                self.assertEqual(direction_for_title(title, [TEACHING, SECURITY])[0]['id'], 'security')

    def test_other_and_left_out_titles_do_not(self):
        for title in ('Fachkraft für Arbeitssicherheit', 'Security Guard', 'Cyber Security Engineer',
                      'Softwareentwickler IT-Sicherheit', 'Produktmanager', '', None):
            with self.subTest(title):
                self.assertIsNone(direction_for_title(title, [SECURITY]))

    def test_choice_overrides_the_title(self):
        title, rows = 'Cyber Security Manager', [SECURITY, TEACHING]
        self.assertEqual(resolve_direction(title, rows, None)['id'], 'security')
        self.assertEqual(resolve_direction(title, rows, 'teaching')['id'], 'teaching')
        self.assertIsNone(resolve_direction(title, rows, ''))
        self.assertEqual(resolve_direction(title, rows, 'removed')['id'], 'security')

    def test_search_terms_are_shared_fairly_and_bounded(self):
        many = {**SECURITY, 'titles': [f'Title {index}' for index in range(20)]}
        terms = direction_search_terms([many, TEACHING])
        self.assertEqual(len(terms), 10)
        self.assertEqual(terms[:2], ('Title 0', 'Lehrkraft'))
        self.assertEqual(direction_search_terms([TEACHING], known=['lehrkraft']), ())

    def test_full_role_list_still_leaves_room_for_directions(self):
        with patch.object(worker, '_profile_role_lists', return_value=[[f'Role {index}' for index in range(30)]]), \
                patch.object(worker, '_profile_directions', return_value=[TEACHING]):
            terms = worker._arbeitsagentur_terms({})
        self.assertEqual((len(terms), terms[-1]), (21, 'Lehrkraft'))


class ScoreTests(unittest.TestCase):
    def score(self, title, **profile):
        return match_job_v3({**JOB, 'title': title}, {**PROFILE, **profile}, analysis=ANALYSIS, evidence=evidence())

    def test_direction_lifts_a_weak_fit_and_keeps_the_cv_score(self):
        result = self.score('Cyber Security Manager', job_directions=[SECURITY])
        plain = self.score('Cyber Security Manager')
        self.assertEqual(result['fit_score'], plain['score'])
        self.assertGreaterEqual(result['score'], 45)
        self.assertEqual(result['fit_tier'], 'possible')
        row = next(row for row in result['explanation'] if row['signal'] == DIRECTION_BOOST_SIGNAL)
        self.assertEqual(result['fit_score'] + row['contribution'], result['score'])
        self.assertEqual(build_explanation(result)['fit_score'], plain['score'])

    def test_other_jobs_keep_their_score(self):
        self.assertEqual(self.score('Cyber Security Engineer', job_directions=[SECURITY]),
                         self.score('Cyber Security Engineer'))

    def test_excluded_job_is_not_lifted(self):
        result = self.score('Cyber Security Manager', job_directions=[SECURITY], excluded_terms=['Cyber'])
        self.assertFalse(result['eligible'])
        self.assertNotIn('fit_score', result)

    def test_direction_moves_a_posting_up_the_analysis_queue(self):
        plain = analysis_gate.prerank_score(0.8, 'x', [])
        self.assertAlmostEqual(analysis_gate.prerank_score(0.8, 'x', [], in_direction=True),
                               plain + analysis_gate.DIRECTION_BOOST)
        self.assertAlmostEqual(analysis_gate.prerank_score(0.8, 'x', [], in_direction=True, language_boosted=True),
                               plain + analysis_gate.DIRECTION_BOOST)


class ProfileTests(unittest.TestCase):
    def save(self, profile, **fields):
        with patch.object(profiles, 'profile_json', side_effect=lambda row: row.preferences):
            return profiles._save(profile, profiles.ProfileRequest(name='Alex', **fields), Mock())

    def test_letter_texts_do_not_reach_matching(self):
        profile = UserProfile(low_afd_vote_share_weight=0)
        self.save(profile, job_directions=[SECURITY])
        matching = profile.matching_preferences
        self.assertEqual(set(matching['job_directions'][0]), {'id', 'name', 'titles', 'excluded_titles'})
        self.save(profile, job_directions=[{**SECURITY, 'motivation': 'Another reason.'}])
        self.assertEqual(profile.matching_preferences, matching)
        self.save(profile)
        self.assertIn('job_directions', profile.preferences)
        self.save(profile, job_directions=[])
        self.assertNotIn('job_directions', profile.preferences)

    def test_limits(self):
        for rows in ([SECURITY, SECURITY], [{**SECURITY, 'id': f'd{index}'} for index in range(6)], [{**SECURITY, 'name': ''}]):
            with self.assertRaises(ValidationError):
                profiles.ProfileRequest(name='Alex', job_directions=rows)


class LetterTests(unittest.TestCase):
    CV = {'language': 'en', 'header': {'name': 'Alex'}, 'headline': {'id': 'u-headline', 'text': 'Manager'}, 'sections': []}

    def inputs(self, direction):
        profile = {'job_direction': direction} if direction else {}
        return pipeline.PreparationInput(base_cv=self.CV, profile=profile, job={'title': 'Cyber Security Manager'},
                                         language='en', today=date(2027, 1, 2))

    def test_direction_rules_reach_letter_and_cv_stages(self):
        inp = self.inputs(SECURITY)
        rules = (pipeline.PROMPTS / 'direction.txt').read_text(encoding='utf-8').splitlines()[0]
        cv_rules = (pipeline.PROMPTS / 'direction_cv.txt').read_text(encoding='utf-8').splitlines()[1]
        for stage in ('letter', 'review', 'revise', 'revise_multi', 'motivation'):
            prompt = pipeline._prompt(stage, inp, {})
            self.assertIn(rules, prompt)
            self.assertIn(SECURITY['letter_instructions'], prompt)
        cv_prompt = pipeline._prompt('cv', inp, {})
        self.assertIn(cv_rules, cv_prompt)
        self.assertIn(SECURITY['name'], cv_prompt)
        self.assertNotIn(SECURITY['letter_instructions'], cv_prompt)
        self.assertNotIn('DIRECTION\n', pipeline._prompt('letter', self.inputs(None), {}))
        self.assertNotIn('DIRECTION\n', pipeline._prompt('cv', self.inputs(None), {}))

    def test_reason_is_citable_in_the_letter_and_kept_out_of_the_cv(self):
        from hiring_scraper.documents.evidence import build_evidence
        from hiring_scraper.documents.schema import CvDocument
        base = CvDocument.model_validate(self.CV)
        facts = build_evidence(base, self.inputs(SECURITY).profile)
        self.assertEqual(facts['profile:direction_motivation'], SECURITY['motivation'])
        self.assertIn('profile:direction_motivation', pipeline._letter_evidence(base, facts))
        self.assertIn('profile:direction_motivation', pipeline._LETTER_ONLY_SOURCES)

    def test_changed_direction_outdates_the_documents(self):
        digests = {pipeline.input_digest(self.inputs(row)) for row in (
            None, SECURITY, {**SECURITY, 'letter_instructions': 'Other'}, {**SECURITY, 'motivation': 'Other'})}
        self.assertEqual(len(digests), 4)

    def test_snapshot_uses_title_then_the_saved_choice(self):
        profile = UserProfile(id=1, name='Alex', preferences={'job_directions': [SECURITY, TEACHING]})
        job = Job(id=2, title='Cyber Security Manager')
        for choice, expected in ((None, 'Cyber security'), ('teaching', 'Teaching'), ('', None)):
            row = ApplicationDirection(profile_id=1, job_id=2, direction_id=choice) if choice is not None else None
            session = types.SimpleNamespace(get=lambda model, _id: row)
            direction = documents._application_direction(session, profile, job)
            self.assertEqual(direction['name'] if direction else None, expected)
            self.assertEqual(documents._direction_json(session, profile, job)['choice'], choice)

    def test_unknown_choice_is_rejected(self):
        profile = UserProfile(id=1, name='Alex', preferences={'job_directions': [SECURITY]})
        session = types.SimpleNamespace(get=lambda model, _id, **_: profile if model is UserProfile else Job(id=2, title='x'))
        with self.assertRaises(HTTPException) as raised:
            documents.save_direction(1, 2, documents.DirectionRequest(choice='removed'), session)
        self.assertEqual(raised.exception.status_code, 422)


if __name__ == '__main__':
    unittest.main()
