"""Find literal and morphological overlaps for the writing prompts. A match never authorizes a claim."""

from __future__ import annotations

import re

from hiring_scraper.documents import editorial
from hiring_scraper.documents.grounding import extract_tech_tokens
from hiring_scraper.documents.schema import MAX_UNIT_TEXT, CvDocument, walk_units
from hiring_scraper.documents.text import unit_full_text
from hiring_scraper.requirements import requirement_polarity, scoped_sentences, structured_text

MAX_KEYWORDS = 20
MAX_TERM_CHARS = 80
MAX_DESCRIPTION = 12000
_NEGATIVE_EVIDENCE = re.compile(
    r'\b(?:no|never|without|lack(?:s|ing)?|kein\w*|nie|ohne|nicht)\b(?:[\s,:-]+\w+){0,5}[\s,:-]+$', re.I)
_POSTING_STOPWORDS = frozenset({
    'about', 'across', 'after', 'also', 'always', 'among', 'around', 'because', 'before',
    'being', 'between', 'both', 'bring', 'build', 'company', 'could', 'daily', 'decisions',
    'ensure', 'every', 'experience', 'from', 'good', 'great', 'have', 'help', 'here',
    'impact', 'into', 'join', 'just', 'know', 'like', 'looking', 'make', 'more', 'most',
    'multiple', 'need', 'needs', 'next', 'only', 'open', 'other', 'others', 'over',
    'overview', 'part', 'people', 'position', 'real', 'really', 'role', 'same', 'some',
    'strong', 'such', 'sure', 'take', 'talk', 'team', 'teams', 'that', 'their', 'them',
    'then', 'there', 'these', 'they', 'this', 'through', 'time', 'together', 'under',
    'using', 'very', 'want', 'wanted', 'well', 'what', 'when', 'where', 'which', 'while',
    'will', 'with', 'within', 'without', 'work', 'working', 'would', 'your',
    'aber', 'aktiv', 'alle', 'allem', 'allen', 'aller', 'alles', 'also', 'auch', 'auf',
    'aus', 'beim', 'bereits', 'bestens', 'bevor', 'bist', 'dabei', 'dadurch', 'damit',
    'dann', 'daran', 'darüber', 'dass', 'dazu', 'dein', 'deine', 'deinen', 'deiner',
    'denn', 'deren', 'deshalb', 'details', 'dich', 'diese', 'diesem', 'diesen', 'dieser',
    'dieses', 'doch', 'dort', 'durch', 'egal', 'ehrlich', 'eigen', 'eigene', 'einem',
    'einen', 'einer', 'eines', 'eins', 'erfolg', 'erfahrung', 'etwa', 'euch', 'fachlich',
    'fachliche', 'form', 'freude', 'freuen', 'führst', 'führen', 'ganz', 'gemeinsam',
    'genau', 'geschlecht', 'gleichzeitig', 'gründen', 'gute', 'haben', 'hast', 'herkunft',
    'hier', 'hintergrund', 'ihre', 'ihrem', 'ihren', 'ihrer', 'ihres', 'immer', 'informiert',
    'keine', 'kennt', 'lesbarkeit', 'machen', 'männliche', 'mehr', 'mein', 'meine',
    'mitbringst', 'möchtest', 'nach', 'nicht', 'niemand', 'noch', 'oder', 'passende',
    'richtig', 'rund', 'sehr', 'sein', 'seine', 'sich', 'sicher', 'sind', 'sowie', 'stellen',
    'suchen', 'team', 'treffen', 'über', 'unser', 'unsere', 'unserem', 'unseren', 'unserer',
    'unter', 'unternehmen', 'unterstützen', 'verstehen', 'verwenden', 'viel', 'viele',
    'weiter', 'weiterer', 'weiterentwicklung', 'einführung', 'welches', 'wenn', 'werden',
    'wichtige', 'wird', 'wirst', 'wobei', 'wollen', 'würde', 'zusammen', 'zwischen',
    'besseren', 'tragen', 'beitragen', 'produkt', 'produkte', 'kunden', 'kunde', 'markt',
    'products', 'product', 'customer', 'customers', 'clients', 'client', 'software',
    'solutions', 'lösungen', 'lösung', 'aufgaben', 'bereich', 'rolle', 'position',
    'entwickeln', 'managen', 'erstellen', 'arbeiten', 'nutzen', 'setzen', 'bringen',
    'against', 'requests', 'abgeschlossene', 'strukturierte', 'digitalen', 'erfahrungen',
    'kenntnisse', 'studium', 'durchführung', 'übernahme', 'begleitung', 'management',
    'existing', 'improve', 'bewertung', 'aufnahme', 'entwicklung', 'entwicklungen',
    'einführungs', 'projekt', 'feature', 'tools',
})
_GENERIC_COMPOUND_HEADS = frozenset({
    'bewertung', 'entwicklung', 'einführung', 'führung', 'leitung', 'planung',
    'prüfung', 'steuerung', 'nutzung', 'setzung', 'aufnahme', 'stellung',
})
_WORD_TOKEN_RE = re.compile(r'[A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß0-9+#/-]{2,}')


