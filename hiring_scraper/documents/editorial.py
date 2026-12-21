from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from hiring_scraper.documents.schema import (
    MAX_UNIT_TEXT,
    CvDocument,
    DocumentLanguage,
    Entry,
    Section,
    Unit,
    walk_units,
)
from hiring_scraper.documents.text import unit_full_text

FIRST_PERSON = re.compile(r"\b(?:I|ich)\b", re.IGNORECASE)
_FIRST_PERSON_I = re.compile(r"\bI\b")
_FIRST_PERSON_CONTRACTION = re.compile(r"\bi['’](?:m|ve|d|ll)\b", re.I)
_FIRST_PERSON_DE = re.compile(r"\bich\b", re.I)
_ROMAN_PREFIX = re.compile(
    r'\b(?:phase|level|part|section|tier|stage|grade|class|type|version|annex|appendix|'
    r'category|step|track|series|module|generation)\s+$', re.I,
)
EN_CONTRACTION = re.compile(
    r"\b(?:\w+n['’]t|\w+['’](?:m|ve|re|ll|d)|(?:it|that|there|what|who|how|he|she|here|let|where)['’]s)\b", re.I,
)
CONDITIONAL = re.compile(r"\b(?:würde(?:st|n|t)?|would)\b", re.I)
GENERIC_ENTRY_LABEL = re.compile(
    r'^(?:university|college|hochschule|universität|internship|praktikum|education|ausbildung)$', re.I,
)
_ROLE_ENTRY_LABEL = re.compile(r'^(?:internship|praktikum)$', re.I)
LEGAL_SUFFIX = re.compile(
    r'(?:[,\s]+(?:(?:GmbH|gGmbH|AG|SE|UG)\s*(?:&|und)\s*Co\.?\s*(?:KGaA|KG|OHG)|'
    r'GmbH|gGmbH|mbH|AG|SE|Inc(?:orporated)?|Corp(?:oration)?|Ltd|Limited|LL[CP]|PLC|'
    r'L\.L\.[CP]|e\.?\s*V|B\.V|N\.V|S\.A\.R\.L|S\.à\s*r\.l|S\.r\.l|S\.L|S\.A|'
    r'Co|KG|KGaA|OHG|UG|GbR|S[àa]rl|SAS|SA|BV|NV|Pty)\.?)+$',
    re.I,
)
_QUOTED_SPAN = re.compile(r'[“"„][^”"‟]{1,240}[”"‟]|(?<!\w)\'[^\']{3,200}\'(?!\w)')
_DEGREE = re.compile(
    r'^(?:[BM]\.?\s?(?:Sc|Eng|Tech|A|S)\.?\b|Bachelor\b|Master\b|Diplom\b|PhD\b|Ph\.D\.)', re.I,
)
_CONNECTORS = frozenset(
    'a an and as at by for from in of on or the to with und oder am an auf aus bei das der die '
    'des den dem ein eine einer eines für im in mit nach über von zur zum '
    'across through between during within around into onto toward towards without while whereas '
    'während zwischen sowie dabei damit darüber darunter unter über durch gegen ohne'.split()
)
_NGRAM_STOPWORDS = _CONNECTORS | frozenset(
    'i me my we our us you your they their them he him his she her it its that this these those '
    'is am are was were be been being have has had do does did will would shall should can could '
    'may might must also about upon over under than then when where which who whom whose what how '
    'why because although if but nor not so very more most such each every other another some any '
    'all both few many together along ahead apart away back down even just now off out still up well '
    'ich mir mich wir uns sie ihr ihre ihrem ihren ihres er ihm ihn es sein seine seinem seinen '
    'seiner ist sind war waren gewesen haben hat hatte hatten habe werde wird wurden wurde kann '
    'können konnte könnte soll sollte will wollte muss müssen darf dürfen mag möchte um zu vom '
    'beim ins ans aufs als wie auch noch nur aber denn wenn weil dass ob sich man einem einen '
    'nicht kein keine keinem keinen keiner zusammen gemeinsam bereits dafür daran darauf daraus '
    'dazu ebenfalls etwa immer jedoch schon sehr sogar wieder weiter'.split()
)
_COMMON_ACTIONS = frozenset(
    'designed developed created worked supported managed planned produced helped built ensured '
    'leading led coordinated coordinating working using creating building supporting managing '
    'developing providing implementing improving delivering conducting collaborating enabling '
    'various different multiple general overall specific related focused based including '
    'entwickelte erstellte arbeitete unterstützte plante koordinierte betreute begleitete '
    'leitete führte nutzte setzte half verbesserte erhöhte steigerte sorgte ermöglichte '
    'verschiedene unterschiedliche zusammenarbeit umsetzung arbeiteten'.split()
)
_STEM_SUFFIXES = (
    'isation', 'ization', 'ationen', 'ations', 'ation', 'ition', 'ungen', 'ieren', 'ierte',
    'ierten', 'endes', 'enden', 'ender', 'ende', 'ings', 'ing', 'ung', 'ied', 'ies', 'ern',
    'ers', 'ten', 'tet', 'es', 'ed', 'er', 'en', 'te', 's', 'e', 'n', 't',
)
_CRITICAL_ACRONYM = re.compile(r'\b(?:[A-Z]{2,6}[0-9]{0,3}|[0-9]+[A-Z]{1,4}|[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*)\b')

