from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy import and_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from hiring_scraper import challenges
from hiring_scraper.app import apply_urls, database, form_questions
from hiring_scraper.app.models import ApplicationFormAnswers, ApplicationMotivation, Job, UserProfile, utcnow

SessionLocal = database.SessionLocal
from hiring_scraper.app.posting_fetch import MAX_HTML_BYTES, _STRIP_BEFORE_CAP_RE
from hiring_scraper.html_tree import _Element, _TreeParser, _clean_text, _visible_text
from hiring_scraper.http import Client

LOG = logging.getLogger(__name__)

MAX_INSPECTED_QUESTIONS = 8
MAX_HTML_FORMS = 12
MAX_FORM_CONTROLS = 120
MAX_REDIRECT_HOPS = 4
_FETCH_TIMEOUT_SECONDS = 6
FORM_INSPECTION_LEASE = timedelta(minutes=3)
FORM_INSPECTION_RETRY_DELAY = timedelta(minutes=2)
MAX_FORM_INSPECTION_ATTEMPTS = 2

InspectionStatus = Literal[
    'ok', 'no_custom_fields', 'no_static_form', 'partial_scan', 'bot_challenge', 'login_wall', 'fetch_failed', 'uninspectable_url',
]

_LOGIN_WALL_RE = re.compile(
    r'\b(?:sign\s+in\s+to\s+apply|log\s+in\s+to\s+apply|please\s+log\s+in|bitte\s+melden\s+sie\s+sich\s+an|'
    r'anmelden\s+um\s+sich\s+zu\s+bewerben)\b',
    re.I,
)
_UNAVAILABLE_OR_JS_SHELL_RE = re.compile(
    r'\b(?:enable\s+javascript|javascript\s+(?:is\s+)?required|please\s+turn\s+on\s+javascript|'
    r'javascript\s+aktivieren|temporarily\s+unavailable|service\s+unavailable|under\s+maintenance|'
    r'wartungsarbeiten|vor[üu]bergehend\s+nicht\s+erreichbar)\b',
    re.I,
)
_EXCLUDED_FORM_RE = re.compile(
    r'\b(?:newsletter|subscribe|abonnieren|job\s*alert|suche|search|cookie|consent|login|log\s*in|sign\s*in|'
    r'anmelden|registrier\w*|sign\s*up|create\s+account|passwort\s+vergessen|forgot\s+password|'
    r'feedback|support|helpdesk|ticket|bug\s*report|contact\s+us|kontaktformular|kommentar|comment)\b',
    re.I,
)
_STANDARD_FIELD_RE = re.compile(
    r'^(?:anrede|salutation|title|titel|gender|geschlecht|'
    r'vorname|first\s*name|given\s*name|nachname|last\s*name|family\s*name|surname|'
    r'(?:vollst[äa]ndiger\s+)?name|full\s*name|'
    r'e-?mail(?:\s*(?:adresse|address|best[äa]tigen|confirm))?|'
    r'telefon(?:nummer)?|phone(?:\s*number)?|mobil(?:telefon|nummer)?|mobile|handy(?:nummer)?|'
    r'stra[ßs]e(?:\s*(?:und|&|/)\s*hausnummer)?|street(?:\s*address)?|hausnummer|house\s*number|'
    r'plz|postleitzahl|postal\s*code|zip(?:\s*code)?|stadt|ort|wohnort|city|land|country|adresse|address|'
    r'geburtsdatum|date\s+of\s+birth|birth\s*date|geburtsort|birth\s*place|staatsangeh[öo]rigkeit|nationality|'
    r'linkedin(?:\s*(?:profil|profile|url|link))?|github(?:\s*(?:profil|profile|url|link))?|'
    r'xing(?:\s*(?:profil|profile|url|link))?|portfolio(?:\s*(?:url|link))?|website|webseite|homepage|'
    r'lebenslauf|cv|resume|r[ée]sum[ée]|anschreiben|cover\s*letter|dokumente|unterlagen|anh[äa]nge|attachments?|'
    r'zeugnis(?:se)?|foto|photo|bild|picture)$',
    re.I,
)
_STANDARD_AUTOCOMPLETE = frozenset({
    'name', 'given-name', 'family-name', 'additional-name', 'honorific-prefix', 'honorific-suffix',
    'email', 'tel', 'tel-national', 'street-address', 'address-line1', 'address-line2',
    'postal-code', 'address-level2', 'country', 'country-name', 'bday', 'sex', 'url',
})
_STANDARD_NAME_TOKEN_RE = re.compile(
    r'(?:^|[_\-\[\].])(?:first_?name|last_?name|vorname|nachname|full_?name|email|e_?mail|phone|telefon|mobile|'
    r'street|strasse|house_?number|hausnummer|zip|plz|postal_?code|city|ort|country|land|salutation|anrede|'
    r'gender|birthday|birth_?date|linkedin|github|xing|portfolio|website|resume|cv|cover_?letter|anschreiben|'
    r'lebenslauf|csrf|token|captcha|honeypot|hp_)(?:$|[_\-\[\].])',
    re.I,
)
_CV_FILE_RE = re.compile(r'(?:^|[^a-z0-9])(?:lebenslauf|cv|resume|r[ée]sum[ée]|curriculum)(?:$|[^a-z0-9])', re.I)
_COVER_LETTER_FILE_RE = re.compile(r'(?:anschreiben|motivationsschreiben|cover[\s_-]*letter|motivation)', re.I)
_GENERIC_DOCS_FILE_RE = re.compile(r'(?:bewerbungsunterlagen|unterlagen|dokumente|documents?|attachments?|anh[äa]nge)', re.I)
_IMAGE_ONLY_FILE_RE = re.compile(
    r'(?:(?:^|[^a-z0-9])(?:bewerbungs|profil|pass|licht)?(?:foto|bild)(?:$|[^a-z0-9])|'
    r'photo|avatar|portrait|headshot|picture|(?:^|[^a-z0-9])image(?:$|[^a-z0-9]))',
    re.I,
)


def _normalize_file_token_text(text: str) -> str:
    split = re.sub(r'([a-z])([A-Z])', r'\1 \2', text or '')
    return re.sub(r'[_\-]+', ' ', split)
_APPLICATION_FORM_CUE_RE = re.compile(
    r'\b(?:bewerb\w*|apply|application|lebenslauf|cv|resume|anschreiben|cover\s*letter|'
    r'gehaltsvorstellung|salary|eintrittstermin|start\s*date|k[üu]ndigungsfrist|notice\s*period|'
    r'erz[äa]hl\s+uns)\b',
    re.I,
)
_IGNORED_INPUT_TYPES = frozenset({'hidden', 'submit', 'button', 'reset', 'image', 'password', 'search', 'file'})


