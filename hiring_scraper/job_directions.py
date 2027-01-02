from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import re
from typing import Any

STANDARD_LETTER = ''
MAX_DIRECTION_TERMS = 10
_WORD_RE = re.compile(r'\w+')


def title_words(text: str | None) -> list[str]:
    return _WORD_RE.findall(str(text or '').casefold())


def contains_phrase(words: Sequence[str], phrase: str) -> bool:
    parts = title_words(phrase)
    return bool(parts) and all(
        any(word == part or (len(part) == 3 and word == part + 's') or (len(part) >= 4 and word.startswith(part)) or (len(part) >= 5 and part in word)
            for word in words)
        for part in parts
    )


def _valid(directions: Any) -> list[Mapping[str, Any]]:
    return [row for row in directions or [] if isinstance(row, Mapping) and row.get('id')]


def _terms(direction: Mapping[str, Any], key: str) -> list[str]:
    return [term for term in direction.get(key) or [] if isinstance(term, str) and term.strip()]


def direction_for_title(title: str | None, directions: Any) -> tuple[Mapping[str, Any], str] | None:
    words = title_words(title)
    for direction in _valid(directions):
        if any(contains_phrase(words, term) for term in _terms(direction, 'excluded_titles')):
            continue
        for term in _terms(direction, 'titles'):
            if contains_phrase(words, term):
                return direction, term
    return None


def resolve_direction(title: str | None, directions: Any, choice: str | None) -> Mapping[str, Any] | None:
    if choice == STANDARD_LETTER:
        return None
    if choice is not None:
        chosen = next((row for row in _valid(directions) if row['id'] == choice), None)
        if chosen is not None:
            return chosen
    match = direction_for_title(title, directions)
    return match[0] if match else None


def matching_directions(directions: Any) -> list[dict[str, Any]]:
    return [{'id': row['id'], 'name': str(row.get('name') or ''), 'titles': _terms(row, 'titles'),
             'excluded_titles': _terms(row, 'excluded_titles')}
            for row in _valid(directions) if _terms(row, 'titles')]


def direction_search_terms(directions: Any, *, known: Iterable[str] = (), limit: int = MAX_DIRECTION_TERMS) -> tuple[str, ...]:
    lists = [_terms(row, 'titles') for row in _valid(directions)]
    seen = {term.casefold() for term in known}
    selected: list[str] = []
    for position in range(max(map(len, lists), default=0)):
        for titles in lists:
            if position >= len(titles) or len(selected) >= limit:
                continue
            term = ' '.join(titles[position].split())[:80]
            if term.casefold() not in seen:
                seen.add(term.casefold())
                selected.append(term)
    return tuple(selected)
