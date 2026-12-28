from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

from hiring_scraper.job_analysis import VERSION as ANALYSIS_VERSION, clean_text, profile_units
from hiring_scraper.matching_v3.profile_text import EXPERIENCE_YEARS_SOURCE, profile_roles
from hiring_scraper.semantic_matching import MODEL_KEY as EMBEDDING_MODEL_KEY

RERANK_MODEL_REPO = 'ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF'
RERANK_MODEL_REVISION = 'a02f48bb4f057028298c21fa033da2b30d7742d5'
RERANK_MODEL_FILE = 'qwen3-reranker-0.6b-q8_0.gguf'
RERANK_MODEL_KEY = f'{RERANK_MODEL_REPO}@{RERANK_MODEL_REVISION[:12]}:{RERANK_MODEL_FILE}'
EVIDENCE_REVISION = 'evidence-v3'
VERSION = f'{EVIDENCE_REVISION}|{RERANK_MODEL_KEY}|{EMBEDDING_MODEL_KEY}'
UNITS_VERSION = f'units-v1|{EMBEDDING_MODEL_KEY}'

SIMILARITY_SUPPORT_FLOOR = 0.84
SIMILARITY_SUPPORT_CEILING = 0.87
CANDIDATES_PER_ITEM = 8
WORK_CANDIDATES = 3
ROLE_CANDIDATES = 4
DOMAIN_CANDIDATES = 6
MAX_SCORED_ITEMS = 28
WORK_UNIT_SOURCES = ('cv.experiences', 'cv.de.experiences', 'experience', 'summary')
EDUCATION_UNIT_SOURCES = ('cv.education', 'cv.de.education')
GATED_KINDS = frozenset({'language', 'authorization'})
FORMAL_KINDS = frozenset({'education', 'certification'})
_SOFT_TRAIT = re.compile(
    r'arbeitsweise|kommunikations|abstimmungsf|teamf[äa]hig|teamplayer|belastbar|eigeninitiative'
    r'|zuverl[äa]ssig|selbstst[äa]ndig|eigenverantwortlich|organisationstalent|organisationsf[äa]hig'
    r'|einsatzbereit|flexibilit|lernbereit|neugier|durchsetzungs|sorgfalt|sorgf[äa]ltig'
    r'|analytisches denk|l[öo]sungsorientiert|kundenorientiert|serviceorientiert|motivation|engagement'
    r'|empathie|kreativit|offenheit|freundlich|souver[äa]n|verhandlungsgeschick'
    r'|\b(?:team player|hands-on|communication skills?|interpersonal|self-motivated|self-starters?|proactive(?:ly)?'
    r'|reliab(?:le|ly|ility)|attention to detail'
    r'|structured (?:and|way|approach|working)|well-organi[sz]ed|organi[sz]ational skills?'
    r'|independent(?:ly)? (?:and|way|work)|work(?:ing)? independently'
    r'|eager to learn|willingness to learn|can-do|problem-solving skills?|team spirit|positive attitude)\b',
    re.IGNORECASE,
)
_TECHNICAL_TERM = re.compile(
    r'\bsite[- ]reliability\b|\breliability[- ](?:engineer\w*|test\w*|analys\w*|centered|centred)'
    r'|\b(?:customer|user|client|stakeholder|community|employee|donor|audience|brand|partner|social media|digital)'
    r'[- ]engagement\b|\bengagement[- ](?:manager|management|lead|platform|metrics|strategy|strategies|model)\b'
    r'|\bkundenengagement\w*|\bmotivational interview\w*',
    re.IGNORECASE,
)
_TENURE_CLAIM = re.compile(r'\byears?\b|jahre|jährig', re.IGNORECASE)
_EXPERIENCE_CLAIM = re.compile(r'erfahrung|experience|jahre|years|kenntnis|knowledge|abschluss|degree|studium', re.IGNORECASE)


def is_soft_requirement(requirement: dict[str, Any]) -> bool:
    if requirement.get('kind') in GATED_KINDS | FORMAL_KINDS:
        return False
    text = str(requirement.get('text') or '')
    return bool(_SOFT_TRAIT.search(_TECHNICAL_TERM.sub(' ', text))) and not _EXPERIENCE_CLAIM.search(text)

