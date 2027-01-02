from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from hiring_scraper.matching import job_city_vote_results, plain_text
from hiring_scraper.gates import evaluate_gates
from hiring_scraper.gates.excluded_title import excluded_term_matches
from hiring_scraper.gates.language_boost import boosted_language_request
from hiring_scraper.job_directions import direction_for_title
from hiring_scraper.matching_v3 import weights as W
from hiring_scraper.matching_v3.evidence import EDUCATION_UNIT_SOURCES, GATED_KINDS, is_soft_requirement

_LIGHT_REMOTE_RE = re.compile(r'\b(?:100\s*%\s*remote|fully\s+remote|remote[- ]first|full[- ]remote|vollständig\s+remote)\b', re.I)
_LIGHT_HYBRID_RE = re.compile(r'\b(?:hybrid|mobiles?\s+arbeiten|home[- ]?office\s+(?:möglich|anteil|tage))\b', re.I)
_LIGHT_ONSITE_RE = re.compile(r'\b(?:on[- ]?site|in[- ]?office|präsenzpflicht|vor\s+ort)\b', re.I)
_LIGHT_EMP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('internship', re.compile(r'\b(?:intern|internship|praktikant\w*|praktikum)\b', re.I)),
    ('working-student', re.compile(r'\b(?:working\s+student|werkstudent\w*|studentische\s+hilfskraft)\b', re.I)),
    ('part-time', re.compile(r'\b(?:part[- ]?time|teilzeit)\b', re.I)),
    ('contract', re.compile(r'\b(?:freelance|contractor|contract\s+role|befristet)\b', re.I)),
    ('full-time', re.compile(r'\b(?:full[- ]?time|vollzeit|unbefristet|permanent)\b', re.I)),
)
_FULL_TIME = {'full-time', 'fulltime', 'permanent', 'vollzeit'}

_OPTIONAL_LEVEL_RE = re.compile(r'\(\s*(?:senior|sr\.?|junior|jr\.?)\s*\)', re.I)
_TITLE_LEVELS: tuple[tuple[int, str, re.Pattern[str]], ...] = (
    (6, 'VP / C-level', re.compile(
        r'\b(?:vp|svp|evp|vice\s+president|chief\s+\w+\s+officer|c[eotfp]o|geschäftsführer\w*|managing\s+director)\b',
        re.I)),
    (5, 'head / director', re.compile(
        r'\b(?:head\s+of|director|direktor\w*|leiter(?:in)?|abteilungsleit\w*|bereichsleit\w*)\b', re.I)),
    (4, 'lead / staff', re.compile(
        r'\b(?:lead|(?<!technical\s)staff|principal|expert|teamleit\w*|team\s*lead\w*)\b', re.I)),
    (3, 'senior', re.compile(r'\b(?:senior|sr\.)(?!\w)', re.I)),
    (1, 'junior', re.compile(
        r'\b(?:junior|jr\.|entry[- ]level|berufseinsteiger\w*|trainee|graduate)(?!\w)', re.I)),
    (0, 'student / intern', re.compile(
        r'\b(?:intern|internship|praktikum|praktikant\w*|werkstudent\w*|working\s+student|studentisch\w*'
        r'|ausbildung|azubi|apprentice\w*)\b', re.I)),
)
_PROFILE_LEVELS = {'student': 0, 'junior': 1, 'senior': 3, 'lead': 4}


def _stated_levels(job: dict) -> list[tuple[int, str, str]]:
    for field in ('title', 'seniority'):
        text = _OPTIONAL_LEVEL_RE.sub(' ', str(job.get(field) or ''))
        found = [(level, label, match.group(0)) for level, label, pattern in _TITLE_LEVELS
                 if (match := pattern.search(text))]
        if found:
            return sorted(found)
    return []


def title_level(job: dict) -> tuple[int, str, str] | None:
    found = _stated_levels(job)
    return found[0] if found else None


def seniority_penalty(job: dict, profile: dict) -> dict[str, Any] | None:
    wanted = [_PROFILE_LEVELS[level] for level in profile.get('seniority_levels') or [] if level in _PROFILE_LEVELS]
    stated = _stated_levels(job)
    if not wanted or not stated:
        return None
    low, high = min(wanted), max(wanted)
    if any(low <= level <= high for level, _, _ in stated):
        return None
    above = [row for row in stated if row[0] > high]
    below = [row for row in stated if row[0] < low]
    up = sum(W.SENIORITY_STEP_UP[step] for step in range(high, above[0][0])) if above else math.inf
    down = W.SENIORITY_STEP_DOWN * (low - below[-1][0]) if below else math.inf
    if up <= down:
        amount, (_, label, quote) = up, above[0]
    else:
        amount, (_, label, quote) = down, below[-1]
    if amount <= 0:
        return None
    return {'signal': 'penalty:seniority', 'amount': amount,
            'detail': f'Career level ({label}) differs from your preferred {", ".join(profile["seniority_levels"])}',
            'job_quote': quote, 'profile_source': 'profile.seniority_levels',
            'profile_quote': ', '.join(profile['seniority_levels'])}