_PROFILE_META_WORDS = frozenset({'experience', 'experiences', 'erfahrung', 'erfahrungen'})
_LETTER_GENERIC_WORDS = frozenset(
    'work working team teams role position experience product products project projects company '
    'business development process processes collaboration arbeit arbeiten stelle erfahrung '
    'produkt produkte entwicklung projekt projekte unternehmen bereich prozess zusammenarbeit'.split()
)
_BRIDGE_VERBS = {
    'anknüpfen': re.compile(r'\b(?:an(?:zu)?knüpf\w*|knüpf(?:e|en|t)\b[^.!?]{0,60}\ban)\b', re.I),
    'aufgreifen': re.compile(r'\b(?:auf(?:zu)?greif\w*|greif(?:e|en|t)\b[^.!?]{0,60}\bauf)\b', re.I),
}
_EN_BRIDGE_VERB = re.compile(
    r'\b(bring|apply|transfer|leverage)\s+(?:this|that|the same)\s+(?:approach|method|experience)\b',
    re.I,
)

_DE_CONJUGATED_VERB_OPENERS = frozenset(
    'bringe verfüge kombiniere verbinde übersetze entwickle unterstütze biete arbeite leite '
    'koordiniere analysiere gestalte plane prüfe steuere strukturiere nutze setze führe '
    'übernehme kenne habe bin kann möchte will schaffe löse baue erstelle konzipiere '
    'organisiere priorisiere recherchiere begleite betreue verfolge kläre stimme bewerte '
    'dokumentiere standardisiere kommuniziere identifiziere liefere trage wirke sammle '
    'überführe bringst bringe'.split()
)
_DE_PRETERITE_VERB_OPENERS = frozenset(
    'koordinierte entwickelte leitete recherchierte erstellte konzipierte analysierte '
    'arbeitete unterstützte organisierte betreute führte steuerte prüfte baute überführte '
    'trug wirkte verfolgte standardisierte priorisierte plante gestaltete begleitete '
    'stimmte nutzte setzte sammelte übernahm bewertete dokumentierte strukturierte '
    'kombinierte verband übersetzte klärte brachte verfügte'.split()
)
_EN_IMPERATIVE_VERB_OPENERS = frozenset(
    'combine turn bring build create develop deliver manage coordinate translate connect '
    'align analyze analyse measure use apply collaborate define prioritize prioritise gather '
    'organize organise validate evaluate assess improve optimize optimise streamline '
    'standardize standardise ensure enable help make take give provide offer demonstrate '
    'leverage utilize utilise execute implement launch own handle oversee supervise guide '
    'facilitate communicate present identify solve produce prepare maintain monitor refine '
    'iterate conduct contribute participate structure'.split()
)
_EN_AMBIGUOUS_VERB_OPENERS = frozenset(
    'lead design research support plan focus test track drive bridge work partner report review map'.split()
)
_EN_ROLE_OR_NOUN_FOLLOWERS = frozenset(
    'engineer manager designer analyst specialist coordinator assistant developer architect '
    'consultant scientist researcher director officer planner strategist lead head graduate '
    'professional areas topics projects skills experience background team teams work focus '
    'and & of for in on across includes spans covers'.split()
)
_EN_THIRD_PERSON_RE = re.compile(r'\b(?:she|he|her|his|herself|himself)\b', re.I)
_DE_THIRD_PERSON_REL_RE = re.compile(
    r',\s*(?:die|den|das|bei\s+der|in\s+der|mit\s+der|an\s+der|wo)\s+(?:sie|er)\b', re.I,
)
_DE_THIRD_PERSON_SUBJ_RE = re.compile(
    r'\b(?:sie|er)\s+(?:koordinierte|leitete|entwickelte|erstellte|führte|begleitete|'
    r'übernahm|verantwortete|steuerte|prüfte|analysierte|gestaltete|organisierte|'
    r'unterstützte|definierte|präzisierte|strukturierte|konzipierte|plante)\b', re.I,
)
_DE_THIRD_PERSON_INV_RE = re.compile(
    r'(?<!\bund\s)\b(?:entwickelte|koordinierte|leitete|erstellte|gestaltete|analysierte|konzipierte|'
    r'strukturierte|baute|steuerte|übernahm|verantwortete|präsentierte|pitchte|'
    r'standardisierte|automatisierte|optimierte|verkürzte|dokumentierte|übersetzte|'
    r'definierte|kartierte|senkte|reduzierte|erhob|verfolgte|prüfte|klärte|betreute|begleitete)\s+'
    r'(?:sie|er)\s+'
    r'(?:ein(?:e[nrms]?)?|den|die|das|für|in|im|am|an|mit|bei|gemeinsam|zusammen|(?-i:[A-ZÄÖÜ][a-zäöüß]+))\b',
    re.I,
)
_DE_THIRD_PERSON_SUBORD_RE = re.compile(
    r'\b(?:nachdem|als|bevor|obwohl|weil)\s+(?:sie|er)\b[^.!?]{0,140}\b'
    r'(?:war|wurde|hatte|konnte|sollte|übernahm|entwickelte|koordinierte|leitete|'
    r'erstellte|gestaltete|analysierte|baute|führte)\b',
    re.I,
)
_EN_PAST_VERB_OPENERS = frozenset(
    'led built designed developed managed coordinated created delivered gathered analyzed '
    'analysed tracked organized organised translated supported worked provided produced '
    'conducted contributed participated prioritized prioritised defined mapped evaluated '
    'tested researched planned implemented standardized standardised streamlined facilitated '
    'structured validated assessed improved aligned connected combined turned'.split()
)

