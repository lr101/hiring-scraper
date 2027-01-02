from __future__ import annotations

from dataclasses import dataclass
from html import unescape
import itertools
import re
from typing import Any, Iterator, Literal
import unicodedata

from hiring_scraper.documents import editorial

_NAME_WORD = r"[^\W\d_]+(?:[-'’][^\W\d_]+)*"
_CAP_WORD = r"[A-ZÄÖÜÀ-Þ][a-zäöüßà-ÿ]+(?:[-'’][A-ZÄÖÜÀ-Þ]?[a-zäöüßà-ÿ]+)*"
_PARTICLE = r"(?:von|van|de|del|della|der|den|du|la|le|zu|zum|zur|da|di|dos|das)"
_FULL_NAME_RE = re.compile(
    rf"({_CAP_WORD}(?:\s+(?:{_PARTICLE}\s+)?{_CAP_WORD}){{1,2}})(?![\w-])"
)
_TITLES_RE = r"(?:(?:Prof\.?|Dr\.?)\s+){0,2}"
_HONORIFIC_DE_RE = r"(Frau|Herrn?)"
_HONORIFIC_EN_RE = r"(?:Mr\.?|Ms\.?|Mrs\.?|Miss|Mx\.?)"

_CAPS_WORD = re.compile(r'[A-ZÄÖÜ][A-ZÄÖÜß]{3,}')
_CAPS_KEEP = frozenset({
    'GMBH', 'MBH', 'KGAA', 'OHG', 'PARTG', 'GBR', 'KFW', 'BMWI', 'BMWK', 'IHK',
    'TÜV', 'TUV', 'ADAC', 'DATEV', 'SAP', 'ERP', 'CRM', 'AWS', 'GCP', 'SQL',
    'API', 'CAD', 'CSWA', 'HTML', 'CSS', 'JSON', 'REST', 'SaaS', 'UX', 'UI',
    'HR', 'IT', 'PR', 'QA', 'BI', 'AI', 'ML', 'KPI', 'OKR', 'GDPR', 'DSGVO',
})

_PARTICLES = frozenset({
    'von', 'van', 'de', 'del', 'della', 'der', 'den', 'du', 'la', 'le', 'zu',
    'zum', 'zur', 'da', 'di', 'dos', 'das',
})

_BOILERPLATE_HEADING_WORDS = frozenset({
    'scam', 'scams', 'fraud', 'fraudulent', 'phishing', 'awareness', 'alert', 'warning', 'notice', 'notices',
    'privacy', 'protection', 'gdpr', 'cookie', 'cookies', 'policy', 'policies', 'disclaimer', 'statement',
    'terms', 'conditions', 'equal', 'equality', 'opportunity', 'opportunities', 'diversity', 'inclusion',
    'accessibility', 'accommodation', 'accommodations', 'imprint', 'copyright', 'datenschutz',
    'datenschutzhinweis', 'datenschutzhinweise', 'datenschutzerklärung', 'datenschutzbestimmungen',
    'nutzungsbedingungen', 'geschäftsbedingungen', 'betrugswarnung', 'warnung', 'warnhinweis', 'impressum',
    'chancengleichheit', 'gleichstellung', 'gleichbehandlung', 'barrierefreiheit', 'vielfalt',
})

