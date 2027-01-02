from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from functools import cache
from html import unescape
from pathlib import Path
from typing import Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

from hiring_scraper.app.application_pdf import PAGE_LIMITS, RenderResult, auto_apply_verified
from hiring_scraper.documents import editorial, keywords
from hiring_scraper.documents.evidence import build_evidence, entry_bullets
from hiring_scraper.documents.grounding import (
    _NOTICE_CLAIM_RE,
    _VISA_CLAIM_RE,
    _extract_calendar_dates,
    check_document,
)
from hiring_scraper.documents.schema import (
    MAX_UNIT_TEXT,
    CvDocument,
    DocumentLanguage,
    Entry,
    Finding,
    FindingCode,
    FindingSeverity,
    LetterDocument,
    Section,
    Unit,
    UnitRole,
    apply_patch,
    unit_by_id,
    walk_units,
)
from hiring_scraper.documents.text import unit_full_text
from hiring_scraper.letter_topics import TOPIC_SOURCE_PREFIX

PIPELINE_VERSION = 'application-documents-v2.50'
SLEEP = time.sleep
PROMPTS = Path(__file__).with_name('prompts')
MAX_CUSTOM_INSTRUCTIONS = 5000
_MIN_LETTER_BODY_WORDS = 180
_MIN_SINGLE_EXAMPLE_BODY_WORDS = 130
_MAX_LETTER_BODY_WORDS = 450
_MAX_LETTER_MOTIVATION_WORDS = 95
_MAX_GENERAL_EVIDENCE = 12
_MAX_LETTER_SKILL_EVIDENCE = 8
DocumentKind = Literal['cv', 'letter']
Document = CvDocument | LetterDocument
Generate = Callable[[str, dict], dict]

_EMAIL_BLOCKING_CODES = frozenset({
    'letter_email_empty',
    'letter_email_paragraph_count',
    'letter_email_too_long',
    'letter_email_boilerplate',
    'letter_email_opening',
    'letter_email_missing_attachment',
})
_EMAIL_ADVISORY_CODES = frozenset({
    'letter_email_punctuation',
    'letter_email_merged_logistics',
    'letter_email_duplicates_letter',
    'letter_email_mentions_past_employer',
})
_EMAIL_ALL_CODES = _EMAIL_BLOCKING_CODES | _EMAIL_ADVISORY_CODES

_BLOCKING_PROSE_CODES = frozenset({
    'cv_headline_too_long',
    'cv_profile_first_person',
    'cv_third_person',
    'cv_forbidden_semicolon',
    'letter_contraction',
    'letter_forbidden_punctuation',
    'letter_repeated_location',
    'letter_motivation_too_long',
    'letter_cv_ngram_overlap',
    'letter_duplicate_employer',
    'letter_overbroad_visa',
    *_EMAIL_BLOCKING_CODES,
})

_EMAIL_GREETING_RE = re.compile(
    r'^(?:sehr\s+geehrte\w*\b|guten\s+tag\b|hallo\b|liebe[rs]?\s|dear\s|hi\b|hello\b)',
    re.I,
)
_EMAIL_SIGNOFF_RE = re.compile(
    r'(?:mit\s+freundlichen\s+grüßen|freundliche\s+grüße|freundliche\s+grüsse|viele\s+grüße|'
    r'herzliche\s+grüße|beste\s+grüße|kind\s+regards|best\s+regards|warm\s+regards|sincerely)'
    r'(?:[,.!]?\s*(?:[^\n.!?]{1,60})?)?\s*$',
    re.I,
)
_EMAIL_PHONE_RE = re.compile(
    r'(?:\+\d[\d\s()/-]{6,}\d|(?:tel\.?|telefon|phone|mobil|handy)\s*:?\s*\+?\d[\d\s()/-]{5,}\d)',
    re.I,
)
_EMAIL_URL_OR_ADDR_RE = re.compile(
    r'(?:https?://\S+|www\.\S+|\b[\w.+-]+@[\w-]+\.[\w.-]+\b|linkedin\.com/\S*)',
    re.I,
)
_EMAIL_OPENING_ANCHOR_RE = re.compile(
    r'\b(?:bewerb\w*|bewerbungsunterlagen|anbei|im\s+anhang|'
    r'stelle|position|rolle|bereich|ausschreibung|'
    r'apply\w*|application|submitting\s+my\s+application|attached\s+my|attaching\s+my|enclos\w*\s+my|'
    r'role|opening)\b',
    re.I,
)
_EMAIL_CLICHE_OPENER_RE = re.compile(
    r'(?:\bhiermit\s+bewerbe\s+ich\s+mich\b|'
    r'\bmit\s+großem\s+interesse\s+habe\s+ich\b|'
    r'\bmit\s+großer\s+begeisterung\b|'
    r'\bklingt\s+(?:sehr\s+)?interessant\b|'
    r'\bweckt\s+mein\s+interesse\b|'
    r'\bsounds?\s+(?:very\s+)?interesting\b|'
    r'\bi\s+hope\s+this\s+email\s+finds\s+you\s+well\b|'
    r'\bi\s+am\s+writing\s+to\s+(?:apply|express\s+my\s+(?:strong\s+)?interest)\b|'
    r'\bwould\s+love\s+to\s+apply\b|'
    r'\bthis\s+role\s+excites\s+me\b|'
    r'\b(?:speaks|appeals)\s+to\s+me\b|'
    r'\bspricht\s+mich\s+(?:sehr\s+)?an\b)',
    re.I,
)
_EMAIL_ATTACHMENT_RE = re.compile(
    r'\b(?:lebenslauf|anschreiben|unterlagen|anhang|angehängt\w*|beigefügt\w*|anbei|'
    r'cv|resum[eé]|cover\s+letter|attach\w*|enclos\w*)\b',
    re.I,
)
_EMAIL_LOGISTICS_RE = re.compile(
    r'\b(?:gehalt\w*|jahresgehalt\w*|vergütung\w*|brutto\w*|salary|compensation|'
    r'frühestens|frühestmöglich\w*|eintritt\w*|verfügbar\s+ab|kündigungsfrist\w*|'
    r'starttermin\w*|available\s+(?:from|starting|as\s+of)|earliest\s+start\w*|start\s+date|'
    r'notice\s+period|can\s+start)\b'
    r'|\d[\d.,]*\s*(?:€|k€|eur\b|euro\b|usd\b)|\$\s*\d[\d.,]*'
    r'|\b\d{1,2}\s*(?:stunden|std\.?|hours?|hrs?)\s*(?:/|pro|per)\s*(?:woche|week)\b'
    r'|\b(?:kann|könnte)\b[^\n!?]{0,45}\b(?:ab|am|zum|sofort|\d{1,2}\.\s*(?:jan|feb|mär|apr|mai|jun|jul|aug|sep|okt|nov|dez|\d{1,2}\.))[^\n!?]{0,30}\b(?:beginnen|starten)\b'
    r'|\b(?:ab|am|zum|sofort)\b[^\n!?]{0,35}\bstehe\b[^\n!?]{0,35}\bzur\s+verfügung\b'
    r'|\bstehe\b[^\n!?]{0,35}\b(?:ab|am|zum|sofort)\b[^\n!?]{0,35}\bzur\s+verfügung\b',
    re.I,
)
_LETTER_DE_JARGON_RE = re.compile(
    r'\b(?:product\s+discovery|point\s+of\s+contact)\b',
    re.I,
)
_LETTER_OVERBROAD_VISA_RE = re.compile(
    r'\b(?:chancenkarte|opportunity\s+card)\b[^.!?]{0,80}\b(?:'
    r'arbeitsberechtigt|'
    r'uneingeschränkt(?:e[nr]?)?\s+(?:arbeitserlaubnis|arbeitsgenehmigung|arbeiten|erwerbstätig\w*)|'
    r'voll(?:e[nr]?)?\s+(?:arbeitserlaubnis|arbeitsgenehmigung)|'
    r'unrestricted\s+work(?:\s+authori[sz]ation|\s+permit)?|'
    r'authori[sz]ed\s+to\s+work\s+without\s+restrictions?'
    r')\b',
    re.I,
)
_POSTING_REF_RE = re.compile(
    r'\b(?:kennziffer|referenznummer|referenzcode|referenz|ref\.?\s*-?\s*nr\.?|'
    r'stellen-?(?:id|nummer)|job-?id|reference\s+(?:number|code|id))'
    r'(?:\s*[:#]\s*|\s+(?:(?:is|lautet)\s+)?)([A-Z0-9][A-Z0-9._/-]{1,31})(?=$|[\s,.;:)\]])',
    re.I,
)
_SALARY_FACT_RE = re.compile(
    r'\d[\d.,]*\s*(?:€|k€|eur\b|euro\b|usd\b)|\$\s*\d[\d.,]*',
    re.I,
)
_WEEKLY_HOURS_FACT_RE = re.compile(
    r'\b\d{1,2}\s*(?:stunden|std\.?|hours?|hrs?)\s*(?:/|pro|per)\s*(?:woche|week)\b',
    re.I,
)
_ONGOING_COURSE_FACT_RE = re.compile(
    r'\b(?:[abc][12][- ]?kurs|laufend\w*\s+(?:deutsch)?kurs|derzeit\s+(?:im\s+)?[abc][12][- ]?kurs|'
    r'currently\s+attending\s+a\s+[abc][12]\s+course|ongoing\s+[abc][12]\s+course)\b',
    re.I,
)
_EMAIL_APPLICATION_FORBIDDEN_RE = re.compile(
    r'(?:'
    r'\bkeine\s+e-?mail-?bewerbung(?:en)?\b'
    r'|\bkeine\s+(?:bewerbung(?:en|sunterlagen)?|unterlagen)\b[^.;!?\n]{0,40}\b(?:per|via|über|ueber)\s+e-?mail\b'
    r'|\b(?:bewerbung(?:en|sunterlagen)?|unterlagen)\b[^.;!?\n]{0,40}\b(?:per|via|über|ueber)\s+e-?mail\b'
    r'[^.;!?\n]{0,90}\b(?:nicht\s+(?:\w+\s+){0,2}(?:ber(?:ü|ue)cksichtig(?:t|en)|angenommen|annehmen|'
    r'akzeptiert|akzeptieren|bearbeitet|bearbeiten|zugelassen|zulassen|m(?:ö|oe)glich|erw(?:ü|ue)nscht|'
    r'gepr(?:ü|ue)ft|pr(?:ü|ue)fen)'
    r'|ausgeschlossen|unzul(?:ä|ae)ssig|abgelehnt)\b'
    r'|\be-?mail-?bewerbung(?:en)?\b[^.;!?\n]{0,90}\b(?:'
    r'nicht\s+(?:\w+\s+){0,2}(?:ber(?:ü|ue)cksichtig(?:t|en)|angenommen|annehmen|akzeptiert|akzeptieren|'
    r'bearbeitet|bearbeiten|zugelassen|zulassen|m(?:ö|oe)glich|erw(?:ü|ue)nscht)'
    r'|ausgeschlossen|unzul(?:ä|ae)ssig|abgelehnt)\b'
    r'|\b(?:bitte\s+)?(?:sehen|verzichten)\s+sie\b[^.;!?\n]{0,45}\b(?:'
    r'bewerbung(?:en|sunterlagen)?\s+(?:per|via|über|ueber)\s+e-?mail|e-?mail-?bewerbung(?:en)?)\b'
    r'|\b(?:senden|schicken|richten)\s+sie\b[^.;!?\n]{0,60}\b(?:keine|nicht)\b[^.;!?\n]{0,60}\b(?:per|via|über|ueber)\s+e-?mail\b'
    r'|\b(?:do\s+not|don\'?t|never|please\s+do\s+not)\s+(?:send|e-?mail|submit|apply)\b'
    r'[^.;!?\n]{0,70}\b(?:by|via)\s+e-?mail\b'
    r'|\bwe\s+(?:do\s+not|don\'?t|cannot|can\'?t)\s+(?:accept|consider|process)\b'
    r'[^.;!?\n]{0,70}\b(?:by|via)\s+e-?mail\b'
    r'|\b(?:no|not)\s+(?:applications?|cvs?|resumes?)\s+(?:accepted\s+|considered\s+)?(?:by|via)\s+e-?mail\b'
    r'|\b(?:e-?mail\s+applications?|applications?\s+(?:sent|submitted|received)\s+(?:by|via)\s+e-?mail)'
    r'[^.;!?\n]{0,90}\b(?:cannot|can\'?t|will\s+not|won\'?t|are\s+not|not)\b'
    r'[^.;!?\n]{0,40}\b(?:accepted|considered|processed|reviewed)\b'
    r')',
    re.I,
)


def posting_allows_email(posting: str | None) -> bool:
    """Return False when a job posting explicitly forbids email applications."""
    text = str(posting or '')
    return not bool(text and _EMAIL_APPLICATION_FORBIDDEN_RE.search(text))


_EMAIL_UNIT_ID = 'u-letter-email'
_PROFILE_CEFR_LEAK_RE = re.compile(
    r'\b(?:[ABC][12]\s*[-–]?\s*(?:Niveau|Kurs|level|course)|(?:Deutsch|Englisch|Spanisch|Französisch|German|English|Spanish|French)(?:kenntnisse)?\s+(?:auf\s+)?[ABC][12]\b)',
    re.I,
)


class GenerationError(Exception):
    def __init__(self, code: str, message: str = '', retryable: bool = False, reasons: tuple[str, ...] = ()):
        super().__init__(message or code)
        self.code = code
        self.retryable = retryable
        self.reasons = reasons


@dataclass
class StageHooks:
    load: Callable[[str], dict | None]
    commit: Callable[[str, dict | None, list[tuple[DocumentKind, dict, list[dict]]]], None]
    stage: Callable[[str], None]
    cancelled: Callable[[], bool]


@dataclass
class PreparationInput:
    base_cv: dict
    profile: dict
    job: dict
    language: DocumentLanguage
    mode: Literal['full', 'fast'] = 'full'
    today: date = field(default_factory=date.today)
    prompts_dir: Path | None = None
    targets: dict | None = None


@dataclass
class PreparationResult:
    cv: dict
    letter: dict
    findings: list[dict]
    telemetry: dict
    stages: dict


class _Response(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class _Text(_Response):
    text: str


class _SourcedText(_Text):
    sources: list[str]


MAX_REVISE_UNITS = 25


class _UnitRevision(_SourcedText):
    unit_id: str


class _MultiRevision(_Response):
    revisions: list[_UnitRevision]


class _KeepBullet(_Response):
    relevance: Literal['high', 'medium', 'low']


class _RewriteBullet(_Text):
    relevance: Literal['high', 'medium', 'low']
    keywords: list[str] = Field(default_factory=list)


class _DropBullet(_Response):
    relevance: Literal['high', 'medium', 'low']
    drop: Literal[True]


class _AddedBullet(_Text):
    keywords: list[str] = Field(default_factory=list)


class _Gap(_Response):
    term: str
    need: Literal['must', 'nice', 'context']


_MAX_ADDED_SKILLS = 4


class _SectionOrder(_Response):
    section_id: str
    unit_ids: list[str]


class _SkillUpdate(_SourcedText):
    unit_id: str
    sources: list[str] = Field(min_length=1)


class _AddedSkill(_SourcedText):
    sources: list[str] = Field(min_length=1)


class _Skills(_Response):
    section_id: str
    unit_ids: list[str]
    updates: list[_SkillUpdate] = Field(default_factory=list)
    added: list[_AddedSkill] = Field(default_factory=list)


class _CvSlots(_Response):
    skills: list[_Skills]
    gaps: list[_Gap] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)


class _Paragraph(_SourcedText):
    role: Literal['motivation', 'experience', 'education', 'bring']


class _EmailBody(_Response):
    paragraphs: list[str]
    sources: list[str] = Field(default_factory=list)


class _LetterResponse(_Response):
    subject: _Text
    contact_name: str
    paragraphs: list[_Paragraph]
    closing: _Text
    email_body: _EmailBody | None = None


class _LetterExample(_Response):
    priority: int
    duty: str


class _EvidencePlan(_Response):
    main_work: str
    product_and_users: str
    comparison: str


class _LetterSlots(_Response):
    subject: _Text
    contact_name: str


class _ReviewFinding(_Response):
    document: DocumentKind
    unit_id: str | None
    category: Literal['grounding', 'coverage', 'style', 'format']
    severity: FindingSeverity
    message: str
    suggestion: str
    claim: str
    replacement: str


class _ReviewPatch(_Text):
    document: DocumentKind
    unit_id: str
    kind: Literal['rephrase', 'shorten', 'content']


class _ReviewEnvelope(_Response):
    findings: list
    patches: list


class _ReviewResponse(_Response):
    findings: list[_ReviewFinding]
    patches: list[_ReviewPatch]


@dataclass(frozen=True)
class _ProseIssue:
    code: str
    retry_message: str
    finding_code: FindingCode
    finding_message: str
    unit_id: str | None = None
    severity: FindingSeverity = 'medium'


@dataclass(frozen=True)
class _Fallback:
    candidate: object
    issues: tuple[_ProseIssue, ...]


class _InvalidResponse(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = 'invalid_response',
        codes: tuple[str, ...] = (),
        candidate=None,
        issues: tuple[_ProseIssue, ...] = (),
    ):
        super().__init__(message)
        self.code = code
        self.codes = codes or (code,)
        self.candidate = candidate
        self.issues = issues


class _Checkpoint(_Response):
    findings: list[Finding]
    render: dict
    attempts: int
    seconds: float


class _CvCheckpoint(_Checkpoint):
    document: CvDocument
    draft_findings: list[Finding]
    keyword_plan: list[dict]
    fallback: bool = False


class _LetterCheckpoint(_Checkpoint):
    document: LetterDocument
    cv_digest: str
    non_prose_findings: list[Finding] = Field(default_factory=list)
    email_sources: list[str] = Field(default_factory=list)
    example_duties: dict[str, str] = Field(default_factory=dict)
    fallback: bool = False


