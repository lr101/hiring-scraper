from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Literal
import unicodedata

from sqlalchemy.orm import Session

from hiring_scraper.app import apply_session, apply_urls
from hiring_scraper.app.board_scope import _COUNTRIES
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
    r'(?:\b(?:password|passwort|kennwort|passphrase|pin|otp|tan|token|secret|captcha|iban|bic|'
    r'bank\w*|kontonummer|credit.?card|kreditkarte\w*|steuernummer|steuer-?id|sozialversicherung\w*|'
    r'social\s+security|ausweisnummer|passport\s+number|data\s+retention|datenaufbewahrung|'
    r'datenspeicherung|bewerberpool|talent\s*pool|dsgvo|gdpr|einverstanden|erm[äa]chtig\w*|'
    r'certif(?:y|ies|ied|ication)|attest\w*|hereby|affirm\w*|swear|warrant|acknowledge\w*|'
    r'consent\w*|opt[\s-]?in|permission|background\s+check|criminal|convict\w*|felony|'
    r'disabilit\w*|disabled|accommodat\w*|handicap\w*|medical|health|veteran|ethnicity|'
    r'gender\s+identity|sexual\s+orientation|religion|marital\s+status|behindert\w*|'
    r'schwerbehinder\w*|gesundheit\w*|strafregister|f[üu]hrungszeugnis|'
    r'security\s+clearance|sicherheits[üu]berpr[üu]fung|versichere|'
    r'best[äa]tige\w*|referenzen\s+einholen)\b|'
    r'(?:store|keep|retain|process|save)\s+(?:your|my)\s+(?:personal\s+)?(?:data|information|cv|resume|application)|'
    r'\b(?:authori[sz](?:e|ing)\s+(?!to\s+work\b)[a-z0-9]|'
    r'(?:check|verify|verifying|validate|validating|investigate|screen|screening)\s+(?:your|my|the\s+applicant\'?s?)\b|'
    r'to\s+(?:check|verify|validate|confirm|investigate|screen)\s+(?:your|my|the\s+applicant\'?s?)\b|'
    r'confirm\s+(?:that\s+)?(?:i|you|my|your)\b|please\s+confirm\b|kindly\s+confirm\b|'
    r'by\s+(?:submitting|checking|selecting|applying)\b|'
    r'declare\s+that|d[üu]rfen\s+wir|[üu]berpr[üu]fung\s+(?:meiner|ihrer)|'
    r'ich\s+erkl[äa]re\s+mich|hiermit\s+(?:best[äa]tige|versichere|erkl[äa]re|willige))\b|'
    r'(?:^|[\s:;,.("\'])(?:i|ich)\s+(?:hereby\s+)?(?:confirm|certify|attest|declare|affirm|agree|'
    r'consent|acknowledge|verify|validate|understand|represent|warrant|state|swear|accept|grant|'
    r'permit|allow|best[äa]tige|versichere|erkl[äa]re|stimme|willige|akzeptiere|erkenne)\b|'
    r'\bpersonal\s+data\b|\bpersonenbezogene\w*\s+daten\b|'
    r'\bfuture\s+(?:vacancies|roles|opportunities|positions)\b|\bzuk[üu]nftige\w*\s+(?:stellen|vakanzen|positionen)\b|'
    r'(?:speicherung|verarbeitung|aufbewahrung)\s+(?:meiner|ihrer)\s+daten)',
    re.I,
)
_GERMAN_DU_RE = re.compile(
    r'\b(?:erz[äa]hl\s+uns|dein(?:e[mnrs]?)?|dir|dich|du|euch|euer|eure[mnrs]?|bewirb\s+dich|schreib\s+uns|'
    r'm[öo]chtest\s+du|willst\s+du|hast\s+du|bist\s+du|kannst\s+du)\b',
    re.I,
)
_GERMAN_SIE_RE = re.compile(
    r'\b(?:erz[äa]hlen\s+sie|m[öo]chten\s+sie|wollen\s+sie|w[üu]rden\s+sie|bringen\s+sie|haben\s+sie|'
    r'sind\s+sie|k[öo]nnen\s+sie|waren\s+sie|arbeiten\s+sie|suchen\s+sie|warum\s+sie|was\s+sie|wie\s+sie|'
    r'wann\s+sie|bewerben\s+sie\s+sich|teilen\s+sie\s+uns|senden\s+sie|nennen\s+sie|beschreiben\s+sie|'
    r'ihnen|ihr(?:e[mnrs]?)?\s+(?:nachricht|anschreiben|bewerbung|lebenslauf|gehaltsvorstellung|'
    r'verf[üu]gbarkeit|eintrittstermin|k[üu]ndigungsfrist|motivation|vorname|nachname|telefon|e-?mail|'
    r'erfahrung|st[äa]rken|profil|gehalt|wunschgehalt))\b',
    re.I,
)
_GERMAN_CUE_RE = re.compile(
    r'\b(?:bewerbung|lebenslauf|anschreiben|nachricht|gehaltsvorstellung|eintrittstermin|k[üu]ndigungsfrist|'
    r'stellenanzeige|arbeitserlaubnis|umzug|erz[äa]hl|warum|wann|wie|bitte|uns|[üu]ber\s+dich|[üu]ber\s+sie|'
    r'arbeiten|unternehmen|team)\b',
    re.I,
)
_ENGLISH_CUE_RE = re.compile(
    r'\b(?:tell\s+us|about\s+yourself|your\s+message|cover\s+letter|resume|salary|notice\s+period|'
    r'start\s+date|work\s+authorization|why\s+do\s+you|please\s+share|how\s+did\s+you\s+hear)\b',
    re.I,
)