_NON_PERSON_WORDS = _BOILERPLATE_HEADING_WORDS | frozenset({
    'team', 'karriere', 'bewerbung', 'bewerbungen', 'bewerbungsmanagement',
    'bewerbermanagement', 'bewerbungsunterlagen', 'unterlagen', 'lebenslauf',
    'anschreiben', 'personal', 'personalabteilung', 'personalwesen',
    'personalberatung', 'personalentwicklung', 'personalmanagement',
    'personalservice', 'personalreferat', 'recruiting', 'talent', 'acquisition',
    'people', 'culture', 'human', 'resources', 'kontakt', 'kontaktperson',
    'kontaktaufnahme', 'ansprechpartner', 'ansprechpartnerin', 'ansprechperson',
    'abteilung', 'bereich', 'fachbereich', 'unternehmen', 'firma', 'konzern',
    'gesellschaft', 'stiftung', 'verein', 'institut', 'akademie', 'universität',
    'universitaet', 'hochschule', 'klinik', 'klinikum', 'krankenhaus',
    'gmbh', 'mbh', 'kgaa', 'ohg', 'gbr', 'partg', 'holding', 'group', 'gruppe',
    'deutschland', 'germany', 'österreich', 'oesterreich', 'schweiz', 'austria',
    'switzerland', 'berlin', 'hamburg', 'münchen', 'muenchen', 'köln', 'koeln',
    'frankfurt', 'stuttgart', 'düsseldorf', 'duesseldorf', 'leipzig', 'dresden',
    'hannover', 'bremen', 'nürnberg', 'nuernberg', 'essen', 'dortmund', 'bonn',
    'mannheim', 'karlsruhe', 'augsburg', 'wiesbaden', 'münster', 'muenster',
    'aachen', 'freiburg', 'heidelberg', 'mainz', 'potsdam', 'rostock', 'kiel',
    'telefon', 'tel', 'fax', 'mobil', 'handy', 'email', 'mail', 'adresse',
    'anschrift', 'straße', 'strasse', 'platz', 'weg', 'allee', 'ring', 'damm',
    'ufer', 'gasse', 'postfach', 'website', 'webseite', 'homepage', 'portal',
    'karriereportal', 'bewerbungsportal', 'online', 'formular',
    'bewerbungsformular', 'datenschutz', 'impressum', 'stellenanzeige',
    'stellenangebot', 'stelle', 'position', 'job', 'jobs', 'vacancies',
    'vacancy', 'careers', 'career', 'fragen', 'rückfragen', 'rueckfragen',
    'informationen', 'infos', 'details', 'hinweis', 'hinweise', 'gerne',
    'bitte', 'ihre', 'ihr', 'ihren', 'ihrer', 'ihrem', 'unser', 'unsere',
    'unserem', 'unseren', 'unserer', 'dein', 'deine', 'deinen', 'deiner',
    'wir', 'sie', 'ich', 'uns', 'euch', 'oder', 'und', 'für', 'fuer', 'mit',
    'bei', 'über', 'ueber', 'per', 'an', 'auf', 'aus', 'in', 'im', 'am', 'vom',
    'nach', 'bis', 'seit', 'gegen', 'ohne', 'durch', 'unter', 'vor', 'hinter',
    'neben', 'zwischen', 'stehen', 'steht', 'wenden', 'richten', 'senden',
    'schicken', 'freuen', 'erreichen', 'melden', 'beantwortet', 'hilft',
    'unterstützt', 'unterstuetzt', 'weiter', 'verfügung', 'verfuegung',
    'jederzeit', 'telefonisch', 'schriftlich', 'direkt', 'erste', 'ersten',
    'weitere', 'weiteren', 'nähere', 'naehere', 'alle', 'alles', 'mehr',
    'heute', 'sofort', 'office', 'service', 'support', 'info', 'sales',
    'vertrieb', 'marketing', 'presse', 'press', 'management', 'geschäftsführung',
    'geschaeftsfuehrung', 'vorstand', 'direktion', 'leitung', 'administration',
    'verwaltung', 'zentrale', 'empfang', 'sekretariat', 'buchhaltung',
    'finanzen', 'einkauf', 'logistik', 'produktion', 'entwicklung', 'forschung',
    'technik', 'recht', 'legal', 'compliance', 'hiring', 'department', 'company',
    'employer', 'organization', 'organisation', 'desk', 'center', 'centre',
    'hub', 'staff', 'board', 'committee', 'panel', 'head', 'lead', 'manager',
    'managerin', 'director', 'specialist', 'coordinator', 'partner', 'assistant',
    'recruiter', 'recruiterin', 'advisor', 'consultant', 'officer', 'executive',
    'personalreferent', 'personalreferentin', 'personalleiter', 'personalleiterin',
    'business', 'operations', 'engineering', 'product', 'design', 'software',
    'project', 'projekt', 'senior', 'junior', 'chief', 'vice', 'president',
    'please', 'contact', 'phone', 'call', 'send', 'apply', 'application',
    'applications', 'questions', 'inquiries', 'enquiries', 'regards',
    'sincerely', 'thanks', 'thank', 'you', 'your', 'our', 'the', 'for', 'with',
    'from', 'this', 'that', 'here', 'there', 'about', 'role', 'opening',
    'opportunity', 'work', 'working', 'location', 'address', 'street', 'city',
    'country', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday',
    'saturday', 'sunday', 'montag', 'dienstag', 'mittwoch', 'donnerstag',
    'freitag', 'samstag', 'sonntag', 'januar', 'februar', 'märz', 'maerz',
    'april', 'mai', 'juni', 'juli', 'august', 'september', 'oktober',
    'november', 'dezember', 'january', 'february', 'march', 'may', 'june',
    'july', 'october', 'december', 'damen', 'herren', 'herr', 'herrn', 'frau',
    'mr', 'ms', 'mrs', 'miss', 'mx', 'dr', 'prof', 'dipl', 'ing', 'med', 'rer',
    'nat', 'phil', 'jur', 'iur', 'oec', 'habil', 'inc', 'ltd', 'llc', 'corp',
    'standort', 'arbeitsort', 'dienstort', 'vollzeit', 'teilzeit', 'remote',
    'hybrid', 'homeoffice', 'kennziffer', 'referenznummer', 'stellen-id',
})

_FEMININE_ROLE_RE = (
    r'(?:Ansprechpartnerin|Recruiterin|Personalreferentin|Personalleiterin|'
    r'Bewerbungsmanagerin|Talent\s+Acquisition\s+Managerin)'
)
_MASCULINE_ROLE_RE = (
    r'(?:(?:Ihr|Dein)\s+Ansprechpartner|Ansprechpartner|Personalreferent|Personalleiter)'
)
_GENDER_NEUTRAL_SUFFIX_NEG = r'(?!\w|[:*/_][iI]n(?!\w)|\([iI]n\)|Innen\b)'

_CONTACT_CUE_RE = re.compile(
    r'\b(?:'
    r'ansprechpartner(?:in)?(?:[:*/_]in|\(in\)|innen)?|ansprechperson|'
    r'kontakt(?:person|daten)?|ihr\s+kontakt|dein\s+kontakt|'
    r'recruiting|recruiter(?:in)?|personal(?:referent(?:in)?|leiter(?:in)?|abteilung|wesen)?|'
    r'talent\s+acquisition|people\s*(?:&|and|und)\s*culture|human\s+resources|hr\b|'
    r'hiring\s+manager|point\s+of\s+contact|contact(?:\s+person)?|'
    r'fragen|r(?:ü|ue)ckfragen|bewerbung(?:en|sunterlagen)?|'
    r'wenden\s+sie\s+sich|steht\s+ihnen|freut\s+sich\s+auf|'
    r'questions?|inquiries|enquiries|reach\s+out|apply\s+to|send\s+(?:your\s+)?application'
    r')',
    re.I,
)

