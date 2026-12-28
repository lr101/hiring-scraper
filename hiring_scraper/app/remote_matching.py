from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from hiring_scraper.app.http_errors import http_exception_types

from hiring_scraper.app import codex_runtime
from hiring_scraper.job_analysis import clean_text, prompt_messages
from hiring_scraper.matching_v3.evidence import _job_context, is_work_unit, scored_items

LOG = logging.getLogger(__name__)
MODEL = 'gpt-6-luna'
MODES = ('luna', 'claude', 'antigravity', 'local', 'static')
REMOTE_MODES = ('luna', 'claude', 'antigravity')
DEFAULT_MODE = 'luna'
_LEGACY_MODES = {'luna_first': 'luna'}
_MODE_PROVIDER = {
    'luna': 'codex',
    'claude': 'claude',
    'antigravity': 'antigravity',
}
_MODE_MODEL_DEFAULTS = {
    'luna': ('RADIUS_MATCHING_LUNA_MODEL', MODEL),
    'claude': ('RADIUS_MATCHING_CLAUDE_MODEL', 'haiku'),
    'antigravity': ('RADIUS_MATCHING_ANTIGRAVITY_MODEL', 'gemini-4-hydrogen'),
}
_MODE_LABELS = {
    'luna': 'ChatGPT',
    'claude': 'Claude',
    'antigravity': 'Google Antigravity',
}
CALL_TIMEOUT_SECONDS = 240


class LunaContextLimit(ValueError):
    pass


class LunaUnavailable(OSError):
    pass


def _settings_path() -> Path:
    return codex_runtime._root() / 'matching.json'


def mode() -> str:
    try:
        value = json.loads(_settings_path().read_text()).get('mode')
    except (OSError, ValueError, AttributeError):
        value = None
    value = _LEGACY_MODES.get(value, value)
    return value if value in MODES else DEFAULT_MODE


def set_mode(value: str) -> str:
    if value not in MODES:
        raise ValueError('Unknown matching mode')
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps({'mode': value}))
    os.replace(temporary, path)
    return value


def use_luna() -> bool:
    return mode() in REMOTE_MODES


def active_runtime_provider(current_mode: str | None = None) -> str | None:
    resolved = mode() if current_mode is None else current_mode
    return _MODE_PROVIDER.get(resolved)


def matching_model_for(current_mode: str | None = None) -> str:
    resolved = mode() if current_mode is None else current_mode
    env_name, default = _MODE_MODEL_DEFAULTS.get(resolved, ('', MODEL))
    return (os.getenv(env_name, '').strip() if env_name else '') or default


def _connected(provider: str | None = None) -> bool:
    try:
        if provider is None or provider == 'codex':
            state = codex_runtime.status() if provider is None else codex_runtime.status(provider='codex')
        else:
            state = codex_runtime.status(provider=provider)
        return bool(state.get('enabled'))
    except Exception:
        return False


def status() -> dict:
    current = mode()
    if current in ('local', 'static'):
        return {'mode': current, 'ready': True, 'reason': ''}
    provider = _MODE_PROVIDER[current]
    connected = _connected(None if current == 'luna' else provider)
    label = _MODE_LABELS[current]
    return {
        'mode': current,
        'ready': connected,
        'reason': '' if connected else f'Connect {label} below; matching waits until then.',
    }


def usage_limit_percent() -> int | None:
    raw = os.getenv('RADIUS_LUNA_USAGE_LIMIT_PERCENT', '').strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return max(1, min(100, value))


def _generate(prompt: str, schema: dict) -> dict:
    current = mode()
    provider = _MODE_PROVIDER.get(current, 'codex')
    kwargs: dict[str, Any] = {'timeout': CALL_TIMEOUT_SECONDS, 'model': matching_model_for(current)}
    if current != 'luna':
        kwargs['provider'] = provider
    elif codex_runtime.selected_provider() != 'codex':
        kwargs['provider'] = 'codex'
    limit = usage_limit_percent()
    if limit is not None and provider == 'codex':
        kwargs['usage_limit_percent'] = limit
    try:
        return codex_runtime.generate(prompt, schema, **kwargs)
    except http_exception_types() as error:
        detail = str(error.detail)
        if 'context limit' in detail:
            raise LunaContextLimit(detail) from None
        raise LunaUnavailable(detail) from None


ANALYSIS_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['analysis'],
                   'properties': {'analysis': {'type': 'string'}}}


def analyse_lines(lines: list[str]) -> str:
    messages = prompt_messages(lines)
    prompt = (messages[0]['content'] + '\n\n' + messages[1]['content']
              + '\n\nReturn the analysis in the exact line format above as the `analysis` string.')
    return str(_generate(prompt, ANALYSIS_SCHEMA).get('analysis') or '')