_DE_GENITIVE_DETERMINERS = frozenset(
    'des eines dieses seines ihres unseres jedes keines deren dessen'.split()
)
_DE_ARTICLES_OR_PREPS = frozenset(
    'der die das den dem des ein eine einen einem einer eines im am vom beim zum zur ins ans aufs'.split()
)
_DE_BOUND_STEM_PREFIXES = (
    'ungs', 'täts', 'keits', 'heits', 'schafts', 'tions',
)
_DE_BOUND_EXACT_FIRST = frozenset(
    'geschäfts arbeits betriebs vertriebs sicherheits wirtschafts qualitäts unternehmens '
    'vor ein soft hard ist auf ab an aus be zu in hoch neu bestands'.split()
)
_DE_COMPOUND_MODIFIER_FIRST = frozenset(
    'markt nutzer kunden produkt projekt prozess kosten system fach bauteil daten '
    'software hardware konzept design team stakeholder lieferanten'.split()
)
_DE_COMPOUND_HEAD_SUFFIXES = (
    'bedürfnisse', 'bedürfnis', 'anforderungen', 'anforderung', 'recherchen', 'recherche',
    'analysen', 'analyse', 'entwicklung', 'optimierung', 'management', 'koordination',
    'planung', 'steuerung', 'prozesse', 'prozess', 'abläufe', 'ablauf', 'ziele', 'ziel',
    'feedback', 'daten', 'kosten', 'kriterien', 'konzepte', 'konzept', 'lösungen', 'lösung',
    'modelle', 'modell', 'unterlagen', 'standards', 'strukturen', 'kennzahlen', 'berichte',
    'bewertung', 'validierung', 'prüfung', 'spezifikationen', 'kräfte', 'teile', 'ware',
    'gänge', 'bau', 'kauf', 'bildung', 'land',
)
_DE_COORD_RE = re.compile(r'\b([A-ZÄÖÜ][a-zäöüß]{1,})\s+(und|oder|sowie)\s+([A-ZÄÖÜ][a-zäöüß]{5,})\b')

_DE_AWKWARD_VERB_RE = re.compile(
    r'\b(?:'
    r'leitete\s+(?:ich\s+)?die\s+koordination|'
    r'führte\s+(?:ich\s+)?die\s+koordination\s+durch|'
    r'auf\s+auswahl\s+(?:der|des|von)|'
    r'standardisierte\s+standard\s+operating\s+procedures|'
    r'anforderungen\s+aus\s+(?:ceo|geschäftsführer(?:in)?|vp|vice\s+president)|'
    r'zum\s+lernbestandteil'
    r')\b',
    re.I,
)

_DE_TRAILING_PARTICIPLE_RE = re.compile(
    r'\b(?:'
    r'bearbeitet|durchgeführt|umgesetzt|erstellt|koordiniert|gesteuert|'
    r'begleitet|betreut|verantwortet|entwickelt|organisiert|geleitet|'
    r'geplant|ausgearbeitet|vorbereitet|dokumentiert|analysiert|aufgebaut'
    r')\s*[.!?]?\s*$',
    re.I,
)
_DE_LIST_COORD_RE = re.compile(r',|\b(?:sowie|und)\b', re.I)

_QUALIFIER_STEMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('technical', re.compile(r'\b(?:technical|technisch(?:e[nrms]?)?)\b', re.I)),
    ('strategic', re.compile(r'\b(?:strategic|strategisch(?:e[nrms]?)?)\b', re.I)),
    ('commercial', re.compile(r'\b(?:commercial|kommerziell(?:e[nrms]?)?)\b', re.I)),
    ('enterprise', re.compile(r'\benterprise\b', re.I)),
    ('global', re.compile(r'\bglobal(?:e[nrms]?)?\b', re.I)),
    ('software', re.compile(r'\bsoftware\b', re.I)),
)

_DE_LOWERCASE_OPENERS = frozenset(
    'an anbei auf bei mit für in als durch nach seit über von zu zur zum ich mich mir mein meine meinem meinen '
    'meiner meines es man wir uns unser unsere unserem unseren unserer unseres der die das den dem '
    'ein eine einen einem einer eines diese dieser dieses diesem diesen welche welcher welches '
    'welchem welchen jeder jede jedes jedem jeden alle aller allem allen alles einige mehrere wenige '
    'beide beides beiden solche solcher solches solchem solchen was wie wenn weil während besonders '
    'insbesondere speziell genau gerade schon bereits aktuell derzeit tatsächlich persönlich '
    'fachlich inhaltlich beruflich methodisch sehr ganz so auch noch nur immer nun jetzt dann gern '
    'gerne hiermit viele vielen sowohl nicht direkt aus seitdem warum wo obwohl damit dabei dafür daraus darin '
    'darauf darunter davon dazu deshalb deswegen daher jedoch allerdings dennoch indem sobald '
    'solange sofern falls ob dass dort hier heute oft stets im am vom beim ins ans aufs um vor unter '
    'neben hinter zwischen trotz wegen statt ohne gegen bis seitens zudem außerdem darüber hinaus'.split()
)

_CLICHE_ENDING_PREFIXES = frozenset({
    ('diese', 'erfahrung'),
    ('dieses', 'wissen'),
    ('diese', 'kenntnisse'),
    ('this', 'experience'),
    ('that', 'experience'),
})

_NON_VERB_OPENERS = frozenset(
    'in im am an auf aus bei für mit nach über unter von vor zu zum zur '
    'at by for from in into of on over through to under with'.split()
)
_INVISIBLE_TITLE_RE = re.compile(r'[\u00ad\u200b-\u200d\u2060\ufeff]')
_JOB_TITLE_GENDER_TAG_RE = re.compile(
    r'\s*(?:'
    r'[\(\[]\s*(?:all\s+genders?|gn|div(?:ers)?/[mfw]/[mfw]|'
    r'[mfw]\s*[/|]\s*[mfw]\s*[/|]\s*(?:d(?:iv)?|x|n|gn)|[mfw]/(?:d(?:iv)?|x|n)/[mfw]|'
    r'(?:d(?:iv)?|x|n)/[mfw]/[mfw]|m/w|w/m|m/f|f/m)\s*[\)\]]'
    r'|(?:[,–—/-]\s*|\s+)(?:all\s+genders?|[mfw]/[mfw]/(?:d(?:iv)?|x|n|gn)|'
    r'(?:d(?:iv)?|x|n)/[mfw]/[mfw]|[mfw]/(?:d(?:iv)?|x|n)/[mfw])\b'
    r')',
    re.I,
)
_PAREN_QUALIFIER_RE = re.compile(
    r'\(\s*(Junior|Senior|Lead|Principal|Associate|Intern|Working\s+Student|Werkstudent(?:in)?|Trainee)\s*\)',
    re.I,
)


