from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import re
import tempfile
from typing import Any, Callable
from urllib.parse import urlsplit

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from hiring_scraper import challenges
from hiring_scraper.app import apply_session, apply_urls, form_questions
from hiring_scraper.app.database import SessionLocal
from hiring_scraper.app.models import ApplicationFormAnswers, Job, UserProfile, utcnow
from hiring_scraper.app.posting_fetch import MAX_HTML_BYTES, _decode_html
from hiring_scraper.html_tree import _Element, _TreeParser, _clean_text, _visible_text
from hiring_scraper.http import Client

LOG = logging.getLogger(__name__)

MAX_INSPECTED_QUESTIONS = 8
MAX_HTML_FORMS = 12
MAX_FORM_CONTROLS = 120
_FETCH_TIMEOUT_SECONDS = 6

_LINKEDIN_HOSTS = frozenset({'linkedin.com', 'lnkd.in'})
_LOGIN_WALL_RE = re.compile(
    r'\b(?:sign\s+in\s+to\s+apply|log\s+in\s+to\s+apply|please\s+log\s+in|bitte\s+melden\s+sie\s+sich\s+an|'
    r'anmelden\s+um\s+sich\s+zu\s+bewerben)\b',
    re.I,
)
_SEARCH_OR_NEWSLETTER_RE = re.compile(
    r'\b(?:newsletter|suche|search|cookie|consent|login|sign\s*in|anmelden|passwort\s+vergessen)\b',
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
_COVER_LETTER_UPLOAD_RE = re.compile(
    r'\b(?:anschreiben|motivationsschreiben|cover\s*letter|bewerbungsunterlagen|unterlagen|dokumente|documents?|attachments?)\b',
    re.I,
)
_APPLICATION_FORM_CUE_RE = re.compile(
    r'\b(?:bewerb|apply|application|lebenslauf|cv|resume|anschreiben|cover\s*letter|nachricht|message|'
    r'gehalt|salary|eintritt|start\s*date|k[üu]ndigungsfrist|notice\s*period|karriere|career|erz[äa]hl)\b',
    re.I,
)
_IGNORED_INPUT_TYPES = frozenset({'hidden', 'submit', 'button', 'reset', 'image', 'password', 'search', 'file'})


@dataclass(frozen=True)
class InspectedForm:
    source_url: str
    tone: str
    has_cover_letter_upload: bool
    questions: tuple[dict[str, Any], ...]


def is_inspectable_url(url: str | None) -> bool:
    """Return True only for public direct employer/ATS URLs eligible for read-only inspection."""
    if not apply_urls.is_safe_http_url(url):
        return False
    cleaned = str(url).strip()
    if apply_urls.is_arbeitsagentur_url(cleaned):
        return False
    host = (urlsplit(cleaned).hostname or '').casefold().rstrip('.')
    if any(host == bad or host.endswith('.' + bad) for bad in _LINKEDIN_HOSTS):
        return False
    return apply_session._public_host(host)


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
    if autocomplete and autocomplete.casefold().split()[-1] in _STANDARD_AUTOCOMPLETE:
        return True
    stripped = _strip_required_markers(label)
    if stripped and _STANDARD_FIELD_RE.fullmatch(stripped):
        return True
    if field_type != 'textarea':
        for attr in (name, field_id):
            if attr and _STANDARD_NAME_TOKEN_RE.search(attr):
                return True
    return False


def _select_options(el: _Element) -> list[str]:
    options: list[str] = []
    seen: set[str] = set()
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
            seen.add(text.casefold())
            options.append(text)
            if len(options) >= form_questions.MAX_OPTIONS:
                break
    return options


def _is_application_form(form_el: _Element) -> bool:
    if (form_el.attrs.get('role') or '').casefold() == 'search':
        return False
    form_text = _visible_text(form_el, limit=2000)
    controls = [el for el in _walk(form_el) if el.tag in {'input', 'textarea', 'select'}]
    if not controls:
        return False
    visible_controls = [
        el for el in controls
        if not el.hidden and (el.attrs.get('type') or 'text').casefold() != 'hidden'
    ]
    if not visible_controls:
        return False
    has_search = any((el.attrs.get('type') or '').casefold() == 'search' for el in visible_controls)
    if has_search and len(visible_controls) <= 3:
        return False
    has_password = any((el.attrs.get('type') or '').casefold() == 'password' for el in visible_controls)
    has_file = any((el.attrs.get('type') or '').casefold() == 'file' for el in visible_controls)
    has_textarea = any(el.tag == 'textarea' for el in visible_controls)
    if has_password and not has_file and not has_textarea and len(visible_controls) <= 4:
        return False
    if has_file or has_textarea:
        return True
    if len(visible_controls) >= 3 and _APPLICATION_FORM_CUE_RE.search(form_text):
        return True
    form_attr = ' '.join(
        filter(None, (form_el.attrs.get('id'), form_el.attrs.get('class'), form_el.attrs.get('action'))),
    )
    if _SEARCH_OR_NEWSLETTER_RE.search(form_attr) and not _APPLICATION_FORM_CUE_RE.search(form_text):
        return False
    return len(visible_controls) >= 4


def extract_custom_form_questions(
    html_bytes: bytes,
    source_url: str,
    *,
    default_language: str = 'de',
    max_questions: int = MAX_INSPECTED_QUESTIONS,
) -> InspectedForm | None:
    """Extract custom non-contact application questions from static HTML without executing scripts."""
    html_text = _decode_html(html_bytes)
    if not html_text or challenges.is_bot_challenge(html_text) or _LOGIN_WALL_RE.search(html_text[:4000]):
        return None
    parser = _TreeParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return None
    root = parser.root
    labels_by_id = _label_map(root)

    forms = [el for el in _walk(root) if el.tag == 'form' and not el.hidden][:MAX_HTML_FORMS]
    app_forms = [form for form in forms if _is_application_form(form)]
    if not app_forms:
        return None

    has_cover_letter_upload = False
    has_any_file_upload = False
    questions: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    tone_samples: list[str] = []

    for form in app_forms:
        form_snippet = _visible_text(form, limit=1500)
        if form_snippet:
            tone_samples.append(form_snippet)
        radio_groups: dict[str, dict[str, Any]] = {}
        controls = [el for el in _walk(form) if el.tag in {'input', 'textarea', 'select'}][:MAX_FORM_CONTROLS]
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
            if raw_type == 'file':
                has_any_file_upload = True
                upload_text = ' '.join(filter(None, (direct_label, nearby, name, field_id, placeholder)))
                if _COVER_LETTER_UPLOAD_RE.search(upload_text):
                    has_cover_letter_upload = True
                continue
            if raw_type in _IGNORED_INPUT_TYPES:
                continue
            if raw_type == 'checkbox':
                continue
            if raw_type == 'radio':
                if not name:
                    continue
                group = radio_groups.setdefault(name, {
                    'label': _fieldset_legend(ctrl) or nearby or name,
                    'options': [],
                    'required': 'required' in ctrl.attrs,
                })
                opt_label = direct_label or _clean_text(ctrl.attrs.get('value') or '')
                if opt_label and opt_label not in group['options']:
                    group['options'].append(opt_label)
                continue

            label = direct_label or nearby or placeholder
            if not label:
                continue
            help_text = nearby if nearby and nearby.casefold() != label.casefold() and nearby.casefold() not in label.casefold() else ''
            field_type = 'textarea' if ctrl.tag == 'textarea' else ('select' if ctrl.tag == 'select' else raw_type)
            if field_type not in form_questions.ALLOWED_FIELD_TYPES:
                field_type = 'text'
            if _is_standard_or_ignored_field(label, name, field_id, autocomplete, field_type):
                continue
            options = _select_options(ctrl) if ctrl.tag == 'select' else []
            if ctrl.tag == 'select' and len(options) < 2:
                continue
            max_len_raw = (ctrl.attrs.get('maxlength') or '').strip()
            max_len = int(max_len_raw) if max_len_raw.isdigit() and int(max_len_raw) > 0 else None
            candidate = form_questions.FormQuestion(
                id=field_id or name or f'field_{len(questions) + 1}',
                label=label[:form_questions.MAX_LABEL_CHARS],
                field_type=field_type,
                placeholder=placeholder[:form_questions.MAX_PLACEHOLDER_CHARS],
                help_text=help_text[:form_questions.MAX_HELP_CHARS],
                options=tuple(options),
                max_length=min(max_len, form_questions.MAX_ANSWER_CHARS) if max_len else None,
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
            if len(group['options']) < 2:
                continue
            label = _clean_text(group['label'])
            if not label or _is_standard_or_ignored_field(label, name, '', '', 'radio'):
                continue
            candidate = form_questions.FormQuestion(
                id=name,
                label=label[:form_questions.MAX_LABEL_CHARS],
                field_type='radio',
                options=tuple(group['options'][:form_questions.MAX_OPTIONS]),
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
                'options': list(candidate.options),
                **({'required': True} if candidate.required else {}),
            })
        if len(questions) >= max_questions:
            break

    if not questions:
        return None
    tone = form_questions.detect_form_tone(
        [*tone_samples, *(q['label'] for q in questions)],
        default_language=default_language,
    )
    return InspectedForm(
        source_url=source_url,
        tone=tone,
        has_cover_letter_upload=has_cover_letter_upload or has_any_file_upload,
        questions=tuple(questions),
    )


def inspect_public_form(
    url: str | None,
    *,
    default_language: str = 'de',
    client_factory: Callable[[], Any] | None = None,
) -> InspectedForm | None:
    """Fetch a public employer page outside DB transactions and inspect custom form questions."""
    if not is_inspectable_url(url):
        return None
    fetch_url = str(url).strip()
    try:
        client = (
            client_factory()
            if client_factory is not None
            else Client(
                Path(tempfile.gettempdir()) / 'radius-form-inspect',
                timeout=_FETCH_TIMEOUT_SECONDS,
                delay=0.2,
                max_requests=3,
                persist_captures=False,
            )
        )
        record, body = client.get(fetch_url)
    except Exception as exc:
        LOG.debug('Form inspection fetch skipped for %s: %s', fetch_url, exc)
        return None
    content_type = str(record.get('content_type') or '').casefold()
    if record.get('state') != 'ok' or not body or (content_type and 'html' not in content_type):
        return None
    if len(body) > MAX_HTML_BYTES * 2:
        body = body[:MAX_HTML_BYTES * 2]
    final_url = str(record.get('final_url') or fetch_url)
    if not is_inspectable_url(final_url):
        return None
    return extract_custom_form_questions(body, final_url, default_language=default_language)


def load_saved_form_answers(session: Session, profile_id: int, job_id: int) -> dict[str, Any] | None:
    row = session.get(ApplicationFormAnswers, (profile_id, job_id))
    if row is None:
        return None
    return {
        'source_url': row.source_url,
        'tone': row.tone,
        'has_cover_letter_upload': bool(row.has_cover_letter_upload),
        'input_digest': row.input_digest,
        'questions': list(row.questions or []),
        'answers': list(row.answers or []),
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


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
) -> dict[str, Any]:
    now = utcnow()
    dialect = session.get_bind().dialect.name if session.get_bind() is not None else ''
    if dialect == 'postgresql':
        statement = pg_insert(ApplicationFormAnswers).values(
            profile_id=profile_id,
            job_id=job_id,
            source_url=source_url[:2000],
            tone=tone[:16],
            has_cover_letter_upload=bool(has_cover_letter_upload),
            input_digest=input_digest[:64] if input_digest else None,
            questions=questions,
            answers=answers,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[ApplicationFormAnswers.profile_id, ApplicationFormAnswers.job_id],
            set_={
                'source_url': statement.excluded.source_url,
                'tone': statement.excluded.tone,
                'has_cover_letter_upload': statement.excluded.has_cover_letter_upload,
                'input_digest': statement.excluded.input_digest,
                'questions': statement.excluded.questions,
                'answers': statement.excluded.answers,
                'updated_at': statement.excluded.updated_at,
            },
        )
        session.execute(statement)
    else:
        existing = session.get(ApplicationFormAnswers, (profile_id, job_id))
        if existing is None:
            session.add(ApplicationFormAnswers(
                profile_id=profile_id,
                job_id=job_id,
                source_url=source_url[:2000],
                tone=tone[:16],
                has_cover_letter_upload=bool(has_cover_letter_upload),
                input_digest=input_digest[:64] if input_digest else None,
                questions=questions,
                answers=answers,
                updated_at=now,
            ))
        else:
            existing.source_url = source_url[:2000]
            existing.tone = tone[:16]
            existing.has_cover_letter_upload = bool(has_cover_letter_upload)
            existing.input_digest = input_digest[:64] if input_digest else None
            existing.questions = questions
            existing.answers = answers
            existing.updated_at = now
    session.flush()
    return {
        'source_url': source_url[:2000],
        'tone': tone[:16],
        'has_cover_letter_upload': bool(has_cover_letter_upload),
        'input_digest': input_digest[:64] if input_digest else None,
        'questions': questions,
        'answers': answers,
        'updated_at': now.isoformat(),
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
    session_factory: Callable[[], Session] = SessionLocal,
) -> dict[str, Any]:
    """Inspect a public employer form and store pre-generated answers without blocking document prep."""
    if not is_inspectable_url(source_url):
        return {'attempted': False, 'questions_found': 0, 'answers_ready': 0}
    inspected = inspect_public_form(
        source_url,
        default_language=language,
        client_factory=client_factory,
    )
    if inspected is None or not inspected.questions:
        return {'attempted': True, 'questions_found': 0, 'answers_ready': 0}

    from hiring_scraper.app import apply_sessions

    with session_factory() as session:
        profile = session.get(UserProfile, profile_id)
        job = session.get(Job, job_id)
        if profile is None or job is None:
            return {'attempted': True, 'questions_found': len(inspected.questions), 'answers_ready': 0}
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

    result = form_questions.answer_form_questions(
        context,
        list(inspected.questions),
        page_url=inspected.source_url,
        page_tone=inspected.tone,
        has_cover_letter_upload=inspected.has_cover_letter_upload,
        generate=generate,
    )
    answers = result.get('answers') or []
    with session_factory() as session:
        saved = save_form_answers(
            session,
            profile_id=profile_id,
            job_id=job_id,
            source_url=inspected.source_url,
            tone=result.get('tone') or inspected.tone,
            has_cover_letter_upload=inspected.has_cover_letter_upload,
            input_digest=input_digest,
            questions=list(inspected.questions),
            answers=answers,
        )
        session.commit()
    ready_count = sum(1 for item in answers if item.get('status') == 'answered' and item.get('value'))
    return {
        'attempted': True,
        'questions_found': len(inspected.questions),
        'answers_ready': ready_count,
        'record': saved,
    }
