import unittest
from pathlib import Path

from hiring_scraper.app.models import ProfileCV, UserProfile
from hiring_scraper.matching_v3.evidence import units_source
from hiring_scraper.app.job_search import _profile_index_version

BASE = (Path(__file__).parent / 'fixtures/documents/flowing_en_cv.tex').read_text()
EXTRA = r"""
\section*{Academic Projects}
\begin{itemize}
\item \textbf{Prototype:} Conducted interviews. Tested user flows.
\end{itemize}
\section*{Skills}
\begin{itemize}
\item CAD and 3D printing
\end{itemize}
\section*{Certifications and Training}
\begin{itemize}
\item CSWA
\end{itemize}
\section*{References}
Do not copy this section.\par
"""


def profile(en=BASE, de=None):
    variants = {key: {'text': value} for key, value in [('en', en), ('de', de)] if value}
    return UserProfile(preferences={}, cv=ProfileCV(variants=variants))


class MatchingSourceTests(unittest.TestCase):
    def test_project_context_survives_splitting_without_contacts_or_unrelated_sections(self):
        text = BASE.replace(r'\end{document}', EXTRA + r'\end{document}')
        p = profile(text)
        rows = units_source(p.matching_preferences)['units']
        joined = ' '.join(row['text'] for row in rows)
        for expected in ['interviews', 'user flows', 'CAD', 'CSWA', 'inventory automation']:
            self.assertIn(expected, joined)
        for private in ['Jonas', 'example.test', '0009876', 'Do not copy']:
            self.assertNotIn(private, joined)
        for row in rows:
            if 'interviews' in row['text'] or 'user flows' in row['text']:
                self.assertIn('Academic Projects', row['text'])
                self.assertIn('Prototype', row['text'])
                self.assertFalse(row['source'].startswith('cv.'))
        self.assertNotEqual(_profile_index_version(p), _profile_index_version(profile()))

    def test_second_language_contributes_evidence_without_duplicate_employment(self):
        de = BASE.replace('Automated weekly KPI reports', 'Automatisierte Wochenberichte')
        p = profile(BASE, de)
        prefs = p.matching_preferences
        self.assertEqual(len(prefs['cv_career_facts']['experiences']), 1)
        lines = [u['text'] for u in units_source(prefs)['units']]
        self.assertTrue(any('Automatisierte Wochenberichte' in line for line in lines))
        self.assertEqual(sum('Coordinated 12' in line for line in lines), 1)
        self.assertNotEqual(_profile_index_version(p), _profile_index_version(profile()))

    def test_unsupported_layout_keeps_marker_history_and_skips_untrusted_sections(self):
        broken = BASE.replace(r'\end{document}', r'\iffalse' + EXTRA + r'\fi\end{document}')
        units = units_source(profile(broken).matching_preferences)['units']
        self.assertTrue(any('Coordinated 12' in row['text'] for row in units))
        self.assertFalse(any('CSWA' in row['text'] for row in units))

    def test_long_projects_keep_context_without_displacing_saved_evidence_or_exceeding_limits(self):
        from hiring_scraper.job_analysis import MAX_PROFILE_UNITS, MAX_UNIT_CHARS, profile_units

        prefs = {'duty_evidence': [{'reference': 'Saved', 'quote': 'Coordinated customer interviews.'}],
                 'cv_matching_sources': [('section.de.unit', 'Studienprojekte — ' + 'A' * 200,
                                          f'{i} ' + 'B' * 500) for i in range(170)]}
        units = profile_units(prefs)
        self.assertEqual(len(units), MAX_PROFILE_UNITS)
        self.assertIn('Coordinated customer interviews', units[0]['text'])
        self.assertTrue(all(len(item['text']) <= MAX_UNIT_CHARS for item in units))
        self.assertTrue(all('Studienprojekte' in item['text'] for item in units[1:]))

    def test_full_profile_keeps_translated_project_and_groups_identical_skill_references(self):
        from hiring_scraper.job_analysis import profile_units
        skills = {f'Skill {i}': {'note': f'Academic project {i // 5}'} for i in range(100)}
        prefs = {'skill_evidence': skills,
                 'content_sources': [(f'skill_evidence.{s}.note', v['note']) for s, v in skills.items()],
                 'cv_matching_sources': [(f'cv.de.experiences[{i}]', '', f'Aufgabe {i}') for i in range(42)]
                 + [('section.de.unit', 'Studienprojekte', 'Nutzerinterviews ausgewertet.')]}
        units = profile_units(prefs)
        lines = [u['text'] for u in units]
        self.assertTrue(any('Nutzerinterviews' in t for t in lines))
        self.assertFalse(any(t.startswith('Academic project') for t in lines))
        self.assertTrue(any('Skill 99' in t and 'Academic project 19' in t for t in lines))
        self.assertFalse(any('Skill 0' in t and 'Academic project 1' in t for t in lines))