class _ReviewCheckpoint(_Checkpoint):
    cv: CvDocument
    letter: LetterDocument
    upstream_digest: str
    applied_patches: list[dict]
    malformed_items: int


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _digest(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _resolve_prompts_dir(prompts_dir: Path | None = None) -> Path:
    if prompts_dir is not None:
        return Path(prompts_dir)
    env_dir = os.environ.get('RADIUS_PROMPTS_DIR')
    if env_dir:
        return Path(env_dir)
    return PROMPTS


def _input_digest(inp: PreparationInput, base: CvDocument, evidence: dict) -> str:
    job_for_digest = {key: value for key, value in inp.job.items() if key != 'company_research'}
    payload = {
        'version': PIPELINE_VERSION,
        'base_cv': base.model_dump(),
        'evidence': evidence,
        'voice': _voice(inp),
        'grounding_profile': {key: inp.profile.get(key) for key in (
            'language_levels', 'application_details', 'experiences', 'cv_career_facts',
            'skills', 'certifications', 'skill_evidence', 'localized_content',
        )},
        'job': job_for_digest,
        'language': inp.language,
    }
    if direction := _direction(inp):
        payload['job_direction'] = direction
    if topics := _topics(inp):
        payload['letter_topics'] = topics
    resolved = _resolve_prompts_dir(inp.prompts_dir).resolve()
    if resolved != PROMPTS.resolve():
        payload['prompts_digest'] = _digest([
            (path.name, path.read_text(encoding='utf-8'))
            for path in sorted(resolved.glob('*.txt'))
        ])
    return _digest(payload)


def input_digest(inp: PreparationInput) -> str:
    base = CvDocument.model_validate(inp.base_cv)
    return _input_digest(inp, base, build_evidence(base, inp.profile))


@cache
def _default_instructions(stage: str) -> str:
    return (PROMPTS / 'common.txt').read_text(encoding='utf-8').rstrip() + '\n\n' + (
        PROMPTS / f'{stage}.txt'
    ).read_text(encoding='utf-8').rstrip()


def _instructions(stage: str, prompts_dir: Path | None = None) -> str:
    directory = _resolve_prompts_dir(prompts_dir)
    if directory == PROMPTS:
        return _default_instructions(stage)
    return (directory / 'common.txt').read_text(encoding='utf-8').rstrip() + '\n\n' + (
        directory / f'{stage}.txt'
    ).read_text(encoding='utf-8').rstrip()


def _exemplar_matches_stage(kind: Any, stage: str | None) -> bool:
    if not stage or stage in ('review', 'revise', 'revise_multi'):
        return True
    norm = str(kind or '').strip().lower()
    if not norm:
        return True
    is_cv = norm in {'cv', 'cv_summary', 'bullet', 'cv_bullet', 'profile'}
    is_letter = norm in {'letter', 'cover_letter', 'email'}
    if stage == 'cv':
        return not is_letter
    if stage in ('letter', 'motivation'):
        return not is_cv
    return True


def _voice(inp: PreparationInput, stage: str | None = None) -> dict:
    settings = inp.profile.get('application_personalization')
    voice = {}
    if isinstance(settings, dict):
        notes = settings.get('voice_notes')
        if isinstance(notes, str) and notes.strip():
            voice['notes'] = notes[:1500]
        avoid = settings.get('wording_to_avoid')
        if isinstance(avoid, (str, list)) and avoid:
            voice['wording_to_avoid'] = avoid
        examples = settings.get('style_exemplars')
        if isinstance(examples, list):
            matched = [
                {'kind': item.get('kind'), 'text': item['text']}
                for item in examples
                if isinstance(item, dict) and item.get('language') == inp.language
                and _exemplar_matches_stage(item.get('kind'), stage)
                and isinstance(item.get('text'), str) and item['text'].strip()
            ][:3]
            if matched:
                voice['exemplars'] = matched
    instructions = inp.profile.get('custom_instructions')
    if isinstance(instructions, str) and instructions.strip():
        voice['custom_instructions'] = instructions.strip()[:MAX_CUSTOM_INSTRUCTIONS]
    return voice


_LETTER_RULE_STAGES = frozenset({'letter', 'review', 'revise', 'revise_multi', 'motivation'})


def _direction(inp: PreparationInput) -> dict[str, str]:
    direction = inp.profile.get('job_direction')
    if not isinstance(direction, dict):
        return {}
    return {'name': str(direction.get('name') or ''), 'instructions': str(direction.get('letter_instructions') or '')}


def _topics(inp: PreparationInput) -> list[dict[str, str]]:
    return [{key: str(topic.get(key) or '') for key in ('id', 'name', 'instructions')}
            for topic in inp.profile.get('requested_topics') or []]


def _extra_rules(name: str, prompts_dir: Path | None) -> str:
    path = _resolve_prompts_dir(prompts_dir) / f'{name}.txt'
    return (path if path.exists() else PROMPTS / f'{name}.txt').read_text(encoding='utf-8').rstrip()


_MAX_TARGETS = 25


def posting_targets(inp: PreparationInput) -> dict:
    raw = inp.targets if isinstance(inp.targets, dict) else {}
    duties = [' '.join(str(item.get('text') if isinstance(item, dict) else item).split())
              for item in raw.get('duties') or []]
    requirements = []
    for item in raw.get('requirements') or []:
        if isinstance(item, dict) and str(item.get('text') or '').strip():
            requirements.append({
                'text': ' '.join(str(item['text']).split()),
                'need': 'nice' if item.get('need') == 'nice' else 'must',
                'kind': str(item.get('kind') or 'other'),
            })
    duties = [text for text in duties if text][:_MAX_TARGETS]
    if not duties and not requirements:
        return {'source': 'none: derive the core duties and requirements from JOB yourself'}
    return {'source': 'matcher', 'duties': duties, 'requirements': requirements[:_MAX_TARGETS]}


def _prompt(stage: str, inp: PreparationInput, evidence: dict, **blocks) -> str:
    language = {'en': 'English', 'de': 'German'}[inp.language]
    job = {key: inp.job.get(key) or '' for key in ('title', 'company_name', 'location', 'description')}
    job['description'] = str(job['description'])[:keywords.MAX_DESCRIPTION]
    company_profile = str(inp.job.get('company_profile') or '').strip()
    if company_profile:
        job['company_profile'] = company_profile[:600]
    company_research = str(inp.job.get('company_research') or '').strip()
    if company_research and stage in ('letter', 'review', 'revise', 'revise_multi', 'motivation'):
        job['company_research'] = company_research[:2400]
    direction = _direction(inp) if stage in _LETTER_RULE_STAGES else {}
    cv_direction = {'name': _direction(inp)['name']} if stage == 'cv' and _direction(inp) else {}
    topics = _topics(inp) if stage in _LETTER_RULE_STAGES else []
    return '\n\n'.join([
        _instructions(stage, inp.prompts_dir),
        *([_extra_rules('direction', inp.prompts_dir), 'DIRECTION\n' + _json(direction)] if direction else []),
        *([_extra_rules('direction_cv', inp.prompts_dir), 'DIRECTION\n' + _json(cv_direction)] if cv_direction else []),
        *([_extra_rules('topic', inp.prompts_dir), 'LETTER TOPICS\n' + _json(topics)] if topics else []),
        f'Target language: {language} ({inp.language})',
        'VOICE (tone only, never facts)\n```json\n' + _json(_voice(inp, stage)) + '\n```',
        'EVIDENCE\n' + _json(evidence),
        'JOB\n' + _json(job),
        *(f'{name.replace("_", " ").upper()}\n{_json(value)}' for name, value in blocks.items()),
    ])


def _check_cancelled(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise GenerationError('cancelled')


def _backoff(seconds: float, cancelled: Callable[[], bool]) -> None:
    remaining = seconds * random.uniform(0.8, 1.2)
    while remaining > 0:
        _check_cancelled(cancelled)
        interval = min(remaining, 0.5)
        SLEEP(interval)
        remaining -= interval


def _all_required(schema):
    if isinstance(schema, dict):
        for value in schema.values():
            _all_required(value)
        properties = schema.get('properties')
        if isinstance(properties, dict):
            schema['required'] = list(properties)
            for value in properties.values():
                if isinstance(value, dict):
                    value.pop('default', None)
    elif isinstance(schema, list):
        for value in schema:
            _all_required(value)
    return schema


def _generate(
    generate: Generate, prompt: str, response: type[_Response], accept: Callable,
    stats: dict, cancelled: Callable[[], bool],
    *,
    return_best: bool = False,
):
    schema = _all_required(response.model_json_schema())
    retry_prompt = prompt
    feedback: list[str] = []
    failures: list[dict] = []
    best_candidate = None
    best_issues: tuple[_ProseIssue, ...] = ()
    for attempt in range(1, 4):
        _check_cancelled(cancelled)
        stats['attempts'] = attempt
        try:
            output = generate(retry_prompt, schema)
            _check_cancelled(cancelled)
            return accept(output)
        except ValidationError as error:
            reason_codes = ('schema_invalid',)
            error_code = 'invalid_response'
            details = []
            for err in error.errors()[:2]:
                loc = '.'.join(str(part) for part in err.get('loc', ()))
                inp_val = err.get('input')
                snippet = f' (got {inp_val!r})' if isinstance(inp_val, str) and len(inp_val) <= 60 else ''
                details.append(f'{loc}: {err.get("msg", "invalid")}{snippet}')
            suffix = f' Issues: {"; ".join(details)}.' if details else ''
            message = f'Return a complete object matching the schema, with valid plain text and source ids.{suffix}'
            failure = GenerationError('invalid_response', message, retryable=True, reasons=reason_codes)
        except _InvalidResponse as error:
            reason_codes = error.codes
            error_code = 'invalid_response'
            message = str(error)
            failure = GenerationError('invalid_response', message, retryable=True, reasons=reason_codes)
            if error.candidate is not None and (best_candidate is None or len(error.issues) < len(best_issues)):
                best_candidate = error.candidate
                best_issues = error.issues
        except GenerationError as error:
            if not error.retryable:
                failures.append({'attempt': attempt, 'code': error.code, 'reasons': [error.code]})
                stats['attempt_failures'] = failures
                raise
            reason_codes = (error.code,)
            error_code = error.code
            failure = error
            message = ('Return a complete JSON object matching the schema.'
                       if error.code == 'invalid_json' else '')
        failures.append({'attempt': attempt, 'code': error_code, 'reasons': list(reason_codes)})
        stats['attempt_failures'] = failures
        if attempt == 3:
            if return_best and best_candidate is not None:
                stats['fallback_reasons'] = sorted({issue.code for issue in best_issues})
                return _Fallback(best_candidate, best_issues)
            raise failure from None
        if message and message not in feedback:
            feedback.append(message)
            retry_prompt = (
                prompt + '\n\nYour previous answer was rejected: resolve these validation issues.\n- '
                + '\n- '.join(feedback)
            )
        _backoff((5, 20)[attempt - 1], cancelled)


_INVISIBLE_FORMAT_RE = re.compile(r'[\u00ad\u200b\u200c\u200d\u2060\ufeff]')


def _plain(text: str, limit: int = MAX_UNIT_TEXT) -> str:
    text = _INVISIBLE_FORMAT_RE.sub('', text)
    text = ' '.join(text.split())
    if not text or len(text) > limit:
        raise _InvalidResponse(f'Each rewritten text must contain 1 to {limit} characters.', code='unit_text_length')
    return text


def _ai(unit_id: str, text: _Text, *, role: UnitRole = '', hidden: bool = False, lead_in: str = '') -> Unit:
    return Unit(
        id=unit_id, text=_plain(text.text), origin='ai', role=role, hidden=hidden,
        lead_in=' '.join(lead_in.split()),
        sources=text.sources if isinstance(text, _SourcedText) else [],
    )


def _finding(
    kind: DocumentKind, code: FindingCode, message: str, *, severity: FindingSeverity = 'info',
    unit_id: str | None = None, suggestion: str = '', claim: str = '', replacement: str = '',
) -> Finding:
    return Finding(id='f-draft', document=kind, unit_id=unit_id, code=code, severity=severity,
                   message=message[:500], suggestion=suggestion[:500], claim=claim[:500],
                   replacement=replacement)


def _issues_to_findings(kind: DocumentKind, issues: tuple[_ProseIssue, ...] | list[_ProseIssue]) -> list[Finding]:
    return [
        _finding(kind, issue.finding_code, issue.finding_message, severity=issue.severity, unit_id=issue.unit_id)
        for issue in issues
    ]


_HEADLINE_SEPARATORS = (' | ', ' · ', ' • ', ' – ', ' — ', ' / ')
_MIN_PROFILE_SENTENCES = 3
_MAX_PROFILE_SENTENCES = 4
_MIN_PROFILE_WORDS = 35


def _headline_separator(text: str) -> str | None:
    for separator in _HEADLINE_SEPARATORS:
        parts = [part for part in text.split(separator) if part.strip()]
        if 2 <= len(parts) <= 5 and len(parts) == text.count(separator) + 1:
            return separator
    return None


def _headline_limit(base_text: str) -> int:
    return max(70, len(base_text.strip()) + 10)


def _has_base_headline(base: CvDocument) -> bool:
    return not base.headline.hidden and bool(base.headline.text.strip())


def cv_format(base: CvDocument) -> dict:
    headline_format = None
    if _has_base_headline(base):
        headline = base.headline.text.strip()
        separator = _headline_separator(headline)
        headline_format = {
            'base_text': headline, 'max_chars': _headline_limit(headline),
            **({'separator': separator, 'segments': len(headline.split(separator))} if separator else {}),
        }
    profile = next((s for s in base.sections if s.kind == 'profile'), None)
    units = [unit for unit in (profile.units if profile else []) if not unit.hidden and unit.text.strip()]
    text = ' '.join(unit.text.strip() for unit in units)
    base_words = len(text.split()) if text else 0
    count = len(editorial.sentences(text)) if text else 0
    sentences = max(_MIN_PROFILE_SENTENCES, min(_MAX_PROFILE_SENTENCES, count))
    return {
        'headline': headline_format,
        'profile': {
            'paragraphs': max(1, len(units)),
            'sentences': sentences,
            'words': {
                'min': 17 * sentences,
                'max': max(25 * sentences, min(base_words, 28 * sentences)),
            },
        },
    }


def _standalone_evidence(base: CvDocument, evidence: dict[str, str]) -> list[dict]:
    items = []
    for section in base.sections:
        if section.kind == 'profile':
            continue
        visible = (unit for unit in section.units if not unit.hidden and unit_full_text(unit))
        for index, _ in enumerate(visible, 1):
            source = f'cv:{section.id}:u{index}'
            if source in evidence:
                items.append({'section_id': section.id, 'section_title': section.title,
                              'kind': section.kind, 'source': source, 'text': evidence[source]})
    return items


def _is_education_entry(section: Section, entry: Entry) -> bool:
    return section.kind == 'education' or entry.kind == 'study'


def _education_unit_ids(doc: CvDocument) -> set[str]:
    ids: set[str] = set()
    for section in doc.sections:
        if section.kind == 'education':
            ids.update(unit.id for unit in section.units)
        for entry in section.entries:
            if _is_education_entry(section, entry):
                ids.update(unit.id for unit in (*entry.intro, *entry.units))
    return ids


def _fixed_education_entries(base: CvDocument, evidence: dict[str, str]) -> list[dict]:
    items: list[dict] = []
    for section in base.sections:
        for entry in section.entries:
            if not _is_education_entry(section, entry):
                continue
            prefix = f'cv:{entry.id}:'
            intros = sorted(
                source for source in evidence
                if re.fullmatch(rf'{re.escape(prefix)}i\d+', source)
            )
            bullets = [source for source, _ in entry_bullets(entry) if source in evidence]
            items.append({
                'entry_id': entry.id,
                **entry.locked.model_dump(),
                'intro_sources': intros,
                'bullet_sources': bullets,
            })
    return items


def _is_reorderable_project_section(section) -> bool:
    if section.kind != 'list':
        return False
    visible = [u for u in section.units if not u.hidden and unit_full_text(u)]
    if len(visible) < 2:
        return False
    title = section.title.casefold()
    return 'projekt' in title or 'project' in title


def _cv_contract(base: CvDocument, evidence: dict[str, str] | None = None) -> tuple[list[dict], type[_CvSlots], dict[str, dict[str, tuple[str, Unit]]]]:
    if evidence is None:
        evidence = build_evidence(base)
    profile_sources = {'cv:headline', 'profile:education', 'profile:certifications', 'profile:experience_years'}
    profile_sources.update(source for source in evidence if source.startswith(('skill:', 'evidence:')))
    standalone_items = _standalone_evidence(base, evidence)
    for item in standalone_items:
        if item['kind'] == 'skills':
            profile_sources.add(item['source'])
    general_sources = profile_sources.intersection(evidence)
    entry_profile_scopes: list[set[str]] = []
    standalone_profile_scopes = [
        general_sources | {item['source']}
        for item in standalone_items
        if item['kind'] != 'skills'
    ]
    bullet_support = sorted(source for source in evidence if source.startswith(('skill:', 'evidence:'))
                            or source == 'profile:certifications')
    entries_prompt: list[dict] = []
    entry_fields: dict[str, tuple] = {}
    slot_map: dict[str, dict[str, tuple[str, Unit]]] = {}
    entry_index = 0
    for section in base.sections:
        for entry in section.entries:
            intro = editorial.study_project_intro(entry)
            bank = [(source, unit) for source, unit in entry_bullets(entry) if unit is not intro]
            prefix = f'cv:{entry.id}:'
            intros = {source: fact for source, fact in evidence.items() if re.fullmatch(
                rf'{re.escape(prefix)}i\d+', source,
            )}
            entry_sources = set(intros) | {source for source, _ in bank}
            if entry_sources:
                entry_profile_scopes.append(general_sources | entry_sources)
            if _is_education_entry(section, entry):
                continue
            entries_prompt.append({
                'entry_id': entry.id,
                'kind': entry.kind,
                **entry.locked.model_dump(),
                'intro_sources': intros,
                'bullets': [],
            })
            if not bank:
                continue
            entry_index += 1
            prompt_bullets = []
            bullet_fields: dict[str, tuple] = {}
            entry_slots: dict[str, tuple[str, Unit]] = {}
            support = tuple(sorted(intros)) + tuple(bullet_support)
            own_sources = tuple(source for source, _ in bank)
            for bullet_index, (source, unit) in enumerate(bank, 1):
                entry_slots[unit.id] = (source, unit)
                item = {'bullet_id': unit.id, 'source': source, 'text': unit.text}
                if unit.lead_in.strip():
                    item['lead_in'] = unit.lead_in.strip()
                prompt_bullets.append(item)
                rewrite_fields: dict = {'source': (Literal[source], ...)}
                bullet_extra = tuple(other for other in own_sources if other != source) + support
                if bullet_extra:
                    rewrite_fields['support'] = (list[Literal[bullet_extra]], Field(default_factory=list))
                rewrite_model = create_model(
                    f'CvRewrite{entry_index}Bullet{bullet_index}', __base__=_RewriteBullet, **rewrite_fields,
                )
                bullet_fields[f'b{bullet_index}'] = (
                    Union[rewrite_model, _KeepBullet, _DropBullet], Field(alias=unit.id),
                )
            ids = tuple(unit.id for _, unit in bank)
            bullets_model = create_model(f'CvBullets{entry_index}', __base__=_Response, **bullet_fields)
            added_model = create_model(
                f'CvAdded{entry_index}', __base__=_AddedBullet,
                sources=(list[Literal[own_sources + support]], Field(min_length=1)),
                after=(Literal[ids + ('start',)] | None, None),
            )
            entry_model = create_model(
                f'CvEntry{entry_index}', __base__=_Response,
                order=(list[Literal[ids]], ...),
                bullets=(bullets_model, ...),
                added=(list[added_model], Field(default_factory=list)),
            )
            entry_fields[f'e{entry_index}'] = (entry_model, Field(alias=entry.id))
            slot_map[entry.id] = entry_slots
            entries_prompt[-1]['bullets'] = prompt_bullets
    entries_model = create_model('CvEntries', __base__=_Response, **entry_fields)
    profile_scopes = [
        *entry_profile_scopes,
        *standalone_profile_scopes,
        *([general_sources] if general_sources else []),
    ]
    if not profile_scopes:
        profile_scopes.append(set(evidence) or {'cv:headline'})
    sentence = Union[tuple(
        create_model(
            f'CvProfileSentence{index}', __base__=_Response,
            sources=(list[Literal[tuple(sorted(sources))]], Field(min_length=1)),
            text=(str, ...),
        )
        for index, sources in enumerate(profile_scopes, 1)
    )]
    shape = cv_format(base)
    profile = create_model(
        'CvProfile', __base__=_Response,
        first=(sentence, ...), second=(sentence | None, ...), third=(sentence | None, ...), fourth=(sentence | None, ...),
    )
    headline_field: dict = {}
    if shape['headline'] is not None:
        if 'separator' in shape['headline']:
            segments = shape['headline']['segments']
            headline_field['headline'] = (create_model(
                'CvHeadlineSegments', __base__=_Response,
                segments=(list[str], Field(min_length=segments, max_length=segments)), sources=(list[str], ...),
            ), ...)
        else:
            headline_field['headline'] = (_SourcedText, ...)
    else:
        headline_field['target_job_title'] = (str, Field(default='', max_length=120))
    project_field: dict = {}
    if any(_is_reorderable_project_section(s) for s in base.sections):
        project_field['project_sections'] = (list[_SectionOrder], Field(default_factory=list))
    response = create_model(
        'CvDraft', __base__=_CvSlots, entries=(entries_model, ...), profile=(profile, ...),
        **headline_field, **project_field,
    )
    return entries_prompt, response, slot_map


def _bullet_coverage(base: Entry, entry: Entry) -> tuple[dict[str, Unit], list[Unit]]:
    caption = editorial.study_project_intro(base)
    promoted = caption is not None and any(unit.id == caption.id and not unit.hidden for unit in entry.intro)
    base_bullets = {source: unit for source, unit in entry_bullets(base) if not (promoted and unit is caption)}
    missing = base_bullets.copy()
    kept = []
    for unit in entry.units:
        if unit.hidden or not unit_full_text(unit):
            kept.append(unit)
            for source in unit.sources if unit.hidden else ():
                missing.pop(source, None)
            continue
        if not unit.sources:
            continue
        primary = next((source for source in unit.sources if source in base_bullets), None)
        if primary is not None and base_bullets[primary].lead_in.strip() and not unit.lead_in.strip():
            continue
        kept.append(unit)
        for source in unit.sources:
            missing.pop(source, None)
    return missing, kept


def _check_cv_coverage(doc: CvDocument, base: CvDocument, *, restore: bool = False) -> list[_ProseIssue]:
    originals = {entry.id: entry for section in base.sections for entry in section.entries}
    issues = []
    for section in doc.sections:
        for entry in section.entries:
            if _is_education_entry(section, entry):
                continue
            missing, kept = _bullet_coverage(originals[entry.id], entry)
            if restore and (missing or len(kept) != len(entry.units)):
                entry.units = kept + [
                    unit.model_copy(update={'origin': 'source', 'sources': [source]})
                    for source, unit in missing.items()
                ]
            if missing:
                issues.append(_ProseIssue(
                    'cv_missing_base_bullet',
                    f'Entry {entry.id}: keep, rewrite or drop each of these base bullets, keeping any project '
                    f'lead-in: {", ".join(missing)}.',
                    'review_coverage',
                    'Restored base bullets whose rewrites lacked a distinct citation or project lead-in.',
                    unit_id=next(iter(missing.values())).id,
                ))
            elif not restore and len(kept) != len(entry.units):
                issues.append(_ProseIssue(
                    'cv_unmatched_bullet',
                    f'Entry {entry.id}: cite at least one source for every bullet and keep project lead-ins.',
                    'review_coverage',
                    'Removed bullets without a citation or without their project lead-in.',
                ))
    return issues


def _forbids_cv_semicolons(profile: dict | None) -> bool:
    if not isinstance(profile, dict):
        return False
    settings = profile.get('application_personalization') if isinstance(profile.get('application_personalization'), dict) else {}
    parts = [
        str(profile.get('custom_instructions') or ''),
        str(settings.get('wording_to_avoid') or ''),
        str(settings.get('voice_notes') or ''),
    ]
    blob = '\n'.join(parts)
    return bool(re.search(r'\b(?:no\s+semicolons?|semicolons?|keine\s+semikol(?:a|ons?)|semikolon)\b', blob, re.I))


def _target_job_headline(title: str) -> str:
    return editorial.clean_job_title_for_prose(title, max_length=MAX_UNIT_TEXT)


def _skill_evidence_sources(evidence: dict[str, str]) -> set[str]:
    return {
        key for key in evidence
        if key.startswith(('cv:', 'skill:', 'evidence:')) or key == 'profile:certifications'
    }


def _skills_prompt_payload(base: CvDocument, evidence: dict[str, str]) -> list[dict]:
    sections = []
    for section in base.sections:
        if section.kind != 'skills':
            continue
        units = []
        u_idx = 0
        for unit in section.units:
            if unit.hidden:
                continue
            data = unit.model_dump()
            if unit_full_text(unit):
                u_idx += 1
                source = f'cv:{section.id}:u{u_idx}'
                if source in evidence:
                    data['source'] = source
            units.append(data)
        sections.append({
            'section_id': section.id,
            'title': section.title,
            'layout': section.layout,
            'units': units,
        })
    return sections


def _join_sentences(texts: Iterable[str]) -> str:
    parts = [text.strip() for text in texts if text.strip()]
    return ' '.join(part if part.endswith(('.', '!', '?', ':')) else f'{part}.' for part in parts)


def _cv_from_slots(
    output: dict, response: type[_CvSlots], slot_map: dict[str, dict[str, tuple[str, Unit]]],
    base: CvDocument, *, forbid_semicolons: bool = False, target_title: str = '',
    evidence: dict[str, str] | None = None,
) -> tuple[CvDocument, list[Finding]]:
    reply = response.model_validate(output).model_dump(by_alias=True)
    findings: list[Finding] = []
    issues: list[_ProseIssue] = []

    def unknown(message: str) -> None:
        issues.append(_ProseIssue('cv_unknown_id', message, 'review_format', message))

    shape = cv_format(base)
    headline: _SourcedText | None = None
    if shape['headline'] is not None:
        raw_headline = reply['headline']
        if 'segments' in raw_headline:
            separator = shape['headline']['separator']
            raw_headline = {'text': separator.join(' '.join(part.split()) for part in raw_headline['segments']),
                            'sources': raw_headline['sources']}
        headline = _SourcedText.model_validate(raw_headline)
        if not headline.sources:
            issues.append(_ProseIssue(
                'cv_missing_sources',
                'Headline is missing evidence ids; cite the evidence supporting the headline.',
                'review_grounding',
                'The rewritten CV headline lacked evidence source citations.',
                unit_id=base.headline.id,
            ))

    skill_sections = {s.id for s in base.sections if s.kind == 'skills'}
    skills: dict[str, _Skills] = {}
    parsed_skills = [_Skills.model_validate(section) for section in reply['skills']]
    for proposed in parsed_skills:
        if proposed.section_id not in skill_sections:
            unknown('The CV response referred to an unknown skills section.')
        elif proposed.section_id in skills:
            raise _InvalidResponse(
                f'Skills section {proposed.section_id} appeared more than once; return each skills section at most once.',
                code='cv_duplicate_skill_section',
            )
        else:
            skills[proposed.section_id] = proposed

    project_section_ids = {s.id for s in base.sections if _is_reorderable_project_section(s)}
    project_orders: dict[str, _SectionOrder] = {}
    for proposed in (_SectionOrder.model_validate(section) for section in reply.get('project_sections') or []):
        if proposed.section_id not in project_section_ids:
            unknown('The CV response referred to an unknown project section.')
        elif proposed.section_id in project_orders:
            raise _InvalidResponse(
                f'Project section {proposed.section_id} appeared more than once; return each project section at most once.',
                code='cv_duplicate_project_section',
            )
        else:
            project_orders[proposed.section_id] = proposed

    doc = _new_cv(base)
    used_ids = {unit.id for unit in walk_units(doc)}

    def new_id(stem: str) -> str:
        candidate = stem
        suffix = 1
        while candidate in used_ids:
            suffix += 1
            candidate = f'{stem}-{suffix}'
        used_ids.add(candidate)
        return candidate

    if headline is not None:
        original_headline = doc.headline
        doc.headline = _ai(original_headline.id, headline, hidden=original_headline.hidden,
                           lead_in=original_headline.lead_in)
        if doc.headline.text == original_headline.text:
            doc.headline.origin = 'source'
        else:
            doc.headline.original_text = original_headline.text
    elif not doc.headline.hidden and not doc.headline.text.strip():
        ai_title = str(reply.get('target_job_title') or '').strip()
        clean_title = _target_job_headline(ai_title or target_title)
        if clean_title:
            doc.headline = Unit(
                id=doc.headline.id, text=clean_title, origin='source',
                sources=['job'], hidden=False, lead_in='',
            )
    profile = next((s for s in doc.sections if s.kind == 'profile'), None)
    if profile is not None:
        written = [_SourcedText.model_validate(sentence) for sentence in reply['profile'].values() if sentence is not None]
        paragraphs = min(shape['profile']['paragraphs'], len(written)) or 1
        size = -(-len(written) // paragraphs)
        groups = [written[start:start + size] for start in range(0, len(written), size)]
        profile.units = [
            *(_ai(new_id(f'u-ai-profile-{idx}'), _SourcedText(
                text=_join_sentences(item.text for item in group),
                sources=list(dict.fromkeys(source for item in group for source in item.sources)),
            )) for idx, group in enumerate(groups, 1)),
            *(unit for unit in profile.units if unit.hidden),
        ]

    entries_reply = reply['entries']
    for section in doc.sections:
        for entry in section.entries:
            if entry.id in slot_map:
                entry_slots = slot_map[entry.id]
                entry_reply = entries_reply[entry.id]
                bullet_choices = entry_reply['bullets']
                ordered_ids = list(dict.fromkeys(
                    [bid for bid in entry_reply['order'] if bid in entry_slots] + list(entry_slots),
                ))
                built_units: list[Unit] = []
                dropped: list[Unit] = []
                for bullet_id in ordered_ids:
                    base_source, base_unit = entry_slots[bullet_id]
                    choice = bullet_choices[bullet_id]
                    if choice.get('drop'):
                        dropped.append(base_unit.model_copy(update={
                            'origin': 'source', 'sources': [base_source], 'hidden': True,
                        }))
                        findings.append(_finding(
                            'cv', 'review_coverage',
                            'This bullet was left out as less relevant for this posting.',
                            unit_id=base_unit.id,
                            suggestion='Show hidden units and restore it if you want to keep it.',
                        ))
                        continue
                    if 'text' not in choice:
                        built_units.append(base_unit.model_copy(update={
                            'origin': 'source',
                            'sources': [base_source],
                        }))
                        continue
                    text = _plain(choice['text'])
                    lead_in = base_unit.lead_in
                    if lead_in and text.casefold().startswith(lead_in.casefold()):
                        text = text[len(lead_in):].lstrip(' -–—') or text
                    changed = text != base_unit.text
                    built_units.append(Unit(
                        id=base_unit.id, text=text, lead_in=lead_in,
                        origin='ai' if changed else 'source',
                        original_text=base_unit.text if changed else None,
                        role=base_unit.role, hidden=False,
                        sources=list(dict.fromkeys([choice['source'], *(choice.get('support') or [])]))
                        if changed else [base_source],
                    ))
                for added in entry_reply.get('added') or []:
                    text = _plain(added['text'])
                    if not text:
                        continue
                    unit = Unit(id=new_id(('u-' + re.sub(r'[^a-z0-9-]+', '-', entry.id.lower()))[:50] + '-new'), text=text, origin='ai',
                                sources=list(dict.fromkeys(added['sources'])))
                    after = added.get('after')
                    if after == 'start':
                        position = 0
                    else:
                        position = next((index + 1 for index, built in enumerate(built_units)
                                         if built.id == after), len(built_units))
                    built_units.insert(position, unit)
                if not built_units and dropped:
                    restored = dropped.pop(0).model_copy(update={'hidden': False})
                    built_units.append(restored)
                    findings = [
                        f for f in findings
                        if not (f.unit_id == restored.id and f.message == 'This bullet was left out as less relevant for this posting.')
                    ]
                entry.units = [
                    *built_units,
                    *dropped,
                    *(unit for unit in entry.units if unit.hidden),
                ]
        if section.id in skills:
            proposed = skills[section.id]
            by_id = {unit.id: unit for unit in section.units}
            order = dict.fromkeys(proposed.unit_ids + list(by_id))
            for _ in dict.fromkeys(key for key in proposed.unit_ids if key not in by_id):
                unknown('The CV response referred to an unknown skill unit.')
            allowed_skill_sources = _skill_evidence_sources(
                evidence if evidence is not None else build_evidence(base),
            )
            updated_by_id: dict[str, Unit] = {}
            for update in proposed.updates:
                if update.unit_id in updated_by_id:
                    raise _InvalidResponse(
                        f'Skill unit {update.unit_id} appeared more than once in updates.',
                        code='cv_duplicate_skill_update',
                    )
                base_unit = by_id.get(update.unit_id)
                if base_unit is None or base_unit.hidden:
                    raise _InvalidResponse(
                        f'Skill update referred to an unknown or hidden unit {update.unit_id}.',
                        code='cv_unknown_skill_unit',
                    )
                bad_sources = [src for src in update.sources if src not in allowed_skill_sources]
                if bad_sources:
                    raise _InvalidResponse(
                        f'Skill update for {update.unit_id} cited unsupported source(s): {", ".join(bad_sources)}.',
                        code='cv_invalid_skill_source',
                    )
                text = _plain(update.text)
                lead_in = base_unit.lead_in
                if lead_in and text.casefold().startswith(lead_in.casefold()):
                    text = text[len(lead_in):].lstrip(' :·•-–—') or text
                changed = text != base_unit.text
                updated_by_id[update.unit_id] = (
                    Unit(
                        id=base_unit.id, text=text, lead_in=lead_in, origin='ai',
                        original_text=base_unit.text, role=base_unit.role, hidden=False,
                        sources=list(dict.fromkeys(update.sources)),
                    )
                    if changed else base_unit
                )
            if len(proposed.added) > _MAX_ADDED_SKILLS:
                raise _InvalidResponse(
                    f'Skills section {section.id} added {len(proposed.added)} skills; add at most {_MAX_ADDED_SKILLS}.',
                    code='cv_too_many_added_skills',
                )
            ordered_units = [updated_by_id.get(key, by_id[key]) for key in order if key in by_id]
            existing_texts = {
                unit_full_text(u).casefold()
                for u in ordered_units if not u.hidden and unit_full_text(u)
            }
            added_units: list[Unit] = []
            for added in proposed.added:
                bad_sources = [src for src in added.sources if src not in allowed_skill_sources]
                if bad_sources:
                    raise _InvalidResponse(
                        f'Added skill in {section.id} cited unsupported source(s): {", ".join(bad_sources)}.',
                        code='cv_invalid_skill_source',
                    )
                limit = 80 if section.layout == 'inline' else MAX_UNIT_TEXT
                text = _plain(added.text, limit)
                if text.casefold() in existing_texts:
                    continue
                existing_texts.add(text.casefold())
                added_units.append(Unit(
                    id=new_id(('u-' + re.sub(r'[^a-z0-9-]+', '-', section.id.lower()))[:50] + '-new'),
                    text=text, origin='ai', sources=list(dict.fromkeys(added.sources)),
                ))
            if added_units:
                visible_units = [u for u in ordered_units if not u.hidden]
                hidden_units = [u for u in ordered_units if u.hidden]
                section.units = [*visible_units, *added_units, *hidden_units]
            else:
                section.units = ordered_units
        if section.id in project_orders:
            proposed = project_orders[section.id]
            by_id = {unit.id: unit for unit in section.units}
            order = dict.fromkeys(proposed.unit_ids + list(by_id))
            for _ in dict.fromkeys(key for key in proposed.unit_ids if key not in by_id):
                unknown('The CV response referred to an unknown project unit.')
            section.units = [by_id[key] for key in order if key in by_id]
    issues.extend(_check_cv_coverage(doc, base))
    doc = CvDocument.model_validate(doc.model_dump())
    findings.extend(_gap_findings(reply['gaps'], doc))
    issues.extend(issue for issue in _cv_prose_issues(doc, forbid_semicolons=forbid_semicolons)
                  if issue.code in _BLOCKING_PROSE_CODES)
    if issues:
        codes = tuple(dict.fromkeys(issue.code for issue in issues))
        message = ' '.join(dict.fromkeys(issue.retry_message for issue in issues))
        raise _InvalidResponse(
            message, code=codes[0], codes=codes, candidate=(doc, findings), issues=tuple(issues),
        )
    return doc, findings


def _visible_text(doc: Document) -> str:
    return '\n'.join(unit_full_text(unit) for unit in walk_units(doc) if not unit.hidden).casefold()


def _gap_findings(gaps: list[dict], doc: CvDocument) -> list[Finding]:
    text = _visible_text(doc)
    findings, seen = [], set()
    for gap in gaps:
        term = ' '.join(str(gap.get('term') or '').split())[:120]
        if not term or term.casefold() in seen or keywords.term_pattern(term).search(text):
            continue
        seen.add(term.casefold())
        if gap.get('need') == 'context':
            message = (f'The posting mentions “{term}” in its role or company context, '
                       'but your CV and profile show no evidence of it. '
                       'It is not listed as an explicit applicant requirement.')
        else:
            need = 'a must-have' if gap.get('need') == 'must' else 'a nice-to-have'
            message = f'The posting lists “{term}” as {need}, but your CV and profile show no evidence of it.'
        findings.append(_finding(
            'cv', 'review_coverage',
            message,
            suggestion='Add it only if it is true: mention it in a bullet, and add it to your profile '
                       'so future applications can use it.',
        ))
    return findings


def _untailored_high_relevance_bullets(
    output: dict,
    doc: CvDocument,
    slot_map: dict[str, dict[str, tuple[str, Unit]]],
) -> list[str] | None:
    if not slot_map:
        return None
    for section in doc.sections:
        for entry in section.entries:
            if entry.id not in slot_map:
                continue
            if any(not unit.hidden and unit.origin == 'ai' for unit in entry.units):
                return None
    entries_reply = output.get('entries') if isinstance(output, dict) else None
    if not isinstance(entries_reply, dict):
        return None
    high_kept: list[str] = []
    for entry_id, entry_slots in slot_map.items():
        entry_reply = entries_reply.get(entry_id)
        if not isinstance(entry_reply, dict):
            continue
        bullets_reply = entry_reply.get('bullets')
        if not isinstance(bullets_reply, dict):
            continue
        for bullet_id in entry_slots:
            choice = bullets_reply.get(bullet_id)
            if isinstance(choice, dict) and choice.get('relevance') == 'high' and not choice.get('drop'):
                high_kept.append(bullet_id)
    return high_kept or None


def _bullet_tailoring_stats(
    doc: CvDocument,
    slot_map: dict[str, dict[str, tuple[str, Unit]]],
) -> dict[str, int]:
    tailored = kept = added = dropped = 0
    for section in doc.sections:
        for entry in section.entries:
            if entry.id not in slot_map:
                continue
            base_ids = slot_map[entry.id]
            for unit in entry.units:
                if unit.id in base_ids:
                    if unit.hidden:
                        dropped += 1
                    elif unit.origin == 'ai':
                        tailored += 1
                    else:
                        kept += 1
                elif not unit.hidden and unit.origin == 'ai':
                    added += 1
    return {'tailored': tailored, 'kept': kept, 'added': added, 'dropped': dropped}


def keyword_coverage(output: dict, doc: CvDocument) -> dict:
    used = [str(term) for term in output.get('keywords') or [] if str(term).strip()]
    for entry in (output.get('entries') or {}).values():
        for choice in [*(entry.get('bullets') or {}).values(), *(entry.get('added') or [])]:
            used.extend(str(term) for term in choice.get('keywords') or [] if str(term).strip())
    terms = {}
    for raw in used:
        term = ' '.join(raw.split())
        if len(term) <= keywords.MAX_TERM_CHARS:
            terms.setdefault(term.casefold(), term)
        if len(terms) >= keywords.MAX_KEYWORDS:
            break
    present = keywords.visible_terms(doc, list(terms.values()))
    return {'used': present, 'claimed_missing': [term for term in terms.values() if term not in present]}


def _keyword_findings(plan: list[dict], doc: CvDocument, *, before: CvDocument | None = None,
                      unit_id: str | None = None) -> list[Finding]:
    if before is not None:
        original = keywords.visible_terms(before, [item['term'] for item in plan])
        plan = [item for item in plan if item['term'] in original]
    present = keywords.visible_terms(doc, [item['term'] for item in plan])
    return [
        _finding('cv', 'review_coverage',
                 f'The posting uses “{item["term"]}”. This wording is missing from the visible CV.',
                 unit_id=unit_id,
                 suggestion=f'Check {item["source"]} and use the term in context if it accurately describes your work.')
        for item in plan if item['term'] not in present and item['priority'] != 'mention'
    ]


def _new_cv(base: CvDocument) -> CvDocument:
    doc = base.model_copy(deep=True)
    doc.page = 'a4'
    doc.photo = True
    for section in doc.sections:
        for entry in section.entries:
            caption = editorial.study_project_intro(entry)
            if caption is not None:
                caption.sources = [source for source, unit in entry_bullets(entry) if unit is caption]
            editorial.normalize_internship(entry, doc.language)
            editorial.normalize_study_entry(entry)
    return doc


def _supported_competency(unit: Unit, evidence: dict[str, str], posting: str) -> bool:
    return (bool(unit.sources) and all(key in evidence for key in unit.sources)
            and editorial.supports_competency(unit.text, (evidence[key] for key in unit.sources), posting))


def _cv_prose_issues(doc: CvDocument, *, forbid_semicolons: bool = False) -> list[_ProseIssue]:
    issues: list[_ProseIssue] = []
    if not doc.headline.hidden and doc.headline.origin == 'ai':
        limit = _headline_limit(doc.headline.original_text or '')
        if len(doc.headline.text) > limit:
            issues.append(_ProseIssue(
                'cv_headline_too_long',
                f'CV headline is {len(doc.headline.text)} characters; keep the CV headline to one line of at most {limit} characters.',
                'review_format',
                'The CV headline is longer than the base headline allows and may wrap onto a second line.',
                unit_id=doc.headline.id,
            ))
    bullets = [
        unit.text
        for section in doc.sections for entry in section.entries for unit in entry.units if not unit.hidden
    ]
    for section in doc.sections:
        if section.kind == 'profile':
            profile_units = [unit for unit in section.units if not unit.hidden and unit.origin == 'ai']
            if profile_units:
                total_profile_words = sum(len(editorial.words(unit.text)) for unit in profile_units)
                if total_profile_words < _MIN_PROFILE_WORDS:
                    issues.append(_ProseIssue(
                        'cv_profile_thin',
                        f'The CV profile has only {total_profile_words} words; write concrete, evidence-backed sentences naming specific objects, methods/tools, and verified deliverables or results.',
                        'review_style',
                        'The CV profile is too brief to give concrete evidence of role fit.',
                        unit_id=profile_units[0].id,
                    ))
            for idx, unit in enumerate(profile_units, 1):
                if forbid_semicolons and ';' in unit.text:
                    issues.append(_ProseIssue(
                        'cv_forbidden_semicolon',
                        f'Profile unit {idx} contains a semicolon; follow the applicant rule forbidding semicolons and use periods, commas or colons instead.',
                        'review_style',
                        'The CV profile contains a semicolon despite the applicant preference against semicolons.',
                        unit_id=unit.id,
                    ))
                if editorial.has_first_person(unit.text):
                    issues.append(_ProseIssue(
                        'cv_profile_first_person',
                        f'Profile unit {idx} uses explicit first person; write a noun-phrase-led CV profile without I or ich.',
                        'review_style',
                        'The CV profile uses explicit first person instead of a noun-phrase-led summary.',
                        unit_id=unit.id,
                    ))
                voice_error = editorial.profile_voice_issue(unit.text, doc.language, first_sentence=idx == 1)
                if voice_error:
                    issues.append(_ProseIssue(
                        'cv_profile_voice',
                        f'Profile unit {idx} uses an unsuitable verb opening; lead with a verified identity, then use idiomatic applicant-centred phrasing.',
                        'review_style',
                        'The CV profile uses an unsuitable verb opening.',
                        unit_id=unit.id,
                    ))
                if idx == 1 and editorial.repeated_profile_term(' '.join(u.text for u in profile_units)):
                    issues.append(_ProseIssue(
                        'cv_profile_repetition',
                        f'Profile unit {idx} uses a content word at least three times; use precise, varied wording.',
                        'review_style',
                        'The CV profile repeats a content word at least three times.',
                        unit_id=unit.id,
                    ))
                if any(editorial.near_duplicate(sentence, bullet)
                       for sentence in editorial.sentences(unit.text) for bullet in bullets):
                    issues.append(_ProseIssue(
                        'cv_profile_duplicate',
                        f'Profile unit {idx} repeats a CV bullet; synthesize the strongest evidence in the CV profile without repeating a bullet.',
                        'review_style',
                        'The CV profile closely repeats an experience or project bullet.',
                        unit_id=unit.id,
                    ))
                if any(len(editorial.words(sentence)) > 28 for sentence in editorial.sentences(unit.text)):
                    issues.append(_ProseIssue(
                        'cv_profile_run_on',
                        f'Profile sentence {idx} is too long; synthesize the strongest evidence in a short sentence.',
                        'review_style',
                        'The CV profile includes a long run-on sentence.',
                        unit_id=unit.id,
                    ))
                if editorial.has_third_person_applicant(unit.text, doc.language):
                    issues.append(_ProseIssue(
                        'cv_third_person',
                        f'Profile unit {idx} refers to the applicant in third person; remove third-person pronouns (she/he/sie/er).',
                        'review_style',
                        'The CV profile refers to the applicant in the third person.',
                        unit_id=unit.id,
                    ))
                if doc.language == 'de' and editorial.missing_german_compound_hyphens(unit.text):
                    issues.append(_ProseIssue(
                        'cv_de_compound_hyphen',
                        f'Profile unit {idx} is missing a German suspension hyphen in a coordinated compound (e.g. "Markt- und Nutzerbedürfnisse").',
                        'review_style',
                        'A coordinated German compound in the CV profile is missing its suspension hyphen.',
                        unit_id=unit.id,
                    ))
                if doc.language == 'de' and editorial.has_awkward_de_verb_phrase(unit.text):
                    issues.append(_ProseIssue(
                        'cv_de_awkward_verb',
                        f'Profile unit {idx} uses an awkward verb-noun phrase such as "Leitete die Koordination"; use a direct active verb instead.',
                        'review_style',
                        'The CV profile uses a redundant German verb-noun construction.',
                        unit_id=unit.id,
                    ))
                if doc.language == 'de' and editorial.has_clunky_de_participle_tail(unit.text):
                    issues.append(_ProseIssue(
                        'cv_de_clunky_profile_sentence',
                        f'Profile unit {idx} stacks multiple items before a clause-final participle; rewrite in crisp, parallel German Nominalstil with one clear focus.',
                        'review_style',
                        'The German CV profile sentence stacks multiple items before a clause-final participle (clunky syntax / zeugma).',
                        unit_id=unit.id,
                    ))
                if _PROFILE_CEFR_LEAK_RE.search(unit.text):
                    issues.append(_ProseIssue(
                        'cv_profile_language_level',
                        f'Profile unit {idx} mentions a language level or course; leave language levels to the Languages/Education section and use the profile slot for a career or project achievement.',
                        'review_style',
                        'The CV profile includes a language level or course that belongs in the Languages section.',
                        unit_id=unit.id,
                    ))
        elif section.kind in ('experience', 'education'):
            for entry in section.entries:
                phrases: set[tuple[str, ...]] = set()
                for unit in entry.units:
                    if unit.hidden or unit.origin != 'ai':
                        continue
                    if forbid_semicolons and ';' in unit.text:
                        issues.append(_ProseIssue(
                            'cv_forbidden_semicolon',
                            f'Entry {entry.id} contains a semicolon; follow the applicant rule forbidding semicolons and use periods, commas or colons instead.',
                            'review_style',
                            'A CV bullet contains a semicolon despite the applicant preference against semicolons.',
                            unit_id=unit.id,
                        ))
                    current = editorial.sentence_phrases(unit_full_text(unit))
                    if phrases & current:
                        issues.append(_ProseIssue(
                            'cv_repeated_bullet_phrase',
                            f'Entry {entry.id} repeats a phrase of four or more words across bullets; give each bullet a distinct focus and wording.',
                            'review_style',
                            'Two bullets in this entry share a phrase of four or more words.',
                            unit_id=unit.id,
                        ))
                    phrases.update(current)
                    if editorial.has_third_person_applicant(unit.text, doc.language):
                        issues.append(_ProseIssue(
                            'cv_third_person',
                            f'Entry {entry.id} refers to the applicant in third person (e.g. "die sie koordinierte" or "she/he"); rewrite in direct CV voice without pronouns.',
                            'review_style',
                            'A CV bullet refers to the applicant in the third person.',
                            unit_id=unit.id,
                        ))
                    if doc.language == 'de' and editorial.missing_german_compound_hyphens(unit_full_text(unit)):
                        issues.append(_ProseIssue(
                            'cv_de_compound_hyphen',
                            f'Entry {entry.id} has a coordinated German compound missing its suspension hyphen (e.g. "Markt- und Nutzerbedürfnisse").',
                            'review_style',
                            'A coordinated German compound in a CV bullet is missing its suspension hyphen.',
                            unit_id=unit.id,
                        ))
                    if doc.language == 'de' and editorial.has_awkward_de_verb_phrase(unit.text):
                        issues.append(_ProseIssue(
                            'cv_de_awkward_verb',
                            f'Entry {entry.id} uses an awkward German calque, tautology or verb-noun construction (e.g. "auf Auswahl der Teamleitung", "Standardisierte Standard Operating Procedures", "Anforderungen aus CEO", "Leitete die Koordination"); rewrite in natural German CV prose.',
                            'review_style',
                            'A CV bullet uses an awkward German phrasing or calque.',
                            unit_id=unit.id,
                        ))
        elif section.kind == 'skills':
            for unit in section.units:
                if unit.hidden or unit.origin != 'ai':
                    continue
                if forbid_semicolons and ';' in unit.text:
                    issues.append(_ProseIssue(
                        'cv_forbidden_semicolon',
                        f'Skills unit {unit.id} contains a semicolon; follow the applicant rule forbidding semicolons and use commas or middle dots instead.',
                        'review_style',
                        'A skills unit contains a semicolon despite the applicant preference against semicolons.',
                        unit_id=unit.id,
                    ))
    for verb, count, unit_id in editorial.repeated_opening_verbs(doc):
        issues.append(_ProseIssue(
            'cv_repeated_opening_verb',
            f'Opening verb "{verb}" starts {count} bullets across the CV; vary bullet openings so no verb starts more than two bullets.',
            'review_style',
            f'The opening verb “{verb}” starts {count} bullets across the CV.',
            unit_id=unit_id,
        ))
    return issues


def _detail_findings(doc: CvDocument, evidence: dict[str, str]) -> list[Finding]:
    return [
        _finding('cv', 'review_coverage', 'A rewritten bullet may omit a distinguishing detail from its cited base bullet.',
                 unit_id=unit.id, suggestion='Compare the rewrite with its cited base bullet and retain verified specifics.')
        for section in doc.sections for entry in section.entries for unit in entry.units
        if unit.origin == 'ai' and not unit.hidden and editorial.omitted_details(unit, evidence, entry.id)
    ]


def _qualifier_findings(doc: CvDocument, evidence: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []
    if doc.headline.origin == 'ai' and not doc.headline.hidden:
        if editorial.added_unsupported_qualifiers(doc.headline, evidence):
            findings.append(_finding(
                'cv', 'review_grounding',
                'The rewritten headline adds a qualifier that does not appear in its cited evidence.',
                unit_id=doc.headline.id,
                suggestion='Verify the qualifier is backed by the evidence or rephrase to match the documented scope.',
            ))
    for section in doc.sections:
        if section.kind == 'profile':
            entry_headers = {
                entry.id: f'{entry.locked.company} {entry.locked.title}'
                for sec in doc.sections
                if sec.kind in ('experience', 'education')
                for entry in sec.entries
            }
            for unit in section.units:
                if unit.origin == 'ai' and not unit.hidden:
                    cited_headers = ' '.join(
                        entry_headers[entry_id]
                        for src in unit.sources
                        if (match := re.fullmatch(r'cv:([^:]+):[bi]\d+', src))
                        and (entry_id := match.group(1)) in entry_headers
                    )
                    if editorial.added_unsupported_qualifiers(unit, evidence, cited_headers):
                        findings.append(_finding(
                            'cv', 'review_grounding',
                            'A profile unit adds a qualifier that does not appear in its cited evidence.',
                            unit_id=unit.id,
                            suggestion='Keep qualifiers strictly grounded in the cited evidence.',
                        ))
        elif section.kind == 'skills':
            for unit in section.units:
                if unit.origin == 'ai' and not unit.hidden and editorial.added_unsupported_qualifiers(unit, evidence):
                    findings.append(_finding(
                        'cv', 'review_grounding',
                        'An updated skill adds a qualifier that does not appear in its cited evidence.',
                        unit_id=unit.id,
                        suggestion='Keep skill proficiency and scope strictly grounded in the cited evidence.',
                    ))
        elif section.kind in ('experience', 'education'):
            for entry in section.entries:
                header_ctx = f'{entry.locked.company} {entry.locked.title}'
                for unit in entry.units:
                    if unit.origin == 'ai' and not unit.hidden and editorial.added_unsupported_qualifiers(unit, evidence, header_ctx):
                        findings.append(_finding(
                            'cv', 'review_grounding',
                            'A rewritten bullet adds a qualifier that does not appear in its cited evidence.',
                            unit_id=unit.id,
                            suggestion='Remove any adjective or scope label not supported by the cited source.',
                        ))
    return findings


def _date_line(inp: PreparationInput, base: CvDocument) -> str:
    months = ('January February March April May June July August September October November December'
              if inp.language == 'en' else
              'Januar Februar März April Mai Juni Juli August September Oktober November Dezember')
    day = str(inp.today.day) + ('.' if inp.language == 'de' else '')
    formatted = f'{day} {months.split()[inp.today.month - 1]} {inp.today.year}'
    location = next((c.text for c in base.header.contacts if c.kind == 'location'), '')
    city = location.split(',', 1)[0].strip()
    return f'{city[:198 - len(formatted)]}, {formatted}' if city else formatted


_NAME_WORD = r"[^\W\d_]+(?:[-'’][^\W\d_]+)*"
_NAME_PARTICLES = frozenset({'al', 'bin', 'da', 'das', 'de', 'del', 'della', 'den',
                             'der', 'di', 'do', 'dos', 'du', 'la', 'le', 'ten',
                             'ter', 'van', 'von', 'zu', 'zum', 'zur'})
def _sender_name(value: str) -> str:
    if value.isupper():
        return ' '.join(word.lower() if word.lower() in _NAME_PARTICLES else word.title()
                        for word in value.split())
    return value


_CAPS_WORD = re.compile(r'[A-ZÄÖÜ][A-ZÄÖÜß]{3,}')
_CAPS_KEEP = {'GMBH': 'GmbH', 'MBH': 'mbH'}


def _styled_caps_words(names) -> dict[str, str]:
    """Map company words set in uppercase styling ("HONEYWELL") to prose capitalization.

    Short single words such as "BASF" or "DATEV" are usually real acronyms, so a lone uppercase
    word counts as styling only from six letters on; a name with two or more uppercase words of
    at least four letters ("DIGITAL CONNECT") is styling as a whole.
    """
    styled: dict[str, str] = {}
    for name in names:
        words = [w for w in re.findall(r'[^\W\d_]+', str(name or '')) if _CAPS_WORD.fullmatch(w)]
        for word in words:
            if word in _CAPS_KEEP:
                continue
            if len(words) >= 2 or len(word) >= 6:
                styled[word] = word.capitalize()
    return styled


def _soften_caps(text: str, styled: dict[str, str]) -> str:
    if not styled:
        return text
    pattern = re.compile(r'(?<![^\W\d_])(' + '|'.join(map(re.escape, sorted(styled, key=len, reverse=True))) + r')(?![^\W\d_])')
    return pattern.sub(lambda m: styled[m.group(1)], text)


def _de_team_salutation(company: str) -> str:
    from hiring_scraper.app import contact_discovery
    return contact_discovery.de_team_salutation(company)


def _nested_contact_name(value: dict[str, Any]) -> str:
    person = str(value.get('full_name') or value.get('name') or '').strip()
    if not person:
        return ''
    parts = [
        str(value.get('salutation') or '').strip(),
        str(value.get('title') or '').strip(),
        person,
    ]
    return ' '.join(part for part in parts if part)


def _contact_metadata_for_discovery(raw_metadata: Any) -> dict[str, str] | None:
    if not isinstance(raw_metadata, dict):
        return None
    normalized: dict[str, str] = {}
    for key in ('contact_name', 'contact_person', 'recruiter_name', 'hiring_manager'):
        val = raw_metadata.get(key)
        if isinstance(val, str) and val.strip():
            normalized[key] = val.strip()
        elif isinstance(val, dict):
            joined = _nested_contact_name(val)
            if joined:
                normalized[key] = joined
    for alias_key, target_key in (('recruiter', 'recruiter_name'), ('contact', 'contact_name')):
        if target_key in normalized:
            continue
        val = raw_metadata.get(alias_key)
        if isinstance(val, str) and val.strip():
            normalized[target_key] = val.strip()
        elif isinstance(val, dict):
            joined = _nested_contact_name(val)
            if joined:
                normalized[target_key] = joined
    return normalized or None


_GLUED_REFERENCE_WORD_RE = re.compile(r'(?<=\d{3})[A-ZÄÖÜ][a-zäöüß]{2,}$')


def _extract_posting_reference(text: str | None) -> str | None:
    found: dict[str, str] = {}
    for match in _POSTING_REF_RE.finditer(text or ''):
        code = _GLUED_REFERENCE_WORD_RE.sub('', match.group(1).strip('.,;:()'))
        if len(code) >= 2 and any(ch.isdigit() for ch in code):
            found.setdefault(code.casefold(), code)
    return next(iter(found.values())) if len(found) == 1 else None


def _salutation(inp: PreparationInput, company: str, proposed_name: str) -> str:
    from hiring_scraper.app import contact_discovery
    description = str(inp.job.get('description') or '')
    raw_metadata = _contact_metadata_for_discovery(inp.job.get('raw_metadata'))
    return contact_discovery.discover_salutation(
        description,
        company=company,
        proposed_name=proposed_name,
        raw_metadata=raw_metadata,
        language=inp.language,
    )


def _quoted(text: str, tokens: tuple[str, ...]) -> str:
    pattern = r'[\W_]+'.join(re.escape(token) for token in tokens)
    match = re.search(pattern, text, flags=re.IGNORECASE)
    return match[0] if match else ' '.join(tokens)


def _letter_prose_issues(
    letter: LetterDocument, cv: CvDocument, base: CvDocument, company: str,
    *, profile: dict | None = None,
) -> list[_ProseIssue]:
    ignore_phrases = editorial.cv_ignore_phrases(cv, extra=(*letter.recipient_lines, letter.subject.text))
    copied = editorial.cv_ngrams(cv, ignore_phrases=ignore_phrases)
    companies: dict[str, str] = {}
    for source_cv in (base, cv):
        for section in source_cv.sections:
            for entry in section.entries:
                companies[entry.id] = editorial.employer_key(entry.locked.company, entry.id)

    issues: list[_ProseIssue] = []
    first_seen: dict[str, int] = {}
    phrases: set[tuple[str, ...]] = set()
    motifs: set[tuple[str, ...]] = set()
    bridges: set[str] = set()
    company_name = editorial.employer_key(company, '')
    company_pattern = re.compile(
        r'(?<!\w)' + r'[\W_]+'.join(map(re.escape, company_name.split())) + r'(?!\w)', re.I,
    ) if company_name else None
    hyphen_names = tuple(dict.fromkeys(
        name for name in (
            company,
            *(entry.locked.company for src_cv in (base, cv) for section in src_cv.sections for entry in section.entries),
        )
        if name and '-' in name
    ))
    other_company_mentions = 0
    conditional_total = 0
    recent_openers: list[str] = []
    for idx, unit in enumerate(letter.paragraphs, 1):
        if unit.hidden:
            continue
        label = 'Closing sentence' if unit.role == 'close' else f'Paragraph {idx}'
        parts = editorial.sentences(unit.text)
        openers = [opener for part in parts if (opener := editorial.sentence_opening(part, letter.language))]
        recent_openers.extend(openers)
        if any(a == b == c for a, b, c in zip(
            recent_openers, recent_openers[1:], recent_openers[2:], strict=False,
        )):
            issues.append(_ProseIssue(
                'letter_repeated_opening',
                f'{label} has three consecutive sentences with the same opening structure; vary the sentence structure.',
                'review_style',
                f'{label} repeats the same sentence opening three times in a row.',
                unit_id=unit.id,
            ))
        recent_openers = recent_openers[-2:]
        if unit.role in ('experience', 'education') and len(parts) > 4:
            issues.append(_ProseIssue(
                'letter_experience_length',
                f'{label} has more than four sentences; focus on the contribution, verified outcome and connection to the role.',
                'review_style',
                f'{label} has more than four sentences.',
                unit_id=unit.id,
            ))
        if unit.role not in ('motivation', 'close') and company_pattern and company_pattern.search(unit.text):
            other_company_mentions += 1
            if other_company_mentions > 1:
                issues.append(_ProseIssue(
                    'letter_company_mentions',
                    f'{label} names the company again; keep its name in motivation and closing, with at most one other paragraph naming it.',
                    'review_style',
                    f'{label} names the target company after another experience or bring paragraph already did.',
                    unit_id=unit.id,
                ))
        current = editorial.sentence_phrases(unit.text)
        current_motifs = editorial.letter_content_trigrams(unit.text, ignore_phrases)
        if current & phrases:
            repeated = _quoted(unit.text, min(current & phrases))
            issues.append(_ProseIssue(
                'letter_repeated_phrase',
                f'{label} repeats a phrase of four or more words from an earlier paragraph; rephrase it.',
                'review_style',
                f'{label} repeats “{repeated}” from an earlier paragraph; say it once.',
                unit_id=unit.id,
            ))
        elif current_motifs & motifs:
            issues.append(_ProseIssue(
                'letter_repeated_motif',
                f'{label} reuses a distinctive sequence of content words from an earlier paragraph.',
                'review_style',
                f'{label} reuses a distinctive phrasing pattern from an earlier paragraph.',
                unit_id=unit.id,
            ))
        phrases.update(current)
        motifs.update(current_motifs)
        if unit.role != 'close':
            current_bridges = editorial.letter_bridge_verbs(unit.text)
            if current_bridges & bridges:
                issues.append(_ProseIssue(
                    'letter_repeated_bridge',
                    f'{label} reuses a bridge verb from an earlier paragraph. Connect the example to a different duty.',
                    'review_style',
                    f'{label} reuses a bridge verb from an earlier paragraph.',
                    unit_id=unit.id,
                ))
            bridges.update(current_bridges)
        if any(editorial.near_duplicate(left, right)
               for i, left in enumerate(parts) for right in parts[i + 1:]):
            issues.append(_ProseIssue(
                'letter_repeated_sentence',
                f'{label} repeats a point. Merge the sentences and keep their distinct verified details.',
                'review_style',
                f'{label} contains sentences that restate the same point.',
                unit_id=unit.id,
            ))
        groups: set[str] = set()
        if unit.role != 'motivation':
            for source in unit.sources:
                match = re.fullmatch(r'cv:([^:]+):[bi]\d+', source)
                if match and match[1] in companies:
                    groups.add(companies[match[1]])
        overlap_prev = sorted({first_seen[group] for group in groups if group in first_seen})
        if overlap_prev:
            prev = overlap_prev[0]
            issues.append(_ProseIssue(
                'letter_duplicate_employer',
                f'{label} cites the same employer or CV entry as Paragraph {prev}. '
                'Use only one paragraph per employer or project; consolidate examples that cite the same entry '
                '(in a bring paragraph, cite job or profile/skill evidence instead).',
                'review_style',
                f'{label} repeats an employer or CV entry already covered in Paragraph {prev}.',
                unit_id=unit.id,
            ))
        for group in groups:
            first_seen.setdefault(group, idx)
        if overlap := editorial.prose_ngrams(unit.text, ignore_phrases=ignore_phrases) & copied:
            issues.append(_ProseIssue(
                'letter_cv_ngram_overlap',
                f'{label} repeats phrasing from the CV. Rewrite {label} in fresh prose so no sequence of eight consecutive words matches the CV.',
                'review_style',
                f'{label} copies “{_quoted(unit.text, min(overlap))}” word for word from the CV; '
                'the letter reads better when it tells the story behind the bullet.',
                unit_id=unit.id,
            ))
        if letter.language == 'en' and editorial.has_en_contraction(unit.text):
            issues.append(_ProseIssue(
                'letter_contraction',
                f'{label} contains a contraction. Spell out all contractions in the English letter.',
                'review_style',
                f'{label} uses a contraction in the English letter.',
                unit_id=unit.id,
            ))
        conditionals = len(editorial.CONDITIONAL.findall(unit.text))
        if conditionals > 1:
            issues.append(_ProseIssue(
                'letter_conditional_count',
                f'{label} uses {conditionals} conditionals (würde or would). Use at most one conditional in the whole letter and prefer the indicative.',
                'review_style',
                f'{label} uses more than one conditional (würde or would).',
                unit_id=unit.id,
            ))
        elif conditionals == 1 and unit.role != 'close' and conditional_total >= 1:
            issues.append(_ProseIssue(
                'letter_conditional_count',
                f'{label} uses another conditional (würde or would) after an earlier paragraph already used one. Use at most one conditional across the entire letter and rewrite this sentence in the indicative.',
                'review_style',
                f'{label} repeats a conditional (würde or would) used in an earlier paragraph.',
                unit_id=unit.id,
            ))
        if unit.role != 'close':
            conditional_total += conditionals
        if bad_punct := editorial.forbidden_letter_punctuation(
            unit.text, ignore_phrases=hyphen_names, language=letter.language,
        ):
            shown = ', '.join(repr(ch) for ch in bad_punct)
            retry_msg = (
                f'{label} uses forbidden punctuation ({shown}). Never use en-dashes, em-dashes, '
                'semicolons, or standalone spaced hyphens (–, —, ;, " - ") in cover letter prose; '
                'standard grammatical compound hyphens (e.g. C1-Kurs, 3D-Druck, hands-on, '
                'cross-functional) are fine.'
            )
            issues.append(_ProseIssue(
                'letter_forbidden_punctuation',
                retry_msg,
                'review_style',
                f'{label} contains forbidden punctuation ({shown}).',
                unit_id=unit.id,
            ))
        if letter.language == 'de' and editorial.has_awkward_de_verb_phrase(unit.text):
            issues.append(_ProseIssue(
                'letter_de_awkward_verb',
                f'{label} uses an awkward German verb-noun phrase such as "leitete ich die Koordination"; use a direct active verb instead.',
                'review_style',
                f'{label} uses a redundant German verb-noun construction.',
                unit_id=unit.id,
            ))
        if letter.language == 'de' and _LETTER_DE_JARGON_RE.search(unit.text):
            issues.append(_ProseIssue(
                'letter_de_jargon',
                f'{label} uses English business jargon in a German letter; replace it with plain German.',
                'review_style',
                f'{label} uses English business jargon that reads better in plain German.',
                unit_id=unit.id,
            ))
        if _LETTER_OVERBROAD_VISA_RE.search(unit.text):
            issues.append(_ProseIssue(
                'letter_overbroad_visa',
                f'{label} states the Chancenkarte as unrestricted work authorization; state holding the Chancenkarte neutrally by name only.',
                'review_grounding',
                f'{label} overstates the Chancenkarte scope as unrestricted work authorization.',
                unit_id=unit.id,
            ))
    for prev_idx, curr_idx in editorial.repeated_paragraph_endings(letter.paragraphs):
        unit = letter.paragraphs[curr_idx - 1]
        issues.append(_ProseIssue(
            'letter_repeated_ending',
            f'Paragraph {curr_idx} ends with the same closing formula as Paragraph {prev_idx}. Vary paragraph endings so no two body paragraphs end with sentences sharing their first three words or a repeated bridge formula.',
            'review_style',
            f'Paragraph {curr_idx} repeats the closing sentence formula of Paragraph {prev_idx}.',
            unit_id=unit.id,
        ))
    first_body = next((u for u in letter.paragraphs if not u.hidden and u.role != 'close'), None)
    if first_body is not None and letter.place_date:
        sender_city = letter.place_date.split(',', 1)[0].strip()
        if len(sender_city) >= 4:
            city_re = re.compile(rf'\b{re.escape(sender_city)}\b', re.I)
            if city_re.search(first_body.text):
                for unit in letter.paragraphs:
                    if unit.id != first_body.id and not unit.hidden and unit.role == 'bring' and city_re.search(unit.text):
                        issues.append(_ProseIssue(
                            'letter_repeated_location',
                            f'The readiness paragraph repeats the applicant city ({sender_city}) already stated in Paragraph 1; state location once.',
                            'review_style',
                            f'The readiness paragraph repeats “{sender_city}” from Paragraph 1.',
                            unit_id=unit.id,
                        ))
    if first_body is not None and first_body.role == 'motivation':
        p1_words = len(first_body.text.split())
        p1_sentences = editorial.sentences(first_body.text)
        if p1_words > _MAX_LETTER_MOTIVATION_WORDS or len(p1_sentences) > 4:
            issues.append(_ProseIssue(
                'letter_motivation_too_long',
                f'Paragraph 1 (motivation) has {p1_words} words ({len(p1_sentences)} sentences); keep the opening to one piece of work plus one sentence about this job (2 to 4 sentences, around 35 to 80 words, at most {_MAX_LETTER_MOTIVATION_WORDS} words) and move further detail to `examples`.',
                'review_style',
                'Paragraph 1 is too long; keep the opening concise and move further detail to the example paragraphs.',
                unit_id=first_body.id,
            ))
    if letter.language == 'de' and first_body is not None:
        if editorial.has_de_salutation_case_error(letter.salutation.text, first_body.text):
            issues.append(_ProseIssue(
                'letter_de_salutation_case',
                'Paragraph 1 starts with a capitalized non-noun after a comma-ended German salutation; start the first word lowercase unless it is a noun, proper name, or Sie/Ihr*.',
                'review_style',
                'German letter body starts capitalized after a comma-ended salutation.',
                unit_id=first_body.id,
            ))
    return issues


_LETTER_STATUS_KEYS = (
    'profile:job_motivation',
    'profile:direction_motivation',
    'profile:form_of_address',
    'profile:personal_story',
    'profile:career_goals',
    'profile:language_levels',
    'profile:work_authorization',
    'profile:relocation',
    'profile:additional_information',
    'profile:salary',
    'profile:notice_period',
    'profile:available_from',
)
_LETTER_ONLY_SOURCES = frozenset({'profile:personal_story', 'profile:job_motivation',
                                  'profile:direction_motivation', 'profile:form_of_address'})
_JOB_SEARCH_AI_META_RE = re.compile(
    r'\b(?:'
    r'human[- ]in[- ]the[- ]loop|'
    r'(?:in\s+meiner\s+jobsuche|bei\s+meiner\s+jobsuche|in\s+my\s+job\s+search)\b[^.\n]{0,140}\b(?:ki\w*|ai|llm|chatgpt|claude)|'
    r'(?:ki[- ]werkzeuge\w*|ai\s+tools?)\b[^.\n]{0,140}\b(?:jobsuche|job\s+search|bewerbungsprozess|application\s+process)'
    r')\b',
    re.I,
)


def _sanitize_letter_additional_info(text: str) -> str:
    """Drop job-search AI-tool meta-disclosures so they never bleed into cover letter prose."""
    kept_sentences = [
        sentence for sentence in editorial.sentences(text)
        if not _JOB_SEARCH_AI_META_RE.search(sentence)
    ]
    return ' '.join(kept_sentences).strip()
_LETTER_STATUS_TITLE_RE = re.compile(
    r'\b(?:'
    r'language\w*|sprache\w*|fremdsprache\w*|'
    r'visa\w*|visum\w*|work\s+permit|work\s+authori[sz]\w*|residence\s+permit|'
    r'arbeitserlaubnis|arbeitsgenehmigung|aufenthalt\w*|status|'
    r'additional\s+info\w*|weitere\s+angaben|zusätzliche\s+angaben|persönliche\s+angaben'
    r')\b',
    re.I,
)
_LETTER_STATUS_TEXT_RE = re.compile(
    r'\b(?:'
    r'A1|A2|B1|B2|C1|C2|muttersprache\w*|native\s+speaker|'
    r'visa\w*|visum\w*|work\s+permit|work\s+authori[sz]\w*|authori[sz]ed\s+to\s+work|'
    r'sponsorship|residence\s+permit|blue\s+card|blaue\s+karte|chancenkarte|'
    r'arbeitserlaubnis|arbeitsgenehmigung|aufenthalt\w*|niederlassungserlaubnis|erwerbstätigkeit'
    r')\b',
    re.I,
)


def _target_corpus_text(posting: str = '', targets: dict | None = None) -> str:
    parts = [str(posting or '').strip()]
    if isinstance(targets, dict):
        for duty in targets.get('duties') or ():
            text = duty.get('text') if isinstance(duty, dict) else duty
            if text:
                parts.append(str(text))
        for req in targets.get('requirements') or ():
            text = req.get('text') if isinstance(req, dict) else req
            if text:
                parts.append(str(text))
    return '\n'.join(part for part in parts if part)


def _skill_has_note(source: str, text: str, profile: dict | None = None) -> bool:
    if isinstance(profile, dict):
        from hiring_scraper.documents.evidence import skill_slug

        localized = profile.get('localized_content')
        sources = [profile.get('skill_evidence')]
        if isinstance(localized, dict):
            for lang_block in localized.values():
                if isinstance(lang_block, dict):
                    sources.append(lang_block.get('skill_evidence'))
        matched_entry = False
        for mapping in sources:
            if not isinstance(mapping, dict):
                continue
            for skill_name, entry in mapping.items():
                if not isinstance(skill_name, str) or f'skill:{skill_slug(skill_name)}' != source:
                    continue
                matched_entry = True
                if isinstance(entry, dict) and str(entry.get('note') or '').strip():
                    return True
                if isinstance(entry, str) and entry.strip():
                    return True
        if matched_entry:
            return False
    _, sep, tail = text.partition(': ')
    return bool(sep and tail.strip())


def _select_letter_skill_notes(
    evidence: dict[str, str],
    *,
    posting: str = '',
    targets: dict | None = None,
    profile: dict | None = None,
) -> dict[str, str]:
    candidates = [
        (source, text)
        for source, text in evidence.items()
        if source.startswith('skill:') and _skill_has_note(source, text, profile)
    ]
    if not candidates:
        return {}
    corpus = _target_corpus_text(posting, targets)
    if not corpus:
        return dict(candidates[:_MAX_LETTER_SKILL_EVIDENCE])
    corpus_tokens = _distinctive_tokens(corpus, min_len=3)
    scored: list[tuple[int, int, str, str]] = []
    for idx, (source, text) in enumerate(candidates):
        head = text.split(':', 1)[0].split('(', 1)[0].strip()
        score = 0
        if head and keywords.term_pattern(head).search(corpus):
            score += 10
        overlap = _distinctive_tokens(text, min_len=3) & corpus_tokens
        score += 2 * len(overlap)
        scored.append((score, idx, source, text))
    matched = [item for item in scored if item[0] > 0]
    chosen = sorted(matched, key=lambda item: (-item[0], item[1])) if matched else scored
    return {source: text for _, _, source, text in chosen[:_MAX_LETTER_SKILL_EVIDENCE]}


def _rank_unmatched_evidence(
    unmatched: dict[str, str],
    *,
    posting: str = '',
    targets: dict | None = None,
) -> dict[str, str]:
    if len(unmatched) <= _MAX_GENERAL_EVIDENCE:
        return dict(unmatched)
    corpus = _target_corpus_text(posting, targets)
    if not corpus:
        return dict(list(unmatched.items())[:_MAX_GENERAL_EVIDENCE])
    corpus_tokens = _distinctive_tokens(corpus, min_len=3)
    scored = [
        (len(_distinctive_tokens(fact, min_len=3) & corpus_tokens), idx, source, fact)
        for idx, (source, fact) in enumerate(unmatched.items())
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return {source: fact for _, _, source, fact in scored[:_MAX_GENERAL_EVIDENCE]}


def _build_letter_groups(
    base: CvDocument,
    evidence: dict[str, str],
    *,
    posting: str = '',
    targets: dict | None = None,
) -> tuple[dict, dict[str, str]]:
    groups: dict[str, dict] = {}
    employer_slots: dict[tuple[str, str], str] = {}
    entry_dates: dict[str, str] = {}
    for section in base.sections:
        for entry in section.entries:
            facts = {source: text for source, text in evidence.items() if re.fullmatch(
                rf'cv:{re.escape(entry.id)}:[bi]\d+', source,
            )}
            if not facts:
                continue
            key = editorial.employer_key(entry.locked.company, entry.id)
            slot = employer_slots.setdefault((entry.kind, key), entry.id)
            group = groups.setdefault(slot, {'entries': {}, 'supplemental': {}})
            entry_dates[entry.id] = f'{entry.locked.start or ""} {entry.locked.end or ""}'.strip()
            group['entries'][entry.id] = {
                'organization': entry.locked.company,
                'title': entry.locked.title,
                'location': entry.locked.location,
                'role': 'education' if entry.kind == 'study' else 'experience',
                'facts': facts,
            }

    standalone_items: dict[str, str] = {}
    for item in _standalone_evidence(base, evidence):
        if item['kind'] != 'list' or _LETTER_STATUS_TITLE_RE.search(item['section_title']):
            continue
        source = item['source']
        standalone_items[source] = item['text']
        groups[source] = {'entries': {item['section_id']: {
            'organization': '', 'title': item['section_title'], 'location': '',
            'role': 'bring', 'facts': {source: item['text']},
        }}, 'supplemental': {}}

    named_employers = {
        key: slot for (kind, key), slot in employer_slots.items() if kind == 'work' and key != slot
    }
    unmatched: dict[str, str] = {}
    for source, fact in evidence.items():
        if not source.startswith('evidence:'):
            continue
        normalized = ' '.join(editorial.words(fact))
        matches = [slot for key, slot in named_employers.items()
                   if re.search(rf'(?<!\w){re.escape(key)}(?!\w)', normalized)]
        if len(matches) > 1:
            header_norm = ' '.join(editorial.words(_evidence_header(fact)))
            header_matches = [slot for key, slot in named_employers.items()
                              if re.search(rf'(?<!\w){re.escape(key)}(?!\w)', header_norm)]
            if len(header_matches) == 1:
                matches = header_matches
        if len(matches) == 1:
            group = groups[matches[0]]
            if len(group['entries']) == 1:
                group['supplemental'][source] = fact
                continue
            matched_entry = _match_employer_entry(fact, group['entries'], entry_dates)
            if matched_entry is not None:
                group['entries'][matched_entry].setdefault('supplemental', {})[source] = fact
                continue
            if not _LETTER_STATUS_TEXT_RE.search(fact):
                unmatched[source] = fact
            continue
        if len(matches) > 1:
            if not _LETTER_STATUS_TEXT_RE.search(fact):
                unmatched[source] = fact
            continue
        if _LETTER_STATUS_TEXT_RE.search(fact):
            continue
        if standalone_items:
            matched_slot = _match_standalone_slot(fact, standalone_items)
            if matched_slot is not None:
                groups[matched_slot]['supplemental'][source] = fact
                continue
        unmatched[source] = fact

    general_evidence = _rank_unmatched_evidence(unmatched, posting=posting, targets=targets)
    if general_evidence:
        groups['general_evidence'] = {
            'entries': {
                source.split(':', 1)[1]: {
                    'organization': '',
                    'title': 'General career evidence',
                    'location': '',
                    'role': 'bring',
                    'facts': {source: fact},
                }
                for source, fact in general_evidence.items()
            },
            'supplemental': {},
        }
    return groups, general_evidence


def _letter_evidence(
    base: CvDocument,
    evidence: dict[str, str],
    *,
    posting: str = '',
    targets: dict | None = None,
    profile: dict | None = None,
    general_evidence: dict[str, str] | None = None,
) -> dict[str, str]:
    kept: dict[str, str] = {}
    for key in _LETTER_STATUS_KEYS:
        if key not in evidence:
            continue
        if key == 'profile:additional_information':
            cleaned = _sanitize_letter_additional_info(evidence[key])
            if cleaned:
                kept[key] = cleaned
        else:
            kept[key] = evidence[key]
    for item in _standalone_evidence(base, evidence):
        if item['kind'] == 'text':
            kept[item['source']] = evidence[item['source']]
        elif item['kind'] in ('list', 'skills') and (
            _LETTER_STATUS_TITLE_RE.search(item['section_title'])
            or _LETTER_STATUS_TEXT_RE.search(item['text'])
        ):
            kept[item['source']] = evidence[item['source']]
    for source, fact in evidence.items():
        if source.startswith(TOPIC_SOURCE_PREFIX) or (
                source.startswith('evidence:') and _LETTER_STATUS_TEXT_RE.search(fact)):
            kept[source] = fact
    if general_evidence is None:
        _, general_evidence = _build_letter_groups(base, evidence, posting=posting, targets=targets)
    for source, fact in general_evidence.items():
        kept.setdefault(source, fact)
    for source, text in _select_letter_skill_notes(
        evidence, posting=posting, targets=targets, profile=profile,
    ).items():
        kept[source] = text
    return kept


_EVIDENCE_HEADER_SPLIT_RE = re.compile(r'(?:\.\s+|\n)')
_STANDALONE_HEADER_SPLIT_RE = re.compile(r'\s*[·|]\s*|:\s+|\.\s+')
_STANDALONE_ACRONYM_RE = re.compile(r'\b[A-Z]{3,6}[0-9]{0,2}\b')


def _evidence_header(text: str) -> str:
    return _EVIDENCE_HEADER_SPLIT_RE.split(text.strip(), maxsplit=1)[0]


def _distinctive_tokens(text: str, *, exclude: set[str] | frozenset[str] = frozenset(), min_len: int = 3) -> set[str]:
    return {
        editorial._stem(tok)
        for tok in editorial.words(text)
        if len(tok) >= min_len
        and tok not in editorial._NGRAM_STOPWORDS
        and tok not in editorial._COMMON_ACTIONS
        and tok not in editorial._LETTER_GENERIC_WORDS
        and tok not in exclude
    }


def _match_employer_entry(fact: str, entries: dict[str, dict], entry_dates: dict[str, str]) -> str | None:
    if len(entries) < 2:
        return None
    org_words = set(editorial.words(next(iter(entries.values()))['organization']))
    header_tokens: dict[str, set[str]] = {}
    fact_tokens: dict[str, set[str]] = {}
    for entry_id, entry in entries.items():
        header_text = f"{entry['title']} {entry['location']} {entry_dates.get(entry_id, '')}"
        header_tokens[entry_id] = {
            tok for tok in editorial.words(header_text)
            if len(tok) >= 3 and tok not in editorial._NGRAM_STOPWORDS and tok not in org_words
        }
        fact_tokens[entry_id] = _distinctive_tokens(
            ' '.join(entry['facts'].values()), exclude=org_words, min_len=4,
        )

    unique_header = {
        eid: toks - set().union(*(other for oid, other in header_tokens.items() if oid != eid))
        for eid, toks in header_tokens.items()
    }
    unique_fact = {
        eid: toks - set().union(*(other for oid, other in fact_tokens.items() if oid != eid))
        for eid, toks in fact_tokens.items()
    }

    fact_words = _distinctive_tokens(fact, exclude=org_words, min_len=4)
    fact_hits = {eid: len(fact_words & toks) for eid, toks in unique_fact.items()}

    for word_set in (set(editorial.words(_evidence_header(fact))), set(editorial.words(fact))):
        header_hits = {eid: len(word_set & toks) for eid, toks in unique_header.items()}
        strong = [
            eid for eid, hits in header_hits.items()
            if hits >= 2 or (hits == 1 and fact_hits[eid] >= 1)
        ]
        if len(strong) == 1 and all(header_hits[eid] == 0 for eid in header_hits if eid != strong[0]):
            return strong[0]
        if any(hits >= 2 for hits in header_hits.values()):
            return None

    winners = [eid for eid, hits in fact_hits.items() if hits >= 2]
    if len(winners) == 1 and all(hits == 0 for eid, hits in fact_hits.items() if eid != winners[0]):
        return winners[0]
    return None


def _match_standalone_slot(fact: str, standalone_items: dict[str, str]) -> str | None:
    if not standalone_items:
        return None
    title_tokens: dict[str, set[str]] = {}
    body_tokens: dict[str, set[str]] = {}
    for slot, text in standalone_items.items():
        header = _STANDALONE_HEADER_SPLIT_RE.split(text.strip(), maxsplit=1)[0]
        title_tokens[slot] = _distinctive_tokens(header)
        body_tokens[slot] = _distinctive_tokens(text)

    unique_title = {
        slot: toks - set().union(*(other for oslot, other in body_tokens.items() if oslot != slot))
        for slot, toks in title_tokens.items()
    }
    unique_body = {
        slot: toks - set().union(*(other for oslot, other in body_tokens.items() if oslot != slot))
        for slot, toks in body_tokens.items()
    }

    fact_header = _evidence_header(fact)
    fact_header_tokens = _distinctive_tokens(fact_header)
    fact_body_tokens = _distinctive_tokens(fact)
    fact_header_acronyms = {tok.casefold() for tok in _STANDALONE_ACRONYM_RE.findall(fact_header)}

    candidates: list[str] = []
    for slot in standalone_items:
        title_hits = len(fact_header_tokens & unique_title[slot])
        body_hits = len(fact_body_tokens & unique_body[slot])
        acronym_hits = len(fact_header_acronyms & unique_title[slot])
        if (title_hits >= 1 and body_hits >= 2) or acronym_hits >= 1:
            candidates.append(slot)
    return candidates[0] if len(candidates) == 1 else None


def _work_slots(groups: dict) -> list[str]:
    return [
        slot for slot, group in groups.items()
        if any(entry['role'] == 'experience' for entry in group['entries'].values())
    ]


def _letter_contract(
    base: CvDocument,
    evidence: dict[str, str],
    *,
    posting: str = '',
    targets: dict | None = None,
    profile: dict | None = None,
    email_allowed: bool = True,
) -> tuple[dict, type[_LetterSlots]]:
    groups, general_evidence = _build_letter_groups(base, evidence, posting=posting, targets=targets)
    letter_ev = _letter_evidence(
        base, evidence, posting=posting, targets=targets, profile=profile, general_evidence=general_evidence,
    )
    shared_example_sources = tuple(
        source for source in letter_ev if source.startswith(('profile:', 'skill:'))
    )
    all_sources: list[str] = []
    fields = {}
    index = 0
    for slot_idx, (slot, group) in enumerate(groups.items(), 1):
        options = []
        for entry in group['entries'].values():
            index += 1
            direct = tuple(entry['facts'])
            entry_supp = tuple(entry.get('supplemental', ()))
            all_sources.extend(direct)
            all_sources.extend(entry_supp)
            allowed = tuple(dict.fromkeys(
                (*direct, *group['supplemental'], *entry_supp, *shared_example_sources, 'job')
            ))
            options.append(create_model(
                f'LetterExample{index}', __base__=_LetterExample,
                anchor=(Literal[direct], ...),
                text=(str, ...),
                sources=(list[Literal[allowed]], Field(min_length=1)),
            ))
        all_sources.extend(group['supplemental'])
        fields[f's{slot_idx}'] = (Union[tuple(options)] | None, Field(alias=slot))
    all_sources.extend(letter_ev)
    all_sources.append('job')
    allowed_all = tuple(dict.fromkeys(all_sources))
    motivation = create_model('LetterMotivation', __base__=_Text, sources=(list[Literal[allowed_all]], ...))
    fit = create_model('LetterFit', __base__=_Text, sources=(list[Literal[allowed_all]], ...))
    email_body = create_model(
        'LetterEmailBody', __base__=_Response,
        paragraphs=(list[str], ...),
        sources=(list[Literal[allowed_all]], ...),
    )
    examples = create_model('LetterExamples', __base__=_Response, **fields)
    plan_field = {}
    if groups:
        slot_names = Literal[tuple(groups)]
        evidence_plan = create_model(
            'LetterEvidencePlan', __base__=_EvidencePlan,
            opening_slot=(slot_names, ...),
            second_slot=(slot_names | None, ...),
        )
        plan_field = {'evidence_plan': (evidence_plan | None, None)}
    response = create_model(
        'LetterDraft', __base__=_LetterSlots,
        **plan_field,
        motivation=(motivation, ...),
        examples=(examples, ...),
        fit=(fit | None, ...),
        closing=(_Text, ...),
        email_body=(email_body, ...) if email_allowed else (email_body | None, ...),
    )
    return groups, response


_DUTY_GENERIC_TOKENS = frozenset({
    'role', 'job', 'position', 'task', 'tasks', 'duty', 'duties', 'work', 'working',
    'experience', 'general', 'other', 'various',
    'stelle', 'rolle', 'aufgabe', 'aufgaben', 'arbeit', 'arbeiten', 'erfahrung',
    'allgemein', 'verschiedene',
})


def _duty_token_in_brief(token: str, brief_tokens: set[str]) -> bool:
    if token in brief_tokens:
        return True
    if any(editorial._same_word(token, other) for other in brief_tokens):
        return True
    if editorial._covered_word(token, brief_tokens):
        return True
    return editorial._compound_parts_supported(token, brief_tokens)


def _is_cross_language_brief(brief_text: str, language: DocumentLanguage) -> bool:
    from hiring_scraper.documents.grounding import _DE_FUNCTION_WORDS, _EN_FUNCTION_WORDS

    tokens = editorial.words(brief_text)
    en_hits = sum(1 for tok in tokens if tok in _EN_FUNCTION_WORDS)
    de_hits = sum(1 for tok in tokens if tok in _DE_FUNCTION_WORDS)
    if language == 'en':
        return de_hits >= 4 and en_hits <= 1
    return en_hits >= 4 and de_hits <= 1


def _duty_matches_job_brief(duty: str, inp: PreparationInput) -> bool:
    cleaned = ' '.join(str(duty or '').split()).strip()
    if not cleaned:
        return False
    duty_tokens = [
        tok for tok in editorial.words(cleaned)
        if len(tok) >= 2 and tok not in editorial._NGRAM_STOPWORDS
    ]
    if not duty_tokens:
        return False
    target_data = posting_targets(inp)
    brief_texts = [
        str(inp.job.get('title') or ''),
        str(inp.job.get('description') or ''),
        *(target_data.get('duties') or ()),
        *(req['text'] for req in target_data.get('requirements') or ()),
    ]
    brief_joined = '\n'.join(part for part in brief_texts if part)
    brief_tokens = {
        tok for tok in editorial.words(brief_joined)
        if len(tok) >= 2 and tok not in editorial._NGRAM_STOPWORDS
    }
    if not brief_tokens:
        return True
    specific = [tok for tok in duty_tokens if tok not in _DUTY_GENERIC_TOKENS]
    if not specific:
        return False
    if any(_duty_token_in_brief(tok, brief_tokens) for tok in specific):
        return True
    return _is_cross_language_brief(brief_joined, inp.language)


def _email_body_grounding_findings(
    letter: LetterDocument,
    email_sources: list[str],
    evidence: dict[str, str],
    inp: PreparationInput,
    base: CvDocument,
) -> list[Finding]:
    if not letter.email_body.strip():
        return []
    probe = _email_probe(letter, letter.email_body, list(dict.fromkeys(email_sources))[:32])
    return [
        f for f in check_document(probe, evidence, language=inp.language, profile=inp.profile, base_cv=base, job=inp.job)
        if f.unit_id == _EMAIL_UNIT_ID and f.severity == 'high'
    ]


def _letter_from_slots(
    output: dict, response: type[_LetterSlots], groups: dict, evidence: dict[str, str],
    inp: PreparationInput, base: CvDocument, cv: CvDocument,
    *, duty_map: dict[str, str] | None = None, email_allowed: bool = True,
) -> LetterDocument:
    reply = response.model_validate(output).model_dump(by_alias=True)
    examples = sorted(
        ((slot, example) for slot, example in reply.pop('examples').items() if example is not None),
        key=lambda item: item[1]['priority'],
    )
    reply.pop('evidence_plan', None)
    motivation = reply.pop('motivation')
    email_payload = reply.pop('email_body')
    email_body: dict | None = None
    if email_allowed and email_payload is not None:
        email_body = {
            'paragraphs': email_payload['paragraphs'],
            'sources': list(dict.fromkeys([*email_payload['sources'], 'job'])),
        }
    paragraphs = [{
        'role': 'motivation',
        'text': motivation['text'],
        'sources': list(dict.fromkeys([*motivation['sources'], 'job'])),
    }]
    extra_issues: list[_ProseIssue] = []
    for example_idx, (slot, example) in enumerate(examples, 2):
        anchor = example['anchor']
        entry = groups[slot]['entries'][anchor.split(':')[1]]
        unit_id = f'u-letter-p{example_idx}'
        duty_text = ' '.join(str(example.get('duty') or '').split()).strip()
        if duty_map is not None and duty_text:
            duty_map[unit_id] = duty_text
        if not _duty_matches_job_brief(duty_text, inp):
            extra_issues.append(_ProseIssue(
                'letter_ungrounded_duty',
                f'Example slot {slot} declared duty {duty_text!r}, which does not link to a concrete duty or requirement in JOB or TARGETS; set `duty` to an actual target duty or requirement from the job brief.',
                'review_coverage',
                'An example paragraph did not link to a concrete duty or requirement from the job posting.',
                unit_id=unit_id,
            ))
        paragraphs.append({
            'role': entry['role'],
            'text': example['text'],
            'sources': list(dict.fromkeys([anchor, *example['sources'], 'job'])),
        })
    if fit := reply.pop('fit'):
        paragraphs.append({
            'role': 'bring',
            'text': fit['text'],
            'sources': list(dict.fromkeys([*fit['sources'], 'job'])),
        })
    styled = _styled_caps_words([
        inp.job.get('company_name'),
        *(entry.locked.company for section in base.sections for entry in section.entries if entry.locked),
    ])
    for paragraph in paragraphs:
        paragraph['text'] = _soften_caps(paragraph['text'], styled)
    if email_body is not None:
        email_body['paragraphs'] = [_soften_caps(text, styled) for text in email_body['paragraphs']]
    if len(groups) >= 1 and len(examples) == 0:
        sample_slots = ', '.join(list(groups.keys())[:16])
        extra_issues.append(_ProseIssue(
            'letter_missing_examples',
            f'Selected 0 example slots in `examples`; populate 1 or 2 non-null slots inside the `examples` object whose experience directly explains why this job or employer appeals to the applicant (choose from: {sample_slots}) with priority 1 (and 2 only when a second directly relevant experience exists), and keep `motivation` concise without putting project examples inside `motivation`.',
            'review_format',
            'The cover letter did not include an experience or project example paragraph.',
        ))
    elif len(examples) > 2:
        extra_issues.append(_ProseIssue(
            'letter_too_many_examples',
            f'Selected {len(examples)} example slots in `examples`; select 1 or at most 2 directly relevant example slots and set the rest to null.',
            'review_format',
            'The cover letter selected more than two example slots.',
        ))
    min_body_words = (
        0 if len(groups) < 2
        else (_MIN_SINGLE_EXAMPLE_BODY_WORDS if len(examples) == 1 else _MIN_LETTER_BODY_WORDS)
    )
    try:
        letter = _letter_draft(
            {**reply, 'paragraphs': paragraphs, 'email_body': email_body},
            inp, base, cv, sparse=len(groups) < 2, extra_issues=extra_issues,
            min_body_words=min_body_words, email_allowed=email_allowed,
        )
    except _InvalidResponse as error:
        if email_body is not None and isinstance(error.candidate, LetterDocument):
            email_grounding = _email_body_grounding_findings(error.candidate, email_body['sources'], evidence, inp, base)
            if email_grounding:
                codes = tuple(dict.fromkeys([*error.codes, *(f.code for f in email_grounding)]))
                instructions = ' '.join(dict.fromkeys([str(error), *(f.suggestion for f in email_grounding)]))
                raise _InvalidResponse(instructions, code=codes[0], codes=codes) from None
        raise
    if email_body is not None:
        email_grounding = _email_body_grounding_findings(letter, email_body['sources'], evidence, inp, base)
        if email_grounding:
            codes = tuple(dict.fromkeys(f.code for f in email_grounding))
            instructions = ' '.join(dict.fromkeys(f.suggestion for f in email_grounding))
            raise _InvalidResponse(f'Email body grounding issue: {instructions}', codes=codes)
    return letter


def _letter_sender_lines(contacts: list) -> list[str]:
    lines: list[str] = []
    for contact in contacts:
        if getattr(contact, 'kind', '') == 'link':
            continue
        text = str(getattr(contact, 'text', '') or '').strip()
        href = str(getattr(contact, 'href', '') or '').strip()
        if not text or 'linkedin' in text.casefold() or 'linkedin' in href.casefold():
            continue
        lines.append(text)
        if len(lines) >= 10:
            break
    return lines


def _clean_letter_subject_title(inp: PreparationInput, cv: CvDocument | None, base: CvDocument) -> str:
    if cv is not None and not _has_base_headline(base) and cv.headline.origin == 'source':
        cleaned = _target_job_headline(cv.headline.text)
        if cleaned:
            return cleaned
    return _target_job_headline(str(inp.job.get('title') or ''))


def _applicant_form_of_address(inp: PreparationInput) -> str:
    details = inp.profile.get('application_details') if isinstance(inp.profile, dict) else None
    return str((details or {}).get('salutation') or '').strip() if isinstance(details, dict) else ''


def _is_gendered_title_variant(subject: str, proposed: str) -> bool:
    """True when `proposed` only adds a German person suffix (-in, :in) to words of `subject`."""
    expected, words = subject.split(), ' '.join(proposed.split()).split()
    if len(expected) != len(words) or words == expected:
        return False
    return all(
        word == base or (word.rstrip(',') in (base.rstrip(',') + 'in', base.rstrip(',') + ':in')
                         and word.endswith(',') == base.endswith(','))
        for base, word in zip(expected, words)
    )


def _email_has_role_or_company_anchor(first_paragraph: str, title: str, company: str) -> bool:
    if _EMAIL_OPENING_ANCHOR_RE.search(first_paragraph):
        return True
    lowered = first_paragraph.casefold()
    company_key = editorial.employer_key(company, '')
    if company_key and len(company_key) >= 3 and re.search(
        r'(?<!\w)' + r'[\W_]+'.join(map(re.escape, company_key.split())) + r'(?!\w)',
        lowered,
        re.I,
    ):
        return True
    clean_title = editorial.clean_job_title_for_prose(title)
    title_tokens = [tok for tok in editorial.words(clean_title) if len(tok) >= 4]
    if title_tokens:
        matched = sum(1 for tok in title_tokens if re.search(rf'(?<!\w){re.escape(tok)}(?:in|innen|s|n|e)?(?!\w)', lowered, re.I))
        if matched >= min(2, len(title_tokens)):
            return True
    return False


def _former_work_companies(base: CvDocument, target_company: str = '') -> tuple[str, ...]:
    target_key = editorial.employer_key(target_company, '')
    found: list[str] = []
    seen_keys: set[str] = set()
    for section in base.sections:
        for entry in section.entries:
            if entry.kind != 'work' or not entry.locked or not entry.locked.company:
                continue
            key = editorial.employer_key(entry.locked.company, '')
            if not key or len(key) < 4 or key == target_key or key in seen_keys:
                continue
            seen_keys.add(key)
            found.append(entry.locked.company)
    return tuple(found)


def _email_body_issues(
    email_paragraphs: list[str],
    *,
    name: str,
    language: DocumentLanguage,
    title: str,
    company: str,
    letter_opening: str,
    hyphen_names: tuple[str, ...] = (),
    former_companies: tuple[str, ...] = (),
) -> list[_ProseIssue]:
    issues: list[_ProseIssue] = []
    email_body_text = '\n\n'.join(email_paragraphs)[:2000]
    if not email_paragraphs:
        issues.append(_ProseIssue(
            'letter_email_empty',
            'Return 1 to 2 short paragraphs in email_body.',
            'review_format',
            'The application email body was empty.',
        ))
        return issues
    if len(email_paragraphs) > 2:
        issues.append(_ProseIssue(
            'letter_email_paragraph_count',
            f'email_body has {len(email_paragraphs)} paragraphs; keep it to 1 or 2 short paragraphs.',
            'review_format',
            'The application email body should have at most two short paragraphs.',
        ))
    email_words = len(email_body_text.split())
    if email_words > 130:
        issues.append(_ProseIssue(
            'letter_email_too_long',
            f'email_body has {email_words} words; keep the application email brief (two short paragraphs, at most 130 words).',
            'review_format',
            'The application email body is too long.',
        ))
    if _EMAIL_GREETING_RE.search(email_paragraphs[0]):
        issues.append(_ProseIssue(
            'letter_email_boilerplate',
            'Do not include a greeting in email_body; the application adds the salutation automatically.',
            'review_format',
            'The application email body included a duplicate greeting.',
        ))
    if _EMAIL_SIGNOFF_RE.search(email_paragraphs[-1]):
        issues.append(_ProseIssue(
            'letter_email_boilerplate',
            'Do not include a sign-off in email_body; the application adds the closing and applicant name automatically.',
            'review_format',
            'The application email body included a duplicate sign-off.',
        ))
    if name and re.search(rf'(?:^|[\s,.!?:]){re.escape(name)}[.!]?\s*$', email_paragraphs[-1], re.I):
        issues.append(_ProseIssue(
            'letter_email_boilerplate',
            'Do not include the applicant name or signature in email_body; the application adds it automatically.',
            'review_format',
            'The application email body included a duplicate signature.',
        ))
    if _EMAIL_PHONE_RE.search(email_body_text):
        issues.append(_ProseIssue(
            'letter_email_boilerplate',
            'Do not include a phone number in email_body.',
            'review_format',
            'The application email body included a phone number.',
        ))
    if _EMAIL_URL_OR_ADDR_RE.search(email_body_text):
        issues.append(_ProseIssue(
            'letter_email_boilerplate',
            'Do not include email addresses or URLs in email_body.',
            'review_format',
            'The application email body included an email address or URL.',
        ))
    if editorial._JOB_TITLE_GENDER_TAG_RE.search(email_body_text):
        issues.append(_ProseIssue(
            'letter_email_boilerplate',
            'Strip gender tags such as (m/w/d) from the role title in email_body prose.',
            'review_format',
            'The application email body contained a gender tag such as (m/w/d).',
        ))
    if bad_punct := editorial.forbidden_letter_punctuation(
        email_body_text, ignore_phrases=hyphen_names, language=language,
    ):
        shown = ', '.join(repr(ch) for ch in bad_punct)
        issues.append(_ProseIssue(
            'letter_email_punctuation',
            f'email_body uses forbidden punctuation ({shown}); avoid en-dashes, em-dashes, semicolons, and standalone spaced hyphens.',
            'review_style',
            f'The application email body contains forbidden punctuation ({shown}).',
        ))
    first_email_paragraph = email_paragraphs[0]
    first_email_sentence = editorial.sentences(first_email_paragraph)[0] if first_email_paragraph else ''
    if first_email_sentence and _EMAIL_CLICHE_OPENER_RE.search(first_email_sentence):
        issues.append(_ProseIssue(
            'letter_email_opening',
            'Sentence 1 of email_body used a cliché opener; open naturally without boilerplate openers or vague enthusiasm.',
            'review_format',
            'The application email opening sentence used a cliché opener.',
        ))
    elif not _email_has_role_or_company_anchor(first_email_paragraph, title, company):
        issues.append(_ProseIssue(
            'letter_email_opening',
            'Paragraph 1 of email_body must name the advertised role in the attachment sentence.',
            'review_format',
            'The application email opening paragraph did not reference the advertised role or employer.',
        ))
    if not _EMAIL_ATTACHMENT_RE.search(email_body_text):
        issues.append(_ProseIssue(
            'letter_email_missing_attachment',
            'Mention the attached CV and cover letter once naturally in email_body.',
            'review_format',
            'The application email body did not mention the attached documents.',
        ))
    if any(
        _EMAIL_ATTACHMENT_RE.search(sentence) and _EMAIL_LOGISTICS_RE.search(sentence)
        for paragraph in email_paragraphs
        for sentence in editorial.sentences(paragraph)
    ):
        issues.append(_ProseIssue(
            'letter_email_merged_logistics',
            'Put the attachment mention and each requested logistics detail (start date, salary, hours) in separate sentences in email_body.',
            'review_format',
            'The application email combined the attachment mention with start-date, salary, or hours details in one sentence.',
        ))
    if letter_opening:
        ignore = tuple(filter(None, (title, company)))
        email_ngrams = editorial.prose_ngrams(first_email_paragraph, size=6, ignore_phrases=ignore)
        letter_ngrams = editorial.prose_ngrams(letter_opening, size=6, ignore_phrases=ignore)
        first_letter_sentence = editorial.sentences(letter_opening)[0] if editorial.sentences(letter_opening) else ''
        if (email_ngrams & letter_ngrams) or (
            first_email_sentence and first_letter_sentence
            and editorial.near_duplicate(first_email_sentence, first_letter_sentence)
        ):
            issues.append(_ProseIssue(
                'letter_email_duplicates_letter',
                'Paragraph 1 of email_body duplicates Paragraph 1 of the cover letter; use fresh wording distinct from the cover letter opening.',
                'review_style',
                'The application email opening duplicates the cover letter opening.',
            ))
    for emp_label in former_companies:
        emp_key = editorial.employer_key(emp_label, '')
        if not emp_key or len(emp_key) < 4:
            continue
        emp_pat = re.compile(r'(?<!\w)' + r'[\W_]+'.join(map(re.escape, emp_key.split())) + r'(?!\w)', re.I)
        if emp_pat.search(email_body_text):
            issues.append(_ProseIssue(
                'letter_email_mentions_past_employer',
                f'Do not mention previous employers ({emp_label}) in email_body; keep work history and motivation in the cover letter.',
                'review_style',
                f'The application email mentions a previous employer ({emp_label}); keep work history in the cover letter.',
            ))
            break
    return issues


def _letter_email_issues(letter: LetterDocument, base: CvDocument, title: str, company: str) -> list[_ProseIssue]:
    if not letter.email_body.strip():
        return []
    email_paragraphs = [p for p in re.split(r'\n\s*\n', letter.email_body.strip()) if p.strip()]
    hyphen_names = tuple(dict.fromkeys(
        item for item in (
            company,
            *(entry.locked.company for section in base.sections for entry in section.entries if entry.locked),
        )
        if item and '-' in item
    ))
    return _email_body_issues(
        email_paragraphs,
        name=letter.signature,
        language=letter.language,
        title=title or letter.subject.text,
        company=company,
        letter_opening=letter.paragraphs[0].text if letter.paragraphs else '',
        hyphen_names=hyphen_names,
        former_companies=_former_work_companies(base, company),
    )


def _normalize_email_patch_text(raw: str, salutation_text: str, language: DocumentLanguage) -> str:
    parts = [_plain(part, 1500) for part in re.split(r'\n\s*\n', str(raw or '').strip()) if part.strip()]
    if language == 'de' and parts:
        parts[0] = editorial.normalize_de_salutation_opening(salutation_text, parts[0])
    return '\n\n'.join(parts)[:2000]


def _letter_draft(
    output: dict, inp: PreparationInput, base: CvDocument, cv: CvDocument | None = None,
    *, sparse: bool = False, extra_issues: list[_ProseIssue] | None = None,
    min_body_words: int | None = None, email_allowed: bool = True,
) -> LetterDocument:
    reply = _LetterResponse.model_validate(output)
    if not reply.paragraphs:
        raise _InvalidResponse(
            'Return 3–5 paragraphs total: 2–4 body paragraphs and the final closing sentence.',
            code='letter_paragraph_count',
        )
    paragraphs = [
        _ai(f'u-letter-p{i}', item, role=item.role) for i, item in enumerate(reply.paragraphs, 1)
    ]
    body_words = sum(len(unit.text.split()) for unit in paragraphs)
    paragraphs.append(_ai('u-letter-closing', _SourcedText(text=reply.closing.text, sources=['job']), role='close'))
    company = ' '.join(str(inp.job.get('company_name') or '').split())
    company = re.sub(r'\s*\([^()]*\)\s*$', '', company).strip()[:200]
    title = _clean_letter_subject_title(inp, cv, base)
    name = _sender_name(base.header.name)
    salutation_text = _salutation(inp, company, reply.contact_name)
    if inp.language == 'de' and paragraphs:
        paragraphs[0].text = editorial.normalize_de_salutation_opening(salutation_text, paragraphs[0].text)
    hyphen_names = tuple(dict.fromkeys(
        item for item in (
            company,
            *(entry.locked.company for section in base.sections for entry in section.entries if entry.locked),
        )
        if item and '-' in item
    ))
    email_issues: list[_ProseIssue] = []
    email_body_text = ''
    if email_allowed and reply.email_body is not None:
        email_paragraphs = [
            ' '.join(str(part).split())
            for part in reply.email_body.paragraphs
            if isinstance(part, str) and str(part).strip()
        ]
        if inp.language == 'de' and email_paragraphs:
            email_paragraphs[0] = editorial.normalize_de_salutation_opening(salutation_text, email_paragraphs[0])
        email_body_text = '\n\n'.join(email_paragraphs)[:2000]
        email_issues = _email_body_issues(
            email_paragraphs,
            name=name,
            language=inp.language,
            title=title or str(inp.job.get('title') or ''),
            company=company,
            letter_opening=paragraphs[0].text if paragraphs else '',
            hyphen_names=hyphen_names,
            former_companies=_former_work_companies(base, company),
        )
    ref_code = _extract_posting_reference(
        f"{inp.job.get('title') or ''}\n{inp.job.get('description') or ''}"
    )
    if title:
        base_subject = editorial.format_application_subject(title, inp.language, max_length=MAX_UNIT_TEXT)
        subject_text = editorial.format_application_subject(
            title, inp.language, ref_code=ref_code, max_length=MAX_UNIT_TEXT,
        )
        if _applicant_form_of_address(inp):
            proposed_subject = ' '.join(reply.subject.text.split())
            if _is_gendered_title_variant(base_subject, proposed_subject):
                subject_text = editorial.format_application_subject(
                    proposed_subject, inp.language, ref_code=ref_code, max_length=MAX_UNIT_TEXT,
                )
            elif _is_gendered_title_variant(subject_text, proposed_subject):
                subject_text = proposed_subject
        subject = Unit(id='u-letter-subject', text=subject_text[:MAX_UNIT_TEXT], sources=['job'])
    else:
        subject_text = _plain(reply.subject.text)
        if ref_code and ref_code.casefold() not in subject_text.casefold():
            ref_label = f'Kennziffer {ref_code}' if inp.language == 'de' else f'Ref. {ref_code}'
            suffix = f' ({ref_label})'
            subject_text = f'{subject_text[:MAX_UNIT_TEXT - len(suffix)].rstrip()}{suffix}'
        subject = Unit(id='u-letter-subject', text=subject_text[:MAX_UNIT_TEXT], origin='ai', sources=['job'])
    letter = LetterDocument(
        language=inp.language, page='a4',
        sender={'name': name, 'lines': _letter_sender_lines(base.header.contacts)},
        place_date=_date_line(inp, base),
        subject=subject,
        salutation=Unit(id='u-letter-salutation', text=salutation_text),
        paragraphs=paragraphs, closing=Unit(id='u-letter-signoff',
                                           text='Mit freundlichen Grüßen' if inp.language == 'de' else 'Kind regards,'),
        signature=name,
        email_body=email_body_text,
    )
    issues: list[_ProseIssue] = [
        *(issue for issue in email_issues if issue.code in _EMAIL_BLOCKING_CODES),
        *(extra_issues or ()),
    ]
    if not (1 if sparse else 2) <= len(reply.paragraphs) <= 4:
        issues.append(_ProseIssue(
            'letter_paragraph_count',
            f'Returned {len(reply.paragraphs)} body paragraphs; return 2 to 4 body paragraphs total (`motivation` + 1 or 2 directly relevant non-null slots in `examples` + optional `fit`) plus the closing sentence.',
            'review_format',
            'The letter body should contain 2 to 4 paragraphs plus a closing sentence.',
        ))
    if reply.paragraphs[0].role != 'motivation' or any(p.role == 'motivation' for p in reply.paragraphs[1:]):
        issues.append(_ProseIssue(
            'letter_motivation_position',
            'Open with one focused opening paragraph (Paragraph 1, role="motivation"), then give 1 or 2 relevant examples.',
            'review_format',
            'The letter should open with a single motivation paragraph.',
        ))
    if min_body_words is None:
        example_count = sum(1 for p in reply.paragraphs if p.role in ('experience', 'education'))
        effective_min_words = (
            0 if sparse
            else (_MIN_SINGLE_EXAMPLE_BODY_WORDS if example_count == 1 and len(reply.paragraphs) <= 3 else _MIN_LETTER_BODY_WORDS)
        )
    else:
        effective_min_words = min_body_words
    if not effective_min_words <= body_words <= _MAX_LETTER_BODY_WORDS:
        issues.append(_ProseIssue(
            'letter_word_count',
            f'Body has {body_words} words; keep the body between {effective_min_words} and {_MAX_LETTER_BODY_WORDS} words (roughly 220 to 320 total words with two stories, or 140 to 220 body words for a focused single-example letter). Deepen concrete verified details rather than padding with a weak second employer or coursework.',
            'review_format',
            f'The letter body length is outside the {effective_min_words} to {_MAX_LETTER_BODY_WORDS} word range.',
        ))
    issues.extend(issue for issue in _letter_prose_issues(letter, cv if cv is not None else base, base, company, profile=inp.profile)
                  if issue.code in _BLOCKING_PROSE_CODES)
    if issues:
        codes = tuple(dict.fromkeys(issue.code for issue in issues))
        message = ' '.join(dict.fromkeys(issue.retry_message for issue in issues))
        raise _InvalidResponse(
            message, code=codes[0], codes=codes, candidate=letter, issues=tuple(issues),
        )
    return letter


def _snapshot_sources(doc: Document, evidence: dict[str, str], inp: PreparationInput) -> None:
    ids = dict.fromkeys(source for unit in walk_units(doc) if unit.origin == 'ai' for source in unit.sources)
    source_texts = {source: evidence[source][:13000] for source in ids if source in evidence}
    if 'job' in ids:
        source_texts['job'] = '\n'.join(
            str(inp.job[key]).strip()
            for key in ('title', 'company_name', 'location', 'company_profile', 'company_research', 'description')
            if inp.job.get(key)
        )[:13000]
    doc.review_sources = source_texts


def _cv_structure(doc: CvDocument) -> dict:
    return {
        'contacts': [contact.kind for contact in doc.header.contacts if contact.text.strip()],
        'sections': [
            {
                'id': section.id,
                'kind': section.kind,
                'title': section.title,
                'layout': section.layout,
                'entries': [
                    {
                        'entry_id': entry.id,
                        'kind': entry.kind,
                        'company': entry.locked.company,
                        'title': entry.locked.title,
                        'start': entry.locked.start,
                        'end': entry.locked.end,
                        'current': entry.locked.current,
                    }
                    for entry in section.entries
                ],
            }
            for section in doc.sections
        ],
    }


def _units(doc: Document, *, include_empty_headline: bool = False) -> list[dict]:
    context = {}
    if isinstance(doc, CvDocument):
        for section in doc.sections:
            for unit in section.units:
                context[unit.id] = {'section': section.kind, 'section_title': section.title}
            for entry in section.entries:
                for unit in entry.intro + entry.units:
                    context[unit.id] = {'section': section.kind, 'section_title': section.title,
                                        'entry_id': entry.id, 'company': entry.locked.company,
                                        'title': entry.locked.title}
    return [
        {**unit.model_dump(exclude={'original_text', 'ai_edited', 'reviewed_text'}), 'context': context.get(unit.id, {})}
        for unit in walk_units(doc)
        if include_empty_headline or not (isinstance(doc, CvDocument) and unit is doc.headline and not unit_full_text(unit))
    ]


def _ground(doc: Document, evidence: dict, inp: PreparationInput, base: CvDocument) -> list[Finding]:
    return check_document(doc, evidence, language=inp.language, profile=inp.profile, base_cv=base, job=inp.job)


def _high(findings: list[Finding]) -> set[tuple]:
    return {(f.unit_id, f.code, f.message) for f in findings if f.severity == 'high'}


def _email_probe(letter: LetterDocument, text: str, sources: list[str]) -> LetterDocument:
    bounded_sources = list(dict.fromkeys(sources))[:32]
    return letter.model_copy(update={
        'subject': letter.subject.model_copy(update={'origin': 'source'}),
        'salutation': letter.salutation.model_copy(update={'origin': 'source'}),
        'closing': letter.closing.model_copy(update={'origin': 'source'}),
        'paragraphs': [
            Unit(
                id=_EMAIL_UNIT_ID,
                text=' '.join(text.split())[:MAX_UNIT_TEXT],
                origin='ai',
                sources=bounded_sources,
                role='motivation',
            ),
        ],
    })


def _extract_exact_claim(raw_claim: str, unit_text: str) -> str:
    claim = raw_claim.strip()
    if not claim or not unit_text:
        return ''
    if claim in unit_text:
        return claim
    unquoted = claim.strip('"\'„“‚‘«»`').strip()
    if unquoted and unquoted in unit_text:
        return unquoted
    return ''


def _valid_replacement_shape(doc: Document, unit: Unit, text: str) -> bool:
    old_words = len(unit.text.split())
    new_words = len(text.split())
    if isinstance(doc, LetterDocument) and old_words >= 15:
        if not re.search(r'[.!?][)"\'“”»]*\s*$', text):
            return False
        if new_words < max(8, old_words // 3):
            return False
    elif isinstance(doc, CvDocument) and old_words >= 12:
        if new_words < max(4, old_words // 3):
            return False
    return True


def _review(
    output: dict, docs: dict[DocumentKind, Document], ground: Callable[[Document], list[Finding]],
    base: CvDocument, evidence: dict[str, str], posting: str, company: str = '',
    *, forbid_semicolons: bool = False, title: str = '', email_sources: list[str] | None = None,
    email_allowed: bool = True, skip_edits_for: set[DocumentKind] | frozenset[DocumentKind] = frozenset(),
) -> tuple[dict, list[Finding], list[dict], int]:
    reply = _ReviewEnvelope.model_validate(output)
    docs = docs.copy()
    review_findings: list[Finding] = []
    review_finding_targets: list[tuple[DocumentKind, str | None]] = []
    finding_email_replacements: list[str] = []
    patch_findings: list[Finding] = []
    applied: list[dict] = []
    touched: set[tuple[DocumentKind, str]] = set()
    patched_targets: set[tuple[DocumentKind, str]] = set()
    malformed = 0
    locked_cv_education = _education_unit_ids(docs['cv']) if isinstance(docs.get('cv'), CvDocument) else set()
    hyphen_names = tuple(dict.fromkeys(
        item for item in (
            company,
            *(entry.locked.company for section in base.sections for entry in section.entries if entry.locked),
        )
        if item and '-' in item
    ))
    letter_doc = docs.get('letter') if isinstance(docs.get('letter'), LetterDocument) else None
    effective_email_sources = list(dict.fromkeys(
        email_sources
        if email_sources
        else ([*(s for p in letter_doc.paragraphs for s in p.sources), 'job'] if letter_doc else ['job'])
    ))[:32]
    former_companies = _former_work_companies(base, company)

    def _try_apply_email_edit(raw_text: str, edit_kind: str) -> bool:
        doc = docs['letter']
        if not isinstance(doc, LetterDocument) or not doc.email_body.strip():
            return False
        key = ('letter', _EMAIL_UNIT_ID)
        if 'letter' in skip_edits_for or key in touched:
            return False
        text = _normalize_email_patch_text(raw_text, doc.salutation.text, doc.language)
        if not text or text == doc.email_body:
            return False
        old_paragraphs = [p for p in re.split(r'\n\s*\n', doc.email_body.strip()) if p.strip()]
        new_paragraphs = [p for p in re.split(r'\n\s*\n', text.strip()) if p.strip()]
        letter_opening = doc.paragraphs[0].text if doc.paragraphs else ''
        effective_title = title or doc.subject.text
        old_email_issues = {
            issue.code for issue in _email_body_issues(
                old_paragraphs, name=doc.signature, language=doc.language,
                title=effective_title, company=company, letter_opening=letter_opening,
                hyphen_names=hyphen_names, former_companies=former_companies,
            ) if issue.code in _EMAIL_ALL_CODES
        }
        new_email_issues = {
            issue.code for issue in _email_body_issues(
                new_paragraphs, name=doc.signature, language=doc.language,
                title=effective_title, company=company, letter_opening=letter_opening,
                hyphen_names=hyphen_names, former_companies=former_companies,
            ) if issue.code in _EMAIL_ALL_CODES
        }
        old_ground = _high(ground(_email_probe(doc, doc.email_body, effective_email_sources)))
        new_ground = _high(ground(_email_probe(doc, text, effective_email_sources)))
        if (not (new_email_issues - old_email_issues)
                and not (new_ground - old_ground)
                and not _drops_sensitive_letter_fact(doc.email_body, text)):
            docs['letter'] = doc.model_copy(update={'email_body': text})
            touched.add(key)
            applied.append({'document': 'letter', 'unit_id': _EMAIL_UNIT_ID, 'kind': edit_kind})
            return True
        return False

    def _try_apply_unit_edit(kind: DocumentKind, unit: Unit, text: str, edit_kind: str) -> bool:
        doc = docs[kind]
        key = (kind, unit.id)
        if kind in skip_edits_for or key in touched:
            return False
        if kind == 'cv' and unit.id in locked_cv_education:
            return False
        if unit.origin != 'ai' or unit.hidden or text == unit.text:
            return False
        candidate = apply_patch(doc, unit.id, text, 'ai')
        if (_valid_review_edit(candidate, docs, unit, base, evidence, posting, company,
                               forbid_semicolons=forbid_semicolons)
                and not _high(ground(candidate)) - _high(ground(doc))):
            docs[kind] = candidate
            touched.add(key)
            applied.append({'document': kind, 'unit_id': unit.id, 'kind': edit_kind})
            return True
        return False

    for item in reply.findings:
        try:
            if not isinstance(item, dict):
                malformed += 1
                continue
            normalized_item = {'claim': '', 'replacement': '', **item}
            if not normalized_item.get('claim') and isinstance(normalized_item.get('quote'), str):
                normalized_item['claim'] = normalized_item['quote']
            normalized_item.pop('quote', None)
            if normalized_item.get('category') == 'content':
                normalized_item['category'] = 'coverage'
            review = _ReviewFinding.model_validate(normalized_item)
            if review.document == 'letter' and review.unit_id == _EMAIL_UNIT_ID:
                if not email_allowed:
                    continue
                if isinstance(docs.get('letter'), LetterDocument) and bool(docs['letter'].email_body.strip()):
                    email_text = docs['letter'].email_body
                    claim = _extract_exact_claim(review.claim, email_text)
                    review_findings.append(_finding(
                        'letter', f'review_{review.category}', _plain(review.message, 500),
                        unit_id=None, severity=review.severity, suggestion=review.suggestion,
                        claim=claim, replacement='',
                    ))
                    review_finding_targets.append(('letter', _EMAIL_UNIT_ID))
                    finding_email_replacements.append(review.replacement.strip())
                    continue
            unit = unit_by_id(docs[review.document], review.unit_id) if review.unit_id is not None else None
            if review.unit_id is not None and unit is None:
                review_findings.append(_finding(review.document, 'review_format', 'The review referred to an unknown unit.'))
                review_finding_targets.append((review.document, None))
                finding_email_replacements.append('')
                continue
            claim = _extract_exact_claim(review.claim, unit.text) if unit else ''
            replacement = ' '.join(review.replacement.split())
            if (len(replacement) > MAX_UNIT_TEXT or not unit or unit.origin != 'ai'
                    or '\x00' in replacement or re.search(r'[\ud800-\udfff]', replacement)):
                replacement = ''
            review_findings.append(_finding(
                review.document, f'review_{review.category}', _plain(review.message, 500),
                unit_id=review.unit_id, severity=review.severity, suggestion=review.suggestion,
                claim=claim, replacement=replacement,
            ))
            review_finding_targets.append((review.document, review.unit_id))
            finding_email_replacements.append('')
        except (ValidationError, _InvalidResponse):
            malformed += 1
    for item in reply.patches:
        try:
            proposed = _ReviewPatch.model_validate(item)
            kind = proposed.document
            doc = docs[kind]
            if kind == 'letter' and proposed.unit_id == _EMAIL_UNIT_ID and not email_allowed:
                continue
            if kind in skip_edits_for:
                continue
            is_email_patch = (
                kind == 'letter'
                and proposed.unit_id == _EMAIL_UNIT_ID
                and isinstance(doc, LetterDocument)
                and bool(doc.email_body.strip())
            )
            text = (
                _normalize_email_patch_text(proposed.text, doc.salutation.text, doc.language)
                if is_email_patch else _plain(proposed.text)
            )
        except (ValidationError, _InvalidResponse):
            malformed += 1
            continue
        patched_targets.add((kind, proposed.unit_id))
        if is_email_patch:
            if text == doc.email_body:
                continue
            if proposed.kind in ('rephrase', 'shorten') and _try_apply_email_edit(proposed.text, proposed.kind):
                continue
            code = 'review_coverage' if proposed.kind == 'content' else 'review_style'
            patch_findings.append(_finding('letter', code, 'Review suggested a manual wording change for the application email.',
                                           unit_id=None, suggestion=text, replacement=''))
            continue
        unit = unit_by_id(doc, proposed.unit_id)
        if unit is None:
            patch_findings.append(_finding(kind, 'review_format', 'The review proposed a patch for an unknown unit.'))
            continue
        if kind == 'cv' and unit.id in locked_cv_education:
            continue
        if (isinstance(doc, LetterDocument) and doc.language == 'de'
                and doc.paragraphs and unit.id == doc.paragraphs[0].id):
            text = editorial.normalize_de_salutation_opening(doc.salutation.text, text)
        if text == unit.text:
            continue
        if proposed.kind in ('rephrase', 'shorten') and _try_apply_unit_edit(kind, unit, text, proposed.kind):
            continue
        code = 'review_coverage' if proposed.kind == 'content' else 'review_style'
        patch_findings.append(_finding(kind, code, 'Review suggested a manual wording change.',
                                       unit_id=unit.id, suggestion=text, replacement=text if unit.origin == 'ai' else ''))

    applied_replacement_targets: set[tuple[DocumentKind, str]] = set()
    for finding, target, raw_email_replacement in zip(
        review_findings, review_finding_targets, finding_email_replacements, strict=True,
    ):
        kind, unit_id = target
        if unit_id is None or target in patched_targets or target in touched or kind in skip_edits_for:
            continue
        auto_eligible = (
            finding.code in {'review_style', 'review_coverage', 'review_format'}
            or (finding.code == 'review_grounding' and finding.severity == 'high')
        )
        if not auto_eligible:
            continue
        if target == ('letter', _EMAIL_UNIT_ID):
            if not raw_email_replacement:
                continue
            doc = docs['letter']
            if not isinstance(doc, LetterDocument):
                continue
            normalized_email = _normalize_email_patch_text(raw_email_replacement, doc.salutation.text, doc.language)
            if finding.code == 'review_grounding' and finding.claim and finding.claim.casefold() in normalized_email.casefold():
                continue
            if _try_apply_email_edit(raw_email_replacement, 'replacement'):
                applied_replacement_targets.add(target)
            continue
        if not finding.replacement:
            continue
        doc = docs[kind]
        unit = unit_by_id(doc, unit_id)
        if unit is None:
            continue
        try:
            text = _plain(finding.replacement)
        except _InvalidResponse:
            continue
        if (isinstance(doc, LetterDocument) and doc.language == 'de'
                and doc.paragraphs and unit.id == doc.paragraphs[0].id):
            text = editorial.normalize_de_salutation_opening(doc.salutation.text, text)
        if not _valid_replacement_shape(doc, unit, text):
            continue
        if finding.code == 'review_grounding' and finding.claim and finding.claim.casefold() in text.casefold():
            continue
        if _try_apply_unit_edit(kind, unit, text, 'replacement'):
            applied_replacement_targets.add(target)

    post_edit_grounding: dict[DocumentKind, list[Finding]] = {}

    def _unit_grounding_clean(target: tuple[DocumentKind, str | None], edited_text: str) -> bool:
        kind, unit_id = target
        if target == ('letter', _EMAIL_UNIT_ID):
            doc = docs['letter']
            if not isinstance(doc, LetterDocument):
                return False
            return not _high(ground(_email_probe(doc, edited_text, effective_email_sources)))
        if kind not in post_edit_grounding:
            post_edit_grounding[kind] = ground(docs[kind])
        return not any(f.unit_id == unit_id and f.severity == 'high' for f in post_edit_grounding[kind])

    kept_findings = []
    for finding, target in zip(review_findings, review_finding_targets, strict=True):
        if target in touched:
            if finding.severity != 'high' and finding.code in {'review_style', 'review_coverage'}:
                continue
            if finding.claim:
                if target == ('letter', _EMAIL_UNIT_ID):
                    edited_text = docs['letter'].email_body
                else:
                    edited = unit_by_id(docs[finding.document], finding.unit_id)
                    edited_text = edited.text if edited else ''
                if edited_text and len(finding.claim) >= 2 and finding.claim.casefold() not in edited_text.casefold():
                    if finding.code == 'review_grounding' and finding.severity == 'high' and _unit_grounding_clean(target, edited_text):
                        continue
                    finding.replacement = ''
                    finding.claim = ''
            if target in applied_replacement_targets:
                finding.replacement = ''
        kept_findings.append(finding)
    return docs, kept_findings + patch_findings, applied, malformed


def _drops_sensitive_letter_fact(old_text: str, new_text: str) -> bool:
    """Return True if an automatic review edit drops a verified permit, CEFR level, course, salary, hours, or date."""
    if _VISA_CLAIM_RE.search(old_text) and not _VISA_CLAIM_RE.search(new_text):
        return True
    old_cefr = {match.group(1).upper() for match in re.finditer(r'\b(A1|A2|B1|B2|C1|C2)\b', old_text)}
    new_cefr = {match.group(1).upper() for match in re.finditer(r'\b(A1|A2|B1|B2|C1|C2)\b', new_text)}
    if old_cefr - new_cefr:
        return True
    if _ONGOING_COURSE_FACT_RE.search(old_text) and not _ONGOING_COURSE_FACT_RE.search(new_text):
        return True
    if _NOTICE_CLAIM_RE.search(old_text) and not _NOTICE_CLAIM_RE.search(new_text):
        return True
    old_dates = {iso for _, iso in _extract_calendar_dates(old_text)}
    new_dates = {iso for _, iso in _extract_calendar_dates(new_text)}
    if old_dates - new_dates:
        return True
    if _SALARY_FACT_RE.search(old_text) and not _SALARY_FACT_RE.search(new_text):
        return True
    if _WEEKLY_HOURS_FACT_RE.search(old_text) and not _WEEKLY_HOURS_FACT_RE.search(new_text):
        return True
    return False


def _valid_review_edit(
    candidate: Document, docs: dict[DocumentKind, Document], unit: Unit,
    base: CvDocument, evidence: dict[str, str], posting: str, company: str,
    *, forbid_semicolons: bool = False,
) -> bool:
    if isinstance(candidate, CvDocument):
        expected_sentences = len(editorial.sentences(unit.text))
        min_profile_words = cv_format(base)['profile']['words']['min']
        old_profile_words = sum(
            len(editorial.words(u.text))
            for section in docs['cv'].sections if section.kind == 'profile'
            for u in section.units if not u.hidden
        )
        new_profile_words = sum(
            len(editorial.words(u.text))
            for section in candidate.sections if section.kind == 'profile'
            for u in section.units if not u.hidden
        )
        if old_profile_words >= min_profile_words and new_profile_words < min_profile_words:
            return False
        for section in candidate.sections:
            if section.kind == 'profile' and any(
                u.id == unit.id and len(editorial.sentences(u.text)) != expected_sentences
                for u in section.units
            ):
                return False

    cv = candidate if isinstance(candidate, CvDocument) else docs['cv']
    letter = candidate if isinstance(candidate, LetterDocument) else docs['letter']
    def blocking_keys(issues):
        return {(issue.code, issue.unit_id) for issue in issues if issue.code in _BLOCKING_PROSE_CODES}

    old_cv_all = _cv_prose_issues(docs['cv'], forbid_semicolons=forbid_semicolons)
    new_cv_all = _cv_prose_issues(cv, forbid_semicolons=forbid_semicolons)
    if blocking_keys(new_cv_all) - blocking_keys(old_cv_all):
        return False
    _cv_no_regress = frozenset({
        'cv_profile_voice',
        'cv_profile_repetition',
        'cv_profile_duplicate',
        'cv_profile_run_on',
        'cv_third_person',
        'cv_de_compound_hyphen',
        'cv_de_awkward_verb',
        'cv_de_clunky_profile_sentence',
        'cv_profile_language_level',
        'cv_profile_thin',
        'cv_repeated_opening_verb',
    })
    old_cv_style = {(issue.code, issue.unit_id) for issue in old_cv_all if issue.code in _cv_no_regress}
    new_cv_style = {(issue.code, issue.unit_id) for issue in new_cv_all if issue.code in _cv_no_regress}
    if new_cv_style - old_cv_style:
        return False
    old_letter_all = _letter_prose_issues(docs['letter'], docs['cv'], base, company)
    new_letter_all = _letter_prose_issues(letter, cv, base, company)
    old_letter_issues = blocking_keys(old_letter_all)
    new_letter_issues = blocking_keys(new_letter_all)
    if new_letter_issues - old_letter_issues:
        return False
    _no_regress = frozenset({
        'letter_duplicate_employer',
        'letter_cv_ngram_overlap',
        'letter_repeated_ending',
        'letter_repeated_phrase',
        'letter_repeated_motif',
        'letter_repeated_bridge',
        'letter_repeated_sentence',
        'letter_repeated_opening',
        'letter_conditional_count',
    })
    old_style = {(issue.code, issue.unit_id) for issue in old_letter_all if issue.code in _no_regress}
    new_style = {(issue.code, issue.unit_id) for issue in new_letter_all if issue.code in _no_regress}
    if new_style - old_style:
        return False
    if isinstance(candidate, LetterDocument):
        patched_unit = unit_by_id(candidate, unit.id)
        if patched_unit is not None and _drops_sensitive_letter_fact(unit.text, patched_unit.text):
            return False
        old_words = sum(
            len(u.text.split()) for u in docs['letter'].paragraphs if not u.hidden and u.role != 'close'
        )
        new_words = sum(
            len(u.text.split()) for u in candidate.paragraphs if not u.hidden and u.role != 'close'
        )
        example_count = sum(
            1 for u in docs['letter'].paragraphs if not u.hidden and u.role in ('experience', 'education')
        )
        min_words = _MIN_SINGLE_EXAMPLE_BODY_WORDS if example_count <= 1 else _MIN_LETTER_BODY_WORDS
        if old_words >= min_words and new_words < min_words:
            return False
    if isinstance(candidate, CvDocument):
        before = {(f.unit_id, f.message) for f in _qualifier_findings(docs['cv'], evidence)}
        after = {(f.unit_id, f.message) for f in _qualifier_findings(candidate, evidence)}
        if after - before:
            return False
        before_details = {f.unit_id for f in _detail_findings(docs['cv'], evidence)}
        after_details = {f.unit_id for f in _detail_findings(candidate, evidence)}
        if after_details - before_details:
            return False
        for section in candidate.sections:
            if section.kind == 'skills':
                updated = next((u for u in section.units if u.id == unit.id), None)
                if updated is not None:
                    if section.layout == 'inline':
                        return _supported_competency(updated, evidence, posting)
                    allowed = _skill_evidence_sources(evidence)
                    return bool(updated.sources) and all(key in allowed for key in updated.sources)
    return True


def _render(
    kind: DocumentKind, doc: Document, render: Callable[[str, dict], RenderResult] | None,
) -> tuple[dict, list[Finding]]:
    if render is None:
        return {}, []
    started = time.monotonic()
    try:
        result = render(kind, doc.model_dump())
    except Exception as error:
        return {'error': getattr(error, 'code', type(error).__name__),
                'seconds': round(time.monotonic() - started, 3)}, [
                    _finding(kind, 'review_format', 'PDF rendering could not be verified.', severity='high'),
                ]
    telemetry = {**result.telemetry, 'pages': result.pages, 'checks': result.checks,
                 'seconds': round(time.monotonic() - started, 3)}
    findings = []
    if result.page_limit_exceeded:
        findings.append(_finding(kind, 'extra_page', f'The PDF spans {result.pages} pages.', severity='medium'))
    elif telemetry.get('overflow_px', 0) > 0:
        findings.append(_finding(kind, 'overflow', 'The document may overflow the page limit.'))
    for unit_id in telemetry.get('beyond_limit_units', [])[:5]:
        if unit_by_id(doc, unit_id) is not None:
            findings.append(_finding(kind, 'overflow', 'This unit extends past the page limit.', unit_id=unit_id))
    for check in result.checks:
        if check['status'] == 'failed':
            findings.append(_finding(kind, 'review_format', f'PDF check failed: {check["code"]}.',
                                     severity='high'))
    return telemetry, findings


def _numbered(findings: list[Finding]) -> list[dict]:
    counts: Counter = Counter()
    result = []
    for finding in findings:
        kind = finding.document
        counts[kind] += 1
        result.append({**finding.model_dump(), 'id': f'f-{kind}-{counts[kind]}'})
    return result


def _load(hooks: StageHooks, key: str, model: type[_Checkpoint]):
    stored = hooks.load(key)
    if stored is not None:
        try:
            return model.model_validate(stored)
        except ValidationError:
            pass
    return None


def prepare_documents(
    inp: PreparationInput, generate: Generate, hooks: StageHooks,
    render: Callable[[str, dict], RenderResult] | None = None,
) -> PreparationResult:
    base = CvDocument.model_validate(inp.base_cv)
    evidence = build_evidence(base, inp.profile)
    posting = ' '.join(str(inp.job.get(key) or '') for key in ('title', 'description'))
    company = ' '.join(str(inp.job.get('company_name') or '').split())
    digest = _input_digest(inp, base, evidence)
    stages = {}
    renders = {}
    applied = []
    malformed = 0

    def ground(doc: Document) -> list[Finding]:
        return _ground(doc, evidence, inp, base)

    def require_grounding(doc: Document) -> None:
        findings = [finding for finding in ground(doc) if finding.severity == 'high']
        qualifiers = _qualifier_findings(doc, evidence) if isinstance(doc, CvDocument) else []
        codes = tuple(dict.fromkeys([f.code for f in findings] +
                                    (['unsupported_qualifier'] if qualifiers else [])))
        if codes:
            instructions = ' '.join(dict.fromkeys(f.suggestion for f in findings + qualifiers))
            raise _InvalidResponse(instructions, codes=codes)

    def accept_grounded(build: Callable, output: dict):
        try:
            result = build(output)
        except _InvalidResponse as error:
            if error.candidate is not None:
                doc = error.candidate[0] if isinstance(error.candidate, tuple) else error.candidate
                require_grounding(doc)
            raise
        require_grounding(result[0] if isinstance(result, tuple) else result)
        return result

    def commit(key, checkpoint: _Checkpoint | None, docs, findings) -> None:
        _check_cancelled(hooks.cancelled)
        outputs = [(kind, doc.model_dump(), _numbered([f for f in findings if f.document == kind]))
                   for kind, doc in docs.items()]
        hooks.commit(key, checkpoint.model_dump() if checkpoint is not None else None, outputs)

    def start(stage: str) -> tuple[float, str, dict]:
        _check_cancelled(hooks.cancelled)
        hooks.stage(stage)
        stats = stages[stage] = {'attempts': 0}
        return time.monotonic(), f'{stage}:{digest}', stats

    def complete(stats: dict, started: float, state: str) -> dict:
        stats.update(state=state, seconds=round(time.monotonic() - started, 3))
        return {name: stats[name] for name in ('attempts', 'seconds')}

    def resume(stats: dict, checkpoint: _Checkpoint, *, fallback: bool = False) -> None:
        stats.update(state='fallback' if fallback else 'resumed',
                     attempts=checkpoint.attempts, seconds=checkpoint.seconds)

    forbid_semicolons = _forbids_cv_semicolons(inp.profile)
    email_allowed = posting_allows_email(posting)

    started, key, stats = start('cv')
    targets = posting_targets(inp)
    checkpoint = _load(hooks, key, _CvCheckpoint)
    cv_state = 'completed'
    if checkpoint is not None:
        cv, cv_findings, renders['cv'] = checkpoint.document, checkpoint.findings, checkpoint.render
        draft_findings = checkpoint.draft_findings
        plan = checkpoint.keyword_plan
        cv_state = 'fallback' if checkpoint.fallback else 'completed'
        resume(stats, checkpoint, fallback=checkpoint.fallback)
    else:
        plan = keywords.keyword_plan(base, evidence, targets, str(inp.job.get('description') or ''))
        entries, cv_response, slot_map = _cv_contract(base, evidence)
        skills = _skills_prompt_payload(base, evidence)
        extra_blocks: dict = {}
        education_entries = _fixed_education_entries(base, evidence)
        if education_entries:
            extra_blocks['education'] = education_entries
        project_sections = [
            {'section_id': s.id, 'title': s.title, 'units': [u.model_dump() for u in s.units if not u.hidden]}
            for s in base.sections if _is_reorderable_project_section(s)
        ]
        if project_sections:
            extra_blocks['project_sections'] = project_sections
        base_profile_section = next((s for s in base.sections if s.kind == 'profile'), None)
        base_profile_text = ' '.join(
            u.text.strip() for u in (base_profile_section.units if base_profile_section else [])
            if not u.hidden and u.text.strip()
        )
        if base_profile_text:
            extra_blocks['base_profile_reference'] = base_profile_text[:600]
        cv_evidence = {
            k: v for k, v in evidence.items()
            if k not in _LETTER_ONLY_SOURCES and not k.startswith(('cv:profile:', TOPIC_SOURCE_PREFIX))
        }
        prompt = _prompt('cv', inp, cv_evidence, targets=targets, keyword_plan=plan, format=cv_format(base),
                         entries=entries, skills=skills, summary_evidence=_standalone_evidence(base, evidence),
                         **extra_blocks)
        last_render = None
        nudged_bullet_tailoring = False

        def accept_cv(output: dict):
            nonlocal last_render, nudged_bullet_tailoring
            doc, findings = accept_grounded(
                lambda reply: _cv_from_slots(
                    reply, cv_response, slot_map, base,
                    forbid_semicolons=forbid_semicolons,
                    target_title=str(inp.job.get('title') or ''),
                    evidence=cv_evidence,
                ),
                output,
            )
            if not nudged_bullet_tailoring and slot_map:
                high_kept = _untailored_high_relevance_bullets(output, doc, slot_map)
                if high_kept is not None:
                    nudged_bullet_tailoring = True
                    sample_ids = ', '.join(high_kept[:6])
                    issue = _ProseIssue(
                        'cv_no_bullet_tailoring',
                        f'No experience bullets were tailored: every bullet was kept verbatim, '
                        f'including high-relevance bullets ({sample_ids}). Rewrite the most relevant bullets to '
                        'mirror this posting\'s core duties and terminology (preserving all verified facts, '
                        'numbers, chronology, and the base CV\'s register) instead of customizing only the profile.',
                        'review_coverage',
                        'No experience bullets were tailored for this posting.',
                        unit_id=high_kept[0],
                    )
                    raise _InvalidResponse(
                        issue.retry_message, code=issue.code,
                        candidate=(doc, findings), issues=(issue,),
                    )
            stats['keywords'] = keyword_coverage(output, doc)
            stats['bullets'] = _bullet_tailoring_stats(doc, slot_map)
            telemetry, render_findings = _render('cv', doc, render)
            last_render = (doc, telemetry, render_findings)
            if any(finding.code == 'extra_page' for finding in render_findings):
                issue = _ProseIssue(
                    'cv_page_limit',
                    'The rendered CV exceeded two pages. Shorten bullets first while keeping the profile '
                    'within FORMAT.profile.words and eliminating redundant wording. Retain every bullet, '
                    'project and quantified result.',
                    'extra_page',
                    'The CV draft exceeded two pages.',
                )
                raise _InvalidResponse(issue.retry_message, code=issue.code,
                                       candidate=(doc, findings), issues=(issue,))
            return doc, findings

        cv_outcome = _generate(generate, prompt, cv_response, accept_cv,
                               stats, hooks.cancelled, return_best=True)
        if isinstance(cv_outcome, _Fallback):
            cv, base_draft_findings = cv_outcome.candidate
            _check_cv_coverage(cv, base, restore=True)
            draft_findings = base_draft_findings + _issues_to_findings(
                'cv', [issue for issue in cv_outcome.issues
                       if issue.code not in _BLOCKING_PROSE_CODES and issue.code != 'cv_page_limit'],
            )
            stats['error'] = 'invalid_response'
            cv_state = 'fallback'
        else:
            cv, draft_findings = cv_outcome
        if last_render is not None and cv == last_render[0]:
            _, renders['cv'], render_findings = last_render
        else:
            renders['cv'], render_findings = _render('cv', cv, render)
        cv_findings = (
            draft_findings
            + _keyword_findings(plan, cv)
            + _issues_to_findings('cv', _cv_prose_issues(cv, forbid_semicolons=forbid_semicolons))
            + _detail_findings(cv, evidence)
            + _qualifier_findings(cv, evidence)
            + ground(cv)
            + render_findings
        )
        timing = complete(stats, started, cv_state)
        _snapshot_sources(cv, evidence, inp)
        saved = _CvCheckpoint(document=cv, findings=cv_findings, draft_findings=draft_findings,
                              keyword_plan=plan, render=renders['cv'], fallback=cv_state == 'fallback', **timing)
        commit(key, saved, {'cv': cv}, cv_findings)

    started, key, stats = start('letter')
    cv_digest = _digest(cv.model_dump())
    checkpoint = _load(hooks, key, _LetterCheckpoint)
    letter_non_prose_findings: list[Finding] = []
    letter_email_sources: list[str] = []
    letter_example_duties: dict[str, str] = {}
    job_title = str(inp.job.get('title') or '')
    if checkpoint is not None and checkpoint.cv_digest == cv_digest:
        letter, letter_findings, renders['letter'] = checkpoint.document, checkpoint.findings, checkpoint.render
        letter_non_prose_findings = checkpoint.non_prose_findings
        letter_email_sources = list(checkpoint.email_sources)
        letter_example_duties = dict(checkpoint.example_duties)
        resume(stats, checkpoint, fallback=checkpoint.fallback)
    else:
        groups, response = _letter_contract(
            base, evidence, posting=posting, targets=targets, profile=inp.profile,
            email_allowed=email_allowed,
        )
        letter_ev = _letter_evidence(base, evidence, posting=posting, targets=targets, profile=inp.profile)
        letter_sources = set(letter_ev)
        for group in groups.values():
            letter_sources.update(group['supplemental'])
            for entry in group['entries'].values():
                letter_sources.update(entry['facts'])
                letter_sources.update(entry.get('supplemental', ()))
        prompt = _prompt('letter', inp, letter_ev, targets=targets,
                         keyword_plan=[item for item in plan if item['source'] in letter_sources],
                         email_allowed=email_allowed,
                         work_slots=_work_slots(groups), example_slots=groups)
        last_letter_render = None
        email_sources_by_doc: dict[str, list[str]] = {}
        duties_by_doc: dict[str, dict[str, str]] = {}

        def accept_letter(reply: dict) -> LetterDocument:
            nonlocal last_letter_render
            raw_email = reply.get('email_body') if email_allowed else None
            current_email_sources: list[str] = []
            if isinstance(raw_email, dict) and isinstance(raw_email.get('sources'), list):
                current_email_sources = list(dict.fromkeys([
                    *(str(s) for s in raw_email['sources'] if isinstance(s, str)),
                    'job',
                ]))[:32]
            example_duties: dict[str, str] = {}
            try:
                doc = accept_grounded(
                    lambda output: _letter_from_slots(
                        output, response, groups, evidence, inp, base, cv,
                        duty_map=example_duties, email_allowed=email_allowed,
                    ),
                    reply,
                )
            except _InvalidResponse as error:
                if isinstance(error.candidate, LetterDocument):
                    cand_digest = _digest(error.candidate.model_dump())
                    email_sources_by_doc[cand_digest] = current_email_sources
                    duties_by_doc[cand_digest] = dict(example_duties)
                raise
            doc_digest = _digest(doc.model_dump())
            email_sources_by_doc[doc_digest] = current_email_sources
            duties_by_doc[doc_digest] = dict(example_duties)
            telemetry, render_findings = _render('letter', doc, render)
            last_letter_render = (doc, telemetry, render_findings)
            if any(finding.code == 'extra_page' for finding in render_findings):
                body_words = sum(
                    len(u.text.split()) for u in doc.paragraphs if not u.hidden and u.role != 'close'
                )
                total_words = sum(len(u.text.split()) for u in doc.paragraphs if not u.hidden)
                pages = telemetry.get('pages', 2)
                issue = _ProseIssue(
                    'letter_page_limit',
                    f'The rendered cover letter spilled onto {pages} pages ({body_words} body words, {total_words} total words). '
                    'Shorten the letter so it fits cleanly on 1 page while keeping concrete verified stories, '
                    'work authorization, language levels, and requested logistics intact.',
                    'extra_page',
                    'The cover letter draft exceeded one page.',
                )
                raise _InvalidResponse(
                    issue.retry_message, code=issue.code, candidate=doc, issues=(issue,),
                )
            return doc

        letter_outcome = _generate(
            generate, prompt, response, accept_letter,
            stats, hooks.cancelled, return_best=True,
        )
        if isinstance(letter_outcome, _Fallback):
            letter = letter_outcome.candidate
            letter_non_prose_findings = _issues_to_findings(
                'letter',
                [
                    issue for issue in letter_outcome.issues
                    if issue.code not in _BLOCKING_PROSE_CODES and issue.code != 'letter_page_limit'
                ],
            )
            stats['error'] = 'invalid_response'
            letter_state = 'fallback'
        else:
            letter = letter_outcome
            letter_state = 'completed'
        winner_digest = _digest(letter.model_dump())
        letter_email_sources = list(email_sources_by_doc.get(winner_digest) or ())
        letter_example_duties = dict(duties_by_doc.get(winner_digest) or {})
        if last_letter_render is not None and letter == last_letter_render[0]:
            _, renders['letter'], render_findings = last_letter_render
        else:
            renders['letter'], render_findings = _render('letter', letter, render)
        letter_findings = (
            letter_non_prose_findings
            + _issues_to_findings('letter', _letter_prose_issues(letter, cv, base, company, profile=inp.profile))
            + _issues_to_findings('letter', _letter_email_issues(letter, base, job_title, company))
            + ground(letter)
            + render_findings
        )
        timing = complete(stats, started, letter_state)
        _snapshot_sources(letter, evidence, inp)
        saved = _LetterCheckpoint(document=letter, cv_digest=cv_digest, findings=letter_findings,
                                  render=renders['letter'], non_prose_findings=letter_non_prose_findings,
                                  email_sources=letter_email_sources,
                                  example_duties=letter_example_duties,
                                  fallback=letter_state == 'fallback', **timing)
        commit(key, saved, {'letter': letter}, letter_findings)

    docs = {'cv': cv, 'letter': letter}
    findings = cv_findings + letter_findings
    if inp.mode == 'full':
        started, key, stats = start('review')
        upstream_digest = _digest([cv_digest, letter.model_dump()])
        checkpoint = _load(hooks, key, _ReviewCheckpoint)
        if checkpoint is not None and checkpoint.upstream_digest == upstream_digest:
            docs = {'cv': checkpoint.cv, 'letter': checkpoint.letter}
            findings, renders = checkpoint.findings, checkpoint.render
            applied, malformed = checkpoint.applied_patches, checkpoint.malformed_items
            resume(stats, checkpoint)
        else:
            review_blocks: dict[str, Any] = {
                'targets': targets,
                'keyword_plan': plan,
                'missing_cv_keywords': keywords.coverage(plan, base, cv)['missing'],
                'cv_structure': _cv_structure(cv),
                'documents': {k: _units(d) for k, d in docs.items()},
                'findings': _numbered(findings),
                'render': renders,
                'email_allowed': email_allowed,
            }
            if letter_example_duties:
                review_blocks['letter_example_duties'] = letter_example_duties
            if email_allowed and letter.email_body.strip():
                review_blocks['email_body'] = {
                    'unit_id': _EMAIL_UNIT_ID,
                    'prepended_salutation': letter.salutation.text,
                    'text': letter.email_body,
                    'appended_signoff': '\n'.join(part for part in (letter.closing.text, letter.signature) if part),
                    'letter_opening': letter.paragraphs[0].text if letter.paragraphs else '',
                }
            prompt = _prompt('review', inp, evidence, **review_blocks)
            def accept_review(output):
                reviewed, review_findings, patches, malformed = _review(
                    output, docs, ground, base, evidence, posting, company,
                    forbid_semicolons=forbid_semicolons,
                    title=job_title,
                    email_sources=letter_email_sources,
                    email_allowed=email_allowed,
                )
                checked = {}
                reverted_kinds: set[DocumentKind] = set()
                for kind, doc in reviewed.items():
                    if doc == docs[kind]:
                        continue
                    telemetry, render_findings = _render(kind, doc, render)
                    limit = PAGE_LIMITS[kind]
                    if (1 <= renders[kind].get('pages', 0) <= limit
                            and any(finding.code == 'extra_page' for finding in render_findings)):
                        reverted_kinds.add(kind)
                    else:
                        checked[kind] = (telemetry, render_findings)
                if reverted_kinds:
                    reviewed, review_findings, patches, malformed = _review(
                        output, docs, ground, base, evidence, posting, company,
                        forbid_semicolons=forbid_semicolons,
                        title=job_title,
                        email_sources=letter_email_sources,
                        email_allowed=email_allowed,
                        skip_edits_for=reverted_kinds,
                    )
                return reviewed, review_findings, patches, malformed, checked

            reviewed, review_findings, applied, malformed, checked = _generate(
                generate, prompt, _ReviewResponse, accept_review, stats, hooks.cancelled,
            )
            final_findings = {'cv': cv_findings, 'letter': letter_findings}
            for kind, (telemetry, render_findings) in checked.items():
                doc = reviewed[kind]
                renders[kind] = telemetry
                final_findings[kind] = ground(doc) + render_findings
                if isinstance(doc, CvDocument):
                    final_findings[kind] = (
                        draft_findings
                        + _keyword_findings(plan, doc)
                        + _issues_to_findings('cv', _cv_prose_issues(doc, forbid_semicolons=forbid_semicolons))
                        + _detail_findings(doc, evidence)
                        + _qualifier_findings(doc, evidence)
                        + final_findings[kind]
                    )
                else:
                    final_findings[kind] = (
                        letter_non_prose_findings
                        + _issues_to_findings('letter', _letter_prose_issues(doc, reviewed['cv'], base, company, profile=inp.profile))
                        + _issues_to_findings('letter', _letter_email_issues(doc, base, job_title, company))
                        + final_findings[kind]
                    )
            docs = reviewed
            findings = final_findings['cv'] + final_findings['letter'] + review_findings
            timing = complete(stats, started, 'completed')
            saved = _ReviewCheckpoint(cv=docs['cv'], letter=docs['letter'], findings=findings,
                                      upstream_digest=upstream_digest, render=renders,
                                      applied_patches=applied, malformed_items=malformed,
                                      **timing)
            commit(key, saved, docs, findings)

    _check_cancelled(hooks.cancelled)
    hooks.stage('finalize')
    telemetry = {
        'cv_keywords': keywords.coverage(plan, base, docs['cv']),
        'attempts': {name: stats['attempts'] for name, stats in stages.items()},
        'stage_seconds': {name: stats['seconds'] for name, stats in stages.items()},
        'attempt_failures': {
            name: stats['attempt_failures']
            for name, stats in stages.items()
            if stats.get('attempt_failures')
        },
        'render': renders,
        'applied_patches': applied,
        'malformed_review_items': malformed,
    }
    if isinstance(stages.get('cv', {}).get('keywords'), dict):
        telemetry['cv_keyword_claims'] = stages['cv']['keywords']
    if isinstance(stages.get('cv', {}).get('bullets'), dict):
        telemetry['cv_bullets'] = stages['cv']['bullets']
    return PreparationResult(docs['cv'].model_dump(), docs['letter'].model_dump(), _numbered(findings),
                             telemetry, stages)


LAYOUT_REPAIR_ATTEMPTS = 2


def audit_repaired_cv(inp: PreparationInput, previous: dict, repaired: dict) -> tuple[dict, list[dict]]:
    base = CvDocument.model_validate(inp.base_cv)
    evidence = build_evidence(base, inp.profile)
    plan = keywords.keyword_plan(base, evidence, posting_targets(inp), str(inp.job.get('description') or ''))
    doc = CvDocument.model_validate(repaired)
    losses = _keyword_findings(plan, doc, before=CvDocument.model_validate(previous))
    return keywords.coverage(plan, base, doc), [
        {**finding.model_dump(), 'id': f'f-layout-keyword-{index}'} for index, finding in enumerate(losses, 1)
    ]


def repair_layout(inp: PreparationInput, bodies: dict, targets: dict, attempt: int, generate: Generate, render):
    base = CvDocument.model_validate(inp.base_cv)
    evidence = build_evidence(base, inp.profile)
    docs = {'cv': CvDocument.model_validate(bodies['cv']), 'letter': LetterDocument.model_validate(bodies['letter'])}
    posting_data = posting_targets(inp)
    plan = keywords.keyword_plan(base, evidence, posting_data, str(inp.job.get('description') or ''))
    prompt = _prompt('review', inp, evidence, targets=posting_data, keyword_plan=plan, cv_structure=_cv_structure(docs['cv']),
                     documents={k: _units(d) for k, d in docs.items()}, render=targets)
    prompt += (
        '\n\nRepair the listed PDF layout problems using only shorten patches in the affected documents. '
        'Shorten AI-written wording, keeping evidence, numbers, qualifications and every entry intact. '
        'Do not change names, dates, greetings, headings, contact details or signatures. '
        'Preserve the visible terms from KEYWORD PLAN. Use compact wording throughout the overflowing document.'
    )
    if attempt > 1:
        prompt += ' The previous repair did not pass. Shorten more substantially while preserving facts.'
    output = generate(prompt, _all_required(_ReviewResponse.model_json_schema()))
    try:
        reply = _ReviewResponse.model_validate(output)
    except ValidationError:
        return {}
    if len(reply.patches) > 24 or any(f.severity == 'high' for f in reply.findings):
        return {}
    locked_education = _education_unit_ids(docs['cv'])
    allowed = {'letter': {p.id for p in docs['letter'].paragraphs},
               'cv': {u['id'] for u in _units(docs['cv']) if u['context'].get('section') != 'skills'
                      and u['context'].get('section') and u['id'] not in locked_education}}
    patches = []
    for patch in reply.patches:
        kind = patch.document
        if kind not in targets or patch.kind != 'shorten' or patch.unit_id not in allowed[kind]:
            continue
        unit = unit_by_id(docs[kind], patch.unit_id)
        if (unit and unit.origin == 'ai' and len(patch.text) < len(unit.text)
                and re.findall(r'\d+', patch.text) == re.findall(r'\d+', unit.text)):
            patches.append(patch.model_dump())

    def ground(doc):
        return _ground(doc, evidence, inp, base)

    reviewed, findings, applied, _ = _review(
        {'findings': [], 'patches': patches}, docs, ground, base, evidence,
        ' '.join(str(inp.job.get(key) or '') for key in ('title', 'description')),
        str(inp.job.get('company_name') or ''), forbid_semicolons=_forbids_cv_semicolons(inp.profile),
    )
    if not applied or findings:
        return {}
    repaired = {}
    for kind in targets:
        doc = reviewed[kind]
        if doc == docs[kind] or _high(ground(doc)):
            return {}
        telemetry, issues = _render(kind, doc, render)
        if (issues or not auto_apply_verified(kind, telemetry.get('pages'), telemetry.get('checks'))):
            return {}
        repaired[kind] = doc.model_dump()
    return repaired


def revise_unit(
    document: dict, kind: str, unit_id: str, instruction: str, inp: PreparationInput, generate: Generate,
) -> dict:
    doc = {'cv': CvDocument, 'letter': LetterDocument}[kind].model_validate(document)
    unit = unit_by_id(doc, unit_id)
    if unit is None:
        raise KeyError(unit_id)
    base = CvDocument.model_validate(inp.base_cv)
    evidence = build_evidence(base, inp.profile)
    context = next(item for item in _units(doc, include_empty_headline=True) if item['id'] == unit_id)
    targets = posting_targets(inp)
    plan = keywords.keyword_plan(base, evidence, targets, str(inp.job.get('description') or ''))
    prompt = _prompt('revise', inp, evidence, targets=targets, keyword_plan=plan, unit=context, instruction=instruction)

    def accept(output: dict) -> Unit:
        reply = _SourcedText.model_validate(output)
        return _ai(unit_id, reply)

    revised = _generate(generate, prompt, _SourcedText, accept, {}, lambda: False)
    candidate = apply_patch(doc, unit_id, revised.text, 'ai', sources=revised.sources)
    findings = [f for f in _ground(candidate, evidence, inp, base) if f.unit_id == unit_id]
    if kind == 'cv':
        findings.extend(_keyword_findings(plan, candidate, before=doc, unit_id=unit_id))
    return {'unit_id': unit_id, 'text': revised.text, 'sources': revised.sources, 'findings': _numbered(findings)}


def revise_units(
    document: dict, kind: str, unit_ids: list[str], instruction: str, inp: PreparationInput, generate: Generate,
) -> dict:
    unique_ids: list[str] = []
    for uid in unit_ids:
        if uid not in unique_ids:
            unique_ids.append(uid)
    if not unique_ids or len(unique_ids) > MAX_REVISE_UNITS:
        raise ValueError(f'unit_ids must contain between 1 and {MAX_REVISE_UNITS} items.')
    if len(unique_ids) == 1:
        single = revise_unit(document, kind, unique_ids[0], instruction, inp, generate)
        return {'revisions': [single], 'findings': single['findings']}

    doc = {'cv': CvDocument, 'letter': LetterDocument}[kind].model_validate(document)
    wanted = set(unique_ids)
    for uid in unique_ids:
        if unit_by_id(doc, uid) is None:
            raise KeyError(uid)
    base = CvDocument.model_validate(inp.base_cv)
    evidence = build_evidence(base, inp.profile)
    units_by_id = {item['id']: item for item in _units(doc, include_empty_headline=True) if item['id'] in wanted}
    contexts = [units_by_id[uid] for uid in unique_ids]
    targets = posting_targets(inp)
    plan = keywords.keyword_plan(base, evidence, targets, str(inp.job.get('description') or ''))
    prompt = _prompt('revise_multi', inp, evidence, targets=targets, keyword_plan=plan,
                     units=contexts, instruction=instruction)

    def accept(output: dict) -> dict[str, Unit]:
        reply = _MultiRevision.model_validate(output)
        seen: dict[str, Unit] = {}
        for item in reply.revisions:
            if item.unit_id not in wanted or item.unit_id in seen:
                raise ValueError(f'Unexpected or duplicate unit_id in revision: {item.unit_id!r}')
            seen[item.unit_id] = _ai(item.unit_id, item)
        if len(seen) != len(unique_ids):
            missing = [uid for uid in unique_ids if uid not in seen]
            raise ValueError(f'Missing revised units: {missing!r}')
        return seen

    revised_map = _generate(generate, prompt, _MultiRevision, accept, {}, lambda: False)
    candidate = doc
    for uid in unique_ids:
        revised = revised_map[uid]
        candidate = apply_patch(candidate, uid, revised.text, 'ai', sources=revised.sources)
    findings = [f for f in _ground(candidate, evidence, inp, base) if f.unit_id in wanted]
    if kind == 'cv':
        for uid in unique_ids:
            findings.extend(_keyword_findings(plan, candidate, before=doc, unit_id=uid))
    numbered = _numbered(findings)
    per_unit_findings: dict[str, list[dict]] = {uid: [] for uid in unique_ids}
    for finding in numbered:
        uid = finding.get('unit_id')
        if uid in per_unit_findings:
            per_unit_findings[uid].append(finding)
    return {
        'revisions': [
            {
                'unit_id': uid,
                'text': revised_map[uid].text,
                'sources': revised_map[uid].sources,
                'findings': per_unit_findings[uid],
            }
            for uid in unique_ids
        ],
        'findings': numbered,
    }


MAX_MOTIVATION_IDEAS = 3
MAX_MOTIVATION_CHARS = 600


def suggest_motivations(inp: PreparationInput, generate: Generate) -> list[dict]:
    """Draft up to three evidence-backed reasons for this job; the applicant picks and edits one."""
    base = CvDocument.model_validate(inp.base_cv)
    evidence = {key: value for key, value in build_evidence(base, inp.profile).items()
                if key != 'profile:job_motivation'}
    if not evidence:
        return []
    allowed = tuple(evidence) + ('job',)
    idea = create_model('MotivationIdea', __base__=_Response, text=(str, ...),
                        sources=(list[Literal[allowed]], ...))
    response = create_model('MotivationIdeas', __base__=_Response, ideas=(list[idea], ...))
    output = generate(_prompt('motivation', inp, evidence), _all_required(response.model_json_schema()))
    try:
        reply = response.model_validate(output)
    except ValidationError:
        raise GenerationError('invalid_response', 'The suggestions did not match the schema.', retryable=True) from None
    ideas: list[dict] = []
    for item in reply.ideas:
        text = ' '.join(item.text.split())
        sources = list(dict.fromkeys(item.sources))
        if text and len(text) <= MAX_MOTIVATION_CHARS and any(source != 'job' for source in sources):
            ideas.append({'text': text, 'sources': sources})
    return ideas[:MAX_MOTIVATION_IDEAS]


def codex_generate(*, model: str | None, cancelled: Callable[[], bool] | None, provider: str | None = None) -> Generate:
    from fastapi import HTTPException

    from hiring_scraper.app import codex_runtime

    def generate(prompt: str, schema: dict) -> dict:
        try:
            kwargs = {'model': model, 'cancelled': cancelled}
            if provider is not None:
                kwargs['provider'] = provider
            return codex_runtime.generate(prompt, schema, **kwargs)
        except HTTPException as error:
            if cancelled is not None:
                _check_cancelled(cancelled)
            if error.status_code == 502 and 'returned an incomplete application.' in str(error.detail):
                raise GenerationError('invalid_json', retryable=True) from None
            code, retryable = {
                401: ('not_connected', False), 409: ('busy', True),
                429: ('usage_limit', False), 502: ('provider_error', True),
                503: ('runtime_unavailable', False), 504: ('timeout', True),
            }.get(error.status_code, ('generation_failed', False))
            raise GenerationError(code, retryable=retryable) from None
        except ValueError:
            raise GenerationError('invalid_json', retryable=True) from None

    return generate