_SALARY_Q_RE = re.compile(r'(?:gehalt|\b(?:salary|compensation|pay\s+expectation|stundenlohn|stundensatz)\b)', re.I)
_CURRENT_SALARY_RE = re.compile(
    r'\b(?:current|present|previous|prior|last|existing|aktuell\w*|bisherig\w*|derzeitig\w*|letzt\w*)\b',
    re.I,
)
_NOTICE_Q_RE = re.compile(r'\b(?:k[üu]ndigungsfrist|notice\s+period)\b', re.I)
_START_DATE_Q_RE = re.compile(r'\b(?:eintrittstermin|eintrittsdatum|fr[üu]hest\w*\s+eintritt|verf[üu]gbar\s+ab|starttermin|startdatum|available\s+from|earliest\s+start|start\s+date)\b', re.I)
_WORK_AUTH_Q_RE = re.compile(r'\b(?:arbeitserlaubnis|aufenthaltstitel|work\s+authori[sz]ation|work\s+permit|authori[sz]ed\s+to\s+work|legally\s+authori[sz]ed|eligible\s+to\s+work|berechtigt.*zu\s+arbeiten)\b', re.I)
_WORK_AUTH_QUALIFIER_RE = re.compile(
    r'\b(?:permanent\w*|unrestricted|unlimited|indefinite|unbefristet\w*|dauerhaft\w*|'
    r'citizen\w*|staatsb[üu]rger\w*|staatsangeh[öo]rigkeit|nationality|national|'
    r'blue\s+card|blaue\s+karte|green\s+card|settlement\s+permit|niederlassungserlaubnis|'
    r'dual\s+citizen\w*|passport|reisepass|residen(?:t|cy)|wohnsitz|'
    r'security\s+clearance|sicherheits[üu]berpr[üu]fung|visa\s+type|aufenthaltsstatus)\b',
    re.I,
)
_DECLARATION_STATEMENT_RE = re.compile(
    r'(?:^\s*(?:i|ich)\b|\b(?:i|ich)\s+(?:hereby\s+)?(?:am|have|hold|confirm|certify|declare|attest|agree|consent|affirm|verify|validate|will|bin|habe|besitze)\b)',
    re.I,
)
_WH_QUESTION_RE = re.compile(
    r'\b(?:what|which|who|where|when|why|how\s+(?:long|often|many|much)|welch\w*|was\s+f[üu]r|wie\s+(?:lange|oft|viele)|bis\s+wann)\b',
    re.I,
)
_NEED_PERMIT_RE = re.compile(r'\b(?:need|require|ben[öo]tig\w*|brauch\w*)\b[^?.!]{0,50}\b(?:work\s+permit|arbeitserlaubnis|aufenthaltstitel|visa|visum)\b', re.I)
_SPONSORSHIP_Q_RE = re.compile(r'\b(?:sponsorship|visa\s+sponsor\w*|visum\w*.*unterst[üu]tz\w*|require\s+sponsor\w*)\b', re.I)
_SPONSORSHIP_REQUIRE_RE = re.compile(
    r'(?:\b(?:require|need|ben[öo]tig\w*|brauch\w*)\b[^?.!]{0,60}\b(?:sponsorship|visa\s+sponsor\w*|visum\w*-?unterst[üu]tz\w*)\b|'
    r'\b(?:sponsorship|visa\s+sponsor\w*)\b[^?.!]{0,40}\b(?:required|needed|erforderlich|notwendig)\b)',
    re.I,
)
_WITHOUT_SPONSORSHIP_RE = re.compile(r'\b(?:without\s+(?:visa\s+)?sponsorship|no\s+(?:visa\s+)?sponsorship|ohne\s+(?:visum\w*-?)?unterst[üu]tz\w*)\b', re.I)
_WORK_WITHOUT_SPONSORSHIP_RE = re.compile(
    r'\b(?:(?:can|may|able)\b[^?.!]{0,30}\bwork|work\s+without|arbeiten\s+ohne|k[öo]nnen\s+sie[^?.!]{0,30}\barbeiten)\b',
    re.I,
)
_NEGATION_RE = re.compile(r"\b(?:not|n't|cannot|can't|no\s+longer|never|without|nicht|kein\w*|ohne)\b", re.I)
_DRIVING_LICENCE_Q_RE = re.compile(r"\b(?:f[üu]hrerschein\w*|driv(?:ing|er'?s?)\s+licen[cs]e\w*|fahrerlaubnis)\b", re.I)
_NATIONALITY_Q_RE = re.compile(r'\b(?:staatsangeh[öo]rigkeit|staatsb[üu]rger\w*|nationality|citizen\w*)\b', re.I)
_BIRTH_DATE_Q_RE = re.compile(r'\b(?:geburtsdatum|date\s+of\s+birth|birth\s+date|birthday)\b', re.I)
_RELOCATE_Q_RE = re.compile(r'\b(?:umzugsbereit\w*|umzug|relocat\w*)\b', re.I)
_RELOCATE_WILLING_RE = re.compile(r'\b(?:willing\s+to\s+relocate|open\s+to\s+relocat\w*|able\s+to\s+relocate|umzugsbereit\w*|bereit\b[^?.!]{0,30}\bumzuziehen)\b', re.I)
_RELOCATE_ASSISTANCE_RE = re.compile(
    r'\b(?:assistance|support|package|reimburse\w*|allowance|bonus|stipend|benefit|cost|costs|expense\w*|'
    r'hilfe|unterst[üu]tz\w*|kosten|zuschuss|pauschale|require\s+relocation|need\s+relocation)\b',
    re.I,
)
_ONSITE_Q_RE = re.compile(r'\b(?:vor\s+ort|pr[äa]senz\w*|on-?site)\b', re.I)
_ONSITE_WILLING_RE = re.compile(
    r'\b(?:willing\s+to\s+work\s+on-?site|open\s+to\s+(?:working\s+)?on-?site|able\s+to\s+work\s+on-?site|'
    r'can\s+you\s+work\s+on-?site|vor\s+ort\s+arbeiten|pr[äa]senz\w*\s+arbeiten|bereit\b[^?.!]{0,30}\bvor\s+ort)\b',
    re.I,
)
_QUANTITATIVE_Q_RE = re.compile(
    r'\b(?:how\s+many|wie\s+viele|number\s+of|anzahl|days\s+per\s+week|tage\s+pro\s+woche|how\s+often|wie\s+oft|'
    r'in\s+weeks|in\s+wochen|in\s+days|in\s+tagen|in\s+months|in\s+monaten|percentage|prozent)\b',
    re.I,
)
_NON_CURRENCY_ACRONYMS = frozenset({
    'FTE', 'OTE', 'CTC', 'GPA', 'MBA', 'PHD', 'PDF', 'MIN', 'MAX', 'NET', 'AVG', 'EST',
    'PER', 'FOR', 'AND', 'THE', 'YOU', 'ARE', 'NOT', 'YES', 'DER', 'DIE', 'DAS', 'UND',
    'MIT', 'VON', 'PRO', 'BIS', 'STD', 'MON', 'JAH', 'HRS', 'DAY', 'JOB', 'PAY', 'TAX',
    'RAW', 'ANN', 'GRO', 'SAL', 'CUR', 'EXP', 'REQ',
})
_NON_CURRENCY_LOWER_3 = frozenset({
    'the', 'and', 'for', 'per', 'all', 'any', 'one', 'two', 'six', 'ten', 'net', 'max',
    'min', 'ote', 'ctc', 'fte', 'der', 'die', 'das', 'dem', 'den', 'ein', 'pro', 'bis',
    'von', 'mit', 'und', 'our', 'his', 'her', 'its', 'you', 'now', 'day', 'hrs', 'job',
    'pay', 'tax', 'raw', 'full',
})
_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('EUR', re.compile(r'(?:\bEUR\b|\beuros?\b|€)', re.I)),
    ('AUD', re.compile(r'(?:\bAUD\b|\bA\$)', re.I)),
    ('CAD', re.compile(r'(?:\bCAD\b|\bC\$)', re.I)),
    ('NZD', re.compile(r'(?:\bNZD\b|\bNZ\$)', re.I)),
    ('HKD', re.compile(r'(?:\bHKD\b|\bHK\$)', re.I)),
    ('SGD', re.compile(r'(?:\bSGD\b|\bS\$)', re.I)),
    ('BRL', re.compile(r'(?:\bBRL\b|\bR\$)', re.I)),
    ('USD', re.compile(r'(?:\bUSD\b|\bUS\$|\bdollars?\b|(?<![ACSRHZK])\$)', re.I)),
    ('CHF', re.compile(r'(?:\bCHF\b|\bfranken\b|\bswiss\s+francs?\b)', re.I)),
    ('GBP', re.compile(r'(?:\bGBP\b|\bpounds?\b|£)', re.I)),
    ('INR', re.compile(r'(?:\bINR\b|\brupees?\b|\bRs\.?(?!\w)|₹)', re.I)),
    ('JPY', re.compile(r'(?:\bJPY\b|\byen\b|¥)', re.I)),
    ('CNY', re.compile(r'(?:\bCNY\b|\bRMB\b|\byuan\b)', re.I)),
    ('KRW', re.compile(r'(?:\bKRW\b|\bwon\b|₩)', re.I)),
    ('PLN', re.compile(r'(?:\bPLN\b|\bz[łl]ot(?:y|ych|e)\b|zł)', re.I)),
    ('NGN', re.compile(r'(?:\bNGN\b|\bnaira\b|₦)', re.I)),
    ('BDT', re.compile(r'(?:\bBDT\b|\btakas?\b|৳)', re.I)),
    ('CZK', re.compile(r'(?:\bCZK\b|Kč)', re.I)),
    ('HUF', re.compile(r'(?:\bHUF\b|\bforint\b|\bFt\b)', re.I)),
    ('TRY', re.compile(r'(?:\bTRY\b|₺)', re.I)),
    ('ILS', re.compile(r'(?:\bILS\b|₪)', re.I)),
    ('PHP', re.compile(r'(?:\bPHP\b|₱)', re.I)),
    ('THB', re.compile(r'(?:\bTHB\b|\bbaht\b|฿)', re.I)),
    ('VND', re.compile(r'(?:\bVND\b|₫)', re.I)),
    ('UAH', re.compile(r'(?:\bUAH\b|₴)', re.I)),
    ('RUB', re.compile(r'(?:\bRUB\b|₽)', re.I)),
    ('__OTHER__', re.compile(r'\b(?:shillings?|dinars?|dirhams?|riyals?|pesos?|kronor|kroner|rand|ringgit|cedis?|tenge|lari|manat|dram|ksh|ush|tsh|rm|rp|kr)\b', re.I)),
)
_KNOWN_CURRENCY_SYMBOLS = frozenset({'€', '$', '£', '₹', '¥', '₩', '₦', '৳', '₺', '₪', '₱', '฿', '₫', '₴', '₽'})
_UPPER_3_RE = re.compile(r'\b([A-Z]{3})\b')
_IN_3_RE = re.compile(r'\bin\s+([a-z]{3})\b', re.I)
_NON_COUNTRY_2LETTER = frozenset({
    'ON', 'TO', 'OF', 'OR', 'AN', 'AS', 'IF', 'BY', 'GO', 'SO',
    'UP', 'WE', 'HE', 'ME', 'MY', 'IM', 'ZU', 'UM', 'AB', 'OB', 'JA',
    'HR', 'CV', 'AI', 'PM', 'QA', 'UX', 'UI', 'PR', 'OK', 'TV', 'IP',
})
_PAREN_2_RE = re.compile(r'[\(\[/]\s*([A-Z]{2})\s*[\)\]/]')
_NON_PLACE_AFTER_IN = frozenset({
    'the', 'this', 'that', 'our', 'your', 'my', 'any', 'all', 'full', 'part', 'time',
    'person', 'office', 'advance', 'writing', 'order', 'case', 'future', 'total', 'detail',
    'question', 'general', 'english', 'german', 'deutsch', 'englisch',
})
_UPPER_2_RE = re.compile(r'\b([A-Z]{2})\b')
_IN_PLACE_RE = re.compile(r'\bin\s+(?:the\s+)?([A-Z][A-Za-z.\-]{1,24})(?=$|[\s?,.;:)!])')
_COUNTRY_NAME_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('US', re.compile(r'(?:\bU\.S\.A?\.?(?!\w)|\bin\s+the\s+us\b|\bUSA\b|(?-i:\bUS\b))', re.I)),
    ('GB', re.compile(r'(?:\bU\.K\.?(?!\w)|\bUK\b)', re.I)),
    ('EU', re.compile(r'(?:\bE\.U\.?(?!\w)|\bEU\b|\bEEA\b|\bEWR\b)', re.I)),
    *tuple(
        (code, re.compile(rf'\b{re.escape(name)}\b', re.I))
        for name, code in sorted(_COUNTRIES.items(), key=lambda item: -len(item[0]))
        if len(name) >= 3
    ),
)