def term_pattern(*terms: str) -> re.Pattern:
    alternatives = [r'[^\S\n]+'.join(re.escape(word) for word in term.split())
                    for term in sorted(terms, key=len, reverse=True)]
    phrase = '(?:' + '|'.join(alternatives) + ')'
    return re.compile(rf'(?<![\w+#]){phrase}(?![\w+#])', re.I)


def visible_terms(doc: CvDocument, terms: list[str]) -> list[str]:
    text = '\n'.join(unit_full_text(unit) for unit in walk_units(doc) if not unit.hidden)
    return [term for term in terms if term_pattern(term).search(text)]


def _posting_lines(targets: dict, description: str):
    seen: set[str] = set()
    for item in targets.get('requirements', []):
        line = item['text'][:600]
        if line.casefold() not in seen:
            seen.add(line.casefold())
            yield line, item['need']
    for duty in targets.get('duties', []):
        line = duty[:600]
        if line.casefold() not in seen:
            seen.add(line.casefold())
            yield line, 'duty'
    if seen and len(description.strip()) < 80:
        return
    scopes = {'requirements': 'must', 'duties': 'duty', 'optional': 'nice', 'neutral': 'mention'}
    for sentence, scope in scoped_sentences(structured_text(description[:MAX_DESCRIPTION])):
        if scope in scopes and sentence.casefold() not in seen:
            seen.add(sentence.casefold())
            yield sentence, scopes[scope]


