from types import SimpleNamespace
import unittest


class AutomaticPreparationTests(unittest.TestCase):
    def test_language_uses_posting_and_available_cv(self):
        from hiring_scraper.app.auto_preparation import document_language
        self.assertEqual(document_language('Wir suchen Sie und Ihre Kenntnisse für unsere Aufgaben', {'de': {}, 'en': {}}), 'de')
        self.assertEqual(document_language('We are looking for you and your experience', {'de': {}, 'en': {}}), 'en')
        self.assertEqual(document_language('We are looking for you', {'de': {}}), 'de')

    def test_posting_language_handles_sparse_german_and_url_hints(self):
        from hiring_scraper.app.auto_preparation import posting_language_with_detail

        amexus = SimpleNamespace(
            title='IT-Projektleiter (m/w/d)',
            url='https://amexus.softgarden.io/job/67845582/IT-Projektleiter-m-w-d-?l=de',
            raw_metadata={},
            description='- Vollzeit\n- Hybrid\n- Mit Berufserfahrung\n- 48599 Gronau, Deutschland',
        )
        self.assertEqual(posting_language_with_detail(amexus), ('de', None))

        title_only_de = SimpleNamespace(
            title='Business Analyst (m/w/d)',
            url='https://www.arbeitsagentur.de/jobsuche/jobdetail/13644-183862-S',
            raw_metadata={},
            description=None,
        )
        self.assertEqual(posting_language_with_detail(title_only_de), ('de', None))

        hetzner = SimpleNamespace(
            title='Technical Business Analyst (m/f/d)',
            url='https://career.hetzner.com/en/jobs/Technical-Business-Analyst-mfd-eng-j743/',
            raw_metadata={},
            description='Who we are: We provide our customers with high-tech products. Your responsibilities: Analyze business processes.',
        )
        self.assertEqual(posting_language_with_detail(hetzner), ('en', None))

    def test_posting_language_detects_unsupported_foreign_and_keeps_ambiguous_none(self):
        from hiring_scraper.app.auto_preparation import posting_language_with_detail

        french = SimpleNamespace(
            title='STAGE - Assistant PMO Programme R&T',
            url='https://careers.liebherr.com/job/Toulouse-STAGE-Assistant-PMO/1457210733/',
            raw_metadata={},
            description="Au sein de l'équipe PMO, vous accompagnerez un programme de Recherche. Ce stage vous permettra de développer des compétences en coordination et gestion de projet avec notre entreprise.",
        )
        self.assertEqual(posting_language_with_detail(french), ('other', 'fr'))

        swedish = SimpleNamespace(
            title='Product Specialist till Vattenfall',
            url='https://careers.vattenfall.com/job/product-specialist-till-vattenfall-in-solna-jid-53398',
            raw_metadata={},
            description='Vill du vara med och utveckla Vattenfalls produkter och tjänster för våra kunder? Vi söker dig som har erfarenhet av arbete i team.',
        )
        self.assertEqual(posting_language_with_detail(swedish), ('other', 'sv'))

        ambiguous = SimpleNamespace(
            title='Product Manager',
            url='https://example.com/jobs/123',
            raw_metadata={},
            description='',
        )
        self.assertEqual(posting_language_with_detail(ambiguous), (None, None))
