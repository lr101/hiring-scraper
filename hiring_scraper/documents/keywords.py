"""Find literal overlaps for the writing prompts. A match never authorizes a claim."""

from __future__ import annotations

import re

from hiring_scraper.documents.grounding import extract_tech_tokens
from hiring_scraper.documents.schema import MAX_UNIT_TEXT, CvDocument, walk_units
from hiring_scraper.documents.text import unit_full_text
from hiring_scraper.requirements import requirement_polarity, scoped_sentences, structured_text

MAX_KEYWORDS = 20
MAX_TERM_CHARS = 80
MAX_DESCRIPTION = 12000
_NEGATIVE_EVIDENCE = re.compile(
    r'\b(?:no|never|without|lack(?:s|ing)?|kein\w*|nie|ohne|nicht)\b(?:[\s,:-]+\w+){0,5}[\s,:-]+$', re.I)


def term_pattern(*terms: str) -> re.Pattern:
    alternatives = [r'[^\S\n]+'.join(re.escape(word) for word in term.split())
                    for term in sorted(terms, key=len, reverse=True)]
    phrase = '(?:' + '|'.join(alternatives) + ')'
    return re.compile(rf'(?<![\w+#]){phrase}(?![\w+#])', re.I)


def visible_terms(doc: CvDocument, terms: list[str]) -> list[str]:
    text = '\n'.join(unit_full_text(unit) for unit in walk_units(doc) if not unit.hidden)
    return [term for term in terms if term_pattern(term).search(text)]


def _posting_lines(targets: dict, description: str):
    for item in targets.get('requirements', []):
        yield item['text'][:600], item['need']
    for duty in targets.get('duties', []):
        yield duty[:600], 'duty'
    if targets.get('requirements') or targets.get('duties'):
        return
    scopes = {'requirements': 'must', 'duties': 'duty', 'optional': 'nice', 'neutral': 'mention'}
    for sentence, scope in scoped_sentences(structured_text(description[:MAX_DESCRIPTION])):
        if scope in scopes:
            yield sentence, scopes[scope]


def keyword_plan(base: CvDocument, evidence: dict[str, str], targets: dict, description: str) -> list[dict]:
    lines = list(_posting_lines(targets, description))
    if not lines:
        return []
    skill_sections = tuple(f'cv:{s.id}:u' for s in base.sections if s.kind == 'skills')
    sources = {}
    for key, value in evidence.items():
        if key.startswith(('cv:', 'skill:', 'evidence:')) or key == 'profile:certifications':
            sources[key] = value[:MAX_UNIT_TEXT]
    terms = []
    for key, value in sources.items():
        if key.startswith('skill:'):
            terms.append(re.split(r'[:(]', value, maxsplit=1)[0])
        elif key.startswith(skill_sections) or key in ('cv:headline', 'profile:certifications'):
            terms.extend(re.split(r'[,;:·•|()]', value))
    posting = '\n'.join(line for line, _ in lines)
    folded = posting.casefold()
    terms.extend(extract_tech_tokens(posting))
    terms.extend(item['text'] for item in targets.get('requirements', []) if len(item['text'].split()) <= 5)

    candidates = {}
    for raw in terms:
        term = ' '.join(raw.split()).rstrip('.')
        if (2 <= len(term) <= MAX_TERM_CHARS and any(c.isalpha() for c in term)
                and term.casefold() in folded):
            candidates.setdefault(term.casefold(), term)
        if len(candidates) >= 256:
            break

    if not candidates:
        return []
    pattern = term_pattern(*candidates.values())
    supported = {}
    for key, value in sources.items():
        for match in pattern.finditer(value):
            if not _NEGATIVE_EVIDENCE.search(value[:match.start()]):
                supported.setdefault(' '.join(match.group().split()).casefold(), key)
    priority = {'must': 0, 'duty': 1, 'nice': 2, 'mention': 3}
    matches = {}
    for line, need in lines:
        for match in pattern.finditer(line):
            term = match.group().casefold()
            if term not in supported:
                continue
            polarity = requirement_polarity(line, *match.span())
            if polarity in ('waived', 'instruction'):
                continue
            level = 'nice' if polarity == 'optional' else need
            if term not in matches or priority[level] < priority[matches[term]['priority']]:
                matches[term] = {'term': match.group(), 'source': supported[term], 'priority': level}
    return sorted(matches.values(), key=lambda item: priority[item['priority']])[:MAX_KEYWORDS]


def coverage(plan: list[dict], base: CvDocument, doc: CvDocument) -> dict:
    terms = [item['term'] for item in plan]
    present = visible_terms(doc, terms)
    original = visible_terms(base, present)
    return {'present': present, 'added': [term for term in present if term not in original],
            'missing': [term for term in terms if term not in present]}
