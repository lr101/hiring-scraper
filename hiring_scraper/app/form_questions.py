from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Literal

from sqlalchemy.orm import Session

from hiring_scraper.app import apply_session
from hiring_scraper.app.models import ApplicationMotivation, Job, UserProfile
from hiring_scraper.app.profile_facts import profile_data

PROMPTS_DIR = Path(__file__).resolve().parent / 'prompts'
MAX_QUESTIONS = 20
MAX_LABEL_CHARS = 300
MAX_PLACEHOLDER_CHARS = 240
MAX_HELP_CHARS = 500
MAX_HINT_CHARS = 500
MAX_OPTIONS = 40
MAX_OPTION_CHARS = 160
MAX_ANSWER_CHARS = 4000
MAX_REASON_CHARS = 240
GENERATION_TIMEOUT_SECONDS = 90

ALLOWED_FIELD_TYPES = frozenset({
    'text', 'textarea', 'select', 'radio', 'checkbox', 'number', 'date', 'url', 'email', 'tel',
})
ALLOWED_TONES = frozenset({'du', 'sie', 'en'})

_RESTRICTED_QUESTION_RE = re.compile(
    r'\b(?:password|passwort|kennwort|passphrase|pin|otp|tan|token|secret|captcha|iban|bic|'
    r'bank\w*|kontonummer|credit.?card|kreditkarte\w*|steuernummer|steuer-?id|sozialversicherung\w*|'
    r'social\s+security|ausweisnummer|passport\s+number)\b',
    re.I,
)
_GERMAN_DU_RE = re.compile(
    r'\b(?:erz[äa]hl\s+uns|dein(?:e[mnrs]?)?|dir|dich|du|euch|euer|eure[mnrs]?|bewirb\s+dich|schreib\s+uns)\b',
    re.I,
)
_GERMAN_SIE_RE = re.compile(
    r'\b(?:erz[äa]hlen\s+sie|ihr(?:e[mnrs]?)?\s+(?:nachricht|anschreiben|bewerbung|lebenslauf|gehaltsvorstellung|'
    r'verf[üu]gbarkeit|eintrittstermin|k[üu]ndigungsfrist|motivation|vorname|nachname|telefon|e-?mail)|'
    r'bewerben\s+sie\s+sich|teilen\s+sie\s+uns|senden\s+sie|haben\s+sie|sind\s+sie|k[öo]nnen\s+sie|w[üu]rden\s+sie)\b',
    re.I,
)
_GERMAN_CUE_RE = re.compile(
    r'\b(?:bewerbung|lebenslauf|anschreiben|nachricht|gehaltsvorstellung|eintrittstermin|k[üu]ndigungsfrist|'
    r'stellenanzeige|arbeitserlaubnis|umzug|erz[äa]hl|warum|wann|wie|bitte|uns|über\s+dich|über\s+sie)\b',
    re.I,
)
_ENGLISH_CUE_RE = re.compile(
    r'\b(?:tell\s+us|about\s+yourself|your\s+message|cover\s+letter|resume|salary|notice\s+period|'
    r'start\s+date|work\s+authorization|why\s+do\s+you|please\s+share|how\s+did\s+you\s+hear)\b',
    re.I,
)

FORM_ANSWERS_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['answers'],
    'properties': {
        'answers': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['id', 'status', 'value', 'reason'],
                'properties': {
                    'id': {'type': 'string'},
                    'status': {'type': 'string', 'enum': ['answered', 'needs_user']},
                    'value': {'type': 'string'},
                    'reason': {'type': 'string'},
                },
            },
        },
    },
}


@dataclass(frozen=True)
class FormQuestion:
    id: str
    label: str
    field_type: str = 'textarea'
    placeholder: str = ''
    help_text: str = ''
    options: tuple[str, ...] = ()
    max_length: int | None = None
    required: bool = False
    hint: str = ''


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split()).strip()[:limit]