def clean_job_title_for_prose(title: str, *, max_length: int = 300) -> str:
    cleaned = _INVISIBLE_TITLE_RE.sub('', str(title or ''))
    cleaned = _JOB_TITLE_GENDER_TAG_RE.sub(' ', cleaned)
    cleaned = _PAREN_QUALIFIER_RE.sub(r' \1 ', cleaned)
    cleaned = re.sub(r'\s+[-–—]\s+', ', ', cleaned)
    cleaned = ' '.join(cleaned.split()).strip(' -–—,|/:;')
    return cleaned[:max_length]


_SUBJECT_PREFIX_RE = re.compile(
    r'^(?:bewerbung\s+(?:als|im\s+bereich|für(?:\s+die\s+stelle(?:\s+(?:als|im))?)?)|'
    r'bewerbung\s*:\s*|application\s+for\s+|application\s*:\s*)',
    re.I,
)
_DE_PERSON_ROLE_RE = re.compile(
    r'(?:manager(?:in)?|berater(?:in)?|consultant|entwickler(?:in)?|ingenieur(?:in)?|'
    r'engineer|developer|specialist|associate|'
    r'analyst(?:in)?|owner|lead|coordinator|koordinator(?:in)?|spezialist(?:in)?|'
    r'expert(?:e|in)?|trainee|assistenz|assistent(?:in)?|mitarbeiter(?:in)?|'
    r'referent(?:in)?|werkstudent(?:in)?|praktikant(?:in)?|architect|architekt(?:in)?|'
    r'designer(?:in)?|director|leiter(?:in)?|head|officer|recruiter(?:in)?|'
    r'partner(?:in)?|product\s+manager|project\s+manager|scrum\s+master)\b',
    re.I,
)
_DE_AREA_HEAD_RE = re.compile(
    r'(?:management|entwicklung|beratung|vertrieb|einkauf|marketing|operations|'
    r'logistik|development|analytics|research|engineering|design|consulting|'
    r'support|commerce|resources|controlling|kommunikation|buchhaltung|'
    r'personalwesen|verwaltung|qualitätssicherung|produktion|forschung)\b',
    re.I,
)


def is_german_area_title(title: str) -> bool:
    clean = clean_job_title_for_prose(title)
    if not clean or _DE_PERSON_ROLE_RE.search(clean):
        return False
    return bool(_DE_AREA_HEAD_RE.search(clean))


def format_application_subject(
    title: str,
    language: str,
    *,
    applicant_name: str = '',
    ref_code: str | None = None,
    max_length: int = 200,
) -> str:
    raw = _SUBJECT_PREFIX_RE.sub('', ' '.join(str(title or '').split())).strip()
    clean = clean_job_title_for_prose(raw, max_length=max_length)
    clean = re.sub(r'\s+[-–—]\s+', ', ', clean)
    clean = ' '.join(clean.split()).strip(' -–—,|/:;')
    if not clean:
        clean = ' '.join(raw.split())[:max_length]
    clean_name = ' '.join(str(applicant_name or '').split())[:120]
    german = language == 'de'
    if german:
        prefix = 'Bewerbung im Bereich ' if is_german_area_title(clean) else 'Bewerbung als '
    else:
        prefix = 'Application: '
    ref_suffix = ''
    if ref_code and ref_code.casefold() not in clean.casefold():
        ref_label = f'Kennziffer {ref_code}' if german else f'Ref. {ref_code}'
        ref_suffix = f' ({ref_label})'
    name_suffix = f' – {clean_name}' if clean_name and clean_name.casefold() not in clean.casefold() else ''
    reserved = len(prefix) + len(ref_suffix) + len(name_suffix)
    title_budget = max(20, max_length - reserved)
    trimmed_title = clean[:title_budget].rstrip(' ,-–—/')
    return f'{prefix}{trimmed_title}{ref_suffix}{name_suffix}'[:max_length].strip()


_FORBIDDEN_LETTER_PUNCT = re.compile(
    r'[–—\u2212;]|(?:\s[-‐‑]\s)|(?:^[-‐‑]\s)|(?:\s[-‐‑]$)',
)


def forbidden_letter_punctuation(
    text: str,
    ignore_phrases: Iterable[str] = (),
    *,
    language: DocumentLanguage = 'en',
) -> list[str]:
    _ = language
    pattern = _FORBIDDEN_LETTER_PUNCT
    cleaned = text
    for phrase in sorted(
        {p.strip() for p in ignore_phrases if p and pattern.search(p)},
        key=len,
        reverse=True,
    ):
        cleaned = re.sub(rf'(?<!\w){re.escape(phrase)}(?!\w)', ' ', cleaned, flags=re.I)
    return list(dict.fromkeys(m.group(0).strip() or m.group(0) for m in pattern.finditer(cleaned)))


def has_first_person(text: str) -> bool:
    if _FIRST_PERSON_DE.search(text) or _FIRST_PERSON_CONTRACTION.search(text):
        return True
    for match in _FIRST_PERSON_I.finditer(text):
        if not _ROMAN_PREFIX.search(text[:match.start()]):
            return True
    return False