def _casefolded(values) -> set[str]:
    return {' '.join(str(value).split()).casefold() for value in values or [] if str(value).strip()}


_WORD_RE = re.compile(r'\w+')


def _names_role(title: str, role: str) -> bool:
    title_words = _WORD_RE.findall(title)
    role_words = _WORD_RE.findall(role)
    return bool(role_words) and all(any(word.startswith(part) for word in title_words) for part in role_words)


def role_source(role: str, profile: dict) -> str:
    key = ' '.join(str(role or '').split()).casefold()
    localized = [content for content in (profile.get('localized_content') or {}).values() if isinstance(content, dict)]
    for name, field in (('desired', 'desired_roles'), ('secondary', 'secondary_roles')):
        targets = _casefolded([*(profile.get(field) or []), *(r for c in localized for r in c.get(field) or [])])
        if key in targets or any(_names_role(key, target) for target in targets):
            return name
    if excluded_term_matches(key, profile.get('excluded_terms') or []):
        return 'past_excluded'
    return 'past'


_ROLE_SOURCE_FIELDS = {'desired': 'profile.desired_roles', 'secondary': 'profile.secondary_roles',
                       'past': 'cv.experience', 'past_excluded': 'cv.experience'}


def lightweight_enrichment(job: dict) -> dict[str, Any]:
    work_style = str(job.get('work_arrangement') or '').strip().lower()
    if not work_style:
        if job.get('is_remote') is True:
            work_style = 'remote'
        else:
            head = f"{plain_text(job.get('title'))}\n{plain_text(job.get('location_text'))}\n{str(job.get('description') or '')[:1500]}"
            if _LIGHT_REMOTE_RE.search(head):
                work_style = 'remote'
            elif _LIGHT_HYBRID_RE.search(head):
                work_style = 'hybrid'
            elif _LIGHT_ONSITE_RE.search(head):
                work_style = 'onsite'
    emp_type = str(job.get('employment_type') or '').strip().lower()
    if not emp_type:
        head = f"{plain_text(job.get('title'))}\n{str(job.get('description') or '')[:800]}"
        for label, pattern in _LIGHT_EMP_PATTERNS:
            if pattern.search(head):
                emp_type = label
                break
    return {'work_style': work_style or None, 'employment_type': emp_type or None}


def local_context(job: dict, profile: dict, gate_result: dict[str, Any]) -> dict[str, Any]:
    fully_remote = (not gate_result['location'].get('onsite_evidence')
                    and (job.get('is_remote') is True or job.get('work_arrangement') == 'remote'))
    vote_results = [] if fully_remote else job_city_vote_results(job)
    remote = job.get('is_remote') is True or job.get('work_arrangement') == 'remote'

    scoring = [row for row in vote_results if row.get('postal_ballots_included')]
    defaults = profile.get('matching_defaults') or {}
    try:
        weight = max(0, min(20, int(defaults.get('low_afd_vote_share_weight', 0))))
    except (TypeError, ValueError):
        weight = 0
    average = (round(sum(row['vote_share_percent'] for row in scoring) / len(scoring), 2)
               if scoring else None)
    adjustment = (int(max(-weight, min(weight, round((25 - average) / 25 * weight))))
                  if average is not None and weight and not remote else 0)
    return {'city_election_results': vote_results, 'average_afd_vote_share_percent': average,
            'score_adjustment': adjustment, 'weight': weight}


def support(probability: float | None) -> float:
    if probability is None:
        return 0.0
    p = min(max(float(probability), 1e-6), 1 - 1e-6)
    low, high = math.log(W.SUPPORT_LOW / (1 - W.SUPPORT_LOW)), math.log(W.SUPPORT_HIGH / (1 - W.SUPPORT_HIGH))
    return max(0.0, min(1.0, (math.log(p / (1 - p)) - low) / (high - low)))


def _shrunk_mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return (sum(values) + W.PRIOR_WEIGHT * W.PRIOR) / (len(values) + W.PRIOR_WEIGHT)


def calibrate(raw: float, knots: Sequence[tuple[float, float]] = W.CALIBRATION_KNOTS,
              tail_slope: float = W.CALIBRATION_TAIL_SLOPE) -> float:
    x0, y0 = knots[0]
    xn, yn = knots[-1]
    if raw <= x0:
        return max(0.0, min(100.0, y0 + (raw - x0) * tail_slope))
    if raw >= xn:
        return max(0.0, min(100.0, yn + (raw - xn) * tail_slope))
    for (lx, ly), (rx, ry) in zip(knots, knots[1:]):
        if lx <= raw <= rx:
            return max(0.0, min(100.0, ly + (raw - lx) / (rx - lx) * (ry - ly)))
    return max(0.0, min(100.0, yn))