@dataclass(frozen=True)
class InspectedForm:
    source_url: str
    tone: str
    has_cover_letter_upload: bool
    questions: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class InspectionOutcome:
    outcome: InspectionStatus
    form: InspectedForm | None = None


def is_inspectable_url(url: str | None) -> bool:
    """Return True only for public direct employer/ATS URLs eligible for read-only inspection."""
    return apply_urls.is_public_employer_url(url, allow_dns_lookup=True)


def canonical_source_url(url: str | None) -> str:
    """Normalize a sanitized employer form URL so redirects adding trailing slashes or www remain consistent."""
    if not isinstance(url, str) or not url.strip():
        return ''
    if not apply_urls.is_safe_http_url(url):
        return url.strip()[:2000]
    cleaned = apply_urls.sanitize_url_for_storage(url)
    parts = urlsplit(cleaned)
    scheme = parts.scheme.casefold()
    netloc = parts.netloc.casefold().removeprefix('www.')
    path = parts.path.rstrip('/') or '/'
    return urlunsplit((scheme, netloc, path, parts.query, parts.fragment))[:2000]


def _walk(node: _Element):
    yield node
    for child in node.children:
        if isinstance(child, _Element):
            yield from _walk(child)


def _label_map(root: _Element) -> dict[str, str]:
    labels: dict[str, str] = {}
    for el in _walk(root):
        if el.tag != 'label':
            continue
        target = (el.attrs.get('for') or '').strip()
        if not target:
            continue
        text = _clean_text(_visible_text(el, limit=320))
        if text:
            labels[target] = text
    return labels


def _enclosing_label_text(node: _Element) -> str:
    cur = node.parent
    for _ in range(4):
        if cur is None:
            break
        if cur.tag == 'label':
            return _clean_text(_visible_text(cur, limit=320))
        cur = cur.parent
    return ''


def _preceding_hint_text(node: _Element) -> str:
    parent = node.parent
    if parent is None:
        return ''
    siblings = [child for child in parent.children if isinstance(child, _Element)]
    try:
        idx = siblings.index(node)
    except ValueError:
        return ''
    parts: list[str] = []
    for sib in siblings[max(0, idx - 2):idx]:
        if sib.tag in {'label', 'span', 'p', 'div', 'legend', 'h2', 'h3', 'h4', 'small'}:
            text = _clean_text(_visible_text(sib, limit=260))
            if text and text not in parts:
                parts.append(text)
    return ' '.join(parts)[:300]


def _fieldset_legend(node: _Element) -> str:
    cur = node.parent
    for _ in range(5):
        if cur is None:
            break
        if cur.tag == 'fieldset':
            for child in cur.children:
                if isinstance(child, _Element) and child.tag == 'legend':
                    return _clean_text(_visible_text(child, limit=260))
        cur = cur.parent
    return ''


def _strip_required_markers(text: str) -> str:
    cleaned = re.sub(r'^\s*\*+\s*|\s*\*+\s*$', '', text)
    cleaned = re.sub(r'\s*\((?:pflichtfeld|erforderlich|required|optional|freiwillig)\)\s*', ' ', cleaned, flags=re.I)
    return _clean_text(cleaned)


def _is_standard_or_ignored_field(label: str, name: str, field_id: str, autocomplete: str, field_type: str) -> bool:
    if autocomplete:
        tokens = [tok.casefold() for tok in autocomplete.split() if tok]
        if any(tok in _STANDARD_AUTOCOMPLETE for tok in tokens):
            return True
    stripped = _strip_required_markers(label)
    if stripped and _STANDARD_FIELD_RE.fullmatch(stripped):
        return True
    if field_type != 'textarea':
        for attr in (name, field_id):
            if attr and _STANDARD_NAME_TOKEN_RE.search(attr):
                return True
    return False


def _select_options(el: _Element) -> tuple[list[str], bool]:
    options: list[str] = []
    seen: set[str] = set()
    oversized = False
    for child in _walk(el):
        if child.tag != 'option':
            continue
        val = (child.attrs.get('value') or '').strip()
        text = _clean_text(_visible_text(child, limit=160))
        if not text:
            continue
        if not val and re.match(r'^(?:bitte\s+w[äa]hlen|ausw[äa]hlen|select|please\s+select|choose|--|-+$)', text, re.I):
            continue
        if text.casefold() not in seen:
            if len(options) >= form_questions.MAX_OPTIONS:
                oversized = True
                break
            seen.add(text.casefold())
            options.append(text)
    return options, oversized