def has_third_person_applicant(text: str, language: DocumentLanguage) -> bool:
    cleaned = _QUOTED_SPAN.sub(' ', text)
    if language == 'de':
        return bool(
            _DE_THIRD_PERSON_REL_RE.search(cleaned)
            or _DE_THIRD_PERSON_SUBJ_RE.search(cleaned)
            or _DE_THIRD_PERSON_INV_RE.search(cleaned)
            or _DE_THIRD_PERSON_SUBORD_RE.search(cleaned)
        )
    return bool(_EN_THIRD_PERSON_RE.search(cleaned))


def has_en_contraction(text: str) -> bool:
    return bool(EN_CONTRACTION.search(_QUOTED_SPAN.sub(' ', text)))


_DE_MONTH_START_RE = re.compile(
    r'^(?:(?:Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)\b|'
    r'(?:Jan|Feb|Mär|Apr|Jun|Jul|Aug|Sep|Sept|Okt|Nov|Dez)\.(?=\s|$|\W))',
)
_ORDINAL_DAY_END_RE = re.compile(r'(?:^|\s)\d{1,2}\.$')
_DE_TWO_PART_ABBR_END_RE = re.compile(r'(?:^|\s)[zd]\.$', re.I)
_DE_TWO_PART_ABBR_NEXT_RE = re.compile(r'^[Bh]\.(?=\s|$|\W)', re.I)


def sentences(text: str) -> list[str]:
    raw = [
        part.strip() for part in re.split(
            r'(?<!\b[A-ZÄÖÜ]\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bvs\.)(?<!\bProf\.)'
            r'(?<!\bbzw\.)(?<!\bca\.)(?<!\binkl\.)(?<!\bNr\.)'
            r'(?<=[.!?])\s+', text.strip(),
        ) if part.strip()
    ]
    merged: list[str] = []
    for part in raw:
        if merged and (
            (_ORDINAL_DAY_END_RE.search(merged[-1]) and _DE_MONTH_START_RE.match(part))
            or (_DE_TWO_PART_ABBR_END_RE.search(merged[-1]) and _DE_TWO_PART_ABBR_NEXT_RE.match(part))
            or (re.search(r'\b(?:Jan|Feb|Mär|Apr|Jun|Jul|Aug|Sep|Sept|Okt|Nov|Dez)\.$', merged[-1])
                and re.match(r'^(?:19|20)\d\d\b', part))
        ):
            merged[-1] = f'{merged[-1]} {part}'
        else:
            merged.append(part)
    return merged


def sentence_opening(sentence: str, language: DocumentLanguage) -> str:
    tokens = words(sentence)
    if not tokens:
        return ''
    first = tokens[0]
    if language == 'de':
        first_clause = words(sentence.split(',', 1)[0])
        if first in _NON_VERB_OPENERS and 'ich' in first_clause[2:10]:
            return 'fronted first person'
    else:
        _, comma, main = sentence.partition(',')
        if comma and first in _NON_VERB_OPENERS and re.match(r'\s*I\b', main):
            return 'fronted first person'
        if first == 'my' and len(tokens) > 1:
            return 'first person possessive'
    return first


def sentence_phrases(text: str, *, size: int = 4) -> set[tuple[str, ...]]:
    return set().union(*(ngrams(sentence, size) for sentence in sentences(text)))


def repeated_profile_term(text: str) -> bool:
    tokens = (token for token in _prose_words(text)
              if token.isalpha() and len(token) >= 3 and token not in _NGRAM_STOPWORDS)
    if any(count >= 3 for count in Counter(map(_stem, tokens)).values()):
        return True
    meta = [set(words(sentence)) & _PROFILE_META_WORDS for sentence in sentences(text)]
    return any(left and right for left, right in zip(meta, meta[1:], strict=False))


def normalize_skills(section: Section, *, preserve_order: bool = False) -> None:
    regular: list[Unit] = []
    qualified: list[Unit] = []
    for unit in section.units:
        text = unit_full_text(unit)
        prefix = re.fullmatch(r'(Grundlagen|Basics)\s*:\s*(.+)', text, re.I)
        if prefix:
            qualifier, skill = prefix.groups()
            normalized = f'{skill.strip()} ({qualifier.capitalize()})'
            if len(normalized) <= MAX_UNIT_TEXT:
                unit.lead_in = ''
                unit.text = normalized
        is_qualified = prefix or re.search(r'\((?:Grundlagen|Basics)\)$', unit.text, re.I)
        (qualified if is_qualified else regular).append(unit)
    if not preserve_order:
        section.units = regular + qualified


def normalize_internship(entry: Entry, language: DocumentLanguage) -> None:
    locked = entry.locked
    company, title = locked.company.strip(), locked.title.strip()
    if not title or not company:
        return
    duplicate = ' '.join(company.casefold().split()) == ' '.join(title.casefold().split())
    company_is_role = bool(_ROLE_ENTRY_LABEL.fullmatch(company))
    if company_is_role and not duplicate:
        company = title
    elif not (duplicate and _ROLE_ENTRY_LABEL.fullmatch(entry.label.strip())):
        return
    entry.locked = locked.model_copy(update={'company': company, 'title': 'Praktikum' if language == 'de' else 'Internship'})
    if _ROLE_ENTRY_LABEL.fullmatch(entry.label.strip()):
        entry.label = ''