def raw_for_score(score: float, knots: Sequence[tuple[float, float]] = W.CALIBRATION_KNOTS) -> float:
    if score <= knots[0][1]:
        return knots[0][0]
    for (lx, ly), (rx, ry) in zip(knots, knots[1:]):
        if ly < score <= ry:
            return lx + (score - ly) / (ry - ly) * (rx - lx)
    return knots[-1][0]


def must_coverage(must_rows: Sequence[Mapping[str, Any]], unchecked: int) -> dict[str, Any]:
    direct = sum(row['support'] >= W.DIRECT_SUPPORT for row in must_rows)
    missing = [row for row in must_rows if row['support'] < W.PARTIAL_SUPPORT]
    checked = len(must_rows)
    supported = checked - len(missing)
    top_gap = min(missing, key=lambda row: row['support'], default=None)
    summary = f'{supported} of {checked} must-haves shown' if checked else ''
    if unchecked:
        summary = '; '.join(part for part in (summary, f'{unchecked} not checked') if part)
    return {
        'direct': direct, 'partial': supported - direct, 'unsupported': len(missing), 'unchecked': unchecked,
        'total': checked + unchecked, 'summary': summary, 'top_gap': _short(top_gap['text'], 140) if top_gap else '',
        'substantial_gaps': (checked >= W.MUST_GAP_MIN_REQUIREMENTS
                             and supported / checked < W.MUST_GAP_MIN_COVERAGE),
    }


def must_gap_penalty(coverage: Mapping[str, Any], raw: float, knots: Sequence[tuple[float, float]]) -> float:
    if not coverage['substantial_gaps']:
        return 0.0
    supported = coverage['direct'] + coverage['partial']
    shown = supported / (supported + coverage['unsupported']) / W.MUST_GAP_MIN_COVERAGE
    low, high = W.MUST_GAP_SCORE_CEILINGS
    excess = raw - raw_for_score(low + (high - low) * shown, knots)
    return round(min(W.MUST_GAP_MAX_PENALTY, max(W.MUST_GAP_BASE_PENALTY * (1 - shown), excess)), 2)


def _short(text: str, limit: int = 60) -> str:
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _status(value: float) -> str:
    return 'direct' if value >= W.DIRECT_SUPPORT else 'transferable' if value >= W.PARTIAL_SUPPORT else 'unverified'


def _items(analysis: dict, evidence: dict) -> tuple[list[dict], list[dict]]:
    by_ref = {row['ref']: row for row in evidence.get('items') or [] if isinstance(row, dict)}
    duties, requirements = [], []
    for index, duty in enumerate(analysis.get('duties') or []):
        row = by_ref.get(f'd{index}')
        if row is None:
            continue
        duties.append({**duty, 'support': support(row.get('support')), 'probability': row.get('support'),
                       'evidence_quote': row.get('quote') or '', 'evidence_source': row.get('source') or ''})
    for index, requirement in enumerate(analysis.get('requirements') or []):
        row = by_ref.get(f'r{index}')
        gated = requirement.get('kind') in GATED_KINDS
        if row is None and not gated:
            continue
        requirements.append({
            **requirement,
            'gated': gated,
            'support': support(row.get('support')) if row else None,
            'probability': row.get('support') if row else None,
            'evidence_quote': (row or {}).get('quote') or '',
            'evidence_source': (row or {}).get('source') or '',
        })
    return duties, requirements


