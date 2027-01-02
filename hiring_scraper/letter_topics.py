from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any

from hiring_scraper.job_directions import contains_phrase, title_words

TOPIC_SOURCE_PREFIX = 'profile:topic:'
_PASSAGE_RE = re.compile(r'[\n.!?;•]+')


def requested_topics(topics: Any, *, title: str | None, description: str | None, targets: Mapping[str, Any] | None
                     ) -> list[dict[str, str]]:
    passages = [title_words(text) for text in _posting_passages(title, description, targets)]
    requested = []
    for topic in topics or []:
        keywords = [term for term in topic.get('keywords') or [] if isinstance(term, str)]
        if any(contains_phrase(words, keyword) for keyword in keywords for words in passages):
            requested.append({key: str(topic.get(key) or '') for key in ('id', 'name', 'facts', 'instructions')})
    return requested


def _posting_passages(title: str | None, description: str | None, targets: Mapping[str, Any] | None) -> Iterable[str]:
    yield str(title or '')
    asked = [item.get('text') if isinstance(item, Mapping) else item
             for key in ('duties', 'requirements') for item in (targets or {}).get(key) or []]
    yield from (str(text or '') for text in asked) if asked else _PASSAGE_RE.split(str(description or ''))