def employer_key(company: str, entry_id: str) -> str:
    cleaned = ' '.join(company.split())
    if not cleaned or GENERIC_ENTRY_LABEL.fullmatch(cleaned):
        return entry_id
    stripped = re.sub(r'\s*\([^()]*\)\s*$', '', cleaned).strip()
    stripped = LEGAL_SUFFIX.sub('', stripped).rstrip(' ,.-–—').strip()
    normalized = ' '.join(re.findall(r'[^\W_]+', (stripped or cleaned).casefold()))
    if not normalized or GENERIC_ENTRY_LABEL.fullmatch(normalized):
        return entry_id
    return normalized


def words(text: str) -> list[str]:
    return re.findall(r'[^\W_]+', text.casefold())


def ngrams(text: str, size: int = 8) -> set[tuple[str, ...]]:
    tokens = words(text)
    return set(zip(*(tokens[offset:] for offset in range(size)), strict=False))


def _strip_ignored_phrases(text: str, ignore_phrases: Iterable[str]) -> list[str]:
    cleaned = _QUOTED_SPAN.sub('\n', text)
    phrases = sorted(
        {' '.join(p.split()) for p in ignore_phrases if len(words(p)) >= 3},
        key=len,
        reverse=True,
    )
    for phrase in phrases:
        cleaned = re.sub(rf'(?<!\w){re.escape(phrase)}(?!\w)', '\n', cleaned, flags=re.I)
    cleaned = re.sub(r'[.!?;:]+(?:\s+|$)', '\n', cleaned)
    return [segment for segment in cleaned.split('\n') if segment.strip()]


def _prose_words(text: str) -> list[str]:
    return re.findall(r'[^\W_]+(?:[-–][^\W_]+)*', text.casefold())


def prose_ngrams(
    text: str,
    *,
    size: int = 8,
    ignore_phrases: Iterable[str] = (),
    min_content: int = 6,
) -> set[tuple[str, ...]]:
    threshold = min(min_content, size)
    result: set[tuple[str, ...]] = set()
    for segment in _strip_ignored_phrases(text, ignore_phrases):
        tokens = _prose_words(segment)
        for gram in zip(*(tokens[offset:] for offset in range(size)), strict=False):
            if sum(1 for token in gram if token not in _NGRAM_STOPWORDS) >= threshold:
                result.add(gram)
    return result


def cv_ignore_phrases(cv: CvDocument, extra: Iterable[str] = ()) -> tuple[str, ...]:
    phrases: list[str] = [cv.header.name, *extra]
    for section in cv.sections:
        for entry in section.entries:
            phrases.extend((entry.locked.company, entry.locked.title))
    return tuple(dict.fromkeys(' '.join(p.split()) for p in phrases if p and len(words(p)) >= 3))


def cv_ngrams(cv: CvDocument, *, ignore_phrases: Iterable[str] = ()) -> set[tuple[str, ...]]:
    ignored = cv_ignore_phrases(cv, ignore_phrases)
    grams: set[tuple[str, ...]] = set()
    for section in cv.sections:
        if section.kind == 'profile':
            for unit in section.units:
                if not unit.hidden:
                    grams.update(prose_ngrams(unit.text, ignore_phrases=ignored))
        elif section.kind in ('experience', 'education'):
            for entry in section.entries:
                for unit in entry.units:
                    if not unit.hidden:
                        grams.update(prose_ngrams(unit.text, ignore_phrases=ignored))
    return grams


def content_words(text: str) -> set[str]:
    return set(words(text)) - _CONNECTORS


def near_duplicate(left: str, right: str) -> bool:
    if prose_ngrams(left) & prose_ngrams(right):
        return True
    a, b = content_words(left), content_words(right)
    return min(len(a), len(b)) >= 4 and len(a & b) / len(a | b) >= 0.75


def _stem(word: str) -> str:
    if not word.isalpha() or len(word) < 5:
        return word
    for suffix in _STEM_SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def _same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    if not (a.isalpha() and b.isalpha()):
        return False
    short, long = sorted((a, b), key=len)
    if len(short) >= 4 and long.startswith(short) and long[len(short):] in {
        's', 'es', 'e', 'en', 'er', 'ern', 'n', 'ed', 'ing', 'ung', 't', 'te', 'ten',
    }:
        return True
    stem_a, stem_b = _stem(a), _stem(b)
    if stem_a == stem_b:
        return True
    if min(len(stem_a), len(stem_b)) >= 5:
        shorter, longer = sorted((stem_a, stem_b), key=len)
        if longer.startswith(shorter) and len(longer) - len(shorter) <= 2:
            return True
    return False


def _covered_word(token: str, retained: Iterable[str]) -> bool:
    stem = _stem(token)
    for other in retained:
        if _same_word(token, other):
            return True
        if len(token) >= 6 and len(other) >= 5 and token.isalpha() and other.isalpha():
            other_stem = _stem(other)
            if (len(other_stem) >= 5 and other_stem in token) or (len(stem) >= 5 and stem in other):
                return True
    return False


def _compound_parts_supported(token: str, corpus_tokens: set[str]) -> bool:
    if any(_same_word(token, src) for src in corpus_tokens):
        return True
    if not token.isalpha() or len(token) < 8:
        return False
    for split_idx in range(4, len(token) - 3):
        left = token[:split_idx]
        if not any(_same_word(left, src) for src in corpus_tokens):
            continue
        for link in ('', 's', 'es', 'n', 'en', 'e'):
            rest_start = split_idx + len(link)
            if rest_start > len(token) - 4:
                continue
            if link and not token[split_idx:rest_start] == link:
                continue
            right = token[rest_start:]
            if any(_same_word(right, src) for src in corpus_tokens):
                return True
    return False


