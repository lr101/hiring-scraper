from __future__ import annotations

from dataclasses import dataclass
from html import unescape
import re
from typing import Any, Literal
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

_NON_PERSON_WORDS = frozenset({
    # German departments, roles, legal forms, boilerplate, cities, contact labels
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
    # German/English direct cues (case-insensitive cue, case-sensitive person name)
    re.compile(
        rf'(?i:(?<!\w)(?:Ihre?\s+|Deine?\s+)?'
        rf'(?:Ansprechpartner(?:[:*/_][iI]n|\([iI]n\)|Innen)|Ansprechperson|'
        rf'Kontaktperson|Kontakt|Recruiting|Recruiter|Talent\s+Acquisition|'
        rf'Hiring\s+Manager|Point\s+of\s+Contact|Contact\s+Person|Contact)'
        rf'(?!\w)[^.!?;:\n]{{0,45}}(?:[:\-–—]|\bist\b|\s)\s*'
        rf'(?:(?:{_HONORIFIC_DE_RE}|{_HONORIFIC_EN_RE})\s+)?)({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
    # German sentence patterns: "wenden Sie sich (gerne/bitte) an [Frau/Herrn] Name"
    re.compile(
        rf'(?i:\b(?:wenden\s+sie\s+sich|richte[nt]?\s+(?:sie\s+)?(?:ihre\s+)?(?:bewerbung(?:en)?|fragen|r(?:ü|ue)ckfragen)?|'
        rf'r(?:ü|ue)ckfragen|fragen|bewerbung(?:en)?)\s+'
        rf'(?:bitte\s+|gerne\s+|jederzeit\s+|direkt\s+|vertrauensvoll\s+){{0,3}}'
        rf'(?:an|zu\s+Händen(?:\s+von)?|z\.?\s*H\.?(?:\s+von)?)\s*:?\s+)'
        rf'(?:(?P<hon>{_HONORIFIC_DE_RE})\s+)?({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
    # German inverted sentence: "steht Ihnen [Frau/Herr] Name (gerne) zur Verfügung" / "beantwortet Ihnen Name"
    re.compile(
        rf'(?i:\b(?:steht\s+(?:ihnen|dir)|beantwortet\s+(?:ihnen|dir)?)\s+'
        rf'(?:bitte\s+|gerne\s+|jederzeit\s+){{0,2}})'
        rf'(?:(?P<hon>{_HONORIFIC_DE_RE})\s+)?({_TITLES_RE}){_FULL_NAME_RE.pattern}',
    ),
    # English sentence patterns: "please contact / reach out to / send your application to [Ms.] Name"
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
        # Check hyphenated sub-parts too (e.g. "HR-Manager" is not a person name)
        parts = re.split(r"[-'’]", low)
        if low in _NON_PERSON_WORDS or any(part in _NON_PERSON_WORDS for part in parts):
            return False
    return non_particle >= min_words


def _clean_lines(description: str) -> list[str]:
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
    return re.sub(r'\S+@\S+', ' ', text)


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
                honorific = 'Liebe Frau' if contact.gender == 'female' else 'Lieber Herr'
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
    if (not bare_name or len(bare_name) > 200
            or not re.fullmatch(rf'{_NAME_WORD}(?: {_NAME_WORD})*', bare_name)
            or bare_name.split()[0].casefold() in {'mr', 'ms', 'mrs', 'miss', 'mx', 'dr', 'prof', 'frau', 'herr', 'herrn'}):
        return None

    lines = _clean_lines(description)
    flat_no_email = _strip_emails(' '.join(lines))

    if language == 'de':
        # 1. Explicit "Frau/Herr(n) [Prof./Dr.] [Optional first name(s)] <bare_name>"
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

        # 2. Gendered German contact role (e.g. "Ansprechpartnerin: Robin Hale",
        #    "Ihre Ansprechpartnerin für diese Stelle ist Dr. Robin Hale",
        #    or multi-line "Ihre Ansprechpartnerin\nRobin Hale")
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

            # Multi-line contact card: gendered heading on line i, bare_name on line i+1 or i+2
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

            # 3. Gender-neutral full name grounded verbatim in description in a contact context
            if _is_plausible_person_name(bare_name, allow_single=False):
                name_match = re.search(rf'(?<!\w)({_TITLES_RE}){re.escape(bare_name)}(?!\w)', flat_no_email)
                if name_match is not None:
                    start, end = name_match.start(), name_match.end()
                    # Check nearby context (same sentence / window) for contact cues, OR email/phone on adjacent lines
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

    # English: accept grounded name (full or single first name if explicitly proposed and present verbatim)
    en_match = re.search(rf'(?<!\w)({_TITLES_RE}){re.escape(bare_name)}(?!\w)', flat_no_email)
    if en_match is not None:
        titles = _normalize_title(en_match.group(1)) or proposed_title
        return ContactPerson(name=bare_name, gender=proposed_gender, title=titles, source='posting')
    return None


def extract_contact_person(
    description: str,
    *,
    raw_metadata: dict[str, Any] | None = None,
    language: str = 'de',
) -> ContactPerson | None:
    """Deterministically extract a vacancy contact person grounded in posting text or metadata."""
    meta_contact = _from_metadata(raw_metadata)
    if meta_contact is not None:
        return meta_contact

    lines = _clean_lines(description)
    if not lines:
        return None

    # 1. Explicit gendered German contact role + name on the same line
    for line in lines:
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
            return ContactPerson(name=candidate, gender=gender, title=titles, source='posting')

    # 2. Explicit "Frau/Herr(n) [Prof./Dr.] <Name>" near a contact cue (same line or neighboring line)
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
            gender = 'female' if match.group('hon') == 'Frau' else 'male'
            titles = _normalize_title(match.group('titles') or '')
            return ContactPerson(name=candidate, gender=gender, title=titles, source='posting')

    # 3. Multi-line contact card: heading line (e.g. "Ihre Ansprechpartnerin" / "Kontakt")
    #    followed within 1-2 lines by a standalone plausible person name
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
            next_line = _strip_emails(lines[idx + offset]).strip(' ,;:|•·-–—')
            if not next_line:
                continue
            bare, hon_gender, titles = _strip_titles_and_honorifics(next_line)
            if _is_plausible_person_name(bare, allow_single=hon_gender != 'unknown'):
                gender = hon_gender if hon_gender != 'unknown' else heading_gender
                return ContactPerson(name=bare, gender=gender, title=titles, source='posting')
            # Allow a role/department title line ("Personalabteilung" / "HR Manager") between heading and name
            if offset == 1 and _ROLE_LINE_RE.search(next_line):
                continue
            break

    # 4. Gender-neutral / English inline contact labels ("Kontakt: Anna Müller",
    #    "Ansprechpartner:in: Robin Hale", "Contact: Sarah Jenkins",
    #    "Bei Fragen wenden Sie sich gerne an Max Mustermann")
    for line in lines:
        clean_line = _strip_emails(line)
        for pattern in _NEUTRAL_LABEL_PATTERNS:
            for match in pattern.finditer(clean_line):
                candidate = match.group(match.lastindex).strip()
                if not _is_plausible_person_name(candidate, allow_single=False):
                    continue
                hon = next((g for g in match.groups() if g and g.casefold() in {'frau', 'herr', 'herrn'}), None)
                gender = ('female' if hon.casefold() == 'frau' else 'male') if hon else 'unknown'
                # Extract optional title group (the group right before candidate)
                title_raw = match.group(match.lastindex - 1) if match.lastindex and match.lastindex >= 2 else ''
                titles = _normalize_title(title_raw or '')
                return ContactPerson(name=candidate, gender=gender, title=titles, source='posting')

    # 5. Standalone name line immediately above a matching personal email address
    #    (e.g. "Anna Müller\nHR Manager\nanna.mueller@firma.de")
    for idx, line in enumerate(lines):
        emails = _EMAIL_RAW_RE.findall(line)
        if not emails:
            continue
        for back in (1, 2):
            if idx - back < 0:
                continue
            prev_clean = _strip_emails(lines[idx - back]).strip(' ,;:|•·-–—')
            bare, hon_gender, titles = _strip_titles_and_honorifics(prev_clean)
            if not _is_plausible_person_name(bare, allow_single=False):
                continue
            if any(_name_matches_email(bare, addr) for addr in emails):
                return ContactPerson(name=bare, gender=hon_gender, title=titles, source='posting')

    return None


def resolve_contact_person(
    description: str,
    *,
    proposed_name: str = '',
    raw_metadata: dict[str, Any] | None = None,
    language: str = 'de',
) -> ContactPerson | None:
    """Resolve a grounded vacancy contact person, validating any proposed name first and falling back deterministically."""
    clean_proposed = ' '.join(str(proposed_name or '').split())
    if clean_proposed:
        matched = _match_proposed_in_description(description, clean_proposed, language=language)
        if matched is not None:
            return matched
        # If the LLM proposed a name that did not match verbatim (e.g. garbled or fabricated
        # like "Morgan Frost" or "Kim Hale"), do NOT replace it with another person if it was
        # explicitly proposed — only fall back when proposed_name was empty.
        return None
    return extract_contact_person(description, raw_metadata=raw_metadata, language=language)


def discover_salutation(
    description: str,
    *,
    company: str = '',
    proposed_name: str = '',
    raw_metadata: dict[str, Any] | None = None,
    language: str = 'de',
) -> str:
    contact = resolve_contact_person(
        description,
        proposed_name=proposed_name,
        raw_metadata=raw_metadata,
        language=language,
    )
    return format_salutation(contact, company=company, language=language)