def _penalties(job: dict, profile: dict, enriched: dict, gate_result: dict,
               formal_gaps: list[dict]) -> tuple[list[dict], list[str]]:
    penalties: list[dict[str, Any]] = []
    soft_conflicts: list[str] = []
    pref_styles = {str(style).casefold() for style in profile.get('work_styles') or []}
    job_style = str(job.get('work_arrangement') or ('remote' if job.get('is_remote') else enriched.get('work_style') or '')
                    ).strip().casefold()
    if pref_styles and job_style and job_style not in pref_styles and gate_result['location']['status'] != 'fail':
        amount = W.SOFT_PENALTIES['work_style_mismatch'] * (0.5 if job_style == 'hybrid' else 1.0)
        detail = f'Work arrangement ({job_style}) differs from preferred {", ".join(sorted(pref_styles))}'
        soft_conflicts.append(detail)
        penalties.append({'signal': 'penalty:work_style', 'amount': amount, 'detail': detail,
                          'job_quote': f'work_arrangement={job_style}', 'profile_source': 'profile.work_styles',
                          'profile_quote': ', '.join(sorted(pref_styles))})
    pref_emp = {str(kind).casefold().replace('_', '-').replace(' ', '-') for kind in profile.get('employment_types') or []}
    job_emp = str(job.get('employment_type') or enriched.get('employment_type') or '').strip().casefold()
    job_emp = job_emp.replace('_', '-').replace(' ', '-')
    if pref_emp and job_emp and job_emp not in pref_emp and not (job_emp in _FULL_TIME and pref_emp & _FULL_TIME):
        detail = f'Employment type ({job_emp}) differs from preferred {", ".join(sorted(pref_emp))}'
        soft_conflicts.append(detail)
        penalties.append({'signal': 'penalty:employment_type', 'amount': W.SOFT_PENALTIES['employment_type_mismatch'],
                          'detail': detail, 'job_quote': f'employment_type={job_emp}',
                          'profile_source': 'profile.employment_types', 'profile_quote': ', '.join(sorted(pref_emp))})
    if formal_gaps:
        amount = min(W.SOFT_PENALTIES['formal_prerequisite_max'], 3.0 * len(formal_gaps))
        detail = f'Unverified formal prerequisite: {formal_gaps[0]["text"][:140]}'
        soft_conflicts.append(detail)
        penalties.append({'signal': 'penalty:formal_prerequisite', 'amount': amount, 'detail': detail,
                          'job_quote': formal_gaps[0]['text'][:240], 'profile_source': 'profile.education',
                          'profile_quote': ''})
    seniority = seniority_penalty(job, profile)
    if seniority is not None:
        soft_conflicts.append(seniority['detail'])
        penalties.append(seniority)
    lang_visa_flags = [flag for flag in gate_result['flags'] if flag.get('gate') in {'language', 'eligibility'}]
    if lang_visa_flags:
        cap = min(5.0, W.SOFT_PENALTIES['language_visa_flag_max'])
        cefr_gaps = [flag for flag in lang_visa_flags if flag.get('kind') == 'language_cefr' and flag.get('gap_steps')]
        if cefr_gaps:
            first = max(cefr_gaps, key=lambda f: int(f.get('gap_steps') or 1))
            max_steps = max(int(f.get('gap_steps') or 1) for f in cefr_gaps)
            amount = min(cap, 2.5 + 1.0 * max(0, max_steps - 1) + (0.5 if len(lang_visa_flags) > 1 else 0.0))
        else:
            first = lang_visa_flags[0]
            soft_cap = min(2.0, cap)
            amount = soft_cap if len(lang_visa_flags) > 1 else 0.75 * soft_cap
        penalties.append({
            'signal': 'penalty:language_visa_flag',
            'amount': amount,
            'detail': f'Language/work-authorization verification flag ({len(lang_visa_flags)}): {first["detail"][:140]}',
            'job_quote': first.get('job_quote', ''), 'profile_source': first.get('profile_source', ''),
            'profile_quote': first.get('profile_quote', ''),
        })
    total = sum(row['amount'] for row in penalties)
    if total > W.SOFT_PENALTIES['total_soft_penalty_cap']:
        scale = W.SOFT_PENALTIES['total_soft_penalty_cap'] / total
        for row in penalties:
            row['amount'] *= scale
    for row in penalties:
        row['amount'] = round(row['amount'], 2)
    return penalties, soft_conflicts


def components(analysis: dict, evidence: dict) -> dict[str, Any]:
    duties, requirements = _items(analysis, evidence)
    scored_req = [row for row in requirements if not row['gated']]
    must = [row['support'] for row in scored_req if row.get('need') != 'nice']
    nice = [row['support'] for row in scored_req if row.get('need') == 'nice']
    role = evidence.get('role') or None
    domain = evidence.get('domain') or None
    if domain and str(domain.get('source') or '').startswith(EDUCATION_UNIT_SOURCES):
        domain = None
    return {
        'values': {
            'duties': _shrunk_mean([row['support'] for row in duties]),
            'must': _shrunk_mean(must),
            'nice': _shrunk_mean(nice),
            'role': support(role['support']) if role else None,
            'domain': support(domain['support']) if domain else None,
        },
        'duties': duties,
        'requirements': requirements,
        'role': role,
        'domain': domain,
    }


def raw_score(values: Mapping[str, float | None], weights: Mapping[str, float] = W.COMPONENT_WEIGHTS
              ) -> tuple[float, dict[str, float]]:
    present = {name: weight for name, weight in weights.items() if values.get(name) is not None}
    total = sum(present.values())
    if not total:
        return 0.0, {}
    contributions = {name: round(100.0 * weight / total * float(values[name]), 2) for name, weight in present.items()}
    return round(sum(contributions.values()), 2), contributions


