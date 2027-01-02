import time
import unittest

from hiring_scraper.app.employer_leads import MAX_LEADS, employer_leads, has_website_lead
from hiring_scraper.website_discovery import OwnerDocument, discover_missing_websites, verify_lead


def posting(description, *locations, employer_type='unverified_employer'):
    return {'description': description, 'locations': [{'label': label} for label in locations],
            'raw_metadata': {'employer_type': employer_type}}


class Site:
    def __init__(self, pages):
        self.pages = pages
        self.records = []

    def get(self, url):
        self.records.append(url)
        body = self.pages.get(url)
        if body is None:
            return {'state': 'http_error', 'status': 404}, b''
        return {'state': 'ok', 'final_url': url, 'content_type': 'text/html'}, body.encode()


def company_site(domain, imprint, title='Startseite'):
    return {f'https://{domain}/': f'<title>{title}</title><p>Willkommen</p><a href="/impressum">Impressum</a>',
            f'https://{domain}/impressum': f'<title>Impressum</title><p>{imprint}</p>'}


class EmployerLeadTests(unittest.TestCase):
    def test_reads_plain_and_obfuscated_addresses_with_the_workplace(self):
        leads = employer_leads('Acme Pumpen GmbH', [
            posting('Bewerbung an jobs(at)acme-pumpen[dot]de, mehr auf www.acme-pumpen.de/karriere.', 'Kehl, 77694')])
        self.assertEqual(leads.urls, (('posting_email', 'https://acme-pumpen.de/'),))
        self.assertEqual(leads.emails, ('jobs@acme-pumpen.de',))
        self.assertEqual((leads.city, leads.postcode), ('Kehl', '77694'))

    def test_german_punctuation_around_an_address_is_not_part_of_it(self):
        for text in ('„www.acme-pumpen.de“', '»https://acme-pumpen.de«', '{www.acme-pumpen.de}', 'www.acme-pumpen.de…',
                     'jobs@acme-pumpen.de.', 'jobs@acme-pumpen.de-Bitte', 'jobs@acme-pumpen.de_', 'Jobs@Acme-Pumpen.DE'):
            with self.subTest(text=text):
                self.assertEqual([url for _, url in employer_leads('Acme Pumpen GmbH', [posting(text)]).urls],
                                 ['https://acme-pumpen.de/'])

    def test_an_austrian_country_code_is_not_an_email_sign(self):
        self.assertEqual(employer_leads('Acme GmbH', [posting('Standort: Wien (AT) www.acme.de')]).urls,
                         (('posting_link', 'https://acme.de/'),))

    def test_shared_hosts_are_never_leads(self):
        text = ('acme@gmail.com max@web.de info@arbeitsagentur.de https://recruitingapp-5074.de.umantis.com/Jobs/1 '
                'https://acme.dvinci.de/jobs https://acme.jobs.personio.de/job/1 https://www.youtube.com/acme '
                'https://www.linkedin.com/company/acme https://bit.ly/3acme http://127.0.0.1/acme')
        self.assertEqual(employer_leads('Acme GmbH', [posting(text)]).urls, ())
        self.assertTrue(has_website_lead('Acme GmbH', posting(text + ' www.acme.de')))

    def test_long_whitespace_is_read_in_linear_time(self):
        started = time.perf_counter()
        self.assertTrue(has_website_lead('Acme GmbH', posting(' \n' * 18_000 + 'job (at) acme.de')))
        self.assertLess(time.perf_counter() - started, 1)

    def test_agency_postings_are_ignored(self):
        self.assertFalse(has_website_lead('Acme GmbH', posting('job@acme.de', employer_type='agency')))
        self.assertEqual(employer_leads('Acme GmbH', [
            posting('job@acme.de', 'Ulm, 89073', employer_type='agency')]).city, None)

    def test_the_company_domain_survives_the_cap(self):
        text = ' '.join(f'https://partner{index}.de' for index in range(MAX_LEADS + 3))
        leads = employer_leads('Zeppelin Werk GmbH', [posting(text + ' https://jobs.zeppelin-werk.de/42')])
        self.assertEqual(len(leads.urls), MAX_LEADS)
        self.assertEqual(leads.urls[0], ('posting_link', 'https://zeppelin-werk.de/'))

    def test_workplace_city_and_postcode_come_from_one_location(self):
        leads = employer_leads('Acme GmbH', [
            posting('', 'Ulm, 89073'), posting('', 'Kehl, 77694'), posting('', 'Ulm, 89073')])
        self.assertEqual((leads.city, leads.postcode), ('Ulm', '89073'))


