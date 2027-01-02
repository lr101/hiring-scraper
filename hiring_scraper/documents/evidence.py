from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Mapping
from typing import Any

from hiring_scraper.documents.schema import CvDocument, Entry, Unit
from hiring_scraper.documents.text import unit_full_text
from hiring_scraper.letter_topics import TOPIC_SOURCE_PREFIX

_MD_HEADING_RE = re.compile(r'^\s*#{1,6}\s+\S')
_MD_RULE_RE = re.compile(r'^\s*(?:[-*_]\s*){3,}$')
_BULLET_LINE_RE = re.compile(r'^\s*[-•*]\s+')
_NEGATIVE_EVIDENCE_RE = re.compile(
    r'^(?:did\s+not|nicht\s+gemacht|nicht\s+verwendet|nicht\s+eingesetzt)\s*:',
    re.I,
)
_MD_BOLD_RE = re.compile(r'\*\*([^*\n]+)\*\*')


def _clean_evidence_text(text: str) -> str:
    return ' '.join(_MD_BOLD_RE.sub(r'\1', text).split()).strip()


def _parse_career_evidence_items(raw: str) -> list[str]:
    items: list[str] = []
    block_parts: list[str] | None = None

    def flush() -> None:
        nonlocal block_parts
        if not block_parts:
            block_parts = None
            return
        joined = block_parts[0]
        for part in block_parts[1:]:
            sep = ' ' if joined.endswith(('.', '!', '?', ':')) else '. '
            joined = f'{joined}{sep}{part}'
        items.append(joined)
        block_parts = None

    for raw_line in raw.splitlines():
        stripped = raw_line.strip()
        if not stripped or _MD_HEADING_RE.match(raw_line) or _MD_RULE_RE.match(raw_line):
            flush()
            continue
        is_bullet = bool(_BULLET_LINE_RE.match(raw_line))
        text = _clean_evidence_text(_BULLET_LINE_RE.sub('', raw_line, count=1) if is_bullet else raw_line)
        if not text:
            continue
        if _NEGATIVE_EVIDENCE_RE.match(text):
            continue
        if is_bullet:
            if block_parts is not None:
                block_parts.append(text)
            else:
                items.append(text)
        else:
            flush()
            block_parts = [text]
    flush()
    return items


def skill_slug(name: str) -> str:
    cleaned = name.strip()
    special = {
        'c++': 'cpp',
        'c#': 'csharp',
        '.net': 'dotnet',
        'node.js': 'nodejs',
    }
    if cleaned.casefold() in special:
        return special[cleaned.casefold()]
    umlauts = {'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss', 'Ä': 'ae', 'Ö': 'oe', 'Ü': 'ue'}
    text = ''.join(umlauts.get(ch, ch) for ch in cleaned)
    text = text.replace('++', '-plus-plus').replace('#', '-sharp')
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^a-zA-Z0-9]+', '-', text).strip('-').lower()
    return slug or 'skill'


def _format_education(items: Any) -> str:
    if isinstance(items, str):
        return items.strip()
    if not isinstance(items, list):
        return ''
    parts: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            parts.append(item.strip())
        elif isinstance(item, Mapping):
            level = str(item.get('level') or '').strip()
            field_name = str(item.get('field') or '').strip()
            note = str(item.get('note') or '').strip()
            head = ' '.join(p for p in (level, field_name) if p)
            if head and note:
                parts.append(f'{head} ({note})')
            elif head or note:
                parts.append(head or note)
    return '; '.join(parts)


def _format_work_authorization(prefs: Mapping[str, Any]) -> str:
    country = str(prefs.get('authorization_country') or '').strip()
    authorized = prefs.get('authorized_to_work')
    sponsorship = prefs.get('sponsorship_required')
    parts: list[str] = []
    if authorized is True:
        parts.append(f'Authorized to work in {country}' if country else 'Authorized to work')
    elif authorized is False:
        parts.append(f'Not yet authorized to work in {country}' if country else 'Not yet authorized to work')
    elif country:
        parts.append(f'Work authorization country: {country}')
    if sponsorship is False:
        parts.append('no visa sponsorship required')
    elif sponsorship is True:
        parts.append('visa sponsorship required')
    return ', '.join(parts)