def _gate_conditions(gate_result: dict) -> tuple[list[dict], list[dict]]:
    conditions: list[dict[str, Any]] = []
    for status, rows in (('fail', gate_result['hard_fails']), ('unknown', gate_result['flags']),
                         ('pass', [*(gate_result['authorization'].get('met_details') or []),
                                   *(gate_result['language'].get('met_details') or [])])):
        for row in rows:
            text = str(row.get('detail') or '')
            conditions.append({
                'kind': row.get('kind', 'flag'), 'gate': row.get('gate', 'eligibility'), 'status': status,
                'reason': text, 'detail': text, 'job_source': row.get('job_source', 'description'),
                'job_quote': row.get('job_quote', ''), 'profile_source': row.get('profile_source', ''),
                'profile_quote': row.get('profile_quote', ''),
            })
    observations = [{
        'kind': item.get('kind', 'prerequisite'), 'requirement': str(item.get('job_quote') or item.get('detail') or '')[:200],
        'status': 'conflict', 'job_source': item.get('job_source', 'description'),
        'job_quote': str(item.get('job_quote') or '')[:240], 'evidence_source': str(item.get('profile_source') or ''),
        'evidence_quote': str(item.get('profile_quote') or ''), 'evidence_context': 'declared',
        'explanation': str(item.get('detail') or ''),
    } for item in gate_result['hard_fails']]
    return conditions, observations


def _pending_result(job: dict, profile: dict, enriched: dict, gate_result: dict) -> dict[str, Any]:
    conflicts = [item['detail'] for item in gate_result['hard_fails']]
    conditions, observations = _gate_conditions(gate_result)
    return {
        'score': 0, 'eligible': bool(gate_result['eligible']), 'pending': True, 'uncertain': True,
        'fit_tier': 'unlikely', 'label': 'Analysing job', 'reasons': [],
        'unknowns': ['The local job analysis has not finished yet.'], 'conflicts': conflicts,
        'soft_conflicts': [], 'requirement_gaps': [], 'matched_skills': [], 'missing_skills': [],
        'gates': gate_result['gates'], 'task_fit': None, 'qualification_fit': None,
        'mandatory_review': False, 'language_review': bool(gate_result['language_review']),
        'duty_evidence': {'score': None, 'coverage': 0.0, 'duties': []}, 'semantic_match': None,
        'requirement_observations': observations, 'prerequisite_conditions': conditions, 'profile_skill_context': [],
        'custom_skill_evidence': [], 'content_match': None,
        'local_context': local_context(job, profile, gate_result),
        'score_source': 'v3', 'version': W.VERSION, 'explanation': [], 'calibration': None,
    }


def _unscorable_result(job: dict, profile: dict, enriched: dict, gate_result: dict,
                       analysis: dict) -> dict[str, Any]:
    result = _pending_result(job, profile, enriched, gate_result)
    context = {key: analysis.get(key) for key in ('occupation', 'industry') if analysis.get(key)}
    return {
        **result, 'pending': False, 'unscorable': True, 'label': 'Not enough text to score',
        'unknowns': ['The posting lists no duties or requirements to compare with your CV.',
                     *(item['detail'] for item in gate_result['flags'])],
        **({'job_context': {'occupation': context.get('occupation', ''), 'industry': context.get('industry', '')}}
           if context else {}),
    }


FEEDBACK_MAX_POINTS = 6.0
FEEDBACK_SIGNAL = 'feedback:journey'
MUST_GAP_SIGNAL = 'penalty:must_requirement_gaps'
LANGUAGE_BOOST_SIGNAL = 'bonus:language_boost'
DIRECTION_BOOST_SIGNAL = 'bonus:job_direction'
_POST_CALIBRATION_SIGNALS = frozenset({'local_context:afd_vote_share', FEEDBACK_SIGNAL})


def clamp_feedback_points(value) -> float:
    try:
        points = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(points):
        return 0.0
    return round(max(-FEEDBACK_MAX_POINTS, min(FEEDBACK_MAX_POINTS, points)), 2)


def boosted_score(fit_score: int, floor: int) -> int:
    return int(round(floor + fit_score * (100 - floor) / 100))