def _clean_multiline(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    lines = [' '.join(line.split()) for line in value.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    text = '\n'.join(lines).strip()
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text[:limit].strip()


def sanitize_questions(raw_questions: Iterable[dict[str, Any]]) -> list[FormQuestion]:
    """Validate and bound a batch of employer form questions."""
    items = list(raw_questions)
    if not items:
        raise ValueError('Provide at least one form question.')
    if len(items) > MAX_QUESTIONS:
        raise ValueError(f'At most {MAX_QUESTIONS} form questions can be answered at once.')
    sanitized: list[FormQuestion] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(items, start=1):
        if not isinstance(raw, dict):
            raise ValueError('Each form question must be an object.')
        label = _clean_text(raw.get('label'), MAX_LABEL_CHARS)
        placeholder = _clean_text(raw.get('placeholder'), MAX_PLACEHOLDER_CHARS)
        help_text = _clean_text(raw.get('help_text'), MAX_HELP_CHARS)
        if not label and not placeholder and not help_text:
            raise ValueError('Each form question needs a label, placeholder, or help text.')
        qid = _clean_text(raw.get('id'), 80) or f'q{index}'
        if qid in seen_ids:
            qid = f'{qid}_{index}'
        seen_ids.add(qid)
        raw_type = _clean_text(raw.get('field_type'), 30).casefold()
        field_type = raw_type if raw_type in ALLOWED_FIELD_TYPES else 'textarea'
        raw_options = raw.get('options')
        options: list[str] = []
        if isinstance(raw_options, list):
            seen_opts: set[str] = set()
            for entry in raw_options[:MAX_OPTIONS]:
                clean_opt = _clean_text(entry, MAX_OPTION_CHARS)
                if clean_opt and clean_opt.casefold() not in seen_opts:
                    seen_opts.add(clean_opt.casefold())
                    options.append(clean_opt)
        max_len = raw.get('max_length')
        bounded_max: int | None = None
        if isinstance(max_len, int) and not isinstance(max_len, bool) and max_len > 0:
            bounded_max = min(max_len, MAX_ANSWER_CHARS)
        sanitized.append(FormQuestion(
            id=qid,
            label=label or placeholder or help_text,
            field_type=field_type,
            placeholder=placeholder,
            help_text=help_text,
            options=tuple(options),
            max_length=bounded_max,
            required=bool(raw.get('required')),
            hint=_clean_text(raw.get('hint'), MAX_HINT_CHARS),
        ))
    return sanitized


def is_restricted_question(question: FormQuestion) -> bool:
    haystack = ' '.join(part for part in (question.label, question.placeholder, question.help_text) if part)
    if apply_session.is_consent(haystack):
        return True
    if _RESTRICTED_QUESTION_RE.search(haystack):
        return True
    return question.field_type == 'checkbox' and not question.options and apply_session.is_consent(haystack)


def detect_form_tone(
    texts: Iterable[str],
    *,
    job_description: str = '',
    default_language: str = 'de',
    explicit_tone: str | None = None,
) -> Literal['du', 'sie', 'en']:
    """Detect whether answers should use German Du, German Sie, or English."""
    if explicit_tone in ALLOWED_TONES:
        return explicit_tone
    form_text = '\n'.join(text for text in texts if isinstance(text, str) and text.strip())
    du_hits = len(_GERMAN_DU_RE.findall(form_text))
    sie_hits = len(_GERMAN_SIE_RE.findall(form_text))
    de_hits = len(_GERMAN_CUE_RE.findall(form_text)) + du_hits + sie_hits
    en_hits = len(_ENGLISH_CUE_RE.findall(form_text))
    if de_hits > 0 and de_hits >= en_hits:
        if du_hits > sie_hits:
            return 'du'
        if sie_hits > 0:
            return 'sie'
    if en_hits > de_hits:
        return 'en'
    job_du = len(_GERMAN_DU_RE.findall(job_description or ''))
    job_sie = len(_GERMAN_SIE_RE.findall(job_description or ''))
    if default_language == 'en' and de_hits == 0 and job_du == 0 and job_sie == 0:
        return 'en'
    if job_du > job_sie and job_du >= 2:
        return 'du'
    if default_language == 'de' or de_hits > 0 or job_sie > 0:
        return 'sie'
    return 'en'


def build_form_answer_context(
    session: Session,
    profile: UserProfile,
    job: Job,
    *,
    language: str | None = None,
    cv_text: str = '',
    letter_text: str = '',
) -> dict[str, Any]:
    """Assemble grounded applicant and job context inside a read-only session before AI generation."""
    from hiring_scraper.app import auto_apply
    from hiring_scraper.app.profiles import localized_preferences

    doc_lang = language if language in ('de', 'en') else (
        'de' if any(
            tok in f'{job.title}\n{job.description or ""}'.casefold()
            for tok in ('bewerbung', 'lebenslauf', 'm/w/d', 'stellenanzeige', 'wir suchen')
        ) else 'en'
    )
    preferences = profile.preferences or {}
    details = preferences.get('application_details') or {}
    localized = localized_preferences(preferences, doc_lang)
    facts = profile_data(profile, language=doc_lang)
    contact_keys = (
        'salutation', 'first_name', 'last_name', 'birth_date', 'nationality',
        'email', 'phone', 'street', 'house_number', 'postal_code', 'city',
        'country', 'linkedin', 'website', 'portfolio', 'github', 'driving_licence',
        'additional_information',
    )
    applicant: dict[str, Any] = {
        'contact': {key: details[key] for key in contact_keys if details.get(key) not in ('', None)},
        'application_preferences': {
            key: value for key, value in auto_apply.saved_application_preferences(profile, doc_lang).items()
            if value not in ('', None)
        },
    }
    for key in (
        'personal_story', 'career_evidence', 'career_goals', 'work_preferences',
        'summary', 'languages', 'language_levels', 'cv_language_levels',
        'work_history', 'education', 'certifications', 'skills', 'experience_years',
        'cv_career_facts',
    ):
        if facts.get(key):
            applicant[key] = facts[key]
    personalization = localized.get('application_personalization') if isinstance(localized, dict) else None
    if isinstance(personalization, dict):
        for key in ('personal_story', 'career_evidence', 'career_goals', 'work_preferences', 'voice_notes'):
            if personalization.get(key):
                applicant[key] = personalization[key]
    motivation = session.get(ApplicationMotivation, (profile.id, job.id))
    if motivation is not None and motivation.text.strip():
        applicant['job_motivation'] = motivation.text.strip()
    if cv_text:
        applicant['tailored_cv_text'] = cv_text[:5000]
    if letter_text:
        applicant['cover_letter_text'] = letter_text[:4000]
    company = auto_apply.job_company_name(job) or ''
    job_payload: dict[str, Any] = {
        'title': job.title,
        'company': company,
        'location': job.location_text or '',
        'description': (job.description or '').strip()[:4500],
    }
    return {
        'language': doc_lang,
        'job': job_payload,
        'applicant': applicant,
    }


def _match_option(value: str, options: tuple[str, ...]) -> str | None:
    if not options:
        return value
    cleaned = value.strip()
    if not cleaned:
        return None
    for option in options:
        if cleaned == option:
            return option
    folded = cleaned.casefold()
    for option in options:
        if folded == option.casefold():
            return option
    return None


def _prompt_instructions() -> str:
    return (PROMPTS_DIR / 'form_answers.txt').read_text(encoding='utf-8').strip()


def _build_prompt(
    context: dict[str, Any],
    questions: list[FormQuestion],
    *,
    tone: Literal['du', 'sie', 'en'],
    page_url: str | None,
    has_cover_letter_upload: bool,
) -> str:
    payload = {
        'TONE': tone,
        'has_cover_letter_upload': bool(has_cover_letter_upload),
        'page_url': page_url or '',
        'JOB': context.get('job') or {},
        'APPLICANT': context.get('applicant') or {},
        'QUESTIONS': [
            {
                'id': q.id,
                'label': q.label,
                'field_type': q.field_type,
                **({'placeholder': q.placeholder} if q.placeholder else {}),
                **({'help_text': q.help_text} if q.help_text else {}),
                **({'options': list(q.options)} if q.options else {}),
                **({'max_length': q.max_length} if q.max_length else {}),
                **({'required': True} if q.required else {}),
                **({'hint': q.hint} if q.hint else {}),
            }
            for q in questions
        ],
    }
    return f'{_prompt_instructions()}\n\nINPUT:\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n'


def answer_form_questions(
    context: dict[str, Any],
    raw_questions: Iterable[dict[str, Any]],
    *,
    page_url: str | None = None,
    page_tone: str | None = None,
    has_cover_letter_upload: bool = True,
    generate: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate grounded answers for a bounded list of employer form questions."""
    questions = sanitize_questions(raw_questions)
    tone = detect_form_tone(
        [part for q in questions for part in (q.label, q.placeholder, q.help_text, q.hint)],
        job_description=str((context.get('job') or {}).get('description') or ''),
        default_language=str(context.get('language') or 'de'),
        explicit_tone=None if page_tone in (None, '', 'auto') else page_tone,
    )
    resolved: dict[str, dict[str, Any]] = {}
    to_generate: list[FormQuestion] = []
    for q in questions:
        if is_restricted_question(q):
            resolved[q.id] = {
                'id': q.id,
                'label': q.label,
                'value': '',
                'status': 'needs_user',
                'reason': 'Requires your direct confirmation or sensitive personal input.',
                'tone': tone,
            }
        else:
            to_generate.append(q)

    provider = None
    model = None
    if to_generate:
        if generate is None:
            from hiring_scraper.app import codex_runtime
            status = codex_runtime.status()
            provider = status.get('provider')
            model = status.get('model')
            prompt = _build_prompt(
                context,
                to_generate,
                tone=tone,
                page_url=page_url,
                has_cover_letter_upload=has_cover_letter_upload,
            )
            raw_result = codex_runtime.generate(
                prompt,
                FORM_ANSWERS_SCHEMA,
                timeout=GENERATION_TIMEOUT_SECONDS,
            )
        else:
            prompt = _build_prompt(
                context,
                to_generate,
                tone=tone,
                page_url=page_url,
                has_cover_letter_upload=has_cover_letter_upload,
            )
            raw_result = generate(prompt, FORM_ANSWERS_SCHEMA)
        returned_items = raw_result.get('answers') if isinstance(raw_result, dict) else []
        by_id: dict[str, dict[str, Any]] = {}
        if isinstance(returned_items, list):
            for entry in returned_items:
                if isinstance(entry, dict) and isinstance(entry.get('id'), str):
                    by_id[entry['id']] = entry
        for q in to_generate:
            entry = by_id.get(q.id)
            if not entry:
                resolved[q.id] = {
                    'id': q.id,
                    'label': q.label,
                    'value': '',
                    'status': 'needs_user',
                    'reason': 'No grounded answer was returned for this field.',
                    'tone': tone,
                }
                continue
            status_val = entry.get('status') if entry.get('status') in ('answered', 'needs_user') else 'needs_user'
            max_chars = min(q.max_length, MAX_ANSWER_CHARS) if q.max_length else MAX_ANSWER_CHARS
            value = _clean_multiline(entry.get('value'), max_chars) if q.field_type == 'textarea' else _clean_text(entry.get('value'), max_chars)
            reason = _clean_text(entry.get('reason'), MAX_REASON_CHARS)
            if status_val == 'answered' and q.options:
                matched = _match_option(value, q.options)
                if matched is None:
                    status_val = 'needs_user'
                    value = ''
                    reason = reason or 'None of the listed options clearly matches your saved profile.'
                else:
                    value = matched
            if status_val == 'answered' and not value:
                status_val = 'needs_user'
                reason = reason or 'Not enough saved profile evidence to answer this field.'
            if status_val == 'needs_user':
                value = ''
                reason = reason or 'Needs your direct input.'
            resolved[q.id] = {
                'id': q.id,
                'label': q.label,
                'value': value,
                'status': status_val,
                'reason': reason,
                'tone': tone,
            }

    return {
        'tone': tone,
        'answers': [resolved[q.id] for q in questions],
        'provider': provider,
        'model': model,
    }