_ISO_DATE_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})$')
_DE_DATE_RE = re.compile(r'^(\d{2})\.(\d{2})\.(\d{4})$')
_PERIOD_YEAR_RE = re.compile(r'(?:jahres|bruttojahres|\bjahr\b|\bannual\b|\byearly\b|\bper\s+year\b|\bp\.?\s*a\.?|/\s*(?:year|yr|jahr)\b)', re.I)
_PERIOD_MONTH_RE = re.compile(r'(?:monats|monatlich|\bmonat\b|\bmonthly\b|\bper\s+month\b|\bpro\s+monat\b|/\s*(?:month|mo|monat)\b)', re.I)
_PERIOD_WEEK_RE = re.compile(r'(?:wochengehalt|wochenlohn|w[öo]chentlich|\bweekly\b|\bper\s+week\b|\bpro\s+woche\b|(?<!\d[hH])(?<!hrs)(?<!hour)(?<!hours)(?<!std)(?<!stunde)(?<!stunden)\s*/\s*(?:week|wk|woche)\b)', re.I)
_PERIOD_DAY_RE = re.compile(r'(?:tagessatz|tagesgehalt|tageslohn|t[äa]glich|\bdaily\b|\bper\s+day\b|\bpro\s+tag\b|(?<!\d[hH])(?<!hrs)(?<!hour)(?<!hours)(?<!std)\s*/\s*(?:day|tag)\b)', re.I)
_PERIOD_HOUR_RE = re.compile(r'(?:stundenlohn|stundensatz|\bstunden?\b|\bhourly\b|\bper\s+hour\b|\bpro\s+stunde\b|/\s*(?:hour|hr|stunde|std)\b)', re.I)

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
    parts = [question.id, question.label, question.placeholder, question.help_text, *question.options]
    haystack = ' '.join(part for part in parts if part)
    if apply_session.is_consent(haystack):
        return True
    if _RESTRICTED_QUESTION_RE.search(haystack):
        return True
    return False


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
    if sie_hits > 0 and sie_hits >= du_hits:
        return 'sie'
    if du_hits > 0 and du_hits > sie_hits:
        return 'du'
    de_hits = len(_GERMAN_CUE_RE.findall(form_text))
    en_hits = len(_ENGLISH_CUE_RE.findall(form_text))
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
    from hiring_scraper.app.application_documents_v2 import localized_preferences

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
    motivation = session.get(ApplicationMotivation, (profile.id, job.id)) if hasattr(session, 'get') else None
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