def match_job_v3(
    job: dict,
    profile: dict,
    enrichment: dict | None = None,
    *,
    analysis: dict | None = None,
    evidence: dict | None = None,
    weights: Mapping[str, float] = W.COMPONENT_WEIGHTS,
    knots: Sequence[tuple[float, float]] | None = None,
    tail_slope: float = W.CALIBRATION_TAIL_SLOPE,
    feedback_adjustment: float = 0.0,
) -> dict[str, Any]:
    if knots is None:
        provider = evidence.get('provider') if isinstance(evidence, dict) else None
        knots = (W.LUNA_CALIBRATION_KNOTS if provider in ('luna', 'claude', 'antigravity')
                 else W.STATIC_CALIBRATION_KNOTS if provider == 'static' else W.CALIBRATION_KNOTS)
    enriched = enrichment if isinstance(enrichment, dict) else lightweight_enrichment(job)
    gate_result = evaluate_gates(job, profile, enriched)
    if not isinstance(analysis, dict) or not isinstance(evidence, dict):
        return _pending_result(job, profile, enriched, gate_result)

    parts = components(analysis, evidence)
    if not parts['duties'] and not any(not row['gated'] for row in parts['requirements']):
        return _unscorable_result(job, profile, enriched, gate_result, analysis)
    evidence_refs = {row.get('ref') for row in evidence.get('items') or [] if isinstance(row, dict)}
    values = dict(parts['values'])
    role_from = role_source(parts['role'].get('role', ''), profile) if parts['role'] else None
    if role_from is not None and values['role'] is not None:
        values['role'] *= W.ROLE_SOURCE_FACTORS[role_from]
    raw, contributions = raw_score(values, weights)
    context = ' · '.join(part for part in (analysis.get('occupation'), analysis.get('industry')) if part)
    formal_gaps = [row for row in parts['requirements']
                   if not row['gated'] and row.get('need') != 'nice' and row.get('kind') in {'education', 'certification'}
                   and row['support'] < W.PARTIAL_SUPPORT]
    penalties, soft_conflicts = _penalties(job, profile, enriched, gate_result, formal_gaps)
    local = local_context(job, profile, gate_result)

    explanation: list[dict[str, Any]] = []
    duties = parts['duties']
    best_duty = max(duties, key=lambda row: row['support'], default=None)
    scored_req = [row for row in parts['requirements'] if not row['gated']]
    must_rows = [row for row in scored_req if row.get('need') != 'nice']
    nice_rows = [row for row in scored_req if row.get('need') == 'nice']
    weakest_must = min(must_rows, key=lambda row: row['support'], default=None)
    best_nice = max(nice_rows, key=lambda row: row['support'], default=None)
    details = {
        'duties': (f'Duty evidence {values["duties"]:.2f} ({sum(row["support"] >= W.PARTIAL_SUPPORT for row in duties)}'
                   f'/{len(duties)} duties shown in your CV)' if values['duties'] is not None else '', best_duty),
        'must': (f'Mandatory requirements {values["must"]:.2f} ({sum(row["support"] >= W.PARTIAL_SUPPORT for row in must_rows)}'
                 f'/{len(must_rows)} supported; weakest shown)' if values['must'] is not None else '', weakest_must),
        'nice': (f'Preferred requirements {values["nice"]:.2f} ({len(nice_rows)} listed)'
                 if values['nice'] is not None else '', best_nice),
        'role': ((f'Role fit {values["role"]:.2f}' + ('' if role_from in (None, 'desired') else
                  f' (via {"secondary role" if role_from == "secondary" else "past job title"})'))
                 if values['role'] is not None else '', None),
        'domain': (f'Occupational field fit {values["domain"]:.2f}' + (f' ({context})' if context else '')
                   if values['domain'] is not None else '', None),
    }
    present_weight = sum(weight for name, weight in weights.items() if values.get(name) is not None)
    counts = {
        'duties': (sum(row['support'] >= W.PARTIAL_SUPPORT for row in duties), len(duties)),
        'must': (sum(row['support'] >= W.PARTIAL_SUPPORT for row in must_rows), len(must_rows)),
        'nice': (sum(row['support'] >= W.PARTIAL_SUPPORT for row in nice_rows), len(nice_rows)),
    }
    for name, contribution in contributions.items():
        detail, row = details[name]
        supported, total = counts.get(name, (None, None))
        entry = {'signal': name, 'contribution': contribution, 'detail': detail,
                 'max_points': round(100.0 * weights[name] / present_weight, 2),
                 'supported': supported, 'total': total,
                 'job_quote': '', 'profile_source': '', 'profile_quote': ''}
        if row is not None:
            entry.update(job_quote=row['text'][:240], profile_source=row['evidence_source'],
                         profile_quote=row['evidence_quote'][:240] if row['support'] >= W.PARTIAL_SUPPORT else '')
        elif name == 'role' and parts['role']:
            entry.update(job_quote=str(job.get('title') or '')[:180], profile_source=_ROLE_SOURCE_FIELDS[role_from],
                         profile_quote=parts['role'].get('role', ''))
        elif name == 'domain' and parts['domain']:
            entry.update(job_quote=parts['domain'].get('field', context)[:180],
                         profile_source=parts['domain'].get('source', ''),
                         profile_quote=parts['domain'].get('quote', '') if values['domain'] >= W.PARTIAL_SUPPORT else '')
        explanation.append(entry)
    for penalty in penalties:
        if penalty['amount'] > 0:
            explanation.append({'signal': penalty['signal'], 'contribution': -penalty['amount'],
                                'detail': penalty['detail'], 'job_quote': penalty['job_quote'],
                                'profile_source': penalty['profile_source'], 'profile_quote': penalty['profile_quote']})
    unchecked = [row for index, row in enumerate(analysis.get('requirements') or [])
                 if row.get('kind') not in GATED_KINDS and not is_soft_requirement(row)
                 and f'r{index}' not in evidence_refs]
    coverage = must_coverage(must_rows, sum(row.get('need') != 'nice' for row in unchecked))
    must_penalty = must_gap_penalty(coverage, sum(entry['contribution'] for entry in explanation), knots)
    if must_penalty:
        explanation.append({
            'signal': MUST_GAP_SIGNAL, 'contribution': -must_penalty,
            'detail': f'Most must-haves are not shown in your CV ({coverage["summary"]}), for example: {coverage["top_gap"]}',
            'job_quote': coverage['top_gap'], 'profile_source': '', 'profile_quote': '',
        })
    if local['score_adjustment']:
        explanation.append({
            'signal': 'local_context:afd_vote_share', 'contribution': float(local['score_adjustment']),
            'detail': (f"Local AfD vote share {local['average_afd_vote_share_percent']}% "
                       f"(weight {local['weight']}, adjustment {local['score_adjustment']:+d})"),
            'job_quote': '', 'profile_source': 'profile.matching_defaults.low_afd_vote_share_weight', 'profile_quote': '',
        })
    feedback = clamp_feedback_points(feedback_adjustment)
    if feedback:
        explanation.append({
            'signal': FEEDBACK_SIGNAL, 'contribution': feedback,
            'detail': (f'Similar to postings you {"progressed" if feedback > 0 else "dismissed"} '
                       f'in your Journey ({feedback:+.1f})'),
            'job_quote': '', 'profile_source': 'journey', 'profile_quote': '',
        })
    total_raw = round(sum(entry['contribution'] for entry in explanation
                          if entry['signal'] not in _POST_CALIBRATION_SIGNALS), 2)
    score = int(round(max(0.0, min(100.0, calibrate(total_raw, knots, tail_slope)
                                   + local['score_adjustment'] + feedback))))

    eligible = bool(gate_result['eligible'])
    fit_score = score
    boost = (boosted_language_request(job, profile.get('boosted_languages') or [], gate_result['parsed_texts'])
             if eligible else None)
    if boost is not None:
        score = boosted_score(fit_score, W.LANGUAGE_BOOST_FLOOR)
        explanation.append({
            'signal': LANGUAGE_BOOST_SIGNAL, 'contribution': float(score - fit_score),
            'detail': f'Asks for {boost["language"]}, which you boost in your profile (score without the boost: {fit_score})',
            'job_quote': boost['job_quote'], 'profile_source': 'profile.boosted_languages',
            'profile_quote': boost['language'],
        })
    direction = direction_for_title(job.get('title'), profile.get('job_directions')) if eligible and boost is None else None
    if direction is not None:
        score = boosted_score(fit_score, W.DIRECTION_BOOST_FLOOR)
        explanation.append({
            'signal': DIRECTION_BOOST_SIGNAL, 'contribution': float(score - fit_score),
            'detail': f'Belongs to your direction "{direction[0]["name"]}" (score from your CV alone: {fit_score})',
            'job_quote': str(job.get('title') or ''), 'profile_source': 'profile.job_directions',
            'profile_quote': direction[1],
        })
    lifted = boost is not None or direction is not None
    conflicts = [item['detail'] for item in gate_result['hard_fails']]
    qualification_review = [{
        'kind': row.get('kind', 'education'), 'gate': 'qualification', 'status': 'unknown',
        'reason': f'Required {row.get("kind", "qualification")} is unverified: {row["text"][:160]}',
        'detail': f'Required {row.get("kind", "qualification")} is unverified: {row["text"][:160]}',
        'job_source': 'description', 'job_quote': row['text'][:240],
        'profile_source': 'profile.education', 'profile_quote': '',
    } for row in formal_gaps]
    unknowns = [*(row['detail'] for row in qualification_review), *(flag['detail'] for flag in gate_result['flags'])]
    if not duties and not scored_req:
        unknowns.append('The posting lists no duties or requirements to compare with your CV.')
    if coverage['substantial_gaps']:
        unknowns.append(f'Most must-haves are not shown in your CV yet ({coverage["summary"]}), '
                        f'for example: {coverage["top_gap"]}')
    if unchecked:
        unknowns.append(f'{len(unchecked)} further requirement(s) of this long posting were not checked against '
                        f'your CV, for example: {unchecked[0].get("text", "")[:120]}')
    language_review = bool(gate_result['language_review'])
    mandatory_review = bool(gate_result['authorization_review'] or qualification_review)
    hard_review = bool(language_review or mandatory_review or coverage['substantial_gaps']
                       or gate_result['location']['status'] == 'unknown')
    if not eligible or (fit_score < W.TIER_POSSIBLE_MIN and not lifted):
        fit_tier = 'unlikely'
    elif fit_score >= W.TIER_RECOMMENDED_MIN and not hard_review:
        fit_tier = 'recommended'
    else:
        fit_tier = 'possible'
    label = ('Preference conflict' if not eligible else 'Strong overlap' if fit_tier == 'recommended'
             else 'Strong overlap (verify requirements)'
             if fit_score >= W.TIER_RECOMMENDED_MIN and not coverage['substantial_gaps']
             else f'Asks for {boost["language"]}' if boost is not None
             else f'Your direction: {direction[0]["name"]}' if direction is not None
             else 'Some overlap' if score >= W.TIER_POSSIBLE_MIN else 'Little evidence of a match')

    def observation(row: dict) -> dict[str, Any]:
        supported = row['support'] is not None and row['support'] >= W.DIRECT_SUPPORT
        partial = row['support'] is not None and row['support'] >= W.PARTIAL_SUPPORT
        return {
            'kind': row.get('kind', 'qualification'), 'requirement': row['text'][:200],
            'status': 'supported' if supported else 'unknown', 'job_source': 'description',
            'job_quote': row['text'][:240], 'evidence_source': row['evidence_source'] if partial else '',
            'evidence_quote': row['evidence_quote'][:240] if partial else '',
            'evidence_context': 'professional' if partial else 'unspecified',
            'explanation': (f'Your CV shows this {"directly" if supported else "partly"}' if partial
                            else 'No CV line shows this yet'),
            'strength': 'direct' if supported else 'partial' if partial else 'none',
            'modality': row.get('need', 'must'),
        }

    gate_conditions, gate_observations = _gate_conditions(gate_result)
    requirement_observations = [observation(row) for row in scored_req] + gate_observations
    prerequisite_conditions = gate_conditions + qualification_review

    duty_score = int(round(100 * values['duties'])) if values['duties'] is not None else None
    task_basis = values['duties'] if values['duties'] is not None else values['must']
    positive = sorted((entry for entry in explanation if entry['contribution'] > 0.5), key=lambda e: -e['contribution'])
    return {
        'score': score,
        **({'fit_score': fit_score} if lifted else {}),
        'eligible': eligible,
        'pending': False,
        'uncertain': bool(unknowns or soft_conflicts),
        'fit_tier': fit_tier,
        'label': label,
        'reasons': [f'{entry["detail"]} (+{entry["contribution"]:.1f})' for entry in positive[:5]],
        'unknowns': unknowns,
        'conflicts': conflicts,
        'soft_conflicts': soft_conflicts,
        'must_coverage': coverage,
        'requirement_gaps': [row['text'][:180] for row in must_rows if row['support'] < W.PARTIAL_SUPPORT],
        'matched_skills': [_short(row['text']) for row in sorted(
            (row for row in scored_req if row['support'] >= W.DIRECT_SUPPORT), key=lambda row: -row['support'])][:4],
        'missing_skills': [],
        'gates': gate_result['gates'],
        'task_fit': int(round(100 * task_basis)) if task_basis is not None else None,
        'qualification_fit': int(round(100 * values['must'])) if values['must'] is not None else None,
        'mandatory_review': mandatory_review,
        'language_review': language_review,
        'duty_evidence': {
            'score': duty_score,
            'coverage': round(sum(row['support'] >= W.PARTIAL_SUPPORT for row in duties) / len(duties), 4) if duties else 0.0,
            'duties': [{
                'job_quote': row['text'][:240], 'status': _status(row['support']),
                'evidence_source': row['evidence_source'] if row['support'] >= W.PARTIAL_SUPPORT else '',
                'evidence_quote': row['evidence_quote'][:240] if row['support'] >= W.PARTIAL_SUPPORT else '',
                'evidence_reference': '', 'evidence_context': context or 'unspecified',
            } for row in duties],
        },
        'semantic_match': None,
        'requirement_observations': requirement_observations,
        'soft_requirements': [{'text': row['text'][:240], 'modality': row.get('need', 'must')}
                              for row in analysis.get('requirements') or [] if is_soft_requirement(row)],
        'prerequisite_conditions': prerequisite_conditions,
        'profile_skill_context': [],
        'custom_skill_evidence': [],
        'content_match': None,
        'local_context': local,
        'job_context': {'occupation': analysis.get('occupation') or '', 'industry': analysis.get('industry') or ''},
        'score_source': 'v3',
        'version': W.VERSION,
        'explanation': explanation,
        'calibration': {'raw': total_raw, 'calibrated': score, 'version': W.VERSION},
    }
