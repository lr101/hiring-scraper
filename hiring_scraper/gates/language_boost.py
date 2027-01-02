from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
import re
from typing import Any

from hiring_scraper.gates.common import (
    NON_REQUIREMENT_V2,
    _is_other_actor_subject,
    job_requirement_texts,
    parse_job_requirement_texts,
)
from hiring_scraper.gates.language import (
    _EXTERNAL_LANGUAGE_USE,
    _EXTRA_LANG_ALIASES,
    _LANG_LEVEL_START_RE,
    _NON_APPLICANT_LANG_CLAUSE_RE,
    _extract_language_requirements,
    _is_non_language_mention,
    canonical_language,
)
from hiring_scraper.matching import LANGUAGE_APPLICANT_CUE, LANGUAGE_EXPECTED_FOLLOWING, OPTIONAL, plain_text
from hiring_scraper.requirements import is_source_instruction, requirement_polarity

_MARKET_TAIL_RE = re.compile(
    r'^[\s-]*(?:market\w*|markt\w*|märkte\w*|clients?|customers?|kunden|law|legislation|recht|entit\w+|'
    r'subsidiar\w+|offices?|standort\w*|sites?)\b', re.I)
_BONUS_RE = re.compile(
    r'\b(?:an?|ein)\s+(?:(?:big|huge|strong|real|definite|great|großes|klares|echtes)\s+)?(?:plus|bonus|asset)\b|'
    r'\bpluspunkt\w*', re.I)
_BONUS_TAIL_RE = re.compile(r'^\s*(?:$|[).;!?]|would\b|wäre\w*\b|welcome\b|ideal\w*\b|plus\b|bonus\b)', re.I)


@lru_cache(maxsize=64)
def _mention_pattern(language: str) -> re.Pattern[str]:
    names = {alias for alias, canonical in _EXTRA_LANG_ALIASES.items() if canonical == language}
    names.add(language.casefold())
    alternatives = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.compile(
        rf'(?<!\w)(?:{alternatives})(?:(?P<speaker>sprachig\w*|sprechend\w*|[- ]speak(?:ing|ers?))|kenntnis\w*)?(?!\w)',
        re.I)


def _names_language(tail: str) -> bool:
    return bool(_BONUS_TAIL_RE.match(tail) or _LANG_LEVEL_START_RE.match(tail)
                or LANGUAGE_EXPECTED_FOLLOWING.match(tail) or OPTIONAL.match(tail.lstrip()))


def _about_someone_else(sentence: str) -> bool:
    return bool(NON_REQUIREMENT_V2.search(sentence) or is_source_instruction(sentence)
                or _is_other_actor_subject(sentence) or _EXTERNAL_LANGUAGE_USE.search(sentence)
                or (_NON_APPLICANT_LANG_CLAUSE_RE.search(sentence) and not LANGUAGE_APPLICANT_CUE.search(sentence)))


def _welcomed(language: str, sentence: str, scope: str) -> bool:
    if scope == 'benefits' or _about_someone_else(sentence):
        return False
    for hit in _mention_pattern(language).finditer(sentence):
        polarity = requirement_polarity(sentence, hit.start(), hit.end())
        if polarity in {'waived', 'instruction'}:
            continue
        if hit.group('speaker'):
            return True
        tail = sentence[hit.end():]
        if _MARKET_TAIL_RE.match(tail) or _is_non_language_mention(language, sentence, hit):
            continue
        if ((scope == 'optional' or polarity == 'optional' or _BONUS_RE.search(sentence))
                and _names_language(tail)):
            return True
    return False


def boosted_language_request(job: dict, languages: Iterable[str], parsed_texts: tuple | None = None
                             ) -> dict[str, Any] | None:
    """Return the first boosted language the posting asks for, as a requirement or as a plus, with its quote."""
    wanted = list(dict.fromkeys(name for value in languages if (name := canonical_language(value))))
    if not wanted:
        return None
    title = plain_text(job.get('title'))
    texts = job_requirement_texts(job)
    for language in wanted:
        pattern = _mention_pattern(language)
        for hit in pattern.finditer(title):
            if not (_MARKET_TAIL_RE.match(title[hit.end():]) or _is_non_language_mention(language, title, hit)):
                return {'language': language, 'job_source': 'title', 'job_quote': title[:240]}
        if not any(pattern.search(str(text)) for _, text, _ in texts):
            continue
        if parsed_texts is None:
            parsed_texts = parse_job_requirement_texts(texts)
        for row in _extract_language_requirements(parsed_texts):
            unresolved = row['ambiguous_floor'] and not row['qualitative_level']
            if row['language'] == language and not unresolved:
                return {'language': language, 'job_source': row['source'], 'job_quote': row['job_quote'][:240]}
        for source, _, sentences in parsed_texts:
            for sentence, scope in sentences:
                if _welcomed(language, sentence, scope):
                    return {'language': language, 'job_source': source, 'job_quote': sentence[:240]}
    return None