def _posting_matches_token(token: str, posting_tokens: set[str]) -> bool:
    if any(_same_word(token, kw) for kw in posting_tokens):
        return True
    if not token.isalpha() or len(token) < 5:
        return False
    stem = _stem(token)
    for kw in posting_tokens:
        if not kw.isalpha() or len(kw) < 5:
            continue
        kw_stem = _stem(kw)
        if (len(kw_stem) >= 5 and kw_stem in token) or (len(stem) >= 5 and stem in kw):
            return True
    return False


def supports_competency(text: str, cited: Iterable[str], posting: str) -> bool:
    all_words = words(text)
    if not (1 <= len(all_words) <= 4):
        return False
    tokens = content_words(text)
    source_tokens = set(words(' '.join(cited)))
    posting_tokens = content_words(posting)
    return (
        bool(tokens)
        and all(_compound_parts_supported(token, source_tokens) for token in tokens)
        and any(_posting_matches_token(token, posting_tokens) for token in tokens)
    )


def profile_voice_issue(
    text: str, language: DocumentLanguage, *, first_sentence: bool | None = None,
) -> str | None:
    for idx, sentence in enumerate(sentences(text)):
        tokens = re.findall(r'[^\W\d_]+', sentence)
        if not tokens:
            continue
        first = tokens[0].casefold()
        second = tokens[1].casefold() if len(tokens) > 1 else ''
        is_first = idx == 0 and first_sentence is not False
        if language == 'de':
            if first in _DE_CONJUGATED_VERB_OPENERS and (is_first or first_sentence is None):
                return 'de_verb_opener'
            if is_first and first in _DE_PRETERITE_VERB_OPENERS:
                return 'de_first_sentence_verb'
        else:
            if first in _EN_IMPERATIVE_VERB_OPENERS:
                return 'en_imperative_opener'
            if first in _EN_AMBIGUOUS_VERB_OPENERS and second not in _EN_ROLE_OR_NOUN_FOLLOWERS:
                return 'en_imperative_opener'
            if is_first and first in _EN_PAST_VERB_OPENERS:
                return 'en_first_sentence_verb'
    return None


def repeated_opening_verbs(doc: CvDocument) -> list[tuple[str, int, str]]:
    counts: Counter[str] = Counter()
    last_ai: dict[str, str] = {}
    for section in doc.sections:
        if section.kind not in ('experience', 'education'):
            continue
        for entry in section.entries:
            for unit in entry.units:
                if unit.hidden:
                    continue
                match = re.match(r'^[\s"„“\'(\[]*([^\W\d_]+)', unit.text)
                if not match:
                    continue
                opener = match.group(1).casefold()
                if opener in _NON_VERB_OPENERS:
                    continue
                counts[opener] += 1
                if unit.origin == 'ai':
                    last_ai[opener] = unit.id
    return sorted(
        ((verb, count, last_ai[verb]) for verb, count in counts.items() if count > 2 and verb in last_ai),
        key=lambda item: (-item[1], item[0]),
    )


def missing_german_compound_hyphens(text: str) -> list[str]:
    hits: list[str] = []
    for match in _DE_COORD_RE.finditer(text):
        first, _conj, second = match.group(1), match.group(2), match.group(3)
        first_cf = first.casefold()
        second_cf = second.casefold()
        before = text[:match.start()]
        prev_tokens = re.findall(r'[^\W\d_]+', before)
        prev_word = prev_tokens[-1].casefold() if prev_tokens else ''

        if match.group(0).startswith(first + '-'):
            continue

        is_bound = (
            first_cf in _DE_BOUND_EXACT_FIRST
            or (len(first_cf) >= 6 and first_cf.endswith(_DE_BOUND_STEM_PREFIXES))
        )
        if is_bound and prev_word not in _DE_GENITIVE_DETERMINERS:
            hits.append(match.group(0))
            continue

        if first_cf in _DE_COMPOUND_MODIFIER_FIRST and prev_word not in _DE_ARTICLES_OR_PREPS:
            for head in _DE_COMPOUND_HEAD_SUFFIXES:
                if second_cf.endswith(head) and len(second_cf) >= len(head) + 3:
                    hits.append(match.group(0))
                    break
    return hits


def has_awkward_de_verb_phrase(text: str) -> bool:
    return bool(_DE_AWKWARD_VERB_RE.search(text))


def has_clunky_de_participle_tail(text: str) -> bool:
    for sentence in sentences(text):
        if not _DE_TRAILING_PARTICIPLE_RE.search(sentence):
            continue
        token_count = len(words(sentence))
        if token_count < 10:
            continue
        coords = _DE_LIST_COORD_RE.findall(sentence)
        has_sowie = bool(re.search(r'\bsowie\b', sentence, re.I))
        if (has_sowie and len(coords) >= 2) or len(coords) >= 3:
            return True
    return False


def added_unsupported_qualifiers(unit: Unit, evidence: dict[str, str], entry_header: str = '') -> set[str]:
    if not unit.sources:
        return set()
    cited_parts = [evidence[src] for src in unit.sources if src in evidence]
    if entry_header:
        cited_parts.append(entry_header)
    if not cited_parts:
        return set()
    corpus = '\n'.join(cited_parts)
    text = unit_full_text(unit)
    added: set[str] = set()
    for label, pattern in _QUALIFIER_STEMS:
        if pattern.search(text) and not pattern.search(corpus):
            added.add(label)
    return added