Embed = Callable[[list[str], str], list[list[float]]]
Rerank = Callable[[str, list[str]], list[float]]


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def units_source(profile: dict) -> dict[str, Any]:
    return {'units': profile_units(profile), 'roles': profile_roles(profile)}


def units_hash(source: dict[str, Any]) -> str:
    return _hash(source)


def evidence_hash(analysis_hash: str, profile_units_hash: str) -> str:
    return _hash([VERSION, ANALYSIS_VERSION, analysis_hash, profile_units_hash])


def _job_context(analysis: dict, title: str) -> str:
    parts = [part for part in (analysis.get('occupation'), analysis.get('industry')) if part]
    context = f'{title.strip()}' if title else ''
    if parts:
        context = f'{context} ({"; ".join(parts)})' if context else '; '.join(parts)
    return context or 'unspecified role'


def scored_items(analysis: dict) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index, duty in enumerate(analysis.get('duties') or []):
        items.append({'ref': f'd{index}', 'type': 'duty', 'text': duty['text']})
    for index, requirement in enumerate(analysis.get('requirements') or []):
        if requirement.get('kind') in GATED_KINDS or is_soft_requirement(requirement):
            continue
        items.append({'ref': f'r{index}', 'type': 'requirement', 'text': requirement['text'],
                      'need': requirement.get('need', 'must'), 'kind': requirement.get('kind', 'other')})
    if len(items) > MAX_SCORED_ITEMS:
        duties = [item for item in items if item['type'] == 'duty']
        requirements = [item for item in items if item['type'] == 'requirement']
        budget = max(MAX_SCORED_ITEMS // 2, MAX_SCORED_ITEMS - len(duties))
        ranked = sorted(requirements, key=lambda item: (item['need'] == 'nice', item['kind'] not in FORMAL_KINDS))
        kept = {item['ref'] for item in ranked[:budget]}
        keep_req = [item for item in requirements if item['ref'] in kept]
        items = duties[:MAX_SCORED_ITEMS - len(keep_req)] + keep_req
    return items


def is_work_unit(unit: dict[str, Any]) -> bool:
    return str(unit.get('source') or '').startswith(WORK_UNIT_SOURCES)


def _candidate_units(ranked: list[int], work: Sequence[bool], tenure: int | None) -> list[int]:
    reserved = [tenure] if tenure is not None and tenure not in ranked[:CANDIDATES_PER_ITEM] else []
    limit = CANDIDATES_PER_ITEM - len(reserved)
    candidates = ranked[:limit]
    missing_work = max(0, WORK_CANDIDATES - sum(bool(work[index]) for index in candidates))
    extra = [index for index in ranked[limit:] if work[index]][:missing_work]
    return candidates[:limit - len(extra)] + extra + reserved


def rerank_query(item: dict[str, Any], context: str) -> str:
    if item['type'] == 'duty':
        return (f'Job: {context}. Task the candidate will perform in this job: {item["text"]}. '
                'Does this CV evidence show the candidate has done this kind of task in a comparable field?')
    return (f'Job: {context}. Requirement the candidate must meet: {item["text"]}. '
            'Does this CV evidence show the candidate meets this requirement in this field?')


def pack_unit_vectors(vectors: Sequence[Sequence[float]]) -> bytes:
    if not vectors:
        return b''
    import numpy as np
    values = np.asarray(vectors, dtype='<f4')
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    return (values / np.maximum(norms, 1e-9)).astype('<f4').tobytes()


def unpack_unit_vectors(blob: bytes, count: int) -> np.ndarray:
    import numpy as np
    if not blob or not count:
        return np.zeros((0, 384), dtype='<f4')
    return np.frombuffer(blob, dtype='<f4').reshape(count, -1)


def embed_units(source: dict[str, Any], embed: Embed) -> bytes:
    texts = [unit['text'] for unit in source['units']]
    vectors: list[list[float]] = []
    for start in range(0, len(texts), 32):
        vectors.extend(embed(texts[start:start + 32], 'passage'))
    return pack_unit_vectors(vectors)


def _closest(query: str, texts: list[str], embed: Embed, limit: int) -> list[int]:
    if len(texts) <= limit:
        return list(range(len(texts)))
    import numpy as np
    vectors = np.asarray(embed([query] + texts, 'query'), dtype='<f4')
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)
    return [int(index) for index in np.argsort(-(vectors[1:] @ vectors[0]))[:limit]]


