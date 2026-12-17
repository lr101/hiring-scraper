"""Job analysis without a language model, for the "Static" matching mode.

Each posting line keeps the section scope the parser already assigned
("Ihre Aufgaben" -> duties, "Ihr Profil" -> requirements). Static evidence then
compares these lines with the CV by E5 similarity instead of an LLM or reranker.
It ranks worse than model analysis (see docs/local-models.md) but needs no
subscription and no model server beyond the embedding service.
"""
from __future__ import annotations

import re
from typing import Any

from hiring_scraper.job_analysis import EXCLUDED_SCOPES, MAX_ITEMS

PROVIDER = 'static'
MIN_ITEM_CHARS = 20
_NICE = re.compile(r'wünschenswert|von vorteil|idealerweise|ideally|nice[- ]to[- ]have|is a plus|\bplus\b|bonus|preferred'
                   r'|optional|gerne auch|wäre schön', re.IGNORECASE)
_LANGUAGE = re.compile(r'deutsch|englisch|german|english|französisch|french|spanisch|spanish|sprachkenntnisse'
                       r'|language skills|\b[abc][12]\b', re.IGNORECASE)
_AUTHORIZATION = re.compile(r'arbeitserlaubnis|aufenthalts|work permit|visa|right to work|authori[sz]ed to work',
                            re.IGNORECASE)
_HEADING = re.compile(r'[:：]\s*$')


def _item_text(line: str) -> str | None:
    text = ' '.join(str(line or '').split()).strip(' •-–*·')
    if len(text) < MIN_ITEM_CHARS or _HEADING.search(text):
        return None
    return text


def _kind(text: str) -> str:
    if _AUTHORIZATION.search(text):
        return 'authorization'
    if _LANGUAGE.search(text):
        return 'language'
    return 'other'


def static_analysis(lines: list[str], scopes: list[str] | None) -> dict[str, Any]:
    scopes = list(scopes or [])
    duties: list[dict[str, Any]] = []
    requirements: list[dict[str, Any]] = []
    neutral: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        if index == 0:
            continue
        scope = scopes[index] if index < len(scopes) else 'neutral'
        text = _item_text(line)
        if text is None or scope in EXCLUDED_SCOPES:
            continue
        if scope == 'duties':
            duties.append({'line': index, 'text': text})
        elif scope == 'requirements':
            requirements.append({'line': index, 'text': text, 'need': 'nice' if _NICE.search(text) else 'must',
                                 'kind': _kind(text)})
        else:
            neutral.append({'line': index, 'text': text})
    if not duties and not requirements:
        # Postings without recognised headings: every substantive line may describe the work.
        duties = neutral
    return {
        'lines': lines,
        'scopes': scopes,
        'occupation': '',
        'industry': '',
        'duties': duties[:MAX_ITEMS],
        'requirements': requirements[:MAX_ITEMS],
        'dropped': 0,
        'provider': PROVIDER,
    }