def _match_boolean_option(flag: bool, options: tuple[str, ...]) -> str | None:
    yes_tokens = {'ja', 'yes', 'true', 'ja, gerne', 'yes, willing', 'yes, i am', 'ja, bin ich'}
    no_tokens = {'nein', 'no', 'false', 'no, i am not', 'nein, bin ich nicht'}
    targets = yes_tokens if flag else no_tokens
    matches = []
    for opt in options:
        norm = ' '.join(opt.casefold().split()).rstrip('.!')
        if norm in targets:
            matches.append(opt)
    return matches[0] if len(matches) == 1 else None


def _parse_valid_date(raw: str) -> date | None:
    text = raw.strip()
    if match := _ISO_DATE_RE.fullmatch(text):
        y, m, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
    elif match := _DE_DATE_RE.fullmatch(text):
        d, m, y = int(match.group(1)), int(match.group(2)), int(match.group(3))
    else:
        return None
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _format_date_value(raw: str, *, field_type: str, tone: str) -> str | None:
    text = raw.strip()
    parsed = _parse_valid_date(text)
    if parsed is not None:
        if field_type == 'date':
            return parsed.isoformat()
        if tone in ('du', 'sie'):
            return parsed.strftime('%d.%m.%Y')
        return parsed.isoformat()
    return None if field_type == 'date' else (text or None)