_ROLE_VECTORS: OrderedDict[tuple, np.ndarray] = OrderedDict()
_ROLE_VECTORS_MAX = 64
_ROLE_VECTORS_LOCK = threading.Lock()


def _role_vectors(roles: list[str], embed: Embed) -> np.ndarray:
    key = (embed, tuple(roles))
    with _ROLE_VECTORS_LOCK:
        cached = _ROLE_VECTORS.get(key)
        if cached is not None:
            _ROLE_VECTORS.move_to_end(key)
            return cached
    import numpy as np
    vectors = np.asarray(embed(list(roles), 'query'), dtype='<f4')
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)
    with _ROLE_VECTORS_LOCK:
        _ROLE_VECTORS[key] = vectors
        while len(_ROLE_VECTORS) > _ROLE_VECTORS_MAX:
            _ROLE_VECTORS.popitem(last=False)
    return vectors


def _closest_roles(query: str, roles: list[str], embed: Embed, limit: int) -> list[int]:
    if len(roles) <= limit:
        return list(range(len(roles)))
    import numpy as np
    matrix = _role_vectors(roles, embed)
    vector = np.asarray(embed([query], 'query')[0], dtype='<f4')
    vector /= max(float(np.linalg.norm(vector)), 1e-9)
    return [int(index) for index in np.argsort(-(matrix @ vector))[:limit]]


def similarity_support(similarity: float) -> float:
    span = SIMILARITY_SUPPORT_CEILING - SIMILARITY_SUPPORT_FLOOR
    return round(min(1.0, max(0.0, (float(similarity) - SIMILARITY_SUPPORT_FLOOR) / span)), 4)


def _unit_rows(vectors: Sequence[Sequence[float]]) -> np.ndarray:
    import numpy as np
    matrix = np.asarray(vectors, dtype='<f4')
    return matrix / np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-9)


def rerank_all(rerank: Rerank, requests: list[tuple[str, list[str]]], workers: int = 1) -> list[list[float]]:
    unique: dict[tuple[str, tuple[str, ...]], int] = {}
    for query, documents in requests:
        unique.setdefault((query, tuple(documents)), len(unique))
    keys = list(unique)

    def call(key: tuple[str, tuple[str, ...]]) -> list[float]:
        return list(rerank(key[0], list(key[1]))) if key[1] else []

    if workers <= 1 or len(keys) <= 1:
        results = [call(key) for key in keys]
    else:
        with ThreadPoolExecutor(min(workers, len(keys))) as pool:
            results = list(pool.map(call, keys))
    return [results[unique[(query, tuple(documents))]] for query, documents in requests]


