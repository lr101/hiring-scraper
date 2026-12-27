from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
import re
from typing import Any

from hiring_scraper.matching import plain_text


_CASE_TRANSLATION = str.maketrans({'İ': 'i', 'ı': 'i', 'ſ': 's'})

EXCLUDED_TERM_FAMILIES: tuple[tuple[str, ...], ...] = (
    ('Praktikant', 'Praktikum', 'Pflichtpraktikum', 'Praxissemester', 'Intern', 'Internship'),
    ('Werkstudent', 'Working Student', 'Studentische Hilfskraft', 'Wissenschaftliche Hilfskraft',
     'Studenten', 'Studierende', 'Studierenden', 'Studentenjob', 'Student Assistant', 'Student Job', 'Student Jobs',
     'Student Internship', 'Student:in'),
    ('Masterarbeit', 'Bachelorarbeit', 'Abschlussarbeit', 'Thesis', 'Masterthesis', 'Bachelorthesis',
     'Bachelorand', 'Masterand', 'Diplomand'),
    ('Ausbildung', 'Azubi', 'Auszubildende', 'Auszubildender', 'Ausbildungsplatz', 'Ausbildungsstelle',
     'Apprenticeship', 'Apprentice'),
    ('Duales Studium', 'Dualer Student', 'Duale Studentin', 'Dual Study', 'Dual Student'),
    ('Doktorand', 'PhD', 'Promotionsoption', 'Promotionsstelle', 'Promotionsabsicht', 'Doctoral', 'Doctoral Candidate'),
    ('Initiativbewerbung', 'Unsolicited Application', 'Speculative Application', 'Open Application'),
    ('Zeitarbeit', 'Arbeitnehmerüberlassung', 'Personalüberlassung', 'Leiharbeit'),
)
COMPOUND_TAIL_MIN_CHARS = 8
COMPOUND_HEAD_MIN_CHARS = 5
_COMPOUND_ROLE_TAILS = (
    r's?(?:manager|director|lead|engineer|consultant|berater|leiter|mitarbeiter|specialist|'
    r'coordinator|assistant|associate|executive|representative|entwickler|support|ops|operations)'
)
NOT_COMPOUND_TAILS = frozenset({'teilzeitarbeit', 'vollzeitarbeit', 'ausbildungsleiter', 'ausbildungsleiterin'})


def _fold(text: str) -> str:
    return text.translate(_CASE_TRANSLATION).casefold()


_FAMILY_BY_TERM = {_fold(term): family for family in EXCLUDED_TERM_FAMILIES for term in family}


@lru_cache(maxsize=512)
def excluded_term_pattern(term: str) -> re.Pattern[str]:
    words = [re.escape(word) for word in term.split()]
    body = r'[\s-]+'.join(words)
    lead = r'[^\W\d_]*' if len(words) == 1 and len(term) >= COMPOUND_TAIL_MIN_CHARS else ''
    tail = rf'(?:{_COMPOUND_ROLE_TAILS})?' if len(words) == 1 and len(term) >= COMPOUND_HEAD_MIN_CHARS else ''
    return re.compile(rf'(?<![\w+#]){lead}{body}{tail}(?:in|innen)?(?![\w+#])', re.IGNORECASE)


def excluded_term_variants(terms: Iterable[Any]) -> list[tuple[str, str]]:
    variants: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in terms or ():
        term = ' '.join(str(raw or '').split())
        if not term:
            continue
        for variant in (term, *_FAMILY_BY_TERM.get(_fold(term), ())):
            key = _fold(variant)
            if key not in seen:
                seen.add(key)
                variants.append((term, variant))
    return variants


def excluded_term_matches(text: str, terms: Iterable[Any]) -> list[tuple[str, str]]:
    """Return (profile term, matched text) for each profile term found in text."""
    folded = _fold(text)
    hits: dict[str, str] = {}
    for term, variant in excluded_term_variants(terms):
        if term in hits:
            continue
        for found in excluded_term_pattern(_fold(variant)).finditer(folded):
            if found.group(0) not in NOT_COMPOUND_TAILS:
                hits[term] = text[found.start():found.end()] if len(folded) == len(text) else found.group(0)
                break
    return list(hits.items())


def _evaluate_excluded_terms(job: dict, profile: dict) -> dict[str, Any]:
    title = plain_text(job.get('title'))
    hard_fails: list[dict[str, Any]] = []
    for term, matched in excluded_term_matches(title, profile.get('excluded_terms') or []):
        detail = f'Excluded title term: {term}'
        if _fold(matched) != _fold(term):
            detail += f' (matched "{matched}")'
        hard_fails.append({
            'kind': 'excluded_term',
            'gate': 'excluded_terms',
            'detail': detail,
            'job_source': 'title',
            'job_quote': title[:240],
            'profile_source': 'profile.excluded_terms',
            'profile_quote': term,
        })
    status = 'fail' if hard_fails else 'pass'
    reason = '; '.join(item['detail'] for item in hard_fails)[:500] if hard_fails else 'No excluded title term matched.'
    return {
        'status': status,
        'reason': reason,
        'hard_fails': hard_fails,
        'flags': [],
    }