def _normalize_country_code(raw: Any) -> str | None:
    text = str(raw or '').strip()
    if not text:
        return None
    upper = text.upper()
    if len(upper) == 2 and upper.isalpha():
        return upper
    return _COUNTRIES.get(text.casefold())


def _split_identifier_text(text: str) -> str:
    split = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', text or '')
    split = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', split)
    return re.sub(r'[_\-\[\].]+', ' ', split)


def _extract_mentioned_countries(text: str) -> set[str]:
    found: set[str] = set()
    for code, pattern in _COUNTRY_NAME_PATTERNS:
        if pattern.search(text):
            found.add(code)
    for match in _PAREN_2_RE.finditer(text):
        code = match.group(1)
        found.add('GB' if code == 'UK' else code)
    if any(ch.islower() for ch in text):
        for match in _UPPER_2_RE.finditer(text):
            code = match.group(1)
            if code not in _NON_COUNTRY_2LETTER:
                found.add('GB' if code == 'UK' else code)
    for match in _IN_PLACE_RE.finditer(text):
        token = match.group(1).strip('.')
        lowered = token.casefold()
        if lowered in _NON_PLACE_AFTER_IN:
            continue
        code = _normalize_country_code(token)
        if code is not None:
            found.add(code)
        else:
            found.add(f'__PLACE__:{lowered}')
    return found


def _extract_asked_currencies(text: str) -> set[str]:
    found = {code for code, pattern in _CURRENCY_PATTERNS if pattern.search(text)}
    if any(unicodedata.category(ch) == 'Sc' and ch not in _KNOWN_CURRENCY_SYMBOLS for ch in text):
        found.add('__OTHER__')
    for match in _UPPER_3_RE.finditer(text):
        code = match.group(1)
        if code not in _NON_CURRENCY_ACRONYMS:
            found.add(code)
    for match in _IN_3_RE.finditer(text):
        raw = match.group(1).casefold()
        if raw not in _NON_CURRENCY_LOWER_3:
            found.add(raw.upper())
    return found


