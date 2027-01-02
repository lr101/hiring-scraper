import unittest
from datetime import date

from hiring_scraper.app import application_pipeline as pipeline, profiles
from hiring_scraper.documents.evidence import build_evidence
from hiring_scraper.documents.schema import CvDocument
from hiring_scraper.letter_topics import requested_topics
import test_job_directions
from hiring_scraper.app.models import UserProfile

AI = {'id': 'ai', 'name': 'Working with AI', 'keywords': ['KI', 'AI', 'Künstliche Intelligenz', 'LLM'],
      'facts': 'I use assistants to organise my job search and check every result.', 'instructions': 'Work first.'}


def names(title='Produktmanager', description='', targets=None):
    return [row['name'] for row in requested_topics([AI], title=title, description=description, targets=targets)]


class RequestTests(unittest.TestCase):
    def test_requirements_duties_and_title_ask_for_a_topic(self):
        for requirement in ('Erfahrung mit KI-Tools', 'Hands-on experience with AI assistants',
                            'Interesse an Künstlicher Intelligenz', 'Umgang mit LLMs'):
            with self.subTest(requirement):
                self.assertEqual(names(targets={'requirements': [{'text': requirement}]}), [AI['name']])
        self.assertEqual(names(targets={'duties': [{'text': 'KI-Projekte koordinieren'}]}), [AI['name']])
        self.assertEqual(names(title='Junior AI Product Manager'), [AI['name']])

    def test_company_text_does_not_count_once_the_job_is_analysed(self):
        description = 'Wir sind ein KI-Unternehmen.\nDu planst Releases.'
        self.assertEqual(names(description=description, targets={'duties': [{'text': 'Releases planen'}]}), [])
        self.assertEqual(names(description=description), [AI['name']])

    def test_similar_words_do_not_count(self):
        self.assertEqual(names(description='Kinder, Kitas, Airlines und Kia-Fahrzeuge. Main tasks: email.'), [])
        self.assertEqual(names(description='Künstliche Blumen.\nIntelligenz ist gefragt.'), [])


class LetterTests(unittest.TestCase):
    def inputs(self, *topics):
        return pipeline.PreparationInput(base_cv=test_job_directions.LetterTests.CV, profile={'requested_topics': list(topics)},
                                         job={'title': 'AI Manager'}, language='en', today=date(2027, 1, 2))

    def test_facts_reach_the_letter_but_not_the_cv_prompt(self):
        inp = self.inputs(AI)
        base = CvDocument.model_validate(inp.base_cv)
        facts = build_evidence(base, inp.profile)
        self.assertEqual(pipeline._letter_evidence(base, facts)['profile:topic:ai'], AI['facts'])
        self.assertIn(AI['instructions'], pipeline._prompt('letter', inp, {}))
        self.assertNotIn('LETTER TOPICS', pipeline._prompt('cv', inp, {}))
        self.assertNotIn('LETTER TOPICS', pipeline._prompt('letter', self.inputs(), {}))

    def test_changed_topic_outdates_the_documents(self):
        digests = {pipeline.input_digest(self.inputs(*rows)) for rows in (
            (), (AI,), ({**AI, 'facts': 'Other'},), ({**AI, 'instructions': 'Other'},))}
        self.assertEqual(len(digests), 4)


class ProfileTests(test_job_directions.ProfileTests):
    def test_letter_texts_do_not_reach_matching(self):
        profile = UserProfile(low_afd_vote_share_weight=0)
        self.save(profile, letter_topics=[AI])
        self.assertNotIn('letter_topics', profile.matching_preferences)
        self.save(profile)
        self.assertEqual(profile.preferences['letter_topics'][0]['id'], 'ai')
        self.save(profile, letter_topics=[])
        self.assertNotIn('letter_topics', profile.preferences)

    def test_limits(self):
        with self.assertRaises(ValueError):
            profiles.ProfileRequest(name='Alex', letter_topics=[AI, AI])


if __name__ == '__main__':
    unittest.main()
