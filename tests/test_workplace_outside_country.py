"""Foreign-only postings are recognised only from positive evidence of a workplace abroad."""
import unittest
from types import SimpleNamespace

from hiring_scraper.app.board_scope import (
    location_text_countries,
    resolve_german_city_centroid,
    workplace_outside_country,
)


def job(location_text=None, locations=(), *, remote=False, raw_metadata=None):
    return SimpleNamespace(
        location_text=location_text,
        locations=[SimpleNamespace(label=label, country_code=code, latitude=lat, longitude=lon)
                   for label, code, lat, lon in locations],
        work_arrangement='remote' if remote else None, is_remote=remote, raw_metadata=raw_metadata or {})


class WorkplaceOutsideCountryTests(unittest.TestCase):
    def test_named_foreign_country_code_or_coordinates_count_as_abroad(self):
        self.assertTrue(workplace_outside_country(job('Kraków, Poland'), 'DE'))
        self.assertTrue(workplace_outside_country(job('Remote France'), 'DE'))
        self.assertTrue(workplace_outside_country(job('Cebu', [('Cebu', 'PH', 10.3, 123.9)]), 'DE'))
        self.assertTrue(workplace_outside_country(job('Sofia', [('Sofia', None, 42.7, 23.3)]), 'DE'))

    def test_german_foreign_country_names_count_as_abroad(self):
        for label in ('Wien, Österreich', 'Zürich, Schweiz', 'Paris, Frankreich',
                      'Warschau, Polen', 'Brüssel, Belgien', 'Prag, Tschechien', 'Luxemburg'):
            with self.subTest(label=label):
                self.assertTrue(workplace_outside_country(job(label), 'DE'))

    def test_us_states_and_ambiguous_abbreviations_do_not_false_positive_as_countries(self):
        # US states must resolve to US rather than CA (Canada), IN (India), or DE (Germany).
        self.assertEqual(location_text_countries('San Francisco, CA'), {'US'})
        self.assertEqual(location_text_countries('Los Angeles, CA 90001'), {'US'})
        self.assertEqual(location_text_countries('Indianapolis, IN'), {'US'})
        self.assertEqual(location_text_countries('Newark, DE, USA'), {'US'})
        self.assertEqual(location_text_countries('Wilmington, DE'), {'US'})
        self.assertTrue(workplace_outside_country(job('Wilmington, DE'), 'DE'))
        self.assertTrue(workplace_outside_country(job('Newark, DE, USA'), 'DE'))
        # Ambiguous English/IT words must not trigger IT/IN/AT/NO country codes.
        for label in ('IT Manager, Berlin', 'IT-Standort, Berlin', 'Office (in Berlin)',
                      'Work IN Berlin', 'No location', 'Working AT HQ'):
            with self.subTest(label=label):
                self.assertEqual(location_text_countries(label), set())
                self.assertFalse(workplace_outside_country(job(label), 'DE'))
        # Real country codes in delimiter slots still match.
        self.assertEqual(location_text_countries('Milan, IT'), {'IT'})
        self.assertEqual(location_text_countries('Vienna, AT'), {'AT'})
        self.assertEqual(location_text_countries('Oslo, NO'), {'NO'})
        self.assertEqual(location_text_countries('Berlin, DE'), {'DE'})

    def test_unknown_or_german_places_are_never_abroad(self):
        for value in ('Bad Vilbel', 'Pfinztal', 'Weil der Stadt', 'Amsterdam', None, 'Karlsruhe',
                      'Parsdorf, Bavaria, Germany', 'Company address, Nordrhein-Westfalen'):
            self.assertFalse(workplace_outside_country(job(value), 'DE'), value)
        self.assertFalse(workplace_outside_country(job('Pfinztal', [('Pfinztal', None, 49.0, 8.5)]), 'DE'))

    def test_one_german_or_unknown_workplace_keeps_a_multi_location_posting(self):
        self.assertFalse(workplace_outside_country(job('Amsterdam, Netherlands; Berlin, Germany'), 'DE'))
        self.assertFalse(workplace_outside_country(job('Kraków, Poland; Ettlingen'), 'DE'))

    def test_remote_postings_follow_their_country_restriction(self):
        self.assertTrue(workplace_outside_country(
            job('Remote', remote=True, raw_metadata={'remote_country_codes': ['US']}), 'DE'))
        self.assertFalse(workplace_outside_country(
            job('Remote', remote=True, raw_metadata={'remote_country_codes': ['US', 'DE']}), 'DE'))
        self.assertFalse(workplace_outside_country(job('Remote', remote=True), 'DE'))

    def test_no_country_disables_the_rule(self):
        self.assertFalse(workplace_outside_country(job('Kraków, Poland'), None))

    def test_german_city_centroid_resolver_covers_major_hubs_and_respects_foreign_country(self):
        for label in ('München', 'Munich, Germany', 'Frankfurt am Main', 'Düsseldorf',
                      'Köln, Deutschland', 'Stuttgart', 'Hamburg', 'Nürnberg', 'Walldorf',
                      'Heidelberg', 'Karlsruhe, Baden-Württemberg'):
            with self.subTest(label=label):
                resolved = resolve_german_city_centroid(label)
                self.assertIsNotNone(resolved)
                lat, lon = resolved
                self.assertTrue(47.0 <= lat <= 55.2)
                self.assertTrue(5.8 <= lon <= 15.1)
        from hiring_scraper.app import worker
        rows = worker._location_rows({'location': 'München'}, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['precision'], rows[0]['country_code']), ('city_centroid', 'de'))
        self.assertTrue(48.0 <= rows[0]['latitude'] <= 48.3)
        self.assertIsNone(resolve_german_city_centroid('Berlin, US', 'US'))
        self.assertIsNone(resolve_german_city_centroid('Berlin, New Hampshire, United States'))
        self.assertIsNone(resolve_german_city_centroid('Wien, Österreich'))


if __name__ == '__main__':
    unittest.main()