def repeated_paragraph_endings(paragraphs: Iterable[Unit]) -> list[tuple[int, int]]:
    seen_three: dict[tuple[str, ...], int] = {}
    seen_cliche: dict[tuple[str, ...], int] = {}
    repeats: list[tuple[int, int]] = []
    for idx, unit in enumerate(paragraphs, 1):
        if unit.hidden or unit.role == 'close':
            continue
        parts = sentences(unit.text)
        if not parts:
            continue
        tail_words = words(parts[-1])
        matched_prev: int | None = None
        if len(tail_words) >= 3:
            prefix3 = tuple(tail_words[:3])
            if prefix3 in seen_three:
                matched_prev = seen_three[prefix3]
            else:
                seen_three[prefix3] = idx
        if len(tail_words) >= 2:
            prefix2 = tuple(tail_words[:2])
            if prefix2 in _CLICHE_ENDING_PREFIXES:
                if prefix2 in seen_cliche and matched_prev is None:
                    matched_prev = seen_cliche[prefix2]
                else:
                    seen_cliche.setdefault(prefix2, idx)
        if matched_prev is not None:
            repeats.append((matched_prev, idx))
    return repeats


def letter_content_trigrams(text: str, ignore_phrases: Iterable[str]) -> set[tuple[str, ...]]:
    trigrams = set()
    for segment in _strip_ignored_phrases(text, ignore_phrases):
        content = [
            (_stem(token), token not in _LETTER_GENERIC_WORDS)
            for token in _prose_words(segment)
            if token.isalpha() and len(token) >= 4 and token not in _NGRAM_STOPWORDS
        ]
        for gram in zip(content, content[1:], content[2:], strict=False):
            stems = tuple(stem for stem, _ in gram)
            if len(set(stems)) == 3 and sum(distinctive for _, distinctive in gram) >= 2:
                trigrams.add(stems)
    return trigrams


def letter_bridge_verbs(text: str) -> set[str]:
    return (
        {label for label, pattern in _BRIDGE_VERBS.items() if pattern.search(text)}
        | set(_EN_BRIDGE_VERB.findall(text.casefold()))
    )


def has_de_salutation_case_error(salutation: str, first_paragraph: str) -> bool:
    if not salutation.rstrip().endswith(','):
        return False
    match = re.match(r'^(\s*)([A-ZÄÖÜ][a-zäöüß]+)\b', first_paragraph)
    if not match:
        return False
    word = match.group(2)
    return word.casefold() in _DE_LOWERCASE_OPENERS


def normalize_de_salutation_opening(salutation: str, first_paragraph: str) -> str:
    if not has_de_salutation_case_error(salutation, first_paragraph):
        return first_paragraph
    return re.sub(
        r'^(\s*)([A-ZÄÖÜ])',
        lambda m: m.group(1) + m.group(2).lower(),
        first_paragraph,
        count=1,
    )


def omitted_critical_details(unit: Unit, evidence: dict[str, str], entry_id: str) -> set[str]:
    sources = [
        evidence[key] for key in unit.sources
        if key.startswith(f'cv:{entry_id}:b') and key in evidence
    ]
    if not sources:
        return set()
    retained_text = unit_full_text(unit)
    retained_words = set(words(retained_text))
    missing: set[str] = set()
    for text in sources:
        for token in words(text):
            if token.isdigit() and token not in retained_words:
                missing.add(token)
        for match in _CRITICAL_ACRONYM.finditer(text):
            tok = match.group(0)
            if tok.casefold() not in retained_words and tok.casefold() not in retained_text.casefold():
                missing.add(tok.casefold())
    return missing


def omitted_details(unit: Unit, evidence: dict[str, str], entry_id: str) -> set[str]:
    source_tokens = set().union(*(
        content_words(evidence[key]) for key in unit.sources
        if key.startswith(f'cv:{entry_id}:b') and key in evidence
    ))
    retained = words(unit_full_text(unit))
    critical = omitted_critical_details(unit, evidence, entry_id)
    dropped = {
        token for token in source_tokens - _COMMON_ACTIONS
        if (len(token) >= 6 or token.isdigit())
        and not _covered_word(token, retained)
    }
    if critical:
        return dropped | critical
    return dropped if len(dropped) >= 2 else set()


def study_project_intro(entry: Entry) -> Unit | None:
    visible = [u for u in entry.units if not u.hidden]
    if entry.kind != 'study' or len(visible) < 2:
        return None
    first = visible[0]
    if (first.origin == 'source' and not first.lead_in.strip()
            and first.text.rstrip().endswith(':') and len(first.text.strip()) <= 100):
        return first
    return None


def normalize_study_entry(entry: Entry) -> None:
    if entry.kind != 'study':
        return
    original_label = entry.label.strip()
    if GENERIC_ENTRY_LABEL.fullmatch(original_label):
        entry.label = ''
    locked = entry.locked
    if GENERIC_ENTRY_LABEL.fullmatch(locked.company.strip()):
        intro = next((unit for unit in entry.intro if not unit.hidden), None)
        promoted = False
        if intro and not intro.lead_in:
            degree, divider, _ = re.match(r'^(.*?)(\s+[–—-]\s+|$)(.*)$', intro.text).groups()
            clean_degree = degree.rstrip('.') if not divider else degree
            if _DEGREE.match(clean_degree) and len(clean_degree) <= 300 and (divider or len(clean_degree) <= 100):
                entry.locked = locked = locked.model_copy(update={'company': locked.title, 'title': clean_degree})
                promoted = True
        if not promoted and locked.title.strip():
            entry.locked = locked = locked.model_copy(update={'company': locked.title})
    lead_unit = study_project_intro(entry)
    if lead_unit is not None:
        entry.units = [u for u in entry.units if u.id != lead_unit.id]
        entry.intro.append(lead_unit)
    if not locked.title.strip():
        return
    for unit in entry.intro:
        title = re.escape(locked.title)
        text = re.sub(rf'^{title}(?:\s+[–—-]\s+|\s*[:.]\s+|\s*[.]?$)', '', unit.text, count=1, flags=re.I)
        if text != unit.text:
            if text or unit.lead_in:
                unit.text = text
            else:
                unit.hidden = True