def _decode_raw_html(body: bytes) -> tuple[str, bool]:
    truncated = len(body) > MAX_HTML_BYTES * 2
    raw = body[:MAX_HTML_BYTES * 2]
    text = ''
    for encoding in ('utf-8', 'latin-1'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode('utf-8', errors='replace')
    return text, truncated


def _decode_html_with_truncation(body: bytes) -> tuple[str, bool]:
    text, truncated = _decode_raw_html(body)
    cleaned = _STRIP_BEFORE_CAP_RE.sub('', text)
    if len(cleaned) > MAX_HTML_BYTES:
        truncated = True
        cleaned = cleaned[:MAX_HTML_BYTES]
    return cleaned, truncated


def _own_file_input_text(ctrl: _Element, labels_by_id: dict[str, str]) -> str:
    field_id = (ctrl.attrs.get('id') or '').strip()
    direct_label = (labels_by_id.get(field_id) if field_id else '') or _enclosing_label_text(ctrl) or _clean_text(ctrl.attrs.get('aria-label') or '')
    return ' '.join(filter(None, (
        direct_label,
        (ctrl.attrs.get('name') or '').strip(),
        field_id,
        _clean_text(ctrl.attrs.get('placeholder') or ''),
    )))


def _is_pdf_compatible_file_input(ctrl: _Element, own_text: str, full_text: str = '') -> bool:
    accept = (ctrl.attrs.get('accept') or '').casefold()
    if accept:
        tokens = [part.strip() for part in accept.split(',') if part.strip()]
        accepts_pdf = any(tok in {'application/pdf', '.pdf', '*/*', 'application/*'} for tok in tokens)
        if not accepts_pdf:
            return False
    own_norm = _normalize_file_token_text(own_text)
    if _IMAGE_ONLY_FILE_RE.search(own_norm) and not _CV_FILE_RE.search(own_norm) and not _COVER_LETTER_FILE_RE.search(own_norm):
        return False
    full_norm = _normalize_file_token_text(full_text or own_text)
    if _IMAGE_ONLY_FILE_RE.search(full_norm) and not _CV_FILE_RE.search(full_norm) and not _COVER_LETTER_FILE_RE.search(full_norm):
        return False
    return True


def _bounded_controls(form_el: _Element, limit: int = MAX_FORM_CONTROLS) -> tuple[list[_Element], bool]:
    collected: list[_Element] = []
    for el in _walk(form_el):
        if el.tag not in {'input', 'textarea', 'select'}:
            continue
        if len(collected) >= limit:
            return collected, True
        collected.append(el)
    return collected, False


def _file_input_text(ctrl: _Element, labels_by_id: dict[str, str]) -> tuple[str, str]:
    own = _own_file_input_text(ctrl, labels_by_id)
    nearby = _preceding_hint_text(ctrl)
    full = ' '.join(filter(None, (own, nearby)))
    return own, full


def _is_application_form(form_el: _Element, labels_by_id: dict[str, str]) -> tuple[bool, bool, list[_Element]]:
    controls, control_truncated = _bounded_controls(form_el, MAX_FORM_CONTROLS)
    if (form_el.attrs.get('role') or '').casefold() == 'search':
        return False, control_truncated, controls
    form_text = _visible_text(form_el, limit=2000)
    form_attr = ' '.join(
        filter(None, (form_el.attrs.get('id'), form_el.attrs.get('class'), form_el.attrs.get('action'), form_el.attrs.get('name'))),
    )
    if not controls:
        return False, control_truncated, controls
    visible_controls = [
        el for el in controls
        if not el.hidden and (el.attrs.get('type') or 'text').casefold() != 'hidden'
    ]
    if not visible_controls:
        return False, control_truncated, controls
    if any((el.attrs.get('type') or '').casefold() == 'password' for el in visible_controls):
        return False, control_truncated, controls
    has_search = any((el.attrs.get('type') or '').casefold() == 'search' for el in visible_controls)
    if has_search and len(visible_controls) <= 3:
        return False, control_truncated, controls

    has_pdf_file = False
    has_explicit_cv_or_letter_file = False
    for el in visible_controls:
        if (el.attrs.get('type') or '').casefold() != 'file':
            continue
        own_text, full_text = _file_input_text(el, labels_by_id)
        if not _is_pdf_compatible_file_input(el, own_text, full_text):
            continue
        has_pdf_file = True
        full_norm = _normalize_file_token_text(full_text)
        if _CV_FILE_RE.search(full_norm) or _COVER_LETTER_FILE_RE.search(full_norm):
            has_explicit_cv_or_letter_file = True

    if _EXCLUDED_FORM_RE.search(f'{_normalize_file_token_text(form_attr)} {form_text[:500]}') and not has_explicit_cv_or_letter_file:
        return False, control_truncated, controls
    has_app_cue = bool(_APPLICATION_FORM_CUE_RE.search(f'{form_attr} {form_text}'))
    if has_explicit_cv_or_letter_file:
        return True, control_truncated, controls
    if has_pdf_file and has_app_cue:
        return True, control_truncated, controls
    return (has_app_cue and len(visible_controls) >= 3), control_truncated, controls


def _parse_maxlength(raw: str | None) -> int | None:
    text = (raw or '').strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return min(parsed, form_questions.MAX_ANSWER_CHARS) if parsed > 0 else None


def extract_custom_form_questions_with_status(
    html_bytes: bytes,
    source_url: str,
    *,
    default_language: str = 'de',
    max_questions: int = MAX_INSPECTED_QUESTIONS,
) -> InspectionOutcome:
    """Extract custom non-contact application questions and an explicit inspection outcome."""
    raw_text, raw_truncated = _decode_raw_html(html_bytes)
    cleaned_text = _STRIP_BEFORE_CAP_RE.sub('', raw_text)
    html_truncated = raw_truncated or len(cleaned_text) > MAX_HTML_BYTES
    html_text = cleaned_text[:MAX_HTML_BYTES]
    if not html_text:
        return InspectionOutcome('fetch_failed')
    if challenges.is_bot_challenge(html_text):
        return InspectionOutcome('bot_challenge')
    if _LOGIN_WALL_RE.search(html_text[:4000]):
        return InspectionOutcome('login_wall')
    if _UNAVAILABLE_OR_JS_SHELL_RE.search(html_text[:20000]):
        return InspectionOutcome('fetch_failed')
    parser = _TreeParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return InspectionOutcome('fetch_failed')
    root = parser.root
    labels_by_id = _label_map(root)

    forms: list[_Element] = []
    truncated = html_truncated or bool(getattr(parser, 'truncated', False))
    for el in _walk(root):
        if el.tag == 'form' and not el.hidden:
            if len(forms) >= MAX_HTML_FORMS:
                truncated = True
                break
            forms.append(el)

    app_forms: list[tuple[_Element, list[_Element]]] = []
    for form in forms:
        is_app, form_ctrl_truncated, form_controls = _is_application_form(form, labels_by_id)
        if form_ctrl_truncated:
            truncated = True
        if is_app:
            app_forms.append((form, form_controls))

    if truncated:
        return InspectionOutcome('partial_scan')
    if not app_forms:
        return InspectionOutcome('no_static_form')

    has_cover_letter_upload = False
    questions: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    tone_samples: list[str] = []

    for form, controls in app_forms:
        form_snippet = _visible_text(form, limit=1500)
        if form_snippet:
            tone_samples.append(form_snippet)
        radio_groups: dict[str, dict[str, Any]] = {}
        for ctrl in controls:
            if ctrl.hidden or 'disabled' in ctrl.attrs:
                continue
            raw_type = (ctrl.attrs.get('type') or ('textarea' if ctrl.tag == 'textarea' else 'select' if ctrl.tag == 'select' else 'text')).casefold()
            name = (ctrl.attrs.get('name') or '').strip()
            field_id = (ctrl.attrs.get('id') or '').strip()
            aria = _clean_text(ctrl.attrs.get('aria-label') or '')
            placeholder = _clean_text(ctrl.attrs.get('placeholder') or '')
            autocomplete = _clean_text(ctrl.attrs.get('autocomplete') or '')
            direct_label = (labels_by_id.get(field_id) if field_id else '') or _enclosing_label_text(ctrl) or aria
            nearby = _preceding_hint_text(ctrl)
            legend = _fieldset_legend(ctrl)
            if raw_type == 'file':
                own_upload_text = ' '.join(filter(None, (direct_label, name, field_id, placeholder)))
                upload_text = ' '.join(filter(None, (own_upload_text, nearby)))
                if _is_pdf_compatible_file_input(ctrl, own_upload_text, upload_text):
                    own_norm = _normalize_file_token_text(own_upload_text)
                    full_norm = _normalize_file_token_text(upload_text)
                    is_cover = bool(_COVER_LETTER_FILE_RE.search(full_norm))
                    is_cv = bool(_CV_FILE_RE.search(own_norm) or _CV_FILE_RE.search(full_norm))
                    is_generic = bool(_GENERIC_DOCS_FILE_RE.search(full_norm))
                    if is_cover or (is_generic and not is_cv) or ('multiple' in ctrl.attrs and not is_cv):
                        has_cover_letter_upload = True
                continue
            if raw_type in _IGNORED_INPUT_TYPES or raw_type == 'checkbox':
                continue
            if raw_type == 'radio':
                if not name:
                    continue
                group = radio_groups.setdefault(name, {
                    'label': legend or nearby or name,
                    'help_parts': [],
                    'options': [],
                    'required': 'required' in ctrl.attrs,
                })
                for part in (legend, nearby):
                    if part and part not in group['help_parts']:
                        group['help_parts'].append(part)
                opt_label = direct_label or _clean_text(ctrl.attrs.get('value') or '')
                if opt_label and opt_label not in group['options']:
                    group['options'].append(opt_label)
                continue

            label = direct_label or nearby or placeholder
            if not label:
                continue
            help_parts = []
            for part in (legend, nearby):
                if part and part.casefold() != label.casefold() and part.casefold() not in label.casefold() and part not in help_parts:
                    help_parts.append(part)
            help_text = ' '.join(help_parts)[:form_questions.MAX_HELP_CHARS]
            field_type = 'textarea' if ctrl.tag == 'textarea' else ('select' if ctrl.tag == 'select' else raw_type)
            if field_type not in form_questions.ALLOWED_FIELD_TYPES:
                field_type = 'text'
            if _is_standard_or_ignored_field(label, name, field_id, autocomplete, field_type):
                continue
            options: list[str] = []
            if ctrl.tag == 'select':
                options, oversized = _select_options(ctrl)
                if oversized or len(options) < 2:
                    continue
            max_len = _parse_maxlength(ctrl.attrs.get('maxlength'))
            candidate = form_questions.FormQuestion(
                id=(field_id or name or f'field_{len(questions) + 1}')[:80],
                label=label[:form_questions.MAX_LABEL_CHARS],
                field_type=field_type,
                placeholder=placeholder[:form_questions.MAX_PLACEHOLDER_CHARS],
                help_text=help_text,
                options=tuple(options),
                max_length=max_len,
                required='required' in ctrl.attrs or '*' in label,
            )
            if form_questions.is_restricted_question(candidate):
                continue
            dedupe_key = f'{field_type}|{_strip_required_markers(candidate.label).casefold()}'
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            questions.append({
                'id': candidate.id,
                'label': candidate.label,
                'field_type': candidate.field_type,
                **({'placeholder': candidate.placeholder} if candidate.placeholder else {}),
                **({'help_text': candidate.help_text} if candidate.help_text else {}),
                **({'options': list(candidate.options)} if candidate.options else {}),
                **({'max_length': candidate.max_length} if candidate.max_length else {}),
                **({'required': True} if candidate.required else {}),
            })
            if len(questions) >= max_questions:
                break

        for name, group in radio_groups.items():
            if len(questions) >= max_questions:
                break
            if len(group['options']) < 2 or len(group['options']) > form_questions.MAX_OPTIONS:
                continue
            label = _clean_text(group['label'])
            if not label or _is_standard_or_ignored_field(label, name, '', '', 'radio'):
                continue
            help_text = ' '.join(group['help_parts'])[:form_questions.MAX_HELP_CHARS]
            candidate = form_questions.FormQuestion(
                id=name[:80],
                label=label[:form_questions.MAX_LABEL_CHARS],
                field_type='radio',
                help_text=help_text,
                options=tuple(group['options']),
                required=bool(group['required']),
            )
            if form_questions.is_restricted_question(candidate):
                continue
            dedupe_key = f'radio|{_strip_required_markers(candidate.label).casefold()}'
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            questions.append({
                'id': candidate.id,
                'label': candidate.label,
                'field_type': 'radio',
                **({'help_text': candidate.help_text} if candidate.help_text else {}),
                'options': list(candidate.options),
                **({'required': True} if candidate.required else {}),
            })
        if len(questions) >= max_questions:
            break

    if truncated:
        return InspectionOutcome('partial_scan')
    if not questions:
        if _UNAVAILABLE_OR_JS_SHELL_RE.search(raw_text[:20000]):
            return InspectionOutcome('fetch_failed')
        return InspectionOutcome('no_custom_fields')
    tone = form_questions.detect_form_tone(
        [*tone_samples, *(q['label'] for q in questions)],
        default_language=default_language,
    )
    return InspectionOutcome(
        'ok',
        InspectedForm(
            source_url=apply_urls.sanitize_url_for_storage(source_url) if apply_urls.is_safe_http_url(source_url) else source_url[:2000],
            tone=tone,
            has_cover_letter_upload=has_cover_letter_upload,
            questions=tuple(questions),
        ),
    )


def extract_custom_form_questions(
    html_bytes: bytes,
    source_url: str,
    *,
    default_language: str = 'de',
    max_questions: int = MAX_INSPECTED_QUESTIONS,
) -> InspectedForm | None:
    """Extract custom non-contact application questions from static HTML without executing scripts."""
    return extract_custom_form_questions_with_status(
        html_bytes,
        source_url,
        default_language=default_language,
        max_questions=max_questions,
    ).form


def _fetch_inspectable_html(client: Any, start_url: str) -> tuple[str, dict[str, Any] | None, bytes]:
    current = start_url
    if hasattr(client, '_raw'):
        for _ in range(MAX_REDIRECT_HOPS + 1):
            if not is_inspectable_url(current):
                return 'uninspectable_url', None, b''
            record, body = client._raw(current)
            if challenges.is_bot_challenge(body, record.get('cf_mitigated')):
                return 'bot_challenge', record, body
            if record.get('status') in {301, 302, 303, 307, 308} and record.get('location'):
                current = urljoin(current, str(record['location']))
                continue
            return 'ok', {**record, 'final_url': current}, body
        return 'fetch_failed', None, b''
    record, body = client.get(current)
    final_url = str(record.get('final_url') or current)
    if not is_inspectable_url(final_url):
        return 'uninspectable_url', None, b''
    return 'ok', {**record, 'final_url': final_url}, body


def inspect_public_form_with_status(
    url: str | None,
    *,
    default_language: str = 'de',
    client_factory: Callable[[], Any] | None = None,
) -> InspectionOutcome:
    """Fetch a public employer page outside DB transactions, checking domain policy before every hop."""
    if not is_inspectable_url(url):
        return InspectionOutcome('uninspectable_url')
    fetch_url = str(url).strip()
    try:
        client = (
            client_factory()
            if client_factory is not None
            else Client(
                Path(tempfile.gettempdir()) / 'radius-form-inspect',
                timeout=_FETCH_TIMEOUT_SECONDS,
                delay=0.2,
                max_requests=MAX_REDIRECT_HOPS + 1,
                persist_captures=False,
            )
        )
        fetch_state, record, body = _fetch_inspectable_html(client, fetch_url)
    except Exception as exc:
        LOG.debug('Form inspection fetch skipped for %s: %s', fetch_url, exc)
        return InspectionOutcome('fetch_failed')
    if fetch_state == 'bot_challenge':
        return InspectionOutcome('bot_challenge')
    if fetch_state == 'uninspectable_url':
        return InspectionOutcome('uninspectable_url')
    if fetch_state != 'ok' or record is None:
        return InspectionOutcome('fetch_failed')
    content_type = str(record.get('content_type') or '').casefold()
    if record.get('state') != 'ok' or not body or (content_type and 'html' not in content_type):
        return InspectionOutcome('fetch_failed')
    final_url = str(record.get('final_url') or fetch_url)
    return extract_custom_form_questions_with_status(body, final_url, default_language=default_language)


def inspect_public_form(
    url: str | None,
    *,
    default_language: str = 'de',
    client_factory: Callable[[], Any] | None = None,
) -> InspectedForm | None:
    return inspect_public_form_with_status(
        url,
        default_language=default_language,
        client_factory=client_factory,
    ).form


def _motivation_text(session: Session | None, profile_id: int, job_id: int) -> str:
    if session is None or not isinstance(session, Session):
        return ''
    row = session.get(ApplicationMotivation, (profile_id, job_id))
    return row.text.strip() if row is not None and isinstance(row.text, str) else ''


def compute_freshness_digest(
    profile: UserProfile,
    job: Job,
    *,
    source_url: str,
    cv_letter_signature: str = '',
    motivation_text: str = '',
) -> str:
    """Compute a deterministic freshness key covering URL, profile facts, localized preferences, employer, location, motivation, job text, and docs."""
    from hiring_scraper.app import auto_apply
    from hiring_scraper.app.application_documents_v2 import localized_preferences

    prefs = profile.preferences or {}
    company_name = auto_apply.job_company_name(job) or ''
    location_text = getattr(job, 'location_text', '') or ''
    job_text_sha = hashlib.sha256(
        f'{getattr(job, "title", "") or ""}\n{company_name}\n{location_text}\n{getattr(job, "description", "") or ""}'.encode('utf-8'),
    ).hexdigest()
    localized_prefs = {
        lang: auto_apply.saved_application_preferences(profile, lang)
        for lang in ('de', 'en')
    }
    localized_personal = {
        lang: (localized_preferences(prefs, lang).get('application_personalization') or {})
        for lang in ('de', 'en')
    }
    payload = {
        'source_url': canonical_source_url(source_url),
        'profile_version': getattr(profile, 'source_version', 0) or 0,
        'details': prefs.get('application_details') or {},
        'preferences': prefs.get('application_preferences') or {},
        'localized_preferences': localized_prefs,
        'personalization': prefs.get('application_personalization') or {},
        'localized_personalization': localized_personal,
        'job_id': job.id,
        'job_text_sha': job_text_sha,
        'motivation': motivation_text.strip(),
        'docs': cv_letter_signature,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _document_signature(session: Session, profile_id: int, job_id: int) -> str:
    from hiring_scraper.app.application_documents_v2 import latest
    parts = []
    for kind in ('cv', 'letter'):
        row = latest(session, profile_id, job_id, kind) if isinstance(session, Session) else None
        if row is not None:
            parts.append(f'{kind}:{row.version}:{row.revision}')
    return '|'.join(parts)


def load_saved_form_answers(
    session: Session,
    profile_id: int,
    job_id: int,
    *,
    profile: UserProfile | None = None,
    job: Job | None = None,
    expected_source_url: str | None = None,
) -> dict[str, Any] | None:
    row = session.get(ApplicationFormAnswers, (profile_id, job_id))
    if row is None:
        return None
    if getattr(row, 'status', 'ok') == 'no_custom_fields' or not row.answers:
        return None
    if expected_source_url and apply_urls.is_safe_http_url(expected_source_url):
        if canonical_source_url(row.source_url) != canonical_source_url(expected_source_url):
            return None
    if profile is not None and job is not None and row.input_digest:
        sig = _document_signature(session, profile_id, job_id)
        motivation = _motivation_text(session, profile_id, job_id)
        expected_digest = compute_freshness_digest(
            profile,
            job,
            source_url=expected_source_url or row.source_url,
            cv_letter_signature=sig,
            motivation_text=motivation,
        )
        if row.input_digest != expected_digest:
            return None
    question_meta = {
        q['id']: q for q in (row.questions or []) if isinstance(q, dict) and isinstance(q.get('id'), str)
    }
    enriched_answers: list[dict[str, Any]] = []
    for entry in (row.answers or []):
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        qmeta = question_meta.get(item.get('id'))
        if qmeta:
            item.setdefault('help_text', qmeta.get('help_text', ''))
            item.setdefault('placeholder', qmeta.get('placeholder', ''))
            if qmeta.get('field_type'):
                item.setdefault('field_type', qmeta['field_type'])
        enriched_answers.append(item)
    return {
        'source_url': row.source_url,
        'tone': row.tone,
        'has_cover_letter_upload': bool(row.has_cover_letter_upload),
        'input_digest': row.input_digest,
        'questions': list(row.questions or []),
        'answers': enriched_answers,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _resolve_session_factory(session_factory: Callable[[], Session] | None) -> Callable[[], Session]:
    return session_factory or SessionLocal


def enqueue_form_inspection(
    profile_id: int,
    job_id: int,
    *,
    source_url: str | None,
    language: str = 'de',
    model: str | None = None,
    provider: str | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> bool:
    """Queue a non-blocking form inspection without altering host/path routing or erasing valid answers."""
    if not apply_urls.is_public_employer_url(source_url, allow_dns_lookup=False):
        return False
    stored_url = apply_urls.sanitize_url_for_storage(str(source_url))
    now = utcnow()
    options = {k: v for k, v in {'model': model, 'provider': provider}.items() if v}
    factory = _resolve_session_factory(session_factory)
    with factory() as session:
        bind = session.get_bind() if hasattr(session, 'get_bind') else None
        dialect = bind.dialect.name if bind is not None else ''
        if dialect == 'postgresql':
            statement = pg_insert(ApplicationFormAnswers).values(
                profile_id=profile_id,
                job_id=job_id,
                source_url=stored_url,
                tone='sie',
                has_cover_letter_upload=False,
                input_digest=None,
                questions=[],
                answers=[],
                status='queued',
                generation=1,
                language=(language or 'de')[:8],
                attempts=0,
                available_at=now,
                lease_token=None,
                request_options=options or None,
                updated_at=now,
            )
            statement = statement.on_conflict_do_update(
                index_elements=[ApplicationFormAnswers.profile_id, ApplicationFormAnswers.job_id],
                set_={
                    'source_url': statement.excluded.source_url,
                    'status': 'queued',
                    'generation': ApplicationFormAnswers.generation + 1,
                    'language': statement.excluded.language,
                    'attempts': 0,
                    'available_at': now,
                    'lease_token': None,
                    'request_options': statement.excluded.request_options,
                    'updated_at': now,
                },
            )
            session.execute(statement)
        else:
            existing = session.get(ApplicationFormAnswers, (profile_id, job_id))
            if existing is None:
                session.add(ApplicationFormAnswers(
                    profile_id=profile_id,
                    job_id=job_id,
                    source_url=stored_url,
                    tone='sie',
                    has_cover_letter_upload=False,
                    input_digest=None,
                    questions=[],
                    answers=[],
                    status='queued',
                    generation=1,
                    language=(language or 'de')[:8],
                    attempts=0,
                    available_at=now,
                    lease_token=None,
                    request_options=options or None,
                    updated_at=now,
                ))
            else:
                existing.source_url = stored_url
                existing.status = 'queued'
                existing.generation = int(getattr(existing, 'generation', 0) or 0) + 1
                existing.language = (language or 'de')[:8]
                existing.attempts = 0
                existing.available_at = now
                existing.lease_token = None
                existing.request_options = options or None
                existing.updated_at = now
        session.commit()
    return True


def claim_form_inspection(*, session_factory: Callable[[], Session] | None = None) -> dict[str, Any] | None:
    """Claim one queued or lease-expired form inspection row with SKIP LOCKED."""
    now = utcnow()
    factory = _resolve_session_factory(session_factory)
    with factory() as session:
        stmt = (
            select(ApplicationFormAnswers)
            .where(
                ApplicationFormAnswers.status.in_(('queued', 'running')),
                ApplicationFormAnswers.available_at <= now,
            )
            .order_by(ApplicationFormAnswers.available_at.asc(), ApplicationFormAnswers.job_id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        row = session.scalars(stmt).first()
        if row is None:
            return None
        attempts = int(getattr(row, 'attempts', 0) or 0)
        if attempts >= MAX_FORM_INSPECTION_ATTEMPTS:
            row.status = 'failed'
            row.available_at = None
            row.lease_token = None
            row.updated_at = now
            session.commit()
            return None
        token = uuid4().hex
        row.status = 'running'
        row.attempts = attempts + 1
        row.lease_token = token
        row.available_at = now + FORM_INSPECTION_LEASE
        row.updated_at = now
        claimed = {
            'profile_id': row.profile_id,
            'job_id': row.job_id,
            'source_url': row.source_url,
            'language': row.language or 'de',
            'generation': int(row.generation),
            'lease_token': token,
            'attempts': row.attempts,
            'request_options': dict(row.request_options or {}),
        }
        session.commit()
        return claimed


def _build_fenced_save_statement(
    *,
    profile_id: int,
    job_id: int,
    clean_url: str,
    tone: str,
    has_cover_letter_upload: bool,
    input_digest: str | None,
    questions: list[dict[str, Any]],
    answers: list[dict[str, Any]],
    status: str,
    now: datetime,
    started_at: datetime | None,
    expected_generation: int | None,
    expected_lease_token: str | None,
):
    if expected_generation is not None:
        where_clause = [
            ApplicationFormAnswers.profile_id == profile_id,
            ApplicationFormAnswers.job_id == job_id,
            ApplicationFormAnswers.generation == expected_generation,
        ]
        if expected_lease_token is not None:
            where_clause.append(ApplicationFormAnswers.lease_token == expected_lease_token)
            where_clause.append(ApplicationFormAnswers.available_at > now)
        return (
            update(ApplicationFormAnswers)
            .where(*where_clause)
            .values(
                source_url=clean_url,
                tone=tone[:16],
                has_cover_letter_upload=bool(has_cover_letter_upload),
                input_digest=input_digest[:64] if input_digest else None,
                questions=questions,
                answers=answers,
                status=status[:32],
                available_at=None,
                lease_token=None,
                updated_at=now,
            )
        )
    statement = pg_insert(ApplicationFormAnswers).values(
        profile_id=profile_id,
        job_id=job_id,
        source_url=clean_url,
        tone=tone[:16],
        has_cover_letter_upload=bool(has_cover_letter_upload),
        input_digest=input_digest[:64] if input_digest else None,
        questions=questions,
        answers=answers,
        status=status[:32],
        generation=1,
        language='de',
        attempts=0,
        available_at=None,
        lease_token=None,
        updated_at=now,
    )
    started_ts = _as_utc(started_at)
    conflict_kwargs: dict[str, Any] = {
        'index_elements': [ApplicationFormAnswers.profile_id, ApplicationFormAnswers.job_id],
        'set_': {
            'source_url': statement.excluded.source_url,
            'tone': statement.excluded.tone,
            'has_cover_letter_upload': statement.excluded.has_cover_letter_upload,
            'input_digest': statement.excluded.input_digest,
            'questions': statement.excluded.questions,
            'answers': statement.excluded.answers,
            'status': statement.excluded.status,
            'generation': ApplicationFormAnswers.generation + 1,
            'available_at': None,
            'lease_token': None,
            'updated_at': statement.excluded.updated_at,
        },
    }
    if started_ts is not None:
        conflict_kwargs['where'] = ApplicationFormAnswers.updated_at <= started_ts
    return statement.on_conflict_do_update(**conflict_kwargs)


def save_form_answers(
    session: Session,
    *,
    profile_id: int,
    job_id: int,
    source_url: str,
    tone: str,
    has_cover_letter_upload: bool,
    input_digest: str | None,
    questions: list[dict[str, Any]],
    answers: list[dict[str, Any]],
    status: str = 'ok',
    started_at: datetime | None = None,
    expected_generation: int | None = None,
    expected_lease_token: str | None = None,
) -> dict[str, Any] | None:
    stored_url = apply_urls.sanitize_url_for_storage(source_url) if apply_urls.is_safe_http_url(source_url) else source_url[:2000]
    now = utcnow()
    bind = session.get_bind() if hasattr(session, 'get_bind') else None
    dialect = bind.dialect.name if bind is not None else ''
    if dialect == 'postgresql':
        statement = _build_fenced_save_statement(
            profile_id=profile_id,
            job_id=job_id,
            clean_url=stored_url,
            tone=tone,
            has_cover_letter_upload=has_cover_letter_upload,
            input_digest=input_digest,
            questions=questions,
            answers=answers,
            status=status,
            now=now,
            started_at=started_at,
            expected_generation=expected_generation,
            expected_lease_token=expected_lease_token,
        )
        result = session.execute(statement)
        if result.rowcount == 0:
            return None
    else:
        existing = session.get(ApplicationFormAnswers, (profile_id, job_id))
        if expected_generation is not None:
            if existing is None or int(getattr(existing, 'generation', 0)) != expected_generation:
                return None
            if expected_lease_token is not None:
                if getattr(existing, 'lease_token', None) != expected_lease_token:
                    return None
                avail_ts = _as_utc(getattr(existing, 'available_at', None))
                if avail_ts is None or avail_ts <= _as_utc(now):
                    return None
        elif existing is not None and started_at is not None:
            existing_ts = _as_utc(existing.updated_at)
            started_ts = _as_utc(started_at)
            if existing_ts is not None and started_ts is not None and existing_ts > started_ts:
                return None
        if existing is None:
            session.add(ApplicationFormAnswers(
                profile_id=profile_id,
                job_id=job_id,
                source_url=stored_url,
                tone=tone[:16],
                has_cover_letter_upload=bool(has_cover_letter_upload),
                input_digest=input_digest[:64] if input_digest else None,
                questions=questions,
                answers=answers,
                status=status[:32],
                generation=1,
                language='de',
                attempts=0,
                available_at=None,
                lease_token=None,
                updated_at=now,
            ))
        else:
            existing.source_url = stored_url
            existing.tone = tone[:16]
            existing.has_cover_letter_upload = bool(has_cover_letter_upload)
            existing.input_digest = input_digest[:64] if input_digest else None
            existing.questions = questions
            existing.answers = answers
            existing.status = status[:32]
            if expected_generation is None:
                existing.generation = int(getattr(existing, 'generation', 0) or 0) + 1
            existing.available_at = None
            existing.lease_token = None
            existing.updated_at = now
    session.flush()
    return {
        'source_url': stored_url,
        'tone': tone[:16],
        'has_cover_letter_upload': bool(has_cover_letter_upload),
        'input_digest': input_digest[:64] if input_digest else None,
        'questions': questions,
        'answers': answers,
        'status': status[:32],
        'updated_at': now.isoformat(),
    }


def _record_non_destructive_outcome(
    session: Session,
    *,
    profile_id: int,
    job_id: int,
    status: str,
    expected_generation: int,
    expected_lease_token: str,
    retry_at: datetime | None = None,
) -> None:
    now = utcnow()
    next_status = 'queued' if retry_at is not None else status[:32]
    bind = session.get_bind() if hasattr(session, 'get_bind') else None
    dialect = bind.dialect.name if bind is not None else ''
    if dialect == 'postgresql':
        session.execute(
            update(ApplicationFormAnswers)
            .where(
                ApplicationFormAnswers.profile_id == profile_id,
                ApplicationFormAnswers.job_id == job_id,
                ApplicationFormAnswers.generation == expected_generation,
                ApplicationFormAnswers.lease_token == expected_lease_token,
                ApplicationFormAnswers.available_at > now,
            )
            .values(
                status=next_status,
                available_at=retry_at,
                lease_token=None,
                updated_at=now,
            ),
        )
    else:
        existing = session.get(ApplicationFormAnswers, (profile_id, job_id))
        avail_ts = _as_utc(getattr(existing, 'available_at', None)) if existing is not None else None
        if (
            existing is not None
            and int(getattr(existing, 'generation', 0)) == expected_generation
            and getattr(existing, 'lease_token', None) == expected_lease_token
            and avail_ts is not None
            and avail_ts > _as_utc(now)
        ):
            existing.status = next_status
            existing.available_at = retry_at
            existing.lease_token = None
            existing.updated_at = now
    session.flush()


def _publish_lock_statements(profile_id: int, job_id: int) -> tuple[Any, Any, Any]:
    return (
        select(UserProfile).where(UserProfile.id == profile_id).with_for_update(read=True),
        select(Job).where(Job.id == job_id).with_for_update(read=True),
        select(ApplicationFormAnswers)
        .where(ApplicationFormAnswers.profile_id == profile_id, ApplicationFormAnswers.job_id == job_id)
        .with_for_update(),
    )


def _run_inspection_and_publish(
    profile_id: int,
    job_id: int,
    *,
    source_url: str | None,
    language: str,
    generate: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    client_factory: Callable[[], Any] | None = None,
    session_factory: Callable[[], Session] | None = None,
    started_at: datetime | None = None,
    expected_generation: int | None = None,
    expected_lease_token: str | None = None,
    attempts: int = 1,
) -> dict[str, Any]:
    factory = _resolve_session_factory(session_factory)
    run_started = started_at or utcnow()
    if not is_inspectable_url(source_url):
        if expected_generation is not None and expected_lease_token is not None:
            with factory() as session:
                _record_non_destructive_outcome(
                    session,
                    profile_id=profile_id,
                    job_id=job_id,
                    status='uninspectable_url',
                    expected_generation=expected_generation,
                    expected_lease_token=expected_lease_token,
                )
                session.commit()
        return {'attempted': False, 'outcome': 'uninspectable_url', 'questions_found': 0, 'answers_ready': 0}

    requested_stored = apply_urls.sanitize_url_for_storage(str(source_url))
    inspection = inspect_public_form_with_status(
        source_url,
        default_language=language,
        client_factory=client_factory,
    )
    if inspection.outcome != 'ok' or inspection.form is None or not inspection.form.questions:
        saved_outcome = inspection.outcome
        with factory() as session:
            if inspection.outcome == 'no_custom_fields':
                saved_empty = save_form_answers(
                    session,
                    profile_id=profile_id,
                    job_id=job_id,
                    source_url=requested_stored,
                    tone='sie',
                    has_cover_letter_upload=False,
                    input_digest=None,
                    questions=[],
                    answers=[],
                    status='no_custom_fields',
                    started_at=run_started if expected_generation is None else None,
                    expected_generation=expected_generation,
                    expected_lease_token=expected_lease_token,
                )
                if saved_empty is None:
                    saved_outcome = 'fenced_out'
            elif expected_generation is not None and expected_lease_token is not None:
                retry_at = (
                    utcnow() + FORM_INSPECTION_RETRY_DELAY
                    if inspection.outcome == 'fetch_failed' and attempts < MAX_FORM_INSPECTION_ATTEMPTS
                    else None
                )
                _record_non_destructive_outcome(
                    session,
                    profile_id=profile_id,
                    job_id=job_id,
                    status=inspection.outcome,
                    expected_generation=expected_generation,
                    expected_lease_token=expected_lease_token,
                    retry_at=retry_at,
                )
            session.commit()
        return {'attempted': True, 'outcome': saved_outcome, 'questions_found': 0, 'answers_ready': 0}

    inspected = inspection.form
    from hiring_scraper.app import apply_sessions

    with factory() as session:
        profile = session.get(UserProfile, profile_id)
        job = session.get(Job, job_id)
        if profile is None or job is None:
            return {'attempted': True, 'outcome': 'ok', 'questions_found': len(inspected.questions), 'answers_ready': 0}
        inv = apply_sessions._document_inventory(session, profile, job)
        cv_text = apply_sessions._tailored_cv_text(session, profile_id, job_id)
        context = form_questions.build_form_answer_context(
            session,
            profile,
            job,
            language=language or inv['language'],
            cv_text=cv_text,
            letter_text=inv['letter'],
        )
        started_digest = compute_freshness_digest(
            profile,
            job,
            source_url=requested_stored,
            cv_letter_signature=_document_signature(session, profile_id, job_id),
            motivation_text=_motivation_text(session, profile_id, job_id),
        )
        has_verified_cover_letter = 'cover_letter' in inv.get('files', {})

    result = form_questions.answer_form_questions(
        context,
        list(inspected.questions),
        page_url=requested_stored,
        page_tone=inspected.tone,
        has_cover_letter_upload=bool(inspected.has_cover_letter_upload and has_verified_cover_letter),
        generate=generate,
    )
    answers = result.get('answers') or []
    with factory() as session:
        bind = session.get_bind() if hasattr(session, 'get_bind') else None
        if bind is not None and bind.dialect.name == 'postgresql' and isinstance(session, Session):
            profile_lock, job_lock, row_lock = _publish_lock_statements(profile_id, job_id)
            profile = session.scalars(profile_lock.execution_options(populate_existing=True)).first()
            job = session.scalars(job_lock.execution_options(populate_existing=True)).first()
            session.scalars(row_lock.execution_options(populate_existing=True)).first()
        else:
            profile = session.get(UserProfile, profile_id)
            job = session.get(Job, job_id)
        if profile is None or job is None:
            return {'attempted': True, 'outcome': 'stale_inputs', 'questions_found': len(inspected.questions), 'answers_ready': 0}
        current_digest = compute_freshness_digest(
            profile,
            job,
            source_url=requested_stored,
            cv_letter_signature=_document_signature(session, profile_id, job_id),
            motivation_text=_motivation_text(session, profile_id, job_id),
        )
        if current_digest != started_digest:
            if expected_generation is not None and expected_lease_token is not None:
                _record_non_destructive_outcome(
                    session,
                    profile_id=profile_id,
                    job_id=job_id,
                    status='stale_inputs',
                    expected_generation=expected_generation,
                    expected_lease_token=expected_lease_token,
                )
                session.commit()
            return {'attempted': True, 'outcome': 'stale_inputs', 'questions_found': len(inspected.questions), 'answers_ready': 0}
        saved = save_form_answers(
            session,
            profile_id=profile_id,
            job_id=job_id,
            source_url=requested_stored,
            tone=result.get('tone') or inspected.tone,
            has_cover_letter_upload=bool(inspected.has_cover_letter_upload and has_verified_cover_letter),
            input_digest=current_digest,
            questions=list(inspected.questions),
            answers=answers,
            status='ok',
            started_at=run_started if expected_generation is None else None,
            expected_generation=expected_generation,
            expected_lease_token=expected_lease_token,
        )
        session.commit()
    if saved is None:
        return {
            'attempted': True,
            'outcome': 'fenced_out',
            'questions_found': len(inspected.questions),
            'answers_ready': 0,
            'record': None,
        }
    ready_count = sum(1 for item in answers if item.get('status') == 'answered' and item.get('value'))
    return {
        'attempted': True,
        'outcome': 'ok',
        'questions_found': len(inspected.questions),
        'answers_ready': ready_count,
        'record': saved,
    }


def pregenerate_for_prepared_job(
    profile_id: int,
    job_id: int,
    *,
    source_url: str | None,
    language: str,
    input_digest: str | None = None,
    generate: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    client_factory: Callable[[], Any] | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> dict[str, Any]:
    """Inspect a public employer form on demand and store pre-generated answers with atomic fencing."""
    return _run_inspection_and_publish(
        profile_id,
        job_id,
        source_url=source_url,
        language=language,
        generate=generate,
        client_factory=client_factory,
        session_factory=session_factory,
    )


def process_form_inspection_once(
    *,
    session_factory: Callable[[], Session] | None = None,
    client_factory: Callable[[], Any] | None = None,
    generate: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> bool:
    """Process one queued background form inspection completely outside preparation lanes."""
    factory = _resolve_session_factory(session_factory)
    claimed = claim_form_inspection(session_factory=factory)
    if claimed is None:
        return False
    opts = claimed.get('request_options') or {}
    effective_generate = generate
    if effective_generate is None:
        from hiring_scraper.app import codex_runtime

        def _worker_generate(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
            kwargs: dict[str, Any] = {'timeout': form_questions.GENERATION_TIMEOUT_SECONDS}
            if opts.get('model'):
                kwargs['model'] = opts['model']
            if opts.get('provider'):
                kwargs['provider'] = opts['provider']
            return codex_runtime.generate(prompt, schema, **kwargs)

        effective_generate = _worker_generate
    try:
        _run_inspection_and_publish(
            claimed['profile_id'],
            claimed['job_id'],
            source_url=claimed['source_url'],
            language=claimed['language'],
            generate=effective_generate,
            client_factory=client_factory,
            session_factory=factory,
            expected_generation=claimed['generation'],
            expected_lease_token=claimed['lease_token'],
            attempts=claimed['attempts'],
        )
    except Exception as exc:
        LOG.warning('Background form inspection failed for job %s (%s)', claimed['job_id'], type(exc).__name__)
        with factory() as session:
            retry_at = (
                utcnow() + FORM_INSPECTION_RETRY_DELAY
                if claimed['attempts'] < MAX_FORM_INSPECTION_ATTEMPTS
                else None
            )
            _record_non_destructive_outcome(
                session,
                profile_id=claimed['profile_id'],
                job_id=claimed['job_id'],
                status='failed',
                expected_generation=claimed['generation'],
                expected_lease_token=claimed['lease_token'],
                retry_at=retry_at,
            )
            session.commit()
    return True