EVIDENCE_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['items', 'role', 'domain'], 'properties': {
    'items': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False, 'required': ['ref', 'line', 'support'],
              'properties': {'ref': {'type': 'string'}, 'line': {'type': 'integer'}, 'support': {'type': 'number'}}}},
    'role': {'type': 'object', 'additionalProperties': False, 'required': ['index', 'support'],
             'properties': {'index': {'type': 'integer'}, 'support': {'type': 'number'}}},
    'domain': {'type': 'object', 'additionalProperties': False, 'required': ['line', 'support'],
               'properties': {'line': {'type': 'integer'}, 'support': {'type': 'number'}}}}}


def evidence_prompt(analysis: dict, title: str, source: dict) -> str:
    units, roles = source['units'], source['roles']
    context = _job_context(analysis, clean_text(title))
    field = '; '.join(part for part in (analysis.get('occupation'), analysis.get('industry')) if part)
    work_lines = ', '.join(str(index) for index, unit in enumerate(units) if is_work_unit(unit))
    return (f'You check a candidate CV against one job. Job: {context}.\n\n'
            'ITEMS (duties the candidate will perform, and requirements the candidate must meet):\n'
            + '\n'.join(f'{item["ref"]} [{item["type"]}] {item["text"]}' for item in scored_items(analysis))
            + '\n\nCV LINES:\n' + '\n'.join(f'{index} {unit["text"]}' for index, unit in enumerate(units))
            + '\n\nCANDIDATE ROLES:\n' + '\n'.join(f'{index} {role}' for index, role in enumerate(roles))
            + '\n\nFor every item, pick the single CV line that best shows the candidate has done this task or meets '
            'this requirement in a comparable field, and give support = probability (0-1) that it really does. '
            'Use 0-0.1 when no line shows it; do not reward keyword overlap without the actual skill. '
            f'role: the candidate role most like the job title "{title}" and the probability it is the same kind of role. '
            f'domain: the work CV line (only lines {work_lines or "none"}; education is not work) that best shows '
            'professional background in '
            f'"{field or "this field"}" and its probability. Return JSON only.')


def evidence_from_reply(reply: dict, analysis: dict, title: str, source: dict, *, provider: str | None = None) -> dict:
    units, roles = source['units'], source['roles']
    resolved_provider = provider if provider in REMOTE_MODES else (mode() if mode() in REMOTE_MODES else 'luna')

    def clamp(value) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, number)) if number == number else 0.0

    by_ref = {row.get('ref'): row for row in reply.get('items') or [] if isinstance(row, dict)}
    result: dict[str, Any] = {'items': [], 'role': None, 'domain': None, 'provider': resolved_provider,
                              'context': _job_context(analysis, clean_text(title))}
    for item in scored_items(analysis):
        row = by_ref.get(item['ref'])
        line = row.get('line') if row else None
        valid = isinstance(line, int) and not isinstance(line, bool) and 0 <= line < len(units)
        unit = units[line] if valid else None
        result['items'].append({'ref': item['ref'], 'support': clamp(row.get('support', 0)) if row and unit else 0.0,
                                'similarity': None, 'quote': unit['text'][:240] if unit else '',
                                'source': unit['source'] if unit else ''})
    if roles and title:
        role_reply = reply.get('role') if isinstance(reply.get('role'), dict) else {}
        index = role_reply.get('index')
        valid = isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(roles)
        result['role'] = {'support': clamp(role_reply.get('support', 0)) if valid else 0.0,
                          'role': roles[index] if valid else roles[0]}
    field = '; '.join(part for part in (analysis.get('occupation'), analysis.get('industry')) if part)
    work_units = [index for index, unit in enumerate(units) if is_work_unit(unit)]
    if field and work_units:
        domain_reply = reply.get('domain') if isinstance(reply.get('domain'), dict) else {}
        line = domain_reply.get('line')
        valid = isinstance(line, int) and not isinstance(line, bool) and line in work_units
        unit = units[line] if valid else units[work_units[0]]
        result['domain'] = {'support': clamp(domain_reply.get('support', 0)) if valid else 0.0,
                            'quote': unit['text'][:240] if valid else '',
                            'source': unit['source'] if valid else '', 'field': field}
    return result


def compute_evidence(analysis: dict, title: str, source: dict) -> dict:
    current = mode()
    reply = _generate(evidence_prompt(analysis, title, source), EVIDENCE_SCHEMA)
    return evidence_from_reply(reply, analysis, title, source, provider=current if current in REMOTE_MODES else 'luna')