def _question_salary_period(text: str) -> str | None:
    if _PERIOD_HOUR_RE.search(text):
        return 'hour'
    if _PERIOD_DAY_RE.search(text):
        return 'day'
    if _PERIOD_WEEK_RE.search(text):
        return 'week'
    if _PERIOD_MONTH_RE.search(text):
        return 'month'
    if _PERIOD_YEAR_RE.search(text):
        return 'year'
    return None


def _normalize_saved_period(raw: Any) -> str | None:
    text = str(raw or '').strip().casefold()
    if not text:
        return None
    if any(tok in text for tok in ('hour', 'stund')):
        return 'hour'
    if any(tok in text for tok in ('month', 'monat')):
        return 'month'
    if any(tok in text for tok in ('year', 'annual', 'jahr')):
        return 'year'
    return None


def _deterministic_fact_answer(
    question: FormQuestion,
    applicant: dict[str, Any],
    *,
    tone: Literal['du', 'sie', 'en'],
) -> dict[str, Any] | None:
    """Resolve structured applicant logistics directly so missing facts can never be invented."""
    raw_haystack = ' '.join(filter(None, (question.label, question.placeholder, question.help_text)))
    haystack = raw_haystack
    id_haystack = _split_identifier_text(' '.join(filter(None, (question.id, raw_haystack))))
    prefs = applicant.get('application_preferences') if isinstance(applicant.get('application_preferences'), dict) else {}
    contact = applicant.get('contact') if isinstance(applicant.get('contact'), dict) else {}

    def _result(value: str | None, missing_reason: str) -> dict[str, Any]:
        if value is None or not value.strip():
            return {
                'id': question.id,
                'label': question.label,
                'value': '',
                'status': 'needs_user',
                'reason': missing_reason,
                'tone': tone,
            }
        chosen = value.strip()
        if question.options:
            matched = _match_option(chosen, question.options)
            if matched is None:
                return {
                    'id': question.id,
                    'label': question.label,
                    'value': '',
                    'status': 'needs_user',
                    'reason': 'None of the listed options clearly matches your saved preference.',
                    'tone': tone,
                }
            chosen = matched
        if question.field_type == 'number' and not _is_valid_number(chosen):
            return {
                'id': question.id,
                'label': question.label,
                'value': '',
                'status': 'needs_user',
                'reason': 'Saved preference cannot be converted into a plain number for this field.',
                'tone': tone,
            }
        if question.field_type == 'date':
            formatted_date = _format_date_value(chosen, field_type='date', tone=tone)
            if not formatted_date:
                return {
                    'id': question.id,
                    'label': question.label,
                    'value': '',
                    'status': 'needs_user',
                    'reason': 'Saved value is not a valid calendar date.',
                    'tone': tone,
                }
            chosen = formatted_date
        if question.max_length and len(chosen) > question.max_length:
            return {
                'id': question.id,
                'label': question.label,
                'value': '',
                'status': 'needs_user',
                'reason': 'Saved answer exceeds this field character limit.',
                'tone': tone,
            }
        return {
            'id': question.id,
            'label': question.label,
            'value': chosen,
            'status': 'answered',
            'reason': '',
            'tone': tone,
        }

    def _boolean_result(flag: bool, missing_label: str) -> dict[str, Any]:
        if question.field_type in ('number', 'date') or _QUANTITATIVE_Q_RE.search(haystack):
            return _result(None, f'This field asks for a specific number or detail beyond your saved {missing_label}.')
        if question.options:
            matched = _match_boolean_option(flag, question.options)
            return _result(matched, f'Confirm your {missing_label} choice directly.')
        return _result(('Ja' if flag else 'Nein') if tone in ('du', 'sie') else ('Yes' if flag else 'No'), '')

    if _SALARY_Q_RE.search(id_haystack):
        if _CURRENT_SALARY_RE.search(id_haystack):
            return _result(None, 'Your profile stores expected salary, not current or previous compensation.')
        amount = prefs.get('salary_amount')
        currency = str(prefs.get('salary_currency') or '').strip().upper()
        saved_period = _normalize_saved_period(prefs.get('salary_period'))
        if amount in ('', None) or not currency or not saved_period:
            return _result(None, 'No complete salary expectation (amount, currency, and period) is saved in your profile.')
        asked_currencies = _extract_asked_currencies(id_haystack)
        if asked_currencies and asked_currencies != {currency}:
            return _result(None, f'Saved salary is in {currency}, while this field asks in {", ".join(sorted(asked_currencies))}.')
        asked_period = _question_salary_period(id_haystack)
        if asked_period is not None and asked_period != saved_period:
            return _result(None, f'Saved salary is per {saved_period}, while this field asks per {asked_period}.')
        amount_str = str(amount).strip()
        if question.field_type == 'number':
            return _result(amount_str if _is_valid_number(amount_str) else None, 'Saved salary cannot be formatted as a plain number for this field.')
        period_labels = {
            'de': {'year': 'pro Jahr', 'month': 'pro Monat', 'hour': 'pro Stunde'},
            'en': {'year': 'per year', 'month': 'per month', 'hour': 'per hour'},
        }
        lang_key = 'de' if tone in ('du', 'sie') else 'en'
        formatted = f'{amount_str} {currency} {period_labels[lang_key][saved_period]}'
        return _result(formatted, '')

    if _NOTICE_Q_RE.search(haystack):
        notice = str(prefs.get('notice_period') or '').strip()
        if not notice:
            return _result(None, 'No notice period is saved in your profile.')
        if question.field_type == 'number' or _QUANTITATIVE_Q_RE.search(haystack):
            return _result(None, 'Confirm your notice period in the exact unit requested by this field.')
        return _result(notice, 'No notice period is saved in your profile.')

    if _START_DATE_Q_RE.search(haystack):
        avail = str(prefs.get('available_from') or '').strip()
        if not avail:
            return _result(None, 'No start date / availability is saved in your profile.')
        formatted = _format_date_value(avail, field_type=question.field_type, tone=tone)
        return _result(formatted, 'Saved start date does not match the required date format.')

    matches_work_auth = bool(_WORK_AUTH_Q_RE.search(haystack))
    matches_sponsorship = bool(_SPONSORSHIP_Q_RE.search(haystack))
    if matches_work_auth or matches_sponsorship:
        if _DECLARATION_STATEMENT_RE.search(raw_haystack) or _WH_QUESTION_RE.search(haystack) or _WORK_AUTH_QUALIFIER_RE.search(haystack):
            return _result(None, 'Confirm specific permit, citizenship, or authorization statements directly.')
        mentioned_countries = _extract_mentioned_countries(raw_haystack)
        saved_country = _normalize_country_code(prefs.get('authorization_country'))
        if mentioned_countries and (saved_country is None or mentioned_countries != {saved_country}):
            return _result(None, 'Work authorization in your profile is not saved for the country requested here.')
        if _WITHOUT_SPONSORSHIP_RE.search(haystack):
            remainder = _WITHOUT_SPONSORSHIP_RE.sub(' ', haystack)
            if (matches_work_auth or _WORK_WITHOUT_SPONSORSHIP_RE.search(haystack)) and not _NEGATION_RE.search(remainder):
                auth = prefs.get('authorized_to_work')
                sponsor = prefs.get('sponsorship_required')
                if isinstance(auth, bool) and isinstance(sponsor, bool):
                    return _boolean_result(auth and not sponsor, 'work authorization without sponsorship')
            return _result(None, 'Confirm this combined work authorization and sponsorship question directly.')
        if matches_work_auth and matches_sponsorship:
            return _result(None, 'Confirm this combined work authorization and sponsorship question directly.')
        if _NEGATION_RE.search(haystack):
            return _result(None, 'Confirm this negated work authorization or sponsorship question directly.')
        if matches_work_auth:
            if _NEED_PERMIT_RE.search(haystack):
                return _result(None, 'Confirm whether you need a work permit directly.')
            auth = prefs.get('authorized_to_work')
            if not isinstance(auth, bool):
                return _result(None, 'No work authorization status is saved in your profile.')
            return _boolean_result(auth, 'work authorization status')
        if not _SPONSORSHIP_REQUIRE_RE.search(haystack):
            return _result(None, 'Confirm this visa sponsorship question directly.')
        sponsor = prefs.get('sponsorship_required')
        if not isinstance(sponsor, bool):
            return _result(None, 'No visa sponsorship requirement is saved in your profile.')
        return _boolean_result(sponsor, 'visa sponsorship requirement')

    if _DRIVING_LICENCE_Q_RE.search(id_haystack):
        licence = str(contact.get('driving_licence') or '').strip()
        if not licence:
            return _result(None, 'No driving licence information is saved in your profile.')
        if question.options or _NEGATION_RE.search(haystack) or _DECLARATION_STATEMENT_RE.search(raw_haystack):
            return _result(None, 'Confirm your driving licence details directly.')
        return _result(licence, 'No driving licence information is saved in your profile.')

    if _NATIONALITY_Q_RE.search(id_haystack):
        nationality = str(contact.get('nationality') or '').strip()
        if not nationality or question.options or _DECLARATION_STATEMENT_RE.search(raw_haystack):
            return _result(None, 'Confirm your nationality or citizenship directly.')
        return _result(nationality, 'No nationality is saved in your profile.')

    if _BIRTH_DATE_Q_RE.search(id_haystack):
        birth_date = str(contact.get('birth_date') or '').strip()
        if not birth_date:
            return _result(None, 'No birth date is saved in your profile.')
        formatted = _format_date_value(birth_date, field_type=question.field_type, tone=tone)
        return _result(formatted, 'Saved birth date does not match the required date format.')

    if _RELOCATE_Q_RE.search(haystack):
        if (
            _RELOCATE_ASSISTANCE_RE.search(haystack)
            or _NEGATION_RE.search(haystack)
            or _DECLARATION_STATEMENT_RE.search(raw_haystack)
            or _WH_QUESTION_RE.search(haystack)
            or not _RELOCATE_WILLING_RE.search(haystack)
        ):
            return _result(None, 'Your profile stores willingness to relocate, not relocation assistance or specific relocation terms.')
        val = prefs.get('willing_to_relocate')
        if not isinstance(val, bool):
            return _result(None, 'No relocation preference is saved in your profile.')
        return _boolean_result(val, 'relocation preference')

    if _ONSITE_Q_RE.search(haystack):
        if (
            _NEGATION_RE.search(haystack)
            or _DECLARATION_STATEMENT_RE.search(raw_haystack)
            or _WH_QUESTION_RE.search(haystack)
            or not _ONSITE_WILLING_RE.search(haystack)
        ):
            return _result(None, 'Confirm this on-site question directly.')
        val = prefs.get('willing_to_work_onsite')
        if not isinstance(val, bool):
            return _result(None, 'No on-site work preference is saved in your profile.')
        return _boolean_result(val, 'on-site work preference')

    return None