def _extract_posting_domain_tokens(lines: list[tuple[str, str]]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for line, need in lines:
        if need == 'mention' and len(lines) > 4:
            continue
        for match in _WORD_TOKEN_RE.finditer(line):
            raw_tok = match.group()
            # Skip German suspension-hyphen fragments like "Einführungs- und Umsetzungsphase".
            tail_after = line[match.end():match.end() + 2]
            if raw_tok.endswith('-') or tail_after.startswith('- '):
                continue
            token = raw_tok.strip('.,;:-/')
            folded = token.casefold()
            if len(token) < 6 or not token.isalpha() or folded in _POSTING_STOPWORDS or folded in seen:
                continue
            seen.add(folded)
            found.append(token)
            if len(found) >= 64:
                return found
    return found


def _morphological_support(term: str, sources: dict[str, str]) -> str | None:
    if not term.isalpha() or len(term) < 6:
        return None
    norm = term.casefold()
    if norm in _POSTING_STOPWORDS:
        return None
    stem = norm[:-2] if norm.endswith('ungen') and len(norm) >= 8 else editorial._stem(norm)
    if len(stem) < 6:
        return None
    for key, value in sources.items():
        if key == 'profile:personal_story' or key.startswith('cv:profile:'):
            continue
        for match in _WORD_TOKEN_RE.finditer(value):
            word = match.group().casefold()
            if not word.isalpha() or len(word) < 6 or _NEGATIVE_EVIDENCE.search(value[:match.start()]):
                continue
            word_stem = word[:-2] if word.endswith('ungen') and len(word) >= 8 else editorial._stem(word)
            if word == norm or (len(word_stem) >= 6 and word_stem == stem):
                return key
            if word.startswith(stem) and len(stem) >= 6:
                return key
            if (
                len(stem) >= 6
                and stem not in _GENERIC_COMPOUND_HEADS
                and (
                    (word.endswith(stem) and len(word) - len(stem) >= 4)
                    or (word_stem.endswith(stem) and len(word_stem) - len(stem) >= 4)
                )
            ):
                return key
    return None


def keyword_plan(base: CvDocument, evidence: dict[str, str], targets: dict, description: str) -> list[dict]:
    lines = list(_posting_lines(targets, description))
    if not lines:
        return []
    skill_sections = tuple(f'cv:{s.id}:u' for s in base.sections if s.kind == 'skills')
    sources = {}
    for key, value in evidence.items():
        if key.startswith(('cv:', 'skill:', 'evidence:')) or key == 'profile:certifications':
            if not key.startswith('cv:profile:'):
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
    terms.extend(_extract_posting_domain_tokens(lines))

    candidates = {}
    for raw in terms:
        term = ' '.join(raw.split()).rstrip('.')
        if (2 <= len(term) <= MAX_TERM_CHARS and any(c.isalpha() for c in term)
                and term.casefold() not in _POSTING_STOPWORDS
                and term.casefold() in folded):
            candidates.setdefault(term.casefold(), term)
        if len(candidates) >= 256:
            break

    if not candidates:
        return []
    pattern = term_pattern(*candidates.values())
    supported: dict[str, str] = {}
    for key, value in sources.items():
        for match in pattern.finditer(value):
            if not _NEGATIVE_EVIDENCE.search(value[:match.start()]):
                supported.setdefault(' '.join(match.group().split()).casefold(), key)
    for key_fold, term in candidates.items():
        if key_fold not in supported:
            morph_source = _morphological_support(term, sources)
            if morph_source is not None:
                supported[key_fold] = morph_source
    priority = {'must': 0, 'duty': 1, 'nice': 2, 'mention': 3}
    matches = {}
    for line, need in lines:
        for match in pattern.finditer(line):
            term = ' '.join(match.group().split()).casefold()
            if term not in supported:
                continue
            polarity = requirement_polarity(line, *match.span())
            if polarity in ('waived', 'instruction'):
                continue
            level = 'nice' if polarity == 'optional' else need
            if term not in matches or priority[level] < priority[matches[term]['priority']]:
                matches[term] = {'term': match.group(), 'source': supported[term], 'priority': level}
    ranked = sorted(matches.values(), key=lambda item: priority[item['priority']])
    deduped: list[dict] = []
    seen_stems: dict[str, int] = {}
    for item in ranked:
        term_fold = item['term'].casefold()
        if term_fold.isalpha() and len(term_fold) >= 6:
            stem = term_fold[:-2] if term_fold.endswith('ungen') and len(term_fold) >= 8 else editorial._stem(term_fold)
            if len(stem) >= 5:
                if stem in seen_stems:
                    existing_idx = seen_stems[stem]
                    if (
                        priority[item['priority']] == priority[deduped[existing_idx]['priority']]
                        and len(item['term']) < len(deduped[existing_idx]['term'])
                    ):
                        deduped[existing_idx] = item
                    continue
                seen_stems[stem] = len(deduped)
        deduped.append(item)
        if len(deduped) >= MAX_KEYWORDS:
            break
    return deduped


def coverage(plan: list[dict], base: CvDocument, doc: CvDocument) -> dict:
    terms = [item['term'] for item in plan]
    present = visible_terms(doc, terms)
    original = visible_terms(base, present)
    return {'present': present, 'added': [term for term in present if term not in original],
            'missing': [term for term in terms if term not in present]}