def compute_evidence(
    analysis: dict,
    title: str,
    source: dict[str, Any],
    unit_vectors: bytes,
    *,
    embed: Embed,
    rerank: Rerank | None,
    rerank_workers: int = 1,
) -> dict[str, Any]:
    """Score each job item against the CV; without a reranker, E5 similarity gives the support."""
    import numpy as np
    units = source['units']
    roles = source['roles']
    context = _job_context(analysis, clean_text(title))
    items = scored_items(analysis)
    result: dict[str, Any] = {'items': [], 'role': None, 'domain': None, 'context': context}
    matrix = unpack_unit_vectors(unit_vectors, len(units))
    requests: list[tuple[str, list[str]]] = []
    similarity_answers: list[list[float]] = []
    item_plans: list[tuple[dict[str, Any], np.ndarray, list[int]]] = []
    if items and len(units):
        queries = [f'{context}: {item["text"]}' for item in items]
        item_vectors: list[list[float]] = []
        for start in range(0, len(queries), 32):
            item_vectors.extend(embed(queries[start:start + 32], 'query'))
        item_matrix = np.asarray(item_vectors, dtype='<f4')
        item_matrix /= np.maximum(np.linalg.norm(item_matrix, axis=1, keepdims=True), 1e-9)
        similarities = item_matrix @ matrix.T
        work = np.array([unit['source'].startswith(('cv.', 'experience', 'duty_evidence')) for unit in units])
        tenure = next((index for index, unit in enumerate(units) if unit['source'] == EXPERIENCE_YEARS_SOURCE), None)
        for item, row in zip(items, similarities):
            ranked = [int(index) for index in np.argsort(-row) if rerank is not None or index != tenure]
            wants_tenure = rerank is not None and item['type'] == 'requirement' and _TENURE_CLAIM.search(item['text'])
            candidates = _candidate_units(ranked, work, tenure if wants_tenure else None)
            item_plans.append((item, row, candidates))
            similarity_answers.append([similarity_support(row[index]) for index in candidates])
            requests.append((rerank_query(item, context), [units[index]['text'] for index in candidates]))
    role_candidates: list[int] = []
    if roles and title:
        role_candidates = _closest_roles(f'{context}', roles, embed, ROLE_CANDIDATES)
        if rerank is None:
            query = _unit_rows(embed([context], 'query'))[0]
            documents = _unit_rows(embed([roles[index] for index in role_candidates], 'passage'))
            similarity_answers.append([similarity_support(value) for value in documents @ query])
        requests.append((f'Job title: {context}. Is this the same kind of role as the candidate\'s target or past role?',
                         [roles[index] for index in role_candidates]))
    work_units = [index for index, unit in enumerate(units) if is_work_unit(unit)]
    domain_chosen: list[int] = []
    domain_similarities: list[float] = []
    field = '; '.join(part for part in (analysis.get('occupation'), analysis.get('industry')) if part)
    if work_units and field:
        rows = matrix[work_units] if len(matrix) else None
        if rows is not None and len(rows):
            query = np.asarray(embed([f'{field}: {title}'], 'query')[0], dtype='<f4')
            scores = rows @ (query / max(float(np.linalg.norm(query)), 1e-9))
            order = np.argsort(-scores)[:DOMAIN_CANDIDATES]
            domain_chosen = [work_units[int(index)] for index in order]
            domain_similarities = [float(scores[int(index)]) for index in order]
        else:
            domain_chosen = work_units[:DOMAIN_CANDIDATES]
        requests.append((f'Occupational field and industry of the job: {field}. '
                         'Does this CV evidence show professional background in this field?',
                         [units[index]['text'] for index in domain_chosen]))
        if rerank is None:
            similarity_answers.append([similarity_support(value) for value in domain_similarities]
                                      or [0.0] * len(domain_chosen))
    answers = iter(similarity_answers if rerank is None else rerank_all(rerank, requests, rerank_workers))

    if item_plans:
        for item, row, candidates in item_plans:
            scores = next(answers)
            best = int(np.argmax(scores)) if scores else 0
            unit = units[candidates[best]] if scores else None
            result['items'].append({
                'ref': item['ref'],
                'support': round(float(scores[best]), 4) if scores else 0.0,
                'similarity': round(float(row[candidates[best]]), 4) if scores else None,
                'quote': unit['text'][:240] if unit else '',
                'source': unit['source'] if unit else '',
            })
    else:
        result['items'] = [{'ref': item['ref'], 'support': 0.0, 'similarity': None, 'quote': '', 'source': ''}
                           for item in items]
    if roles and title:
        scores = next(answers)
        best = int(np.argmax(scores))
        result['role'] = {'support': round(float(scores[best]), 4), 'role': roles[role_candidates[best]]}
    if work_units and field:
        scores = next(answers)
        best = int(np.argmax(scores))
        unit = units[domain_chosen[best]]
        result['domain'] = {'support': round(float(scores[best]), 4), 'quote': unit['text'][:240],
                            'source': unit['source'], 'field': field}
    return result