def _format_experience_years(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ''
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ''
    rendered = str(int(num)) if num.is_integer() else f'{num:g}'
    return f'{rendered} years'


def _format_skill_text(skill: str, evidence_entry: Any) -> str:
    if isinstance(evidence_entry, Mapping):
        context = str(evidence_entry.get('context') or '').strip()
        note = str(evidence_entry.get('note') or '').strip()
        if context and note:
            return f'{skill} ({context}): {note}'
        if note:
            return f'{skill}: {note}'
        if context:
            return f'{skill} ({context})'
    elif isinstance(evidence_entry, str) and evidence_entry.strip():
        return f'{skill}: {evidence_entry.strip()}'
    return skill


def entry_bullets(entry: Entry) -> Iterator[tuple[str, Unit]]:
    visible = (unit for unit in entry.units if not unit.hidden and unit_full_text(unit))
    for index, unit in enumerate(visible, 1):
        yield f'cv:{entry.id}:b{index}', unit


def build_evidence(base_cv: CvDocument, profile: Mapping[str, Any] | None = None) -> dict[str, str]:
    evidence: dict[str, str] = {}
    prof: Mapping[str, Any] = profile or {}
    localized: Mapping[str, Any] = {}
    raw_localized = prof.get('localized_content')
    if isinstance(raw_localized, Mapping):
        lang_block = raw_localized.get(base_cv.language)
        if isinstance(lang_block, Mapping):
            localized = lang_block

    if not base_cv.headline.hidden:
        headline_text = unit_full_text(base_cv.headline)
        if headline_text:
            evidence['cv:headline'] = headline_text

    profile_idx = 0
    for section in base_cv.sections:
        if section.kind == 'profile':
            for unit in section.units:
                if unit.hidden:
                    continue
                text = unit_full_text(unit)
                if text:
                    profile_idx += 1
                    evidence[f'cv:profile:p{profile_idx}'] = text
            continue

        if section.kind in ('experience', 'education'):
            for u_idx, unit in enumerate(
                (u for u in section.units if not u.hidden and unit_full_text(u)), 1
            ):
                evidence[f'cv:{section.id}:u{u_idx}'] = unit_full_text(unit)
            for entry in section.entries:
                intro_idx = 0
                for unit in entry.intro:
                    if unit.hidden:
                        continue
                    text = unit_full_text(unit)
                    if text:
                        intro_idx += 1
                        evidence[f'cv:{entry.id}:i{intro_idx}'] = text
                for source, unit in entry_bullets(entry):
                    evidence[source] = unit_full_text(unit)
            continue

        u_idx = 0
        for unit in section.units:
            if unit.hidden:
                continue
            text = unit_full_text(unit)
            if text:
                u_idx += 1
                evidence[f'cv:{section.id}:u{u_idx}'] = text

    skill_evidence: dict[str, Any] = {}
    for src in (prof.get('skill_evidence'), localized.get('skill_evidence')):
        if isinstance(src, Mapping):
            for k, v in src.items():
                if isinstance(k, str) and k.strip():
                    skill_evidence[k.strip()] = v

    raw_skills: list[str] = []
    for src in (prof.get('skills'), localized.get('skills')):
        if isinstance(src, list):
            for item in src:
                if isinstance(item, str) and item.strip():
                    raw_skills.append(item.strip())
    for k in skill_evidence:
        if k not in raw_skills:
            raw_skills.append(k)

    for skill in raw_skills:
        key = f'skill:{skill_slug(skill)}'
        text = _format_skill_text(skill, skill_evidence.get(skill))
        if key not in evidence or len(text) > len(evidence[key]):
            evidence[key] = text

    personalization = prof.get('application_personalization')
    loc_personalization = localized.get('application_personalization')
    career_evidence_raw = ''
    if isinstance(loc_personalization, Mapping) and str(loc_personalization.get('career_evidence') or '').strip():
        career_evidence_raw = str(loc_personalization['career_evidence'])
    elif isinstance(personalization, Mapping) and str(personalization.get('career_evidence') or '').strip():
        career_evidence_raw = str(personalization['career_evidence'])

    if career_evidence_raw:
        for ev_idx, item in enumerate(_parse_career_evidence_items(career_evidence_raw), 1):
            evidence[f'evidence:{ev_idx}'] = item

    for field_name, ev_key in (('personal_story', 'profile:personal_story'), ('career_goals', 'profile:career_goals')):
        val = ''
        if isinstance(loc_personalization, Mapping) and str(loc_personalization.get(field_name) or '').strip():
            val = str(loc_personalization[field_name]).strip()
        elif isinstance(personalization, Mapping) and str(personalization.get(field_name) or '').strip():
            val = str(personalization[field_name]).strip()
        if val:
            evidence[ev_key] = val

    summary = str(localized.get('summary') or prof.get('summary') or '').strip()
    if summary:
        evidence['profile:summary'] = summary

    education = _format_education(localized.get('education') or prof.get('education'))
    if education:
        evidence['profile:education'] = education

    raw_certs = localized.get('certifications') or prof.get('certifications')
    if isinstance(raw_certs, list):
        certs = [str(c).strip() for c in raw_certs if str(c).strip()]
        if certs:
            evidence['profile:certifications'] = ', '.join(certs)
    elif isinstance(raw_certs, str) and raw_certs.strip():
        evidence['profile:certifications'] = raw_certs.strip()

    lang_levels = prof.get('language_levels')
    if isinstance(lang_levels, Mapping) and lang_levels:
        pairs = [f'{str(lang).strip()}: {str(level).strip()}' for lang, level in lang_levels.items() if str(lang).strip() and str(level).strip()]
        if pairs:
            evidence['profile:language_levels'] = ', '.join(pairs)

    exp_years = _format_experience_years(prof.get('experience_years'))
    if exp_years:
        evidence['profile:experience_years'] = exp_years

    job_motivation = str(prof.get('job_motivation') or '').strip()
    if job_motivation:
        evidence['profile:job_motivation'] = job_motivation

    direction = prof.get('job_direction')
    if isinstance(direction, Mapping) and str(direction.get('motivation') or '').strip():
        evidence['profile:direction_motivation'] = str(direction['motivation']).strip()

    for topic in prof.get('requested_topics') or []:
        if isinstance(topic, Mapping) and topic.get('id') and str(topic.get('facts') or '').strip():
            evidence[f"{TOPIC_SOURCE_PREFIX}{topic['id']}"] = str(topic['facts']).strip()

    app_details = prof.get('application_details')
    if isinstance(app_details, Mapping):
        form_of_address = str(app_details.get('salutation') or '').strip()
        if form_of_address:
            evidence['profile:form_of_address'] = form_of_address
        additional_info = str(app_details.get('additional_information') or '').strip()
        if additional_info:
            evidence['profile:additional_information'] = additional_info
        prefs = app_details.get('preferences')
        loc_prefs = localized.get('application_preferences')
        if isinstance(prefs, Mapping):
            notice = str(
                (loc_prefs.get('notice_period') if isinstance(loc_prefs, Mapping) else '')
                or prefs.get('notice_period')
                or ''
            ).strip()
            if notice:
                evidence['profile:notice_period'] = notice
            available_from = str(prefs.get('available_from') or '').strip()
            if available_from:
                evidence['profile:available_from'] = available_from
            salary_amount = str(prefs.get('salary_amount') or '').strip()
            if salary_amount:
                currency = str(prefs.get('salary_currency') or '').strip()
                period = str(prefs.get('salary_period') or '').strip()
                parts = [p for p in (salary_amount, currency, f'/{period}' if period else '') if p]
                evidence['profile:salary'] = ' '.join(parts)
            work_auth = _format_work_authorization(prefs)
            if work_auth:
                evidence['profile:work_authorization'] = work_auth
            relocate = prefs.get('willing_to_relocate')
            if relocate is True:
                evidence['profile:relocation'] = 'Willing to relocate for the role'
            elif relocate is False:
                evidence['profile:relocation'] = 'Not willing to relocate'

    return evidence