def _is_valid_number(text: str) -> bool:
    cleaned = text.strip().replace(',', '.')
    if not cleaned:
        return False
    try:
        value = float(cleaned)
    except ValueError:
        return False
    return math.isfinite(value)


def _trim_textarea_cleanly(text: str, limit: int) -> str | None:
    if len(text) <= limit:
        return text
    candidate = text[:limit].rstrip()
    last_end = max(candidate.rfind('.'), candidate.rfind('!'), candidate.rfind('?'))
    if last_end >= int(limit * 0.6):
        return candidate[:last_end + 1].strip()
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
    safe_url = apply_urls.sanitize_url_for_storage(page_url) if page_url and apply_urls.is_safe_http_url(page_url) else ''
    payload = {
        'TONE': tone,
        'has_cover_letter_upload': bool(has_cover_letter_upload),
        'page_url': safe_url,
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
    applicant = context.get('applicant') if isinstance(context.get('applicant'), dict) else {}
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
            continue
        deterministic = _deterministic_fact_answer(q, applicant, tone=tone)
        if deterministic is not None:
            resolved[q.id] = deterministic
            continue
        to_generate.append(q)

    provider = None
    model = None
    if to_generate:
        prompt = _build_prompt(
            context,
            to_generate,
            tone=tone,
            page_url=page_url,
            has_cover_letter_upload=has_cover_letter_upload,
        )
        if generate is None:
            from hiring_scraper.app import codex_runtime
            status = codex_runtime.status()
            provider = status.get('provider')
            model = status.get('model')
            raw_result = codex_runtime.generate(
                prompt,
                FORM_ANSWERS_SCHEMA,
                timeout=GENERATION_TIMEOUT_SECONDS,
            )
        else:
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
            raw_value = _clean_multiline(entry.get('value'), MAX_ANSWER_CHARS) if q.field_type == 'textarea' else _clean_text(entry.get('value'), MAX_ANSWER_CHARS)
            reason = _clean_text(entry.get('reason'), MAX_REASON_CHARS)
            value = raw_value

            if status_val == 'answered' and q.options:
                matched = _match_option(value, q.options)
                if matched is None:
                    status_val = 'needs_user'
                    value = ''
                    reason = reason or 'None of the listed options clearly matches your saved profile.'
                else:
                    value = matched

            if status_val == 'answered' and q.field_type == 'number' and not _is_valid_number(value):
                status_val = 'needs_user'
                value = ''
                reason = reason or 'Generated value is not a valid number.'

            if status_val == 'answered' and q.field_type == 'date':
                formatted_date = _format_date_value(value, field_type='date', tone=tone)
                if not formatted_date:
                    status_val = 'needs_user'
                    value = ''
                    reason = reason or 'Generated value is not a valid date.'
                else:
                    value = formatted_date

            if status_val == 'answered' and q.max_length and len(value) > q.max_length:
                if q.field_type == 'textarea':
                    trimmed = _trim_textarea_cleanly(value, q.max_length)
                    if trimmed:
                        value = trimmed
                    else:
                        status_val = 'needs_user'
                        value = ''
                        reason = reason or 'Drafted answer exceeds this field character limit.'
                else:
                    status_val = 'needs_user'
                    value = ''
                    reason = reason or 'Answer exceeds this field character limit.'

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