_NEUTRAL_LABEL_PATTERNS = (
    re.compile(
        rf'(?i:(?<!\w)(?:Ihre?\s+|Deine?\s+)?'
        rf'(?:Ansprechpartner(?:[:*/_][iI]n|\([iI]n\)|Innen)|Ansprechperson|'
        rf'Kontaktperson|Kontakt|Recruiting|Recruiter|Talent\s+Acquisition|'
        rf'Hiring\s+Manager|Point\s+of\s+Contact|Contact\s+Person|Contact)'
        rf'(?!\w)[^.!?;:\n]{{0,45}}(?:[:\-–—]|\bist\b|\s)\s*'
        rf'(?:(?:{_HONORIFIC_DE_RE}|{_HONORIFIC_EN_RE})\s+)?)({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
    re.compile(
        rf'(?i:\b(?:wenden\s+sie\s+sich|richte[nt]?\s+(?:sie\s+)?(?:ihre\s+)?(?:bewerbung(?:en)?|fragen|r(?:ü|ue)ckfragen)?|'
        rf'r(?:ü|ue)ckfragen|fragen|bewerbung(?:en)?)\s+'
        rf'(?:bitte\s+|gerne\s+|jederzeit\s+|direkt\s+|vertrauensvoll\s+){{0,3}}'
        rf'(?:an|zu\s+Händen(?:\s+von)?|z\.?\s*H\.?(?:\s+von)?)\s*:?\s+)'
        rf'(?:(?P<hon>{_HONORIFIC_DE_RE})\s+)?({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
    re.compile(
        rf'(?i:\b(?:steht\s+(?:ihnen|dir)|beantwortet\s+(?:ihnen|dir)?)\s+'
        rf'(?:bitte\s+|gerne\s+|jederzeit\s+){{0,2}})'
        rf'(?:(?P<hon>{_HONORIFIC_DE_RE})\s+)?({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
    re.compile(
        rf'(?i:\b(?:please\s+)?(?:contact|reach\s+out\s+to|get\s+in\s+touch\s+with|'
        rf'send\s+(?:us\s+)?your\s+(?:application|cv|resume)\s+to|apply\s+to)\s+'
        rf'(?:{_HONORIFIC_EN_RE}\s+)?)({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
)

_GENDERED_LABEL_RE = re.compile(
    rf'(?<!\w)(?:(?:Ihre|Deine)\s+)?(?P<role>{_FEMININE_ROLE_RE}|{_MASCULINE_ROLE_RE}){_GENDER_NEUTRAL_SUFFIX_NEG}'
    rf'[^.!?;:\n]{{0,50}}(?:[:\-–—]|\bist\b|\s)\s*'
    rf'(?:(?P<hon>{_HONORIFIC_DE_RE})\s+)?(?P<titles>{_TITLES_RE}){_FULL_NAME_RE.pattern}',
)

_HONORIFIC_NAME_RE = re.compile(
    rf'(?<!\w)(?P<hon>{_HONORIFIC_DE_RE})\s+(?P<titles>{_TITLES_RE})'
    rf'(?P<name>{_CAP_WORD}(?:\s+(?:{_PARTICLE}\s+)?{_CAP_WORD}){{0,2}})(?![\w-])'
)

_EMAIL_RAW_RE = re.compile(
    r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
    re.I,
)
_PHONE_LINE_RE = re.compile(r'(?:\b(?:tel(?:efon)?|phone|mobil|fon)\b|\+\d{2}\s*\d)', re.I)
_ROLE_LINE_RE = re.compile(
    r'\b(?:hr|human\s+resources|recruiting|recruiter(?:in)?|talent\s+acquisition|'
    r'personal(?:abteilung|referent(?:in)?|leiter(?:in)?|wesen|management)?|'
    r'people\s*(?:&|and|und)\s*culture|hiring\s+manager|bewerbungsmanagement|'
    r'geschäftsführ\w*|team\s*lead|head\s+of|director|manager(?:in)?)\b',
    re.I,
)

_CONTACT_HEADING_LINE_RE = re.compile(
    r'^(?:ihr(?:e)?\s+|dein(?:e)?\s+)?'
    r'(?:ansprechpartner(?:in)?(?:[:*/_]in|\(in\)|innen)?|ansprechperson|'
    r'kontakt(?:person|daten)?|contact(?:\s+person)?|point\s+of\s+contact|'
    r'recruiting|recruiter(?:in)?|hiring\s+manager|fragen\s+zur\s+stelle|'
    r'bei\s+fragen|r(?:ü|ue)ckfragen)\b',
    re.I,
)

_APPLICATION_PURPOSE = (
    r'\b(?:bewerb\w*|bewirb\w*|unterlagen|lebenslauf|personal(?:referent|leiter|abteilung|wesen|verantwortlich)\w*|'
    r'recruit\w*|talent\s+acquisition|human\s+resources|hiring\s+manager|'
    r'applications?|apply|cv|resume)\b'
)
_TECHNICAL_PURPOSE = (
    r'\b(?:fachlich\w*|inhaltlich\w*|fach(?:bereich|abteilung|frage|vorgesetzt)\w*|'
    r'technische\w*\s+(?:r(?:ü|ue)ck)?fragen|aufgaben(?:gebiet|bereich)\w*|'
    r'(?:technical|functional|role-specific)\s+(?:\w+\s+){0,2}(?:questions?|inquiries|enquiries|contact))\b'
)
_PURPOSE_RE = re.compile(rf'(?P<application>{_APPLICATION_PURPOSE})|(?P<technical>{_TECHNICAL_PURPOSE})', re.I)
_BACKGROUND_MENTION_RE = re.compile(
    r'\b(?:gegründet|gründete[nr]?|(?:mit)?gründer(?:in)?|inhaber(?:in)?|geschäftsführ\w*|vorstand\w*|'
    r'founded|(?:co-?)?founders?|owned|owner|ceo|cto|led|headed)\b',
    re.I,
)
_DIRECT_CONTACT_RE = re.compile(
    r'\b(?:ansprech\w*|kontakt\w*|bewerb\w*|wenden|(?:rück|rueck)?fragen|contact|apply|applications?|questions?)\b',
    re.I,
)
_SENTENCE_BREAK_RE = re.compile(
    r'(?<!\bDr)(?<!\bProf)(?<!\bMr)(?<!\bMs)(?<!\bMx)(?<!\bMrs)(?<!\bz)(?<!\bH)(?<!\bbzw)[.!?](?=\s|$)|[;|•]'
)

_ROLE_MAILBOX_WORDS = frozenset({
    'bewerbung', 'bewerbungen', 'bewerber', 'bewerbermanagement', 'job', 'jobs', 'hr', 'karriere', 'career',
    'careers', 'recruiting', 'recruitment', 'recruiter', 'talent', 'talents', 'people', 'hiring', 'personal',
    'personalabteilung', 'ausbildung', 'praktikum', 'praktika', 'team', 'info', 'mail', 'email', 'kontakt',
    'contact', 'office', 'hello', 'hallo', 'support', 'service', 'no', 'noreply', 'reply', 'admin', 'stellen',
    'application', 'applications', 'apply', 'work', 'join', 'us', 'de', 'en', 'at', 'ch', 'com', 'dach', 'eu',
    'nord', 'sued', 'ost', 'west', 'gmbh', 'ag', 'group', 'kanzlei', 'praxis', 'buero', 'studio', 'agentur',
})
_SALUTATION_RE = re.compile(
    r'^(?:sehr\s+geehrte[rs]?|liebe[rs]?|guten\s+tag|hallo|dear|hello|hi)\s+(?P<name>[^,!:\n]+?)\s*[,!:]?$',
    re.I,
)

_BLOCK_TAG_RE = re.compile(r'<(?:br|/?(?:p|div|li|tr|td|th|h[1-6]|section|article|aside|header|footer|dd|dt))\b[^>]*>', re.I)
_ANY_TAG_RE = re.compile(r'<[^>]*>')


@dataclass(frozen=True)
class ContactPerson:
    name: str
    gender: Literal['female', 'male', 'unknown'] = 'unknown'
    title: str = ''
    source: str = 'posting'


def _fold_ascii(value: str) -> str:
    text = value.casefold()
    text = text.replace('ä', 'ae').replace('ö', 'oe').replace('ü', 'ue').replace('ß', 'ss')
    norm = unicodedata.normalize('NFKD', text)
    return ''.join(ch for ch in norm if not unicodedata.combining(ch))


def _strip_titles_and_honorifics(raw: str) -> tuple[str, Literal['female', 'male', 'unknown'], str]:
    text = ' '.join(str(raw or '').split()).strip(' ,;:-–—')
    gender: Literal['female', 'male', 'unknown'] = 'unknown'
    hon_match = re.match(r'^(Frau|Herrn?)\s+', text, flags=re.I)
    if hon_match:
        gender = 'female' if hon_match.group(1).casefold() == 'frau' else 'male'
        text = text[hon_match.end():].strip()
    else:
        en_hon = re.match(rf'^{_HONORIFIC_EN_RE}\s+', text, flags=re.I)
        if en_hon:
            text = text[en_hon.end():].strip()
    title_match = re.match(rf'^({_TITLES_RE})', text, flags=re.I)
    title = ''
    if title_match and title_match.group(1).strip():
        raw_titles = title_match.group(1).strip().split()
        normalized_titles = []
        for tok in raw_titles:
            clean_tok = tok.rstrip('.')
            if clean_tok.casefold() == 'prof':
                normalized_titles.append('Prof.')
            elif clean_tok.casefold() == 'dr':
                normalized_titles.append('Dr.')
        title = ' '.join(normalized_titles)
        text = text[title_match.end():].strip()
    return text, gender, title


def _normalize_title(raw_title: str) -> str:
    tokens = [tok.rstrip('.') for tok in str(raw_title or '').split() if tok.strip()]
    out = []
    for tok in tokens:
        if tok.casefold() == 'prof':
            out.append('Prof.')
        elif tok.casefold() == 'dr':
            out.append('Dr.')
    return ' '.join(out)


def _is_plausible_person_name(name: str, *, allow_single: bool = False) -> bool:
    clean = ' '.join(str(name or '').split()).strip()
    if not clean or len(clean) > 120:
        return False
    if not re.fullmatch(rf'{_NAME_WORD}(?: {_NAME_WORD})*', clean):
        return False
    words = clean.split()
    min_words = 1 if allow_single else 2
    if len(words) < min_words or len(words) > 4:
        return False
    if words[0].casefold() in _PARTICLES or words[-1].casefold() in _PARTICLES:
        return False
    non_particle = 0
    for word in words:
        low = word.casefold()
        if low in _PARTICLES:
            continue
        non_particle += 1
        if len(word) < 2:
            return False
        if word.isupper() and len(word) >= 2:
            return False
        if not word[0].isupper():
            return False
        parts = re.split(r"[-'’]", low)
        if low in _NON_PERSON_WORDS or any(part in _NON_PERSON_WORDS for part in parts):
            return False
    return non_particle >= min_words


def posting_lines(description: str) -> list[str]:
    if not description:
        return []
    text = _BLOCK_TAG_RE.sub('\n', str(description))
    text = _ANY_TAG_RE.sub(' ', text)
    text = unescape(text)
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = ' '.join(raw_line.split()).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _strip_emails(text: str) -> str:
    return re.sub(r'\S+@\S+?(?=[.!?;]?(?:\s|$))', ' ', text)


def _styled_caps_words(names: list[str]) -> dict[str, str]:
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
    pattern = re.compile(
        r'(?<![^\W\d_])(' + '|'.join(map(re.escape, sorted(styled, key=len, reverse=True))) + r')(?![^\W\d_])'
    )
    return pattern.sub(lambda m: styled[m.group(1)], text)


def de_team_salutation(company: str) -> str:
    raw = ' '.join(str(company or '').split())
    if not raw:
        return 'Liebes Team,'
    styled = _styled_caps_words([raw])
    cleaned = _soften_caps(raw, styled)
    short = editorial.LEGAL_SUFFIX.sub('', cleaned).rstrip(' ,.-–—:')
    if (not short or len(short) > 45 or len(short.split()) > 4
            or any(sep in short for sep in ('—', '|', ':', ';'))
            or re.search(r'\b(?:karriere|stellenangebote|vacancies|jobs)\b', short, re.I)):
        return 'Liebes Team,'
    if re.search(r'\bteam$', short, re.I):
        return f'Liebes {short},'
    if ' ' not in short:
        return f'Liebes {short.rstrip("-")}-Team,'
    return f'Liebes Team von {short},'


def en_team_salutation(company: str) -> str:
    short = editorial.LEGAL_SUFFIX.sub('', str(company or '')).rstrip(' ,.')
    return f'Dear {short + " " if short else ""}Hiring Team,'


def _surname_parts(full_name: str) -> list[str]:
    words = full_name.split()
    cut = len(words) - 1
    while cut > 1 and words[cut - 1].islower():
        cut -= 1
    return words[cut:]


def format_salutation(contact: ContactPerson | None, *, company: str, language: str) -> str:
    if contact is not None and contact.name:
        if language == 'de':
            if contact.gender in ('female', 'male'):
                honorific = 'Sehr geehrte Frau' if contact.gender == 'female' else 'Sehr geehrter Herr'
                surname = _surname_parts(contact.name)
                return f'{honorific} {" ".join(filter(None, (contact.title, *surname)))},'
            if len(contact.name.split()) >= 2:
                return f'Guten Tag {" ".join(filter(None, (contact.title, contact.name)))},'
            return de_team_salutation(company)
        return f'Dear {" ".join(filter(None, (contact.title, contact.name)))},'
    return de_team_salutation(company) if language == 'de' else en_team_salutation(company)


def _role_gender(role_text: str) -> Literal['female', 'male', 'unknown']:
    low = ' '.join(role_text.split()).casefold()
    if re.search(r'[:*/_]in\b|\(in\)|innen\b', low):
        return 'unknown'
    if low.endswith('in'):
        return 'female'
    if low in {'ansprechpartner', 'ihr ansprechpartner', 'dein ansprechpartner', 'personalreferent', 'personalleiter'}:
        return 'male'
    return 'unknown'


def _name_matches_email(full_name: str, email_addr: str) -> bool:
    local = _fold_ascii(email_addr.split('@', 1)[0])
    tokens = [_fold_ascii(w) for w in full_name.split() if w.casefold() not in _PARTICLES]
    if len(tokens) < 2:
        return False
    surname = tokens[-1]
    firstname = tokens[0]
    if len(surname) >= 3 and surname in local:
        return True
    if len(firstname) >= 3 and firstname in local and surname[:1] in local:
        return True
    return False


def _surname_variants(surname: str) -> set[str]:
    folded = _fold_ascii(surname)
    plain = ''.join(
        ch for ch in unicodedata.normalize('NFKD', surname.casefold().replace('ß', 'ss')) if not unicodedata.combining(ch)
    )
    variants: set[str] = set()
    for value in (folded, plain):
        parts = [part for part in re.split(r"[-'’]", value) if len(part) >= 2]
        variants.update({*parts, ''.join(parts)})
    return variants - {''}


def _is_boilerplate_heading(name: str) -> bool:
    return not _BOILERPLATE_HEADING_WORDS.isdisjoint(re.findall(r'[^\W\d_]+', str(name or '').casefold()))


def personal_mailbox_names(address: str) -> tuple[str, ...]:
    """Return the name parts of a `firstname.lastname@` mailbox, or an empty tuple for shared mailboxes."""
    local, _, domain = _fold_ascii(str(address or '')).rpartition('@')
    tokens = [re.sub(r'\d+$', '', token) for token in re.split(r'[._-]+', local)]
    if not 2 <= len(tokens) <= 4 or not all(token.isalpha() for token in tokens):
        return ()
    if len(tokens[-1]) < 2 and len(tokens[0]) < 2:
        return ()
    if set(tokens) <= set(re.split(r'[.-]', domain)):
        return ()
    if any(
        token in _ROLE_MAILBOX_WORDS or (token in _NON_PERSON_WORDS and token not in _PARTICLES)
        for token in tokens
    ):
        return ()
    return tuple(tokens)


def mailbox_belongs_to(address: str, name: str) -> bool:
    """Tell whether a mailbox address carries this person's surname."""
    words = [word for word in str(name or '').split() if word.casefold() not in _PARTICLES]
    if not words:
        return False
    variants = _surname_variants(words[-1])
    local = _fold_ascii(str(address or '')).split('@', 1)[0]
    if variants & {re.sub(r'\d+$', '', token) for token in re.split(r'[._-]+', local)}:
        return True
    initial = _fold_ascii(words[0])[:1] if len(words) > 1 else ''
    return bool(initial) and any(local in (initial + surname, surname + initial) for surname in variants)


def salutation_person(salutation: str) -> str | None:
    """Return the person a salutation line addresses, or None when it greets a team."""
    line = next((part.strip() for part in str(salutation or '').splitlines() if part.strip()), '')
    match = _SALUTATION_RE.match(line)
    if match is None:
        return None
    bare, _gender, _title = _strip_titles_and_honorifics(match.group('name'))
    return bare if _is_plausible_person_name(bare, allow_single=True) else None


def _greets_boilerplate_heading(salutation: str) -> bool:
    line = next((part.strip() for part in str(salutation or '').splitlines() if part.strip()), '')
    match = _SALUTATION_RE.match(line)
    return (match is not None and _is_boilerplate_heading(match.group('name'))
            and not re.search(r'\bteam\b', match.group('name'), re.I))


def _from_metadata(raw_metadata: dict[str, Any] | None) -> ContactPerson | None:
    if not isinstance(raw_metadata, dict):
        return None
    for key in ('contact_name', 'contact_person', 'recruiter_name', 'hiring_manager'):
        val = raw_metadata.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        bare, gender, title = _strip_titles_and_honorifics(val)
        if _is_plausible_person_name(bare, allow_single=gender != 'unknown'):
            return ContactPerson(name=bare, gender=gender, title=title, source='metadata')
    return None


def _match_proposed_in_description(
    description: str,
    proposed_name: str,
    *,
    language: str,
) -> ContactPerson | None:
    bare_name, proposed_gender, proposed_title = _strip_titles_and_honorifics(proposed_name)
    if (not bare_name or len(bare_name) > 200 or _is_boilerplate_heading(bare_name)
            or not re.fullmatch(rf'{_NAME_WORD}(?: {_NAME_WORD})*', bare_name)
            or bare_name.split()[0].casefold() in {'mr', 'ms', 'mrs', 'miss', 'mx', 'dr', 'prof', 'frau', 'herr', 'herrn'}):
        return None

    lines = posting_lines(description)
    flat_no_email = _strip_emails(' '.join(lines))

    if language == 'de':
        hon_exact = re.search(
            rf'(?<!\w)(Frau|Herrn?)\s+({_TITLES_RE}){re.escape(bare_name)}(?!\w)',
            flat_no_email,
        )
        if hon_exact is None and len(bare_name.split()) == 1:
            hon_exact = re.search(
                rf'(?<!\w)(Frau|Herrn?)\s+({_TITLES_RE})(?:{_CAP_WORD}\s+){{1,2}}{re.escape(bare_name)}(?!\w)',
                flat_no_email,
            )
        if hon_exact is not None:
            gender: Literal['female', 'male'] = 'female' if hon_exact.group(1) == 'Frau' else 'male'
            titles = _normalize_title(hon_exact.group(2)) or proposed_title
            return ContactPerson(name=bare_name, gender=gender, title=titles, source='posting')

        if len(bare_name.split()) >= 2:
            role_match = re.search(
                rf'(?<!\w)(?P<role>{_FEMININE_ROLE_RE}|{_MASCULINE_ROLE_RE}){_GENDER_NEUTRAL_SUFFIX_NEG}'
                rf'[^.!?;:\n]{{0,50}}(?:[:\-–—]|\bist\b|\s)\s*(?P<titles>{_TITLES_RE}){re.escape(bare_name)}(?!\w)',
                flat_no_email,
            )
            if role_match is not None:
                gender_r = _role_gender(role_match.group('role'))
                titles = _normalize_title(role_match.group('titles')) or proposed_title
                if gender_r in ('female', 'male'):
                    return ContactPerson(name=bare_name, gender=gender_r, title=titles, source='posting')

            for idx, line in enumerate(lines):
                if not re.search(rf'(?<!\w){re.escape(bare_name)}(?!\w)', _strip_emails(line)):
                    continue
                for back in (1, 2):
                    if idx - back < 0:
                        continue
                    prev = lines[idx - back]
                    head = re.match(
                        rf'^(?:Ihr(?:e)?\s+|Dein(?:e)?\s+)?(?P<role>{_FEMININE_ROLE_RE}|{_MASCULINE_ROLE_RE}){_GENDER_NEUTRAL_SUFFIX_NEG}\b',
                        prev,
                    )
                    if head is not None:
                        gender_r = _role_gender(head.group('role'))
                        if gender_r in ('female', 'male'):
                            title_in_line = re.search(rf'({_TITLES_RE}){re.escape(bare_name)}(?!\w)', _strip_emails(line))
                            titles = _normalize_title(title_in_line.group(1) if title_in_line else '') or proposed_title
                            return ContactPerson(name=bare_name, gender=gender_r, title=titles, source='posting')

            if _is_plausible_person_name(bare_name, allow_single=False):
                name_match = re.search(rf'(?<!\w)({_TITLES_RE}){re.escape(bare_name)}(?!\w)', flat_no_email)
                if name_match is not None and not _named_only_as_background(lines, bare_name):
                    start, end = name_match.start(), name_match.end()
                    win_start = max(0, start - 90)
                    win_end = min(len(flat_no_email), end + 90)
                    window = flat_no_email[win_start:win_end]
                    in_contact_context = bool(_CONTACT_CUE_RE.search(window))
                    if not in_contact_context:
                        for idx, line in enumerate(lines):
                            if re.search(rf'(?<!\w){re.escape(bare_name)}(?!\w)', _strip_emails(line)):
                                neighbors = ' '.join(lines[max(0, idx - 2):min(len(lines), idx + 3)])
                                if _CONTACT_CUE_RE.search(neighbors) or _EMAIL_RAW_RE.search(neighbors) or _PHONE_LINE_RE.search(neighbors):
                                    in_contact_context = True
                                    break
                    if in_contact_context:
                        titles = _normalize_title(name_match.group(1)) or proposed_title
                        return ContactPerson(name=bare_name, gender='unknown', title=titles, source='posting')
        return None

    for idx, line in enumerate(lines):
        for en_match in re.finditer(rf'(?<!\w)({_TITLES_RE}){re.escape(bare_name)}(?!\w)', _strip_emails(line)):
            if _has_contact_context(lines, idx, en_match.start(), en_match.end()):
                titles = _normalize_title(en_match.group(1)) or proposed_title
                return ContactPerson(name=bare_name, gender=proposed_gender, title=titles, source='posting')
    return None


def _sentence_span(line: str, start: int, end: int) -> tuple[int, int]:
    left, right = 0, len(line)
    for match in _SENTENCE_BREAK_RE.finditer(line):
        if match.end() <= start:
            left = match.end()
        elif match.start() >= end:
            right = match.start()
            break
    return left, right


def _is_name_card(line: str, start: int, end: int) -> bool:
    return len(f'{line[:start]} {line[end:]}'.split()) <= 4


def _is_background_mention(text: str, start: int, end: int) -> bool:
    left, right = _sentence_span(text, start, end)
    sentence = text[left:right]
    return bool(_BACKGROUND_MENTION_RE.search(sentence)) and not _DIRECT_CONTACT_RE.search(sentence)


def _named_only_as_background(lines: list[str], name: str) -> bool:
    mentions = [
        _is_background_mention(line, match.start(), match.end())
        for line in map(_strip_emails, lines)
        for match in re.finditer(rf'(?<!\w){re.escape(name)}(?!\w)', line)
    ]
    return bool(mentions) and all(mentions)


def _has_contact_context(lines: list[str], idx: int, start: int, end: int) -> bool:
    line = _strip_emails(lines[idx])
    if _is_background_mention(line, start, end):
        return False
    left, right = _sentence_span(line, start, end)
    if _CONTACT_CUE_RE.search(line[left:right]):
        return True
    if not _is_name_card(line, start, end):
        return False
    neighbors = ' '.join(lines[max(0, idx - 2):idx + 3])
    return bool(_CONTACT_CUE_RE.search(neighbors) or _EMAIL_RAW_RE.search(neighbors) or _PHONE_LINE_RE.search(neighbors))


def _last_purpose(text: str) -> str | None:
    matches = list(_PURPOSE_RE.finditer(text))
    return matches[-1].lastgroup if matches else None


def _first_purpose(text: str) -> str | None:
    match = _PURPOSE_RE.search(text)
    return match.lastgroup if match else None


def _contact_purpose(lines: list[str], idx: int, start: int, end: int) -> str:
    line = _strip_emails(lines[idx])
    left, right = _sentence_span(line, start, end)
    lead, tail = line[left:start], line[end:right]
    bracket = re.match(r'\s*\(([^)]*)\)', tail)
    purpose = (
        (_first_purpose(bracket.group(1)) if bracket else None)
        or _last_purpose(lead.rsplit(',', 1)[-1])
        or _first_purpose(tail.split(',', 1)[0])
        or _last_purpose(lead)
        or _first_purpose(tail)
    )
    if purpose:
        return purpose
    if idx + 1 < len(lines) and not lines[idx + 1].endswith(':') and len(lines[idx + 1].split()) <= 6:
        purpose = _first_purpose(_strip_emails(lines[idx + 1]))
    for back in (1, 2):
        if purpose or idx - back < 0 or _EMAIL_RAW_RE.search(lines[idx - back]):
            break
        purpose = _last_purpose(lines[idx - back])
    return purpose or 'general'


def _name_position(line: str, name: str) -> tuple[int, int]:
    start = line.find(name)
    return (start, start + len(name)) if start >= 0 else (0, len(line))


def _posting_contacts(lines: list[str]) -> Iterator[tuple[ContactPerson, int, int, int]]:
    for idx, line in enumerate(lines):
        clean_line = _strip_emails(line)
        for match in _GENDERED_LABEL_RE.finditer(clean_line):
            candidate = match.group(match.lastindex).strip()
            if not _is_plausible_person_name(candidate, allow_single=False):
                continue
            hon = match.group('hon')
            if hon:
                gender: Literal['female', 'male', 'unknown'] = 'female' if hon == 'Frau' else 'male'
            else:
                gender = _role_gender(match.group('role'))
            titles = _normalize_title(match.group('titles') or '')
            yield (ContactPerson(name=candidate, gender=gender, title=titles, source='posting'),
                   idx, match.start(match.lastindex), match.end())

    for idx, line in enumerate(lines):
        clean_line = _strip_emails(line)
        neighbors = ' '.join(lines[max(0, idx - 2):min(len(lines), idx + 3)])
        has_cue = bool(_CONTACT_CUE_RE.search(neighbors) or _EMAIL_RAW_RE.search(neighbors) or _PHONE_LINE_RE.search(neighbors))
        if not has_cue:
            continue
        for match in _HONORIFIC_NAME_RE.finditer(clean_line):
            candidate = match.group('name').strip()
            if not _is_plausible_person_name(candidate, allow_single=True):
                continue
            if _is_background_mention(clean_line, match.start(), match.end()):
                continue
            gender = 'female' if match.group('hon') == 'Frau' else 'male'
            titles = _normalize_title(match.group('titles') or '')
            yield (ContactPerson(name=candidate, gender=gender, title=titles, source='posting'),
                   idx, match.start(), match.end())

    for idx, line in enumerate(lines):
        heading = _CONTACT_HEADING_LINE_RE.match(_strip_emails(line))
        if heading is None:
            continue
        heading_role = re.match(
            rf'^(?:Ihr(?:e)?\s+|Dein(?:e)?\s+)?(?P<role>{_FEMININE_ROLE_RE}|{_MASCULINE_ROLE_RE}){_GENDER_NEUTRAL_SUFFIX_NEG}\b',
            _strip_emails(line),
        )
        heading_gender: Literal['female', 'male', 'unknown'] = (
            _role_gender(heading_role.group('role')) if heading_role else 'unknown'
        )
        for offset in (1, 2):
            if idx + offset >= len(lines):
                break
            next_line = _strip_emails(lines[idx + offset]).strip(' .,;:|•·-–—')
            if not next_line:
                continue
            bare, hon_gender, titles = _strip_titles_and_honorifics(next_line)
            if _is_plausible_person_name(bare, allow_single=hon_gender != 'unknown'):
                gender = hon_gender if hon_gender != 'unknown' else heading_gender
                yield (ContactPerson(name=bare, gender=gender, title=titles, source='posting'),
                       idx + offset, *_name_position(_strip_emails(lines[idx + offset]), bare))
                break
            if offset == 1 and _ROLE_LINE_RE.search(next_line):
                continue
            break

    for idx, line in enumerate(lines):
        clean_line = _strip_emails(line)
        for pattern in _NEUTRAL_LABEL_PATTERNS:
            for match in pattern.finditer(clean_line):
                candidate = match.group(match.lastindex).strip()
                if not _is_plausible_person_name(candidate, allow_single=False):
                    continue
                hon = next((g for g in match.groups() if g and g.casefold() in {'frau', 'herr', 'herrn'}), None)
                gender = ('female' if hon.casefold() == 'frau' else 'male') if hon else 'unknown'
                title_raw = match.group(match.lastindex - 1) if match.lastindex and match.lastindex >= 2 else ''
                titles = _normalize_title(title_raw or '')
                yield (ContactPerson(name=candidate, gender=gender, title=titles, source='posting'),
                       idx, match.start(match.lastindex), match.end())

    for idx, line in enumerate(lines):
        emails = _EMAIL_RAW_RE.findall(line)
        if not emails:
            continue
        for back in (1, 2):
            if idx - back < 0:
                continue
            prev_clean = _strip_emails(lines[idx - back]).strip(' .,;:|•·-–—')
            bare, hon_gender, titles = _strip_titles_and_honorifics(prev_clean)
            if not _is_plausible_person_name(bare, allow_single=False):
                continue
            if any(_name_matches_email(bare, addr) for addr in emails):
                yield (ContactPerson(name=bare, gender=hon_gender, title=titles, source='posting'),
                       idx - back, *_name_position(_strip_emails(lines[idx - back]), bare))
                break


_PURPOSE_RANK = {'application': 1, 'general': 2, 'technical': 3}
_MAX_CONTACT_CANDIDATES = 50


def _ranked_contacts(
    description: str,
    *,
    raw_metadata: dict[str, Any] | None = None,
    recipient_email: str = '',
) -> list[tuple[int, ContactPerson]]:
    def rank(contact: ContactPerson, purpose: str) -> int:
        if recipient_email and mailbox_belongs_to(recipient_email, contact.name):
            return 0
        return _PURPOSE_RANK[purpose]

    ranked: list[tuple[int, ContactPerson]] = []
    meta_contact = _from_metadata(raw_metadata)
    if meta_contact is not None:
        ranked.append((rank(meta_contact, 'application'), meta_contact))
    lines = posting_lines(description)
    for contact, idx, start, end in itertools.islice(_posting_contacts(lines), _MAX_CONTACT_CANDIDATES):
        ranked.append((rank(contact, _contact_purpose(lines, idx, start, end)), contact))
    ranked.sort(key=lambda item: item[0])
    return ranked


def extract_contact_person(
    description: str,
    *,
    raw_metadata: dict[str, Any] | None = None,
    language: str = 'de',
    recipient_email: str = '',
) -> ContactPerson | None:
    """Deterministically extract the vacancy contact grounded in posting text or metadata.

    The owner of `recipient_email` wins, then an explicit application contact, a general contact,
    and last a contact named only for technical questions.
    """
    ranked = _ranked_contacts(description, raw_metadata=raw_metadata, recipient_email=recipient_email)
    return ranked[0][1] if ranked else None


def resolve_contact_person(
    description: str,
    *,
    proposed_name: str = '',
    raw_metadata: dict[str, Any] | None = None,
    language: str = 'de',
    recipient_email: str = '',
) -> ContactPerson | None:
    """Resolve a grounded vacancy contact person, validating any proposed name first and falling back deterministically."""
    ranked = _ranked_contacts(description, raw_metadata=raw_metadata, recipient_email=recipient_email)
    best = ranked[0] if ranked else None
    clean_proposed = ' '.join(str(proposed_name or '').split())
    matched = (
        _match_proposed_in_description(description, clean_proposed, language=language) if clean_proposed else None
    )
    if matched is None:
        return best[1] if best else None
    surname = matched.name.split()[-1].casefold()
    proposed_rank = min(
        (rank for rank, contact in ranked if contact.name.split()[-1].casefold() == surname),
        default=_PURPOSE_RANK['general'],
    )
    outranked = best is not None and best[0] < proposed_rank and (
        best[0] == 0 or proposed_rank == _PURPOSE_RANK['technical']
    )
    return best[1] if outranked else matched


def discover_salutation(
    description: str,
    *,
    company: str = '',
    proposed_name: str = '',
    raw_metadata: dict[str, Any] | None = None,
    language: str = 'de',
    recipient_email: str = '',
) -> str:
    contact = resolve_contact_person(
        description,
        proposed_name=proposed_name,
        raw_metadata=raw_metadata,
        language=language,
        recipient_email=recipient_email,
    )
    return format_salutation(contact, company=company, language=language)


def salutation_matches_recipient(
    recipient_email: str,
    salutation: str,
    *,
    description: str = '',
    raw_metadata: dict[str, Any] | None = None,
) -> bool:
    """Tell whether a salutation can go to a mailbox.

    Team salutations and shared mailboxes always match. A personal mailbox, or one belonging to a contact
    the posting names, must belong to the person the salutation addresses. A salutation that greets a posting
    heading such as "Scam Awareness" never matches.
    """
    if _greets_boilerplate_heading(salutation):
        return False
    person = salutation_person(salutation)
    if person is None or mailbox_belongs_to(recipient_email, person):
        return True
    if personal_mailbox_names(recipient_email):
        return False
    ranked = _ranked_contacts(description, raw_metadata=raw_metadata, recipient_email=recipient_email)
    return not (ranked and ranked[0][0] == 0)
