import unittest
from types import SimpleNamespace

from hiring_scraper.app.document_filenames import applicant_first_name, document_filename


class DocumentFilenameTests(unittest.TestCase):
    def test_names_follow_label_company_first_name(self):
        for kind, language, expected in [
            ('letter', 'de', 'Anschreiben_Kestrel_Werke_Eli.pdf'),
            ('cv', 'de', 'Lebenslauf_Kestrel_Werke_Eli.pdf'),
            ('cv', 'en', 'CV_Kestrel_Werke_Eli.pdf'),
            ('letter', 'en', 'Cover_Letter_Kestrel_Werke_Eli.pdf'),
        ]:
            with self.subTest(kind=kind, language=language):
                self.assertEqual(document_filename(kind, language, 'Eli', 'Kestrel Werke'), expected)

    def test_company_drops_legal_form_parenthetical_and_path_characters(self):
        self.assertEqual(document_filename('letter', 'de', 'Eli', 'Wren Verlag für Recht GmbH & Co. KG'),
                         'Anschreiben_Wren_Verlag_für_Recht_Eli.pdf')
        self.assertEqual(document_filename('letter', 'de', 'Eli', 'Wren Museum (Wren Museum GmbH)'),
                         'Anschreiben_Wren_Museum_Eli.pdf')
        self.assertEqual(document_filename('cv', 'en', 'Eli', '../A/B: "C"*'), 'CV_A_B_C_Eli.pdf')
        self.assertEqual(document_filename('cv', 'en', 'Eli', 'AG'), 'CV_AG_Eli.pdf')

    def test_missing_parts_are_left_out_and_long_names_are_bounded(self):
        self.assertEqual(document_filename('letter', 'de', '', None), 'Anschreiben.pdf')
        self.assertEqual(document_filename('cv', None, 'Eli', '  '), 'CV_Eli.pdf')
        long_name = document_filename('letter', 'de', 'E' * 500, 'K' * 500)
        self.assertLessEqual(len(long_name), 180)
        self.assertTrue(long_name.startswith('Anschreiben_K') and long_name.endswith('E.pdf'))

    def test_first_name_comes_from_application_details_then_profile_name(self):
        details = {'application_details': {'first_name': ' Anna  Lena ', 'last_name': 'Example'}}
        self.assertEqual(applicant_first_name(SimpleNamespace(preferences=details, name='Other Person')), 'Anna Lena')
        self.assertEqual(applicant_first_name(SimpleNamespace(preferences={}, name='Eli Example')), 'Eli')
        self.assertEqual(applicant_first_name(SimpleNamespace(preferences=None, name='')), '')
        self.assertEqual(applicant_first_name(None), '')
        self.assertEqual(document_filename('cv', 'de', 'Anna Lena', 'Kestrel'), 'Lebenslauf_Kestrel_Anna_Lena.pdf')


if __name__ == '__main__':
    unittest.main()