class PostingLeadVerificationTests(unittest.TestCase):
    def verify(self, name, domain, imprint, method='posting_email', **tags):
        return verify_lead({'source_id': '1', 'name': name, 'tags': tags}, f'https://{domain}/',
                           Site(company_site(domain, imprint)), method)

    def test_an_imprint_with_the_exact_legal_name_verifies_a_branch_workplace(self):
        decision = self.verify('Acme Pumpen GmbH & Co. KG', 'acme-pumpen.de',
                               'Acme Pumpen GmbH und Co. KG, Hafenweg 1, 20095 Hamburg', **{'addr:city': 'Kehl'})
        self.assertTrue(decision['accepted'], decision)
        self.assertEqual(decision['website_url'], 'https://acme-pumpen.de/')

    def test_a_parent_company_or_other_legal_entity_is_rejected(self):
        for name, domain, imprint in (
                ('FairNetz GmbH', 'stadtwerke-reutlingen.de', 'Stadtwerke Reutlingen GmbH und FairNetz GmbH'),
                ('Acme Pumpen GmbH', 'acme-pumpen.de', 'Acme Holding AG, Hafenweg 1, 20095 Hamburg'),
                ('Acme Verwaltungs GmbH', 'acme-pumpen.de',
                 'Acme Pumpen GmbH & Co. KG<br>Komplementärin:<br>Acme Verwaltungs GmbH'),
                ('Stadtwerke Reutlingen Netz GmbH', 'stadtwerke-reutlingen.de', 'Stadtwerke Reutlingen GmbH'),
                ('Klara Info GmbH', 'muster-portal.info', 'Muster Verlag GmbH<br>Hosting:<br>Klara Info GmbH'),
                ('Henkel AG', 'henkel.de', 'Henkel AG & Co. KGaA'),
                ('Acme Pumpen GmbH', 'acme-pumpen.de', 'Nord Acme Pumpen GmbH, 20095 Hamburg'),
                ('Acme Pumpen GmbH', 'acme-pumpen.de', 'Acme Pumpen GmbH & Co. KG, 20095 Hamburg'),
                ('Acme Pumpen GmbH', 'acme-pumpen.de',
                 'Acme Holding AG<br>vertreten durch<br>Acme Pumpen GmbH, 20095 Hamburg')):
            with self.subTest(imprint=imprint):
                self.assertFalse(self.verify(name, domain, imprint)['accepted'])

    def test_inline_markup_and_line_breaks_do_not_shorten_the_operator(self):
        for imprint in ('<strong>Acme Pumpen GmbH</strong> &amp; Co. KG', '<b>Acme Pumpen GmbH</b><br>&amp; Co. KG',
                        '<span>Acme</span> <span>Pumpen GmbH</span><br>und Co. KG', 'Acme Pumpen GmbH u. Co. KG',
                        'Acme Pumpen GmbH<br>u. Co. KG', 'Acme Pumpen GmbH u.Co. KG'):
            with self.subTest(imprint=imprint):
                self.assertFalse(self.verify('Acme Pumpen GmbH', 'acme.de', imprint)['accepted'])
                self.assertTrue(self.verify('Acme Pumpen GmbH & Co. KG', 'acme.de', imprint)['accepted'])

    def test_a_conflicting_operator_outweighs_branding_and_other_imprints(self):
        branded = company_site('acme.de', 'Acme Pumpen GmbH & Co. KG', title='Acme Pumpen GmbH')
        archived = company_site('acme.de', 'Acme Holding AG<br><a href="/impressum-archiv">Impressum Archiv</a>')
        archived['https://acme.de/impressum-archiv'] = '<title>Impressum</title><p>Acme Pumpen GmbH</p>'
        translated = company_site('acme.de', 'Acme Pumpen GmbH<br><a href="/imprint">Imprint</a>')
        translated['https://acme.de/imprint'] = '<title>Imprint</title><p>Provider: Acme Pumpen GmbH</p>'
        for pages, accepted in ((branded, False), (archived, False), (translated, True)):
            with self.subTest(pages=pages):
                self.assertEqual(verify_lead({'source_id': '1', 'name': 'Acme Pumpen GmbH', 'tags': {}},
                                             'https://acme.de/', Site(pages), 'posting_email')['accepted'], accepted)

    def test_credits_directories_and_top_level_domains_are_not_ownership(self):
        for name, domain, imprint in (
                ('Klara Info GmbH', 'mustermann-portal.info', 'Max Mustermann'),
                ('Klara Info GmbH', 'mustermann-info.de',
                 'Max Mustermann<h2>Konzept &amp; Gestaltung</h2>Klara Info GmbH'),
                ('Acme Pumpen GmbH', 'acme.de', '<nav>Firma eintragen</nav><p>Acme Pumpen GmbH</p>'),
                ('Klara Info GmbH', 'mustermann-portal.info', 'Klara Info GmbH')):
            with self.subTest(domain=domain, imprint=imprint):
                self.assertFalse(self.verify(name, domain, imprint)['accepted'])

    def test_a_rejected_operator_is_not_accepted_through_a_map_email_or_search(self):
        pages = company_site('acme.de', 'Acme Pumpen GmbH & Co. KG, Hafenweg 1, 77694 Kehl', title='Acme Pumpen GmbH')
        candidate = {'source_id': '1', 'name': 'Acme Pumpen GmbH',
                     'tags': {'addr:city': 'Kehl', 'addr:postcode': '77694', 'email': 'info@acme.de'},
                     'known_from_postings': True}
        for method in ('posting_link', 'email', 'search'):
            with self.subTest(method=method):
                self.assertFalse(verify_lead(candidate, 'https://acme.de/', Site(pages), method)['accepted'])

    def test_an_employer_without_a_legal_form_is_also_checked_against_the_operator(self):
        for imprint, accepted in (('Acme Pumpen GmbH, jobs@acme.de', True),
                                  ('Acme Pumpen GmbH – Betreiber: Acme Holding AG, jobs@acme.de', False)):
            with self.subTest(imprint=imprint):
                pages = company_site('acme.de', imprint, title='Acme Pumpen')
                decision = verify_lead({'source_id': '1', 'name': 'Acme Pumpen', 'tags': {'posting:email': 'jobs@acme.de'}},
                                       'https://acme.de/', Site(pages), 'posting_email')
                self.assertEqual(decision['accepted'], accepted)

    def test_an_operator_that_equals_the_page_title_still_counts(self):
        for body, accepted in (('<h1>Impressum</h1><p>Acme Pumpen GmbH</p>', True),
                               ('<h1>Acme Pumpen GmbH</h1><p>Hafenweg 1</p>', True),
                               ('<h1>Acme Pumpen GmbH</h1><p>Betreiber: Acme Holding AG</p>', False),
                               ('<h1>Acme Holding AG</h1><p>Acme Pumpen GmbH</p>', False),
                               ('<h1>Acme <span>Pumpen</span> GmbH</h1><p>Betreiber: Acme Holding AG</p>', False),
                               ('<h1>Acme Pumpen GmbH</h1><h2>Betreiber: Acme Holding AG</h2>', False),
                               ('<p>Acme Pumpen GmbH</p><p>Betreiber:<br>Acme Holding AG</p>', False),
                               ('<p>Acme Pumpen GmbH – Betreiber: Acme Holding AG</p>', False),
                               ('<p>Acme Pumpen GmbH</p><p>Website-Betreiber: Acme Holding AG</p>', False),
                               ('Acme Pumpen GmbH<br>Betreiber dieser Internetpräsenz:<br>Acme Holding AG', False),
                               ('<p>Betreiber der Website ist die Acme Pumpen GmbH</p>', True),
                               ('<p>Acme Pumpen GmbH</p><p>Hausbank: Nord Bank AG</p>', True)):
            pages = company_site('acme.de', '')
            pages['https://acme.de/impressum'] = f'<title>Acme Pumpen GmbH</title>{body}'
            with self.subTest(body=body):
                self.assertEqual(verify_lead({'source_id': '1', 'name': 'Acme Pumpen GmbH', 'tags': {}},
                                             'https://acme.de/', Site(pages), 'posting_email')['accepted'], accepted)

    def test_german_legal_forms_and_umlaut_domains_are_understood(self):
        for name, domain, imprint in (
                ('Henkel AG & Co. KGaA', 'henkel.de', 'Henkel AG und Co. KGaA'),
                ('Volksbank Karlsruhe eG', 'volksbank-karlsruhe.de', 'Volksbank Karlsruhe eG'),
                ('Müller & Söhne GmbH', 'mueller-soehne.de', 'Müller und Söhne GmbH'),
                ('Bäckerei Müller GmbH', 'xn--bckerei-mller-bfb28a.de', 'Bäckerei Müller GmbH')):
            with self.subTest(name=name):
                self.assertTrue(self.verify(name, domain, imprint)['accepted'])

    def test_common_imprint_wording_may_precede_the_operator(self):
        for imprint in ('Angaben gemäß § 5 DDG: Acme Pumpen GmbH, 20095 Hamburg',
                        '<h2>Acme Pumpen GmbH</h2>Hafenweg 1', 'Diensteanbieter<br>Acme Pumpen GmbH'):
            with self.subTest(imprint=imprint):
                self.assertTrue(self.verify('Acme Pumpen GmbH', 'acme-pumpen.de', imprint)['accepted'])

    def test_a_domain_that_redirects_to_an_application_system_is_rejected(self):
        class Redirecting(Site):
            def get(self, url):
                record, body = super().get(url)
                return {**record, 'final_url': url.replace('acme-pumpen.de', 'acme-pumpen.jobs.personio.de')}, body

        site = Redirecting(company_site('acme-pumpen.de', 'Acme Pumpen GmbH'))
        decision = verify_lead({'source_id': '1', 'name': 'Acme Pumpen GmbH', 'tags': {}},
                               'https://acme-pumpen.de/', site, 'posting_email')
        self.assertFalse(decision['accepted'])

    def test_a_map_email_for_the_same_domain_does_not_hide_the_posting_evidence(self):
        pages = {**company_site('acme-pumpen.de', 'Acme Pumpen GmbH'),
                 **company_site('acme-pumpen.com', 'Acme Pumpen GmbH')}
        candidate = {'source_id': '1', 'name': 'Acme Pumpen GmbH', 'tags': {'email': 'info@acme-pumpen.de'},
                     'posting_leads': (('posting_link', 'https://acme-pumpen.de/'),
                                       ('posting_link', 'https://acme-pumpen.com/'))}
        discover_missing_websites([candidate], Site(pages))
        self.assertIsNone(candidate.get('website_url'))
        candidate['posting_leads'] = candidate['posting_leads'][:1]
        discover_missing_websites([candidate], Site(pages))
        self.assertEqual(candidate['website_url'], 'https://acme-pumpen.de/')

    def test_search_results_keep_the_stricter_location_check(self):
        self.assertFalse(self.verify('Acme Pumpen GmbH', 'acme-pumpen.de', 'Acme Pumpen GmbH, 20095 Hamburg',
                                     method='search')['accepted'])

    def test_two_verified_domains_stay_unresolved(self):
        pages = {**company_site('acme-pumpen.de', 'Acme Pumpen GmbH'),
                 **company_site('acme-pumpen.com', 'Acme Pumpen GmbH')}
        leads = (('posting_email', 'https://acme-pumpen.de/'), ('posting_link', 'https://acme-pumpen.com/'))
        candidate = {'source_id': '1', 'name': 'Acme Pumpen GmbH', 'tags': {}, 'posting_leads': leads}
        discover_missing_websites([candidate], Site(pages))
        self.assertIsNone(candidate.get('website_url'))

        candidate['posting_leads'] = leads[1:]
        discover_missing_websites([candidate], Site(pages))
        self.assertEqual(candidate['website_url'], 'https://acme-pumpen.com/')
        self.assertEqual(candidate['domain_match_method'], 'posting_link_verified_page')

    def test_valueless_attributes_do_not_break_the_reader(self):
        document = OwnerDocument()
        document.feed('<div class id><p>Acme GmbH</p></div>')
        self.assertIn('Acme GmbH', ' '.join(document.text))


if __name__ == '__main__':
    unittest.main()
