import unittest

from hiring_scraper.app.analysis_gate import title_role_fit, title_roles
from hiring_scraper.gates import evaluate_gates
from hiring_scraper.gates.excluded_title import excluded_term_matches
from hiring_scraper.matching_v3.score import role_source

TERMS = ['Werkstudent', 'Praktikant', 'Masterarbeit', 'Ausbildung', 'Promotionsoption',
         'Vertrieb', 'Assistenz', 'Zeitarbeit', 'Sales', 'Kundenberater']


def hidden(title, terms=TERMS):
    return bool(excluded_term_matches(title, terms))


class ExcludedTitleTermTests(unittest.TestCase):
    def test_related_forms_of_an_excluded_term_are_hidden(self):
        for title in ('Praktikum Product Management (m/w/d)', 'Pflichtpraktikum Marketing', 'Praktikantin HR',
                      'Founders Associate Intern (m/w/d)', 'Internship in PRODUCT DESIGN (M/F/D)',
                      'Student Assistant (f/m/d) in Event Management', 'Studentenjob Büro', 'Student:in BA/Science',
                      "Bachelor's Thesis: Stress Analysis", 'Abschlussarbeit - Qualität in der Batterieproduktion',
                      'Ausbildungsplatz Fachinformatiker', 'Auszubildender zum Industriekaufmann (m/w/d)',
                      'Consultant mit Promotionsabsicht', 'Mitarbeiter Innenvertrieb', 'Teamassistenz (m/w/d)',
                      'Telefonische Kundenberaterin (m/w/d)', 'Sales-Manager (m/w/d)',
                      'Salesmanager:in/ Mediaberater:in (m/w/d)', 'Bachelorand / Masterand (m/w/d)'):
            with self.subTest(title=title):
                self.assertTrue(hidden(title))

    def test_look_alike_titles_stay_visible(self):
        for title in ('Internationaler Projektmanager (m/w/d)', 'Referent Interne Kommunikation',
                      'Salesforce Consultant', 'Promotion Manager', 'Projektmanager in Teilzeitarbeit',
                      'Student Service Specialist (m/w/d)', 'Studentenwerk Projektleiter', 'Ausbildungsleiter',
                      'Product Owner (m/w/d)', 'Hypothesis-driven Product Manager'):
            with self.subTest(title=title):
                self.assertFalse(hidden(title))

    def test_families_expand_only_terms_the_profile_lists(self):
        self.assertFalse(hidden('Praktikum Marketing', ['Werkstudent']))
        self.assertFalse(hidden('Initiativbewerbung (m/w/d)', TERMS))
        self.assertTrue(hidden('Unsolicited Application', ['Initiativbewerbung']))
        self.assertEqual(excluded_term_matches('Praktikum Marketing', []), [])

    def test_short_terms_do_not_match_inside_other_words(self):
        self.assertFalse(hidden('Presales Engineer', ['Sales']))
        self.assertTrue(hidden('Presales Engineer', ['Presales']))

    def test_gate_hides_the_job_and_names_both_the_term_and_the_matched_form(self):
        result = evaluate_gates({'title': 'Praktikum Projektmanagement (m/w/d)', 'description': ''},
                                {'excluded_terms': ['Praktikant']}, {})
        self.assertFalse(result['eligible'])
        gate = result['gates']['excluded_terms']
        self.assertEqual(gate['status'], 'fail')
        self.assertIn('Praktikant', gate['reason'])
        self.assertIn('Praktikum', gate['reason'])

    def test_gate_passes_a_wanted_title(self):
        result = evaluate_gates({'title': 'Junior Projektmanager (m/w/d)', 'description': ''},
                                {'excluded_terms': ['Praktikant', 'Werkstudent']}, {})
        self.assertTrue(result['eligible'])

    def test_past_titles_matching_a_family_do_not_lift_queue_order_or_role_fit(self):
        profile = {'desired_roles': ['Product Owner'], 'excluded_terms': ['Praktikant'],
                   'cv_career_facts': {'experiences': [{'title': 'Intern Marketing'},
                                                       {'title': 'Data Analyst'}]}}
        roles = title_roles(profile)
        self.assertEqual(title_role_fit('Intern Marketing', roles), 0.0)
        self.assertGreater(title_role_fit('Data Analyst', roles), 0.0)
        self.assertEqual(role_source('Intern Marketing', profile), 'past_excluded')
        self.assertEqual(role_source('Data Analyst', profile), 'past')


if __name__ == '__main__':
    unittest.main()
