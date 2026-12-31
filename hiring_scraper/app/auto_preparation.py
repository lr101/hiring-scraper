from __future__ import annotations

import fcntl
import logging
import os
import re
import time

from hiring_scraper.app.http_errors import http_exception_types
from sqlalchemy import select

from hiring_scraper.app import (
    application_preparation_queue, codex_runtime,
)
from hiring_scraper.app.applications import canonical_application_states
from hiring_scraper.app.database import SessionLocal
from hiring_scraper.app.job_search import profile_match_index_stale
from hiring_scraper.app.models import Job, UserProfile

LOG = logging.getLogger(__name__)
RETRY_SECONDS = 3600
MAX_ACTIVE_TOP_MATCHES = 2


_EXPLICIT_DOC_NOUNS = (
    r'(?:apply|application(?:\s+documents?)?|cv|resum[eé]|cover\s+letter|'
    r'bewerbung(?:en|sunterlagen)?|lebenslauf|anschreiben|'
    r'(?:ihre[nr]?|deine[nr]?)\s+unterlagen|'
    r'bewerben\s+sie\s+sich|bewirb\s+dich)'
)
_EXPLICIT_DE_RE = re.compile(
    rf'\b{_EXPLICIT_DOC_NOUNS}\b[^.\n;!?]{{0,90}}\b(?:in\s+(?:german|deutsch)|auf\s+deutsch|in\s+deutscher\s+sprache)\b'
    r'|\b(?:auf\s+deutsch|in\s+deutscher\s+sprache)\s+(?:zu\s+)?(?:bewerben|einreichen|einzureichen|senden|zusenden|schicken|bereitzustellen|bereitstellen)\b'
    r'|\bdeutschsprachige[nr]?\s+(?:bewerbung(?:en|sunterlagen)?|lebenslauf|anschreiben|cv)\b',
    re.I,
)
_EXPLICIT_EN_RE = re.compile(
    rf'\b{_EXPLICIT_DOC_NOUNS}\b[^.\n;!?]{{0,90}}\b(?:in\s+english|auf\s+englisch|in\s+englischer\s+sprache)\b'
    r'|\b(?:auf\s+englisch|in\s+englischer\s+sprache)\s+(?:zu\s+)?(?:bewerben|einreichen|einzureichen|senden|zusenden|schicken|bereitzustellen|bereitstellen)\b'
    r'|\benglischsprachige[nr]?\s+(?:bewerbung(?:en|sunterlagen)?|lebenslauf|anschreiben|cv)\b',
    re.I,
)
_EXPLICIT_EITHER_LANG_RE = re.compile(
    r'\b(?:deutsch\w*|german)\s*(?:oder|or|/)\s*(?:auf\s+|in\s+)?(?:englisch\w*|english)\b'
    r'|\b(?:englisch\w*|english)\s*(?:oder|or|/)\s*(?:auf\s+|in\s+)?(?:deutsch\w*|german)\b',
    re.I,
)
_PROSE_SCORE_LIMIT = 4000
_LEAD_PROSE_LIMIT = 1500
_HTML_BLOCK_TAG_RE = re.compile(r'<(?:br|/?(?:p|div|li|h[1-6]|tr|section|article|header|footer|nav|dd|dt))\b[^>]*>', re.I)
_HTML_ANY_TAG_RE = re.compile(r'<[^>]+>')
_NAV_CHROME_LINE_RE = re.compile(
    r'^(?:'
    r'skip\s+to\s+(?:main\s+)?content|home|jobs?|careers?|apply(?:\s+now)?|save(?:\s+job)?|'
    r'share(?:\s+this\s+job)?|print|back(?:\s+to\s+\w+)?|menu|search|log\s*in|sign\s*in|'
    r'accept\s+(?:all\s+)?cookies?|cookie\s+(?:settings?|policy|preferences?)|privacy\s+policy|'
    r'terms\s+(?:of\s+use|&\s+conditions)|follow\s+us|all\s+jobs|related\s+jobs|similar\s+jobs|'
    r'more\s+jobs|job\s+id\s*:.*|req(?:uisition)?\s+id\s*:.*|location\s*:.*|date\s+posted\s*:.*|'
    r'employment\s+type\s*:.*|work\s+type\s*:.*|department\s*:.*|category\s*:.*'
    r')$',
    re.I,
)
_FOOTER_STOP_LINE_RE = re.compile(
    r'^(?:#{1,6}\s+)?(?:'
    r'similar\s+(?:jobs|roles|positions)|related\s+(?:jobs|roles|positions)|more\s+(?:jobs|openings)|'
    r'cookie\s+(?:settings?|policy|notice)|privacy\s+(?:policy|notice)|terms\s+of\s+use|'
    r'follow\s+us(?:\s+on)?|share\s+this\s+(?:job|vacancy|position)|'
    r'ähnliche\s+stellen|weitere\s+(?:stellen|jobs)|datenschutz|impressum'
    r')\b',
    re.I,
)
_BARE_URL_LINE_RE = re.compile(r'^https?://\S+$', re.I)
_DE_WORDS_RE = re.compile(
    r'(?<!\w)(?:wir|suchen|einen|eine|einem|einer|für|und|sie|ihre|ihren|ihrer|aufgaben|kenntnisse|bewerbung|'
    r'unser|unsere|unserem|unserer|vollzeit|teilzeit|berufserfahrung|deutschland|unbefristet|befristet|'
    r'anforderungen|quereinsteiger|mitarbeiter|mitarbeitende|stelle|stellenanzeige|standort|kunden|bereich|'
    r'sowie|oder|bei|aus|mit|von|zum|zur|dich|deine|deinen|du|bist|hast|freuen|gerne|über|durch|werden|'
    r'wird|sind|haben|kannst|können|bietet|bieten|erfahrung|tätigkeit|verantwortung|zusammenarbeit)(?!\w)',
    re.I,
)
_EN_WORDS_RE = re.compile(
    r'(?<!\w)(?:we|are|looking|for|and|you|your|the|experience|application|our|with|from|this|that|will|'
    r'have|has|role|responsibilities|requirements|qualifications|about|work|working|skills|company|fulltime|'
    r'please|apply|join|opportunity|position|their|they|who|what|how|into|across|both|must|strong|ability|'
    r'fluent|salary)(?!\w)',
    re.I,
)
_FOREIGN_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('fr', re.compile(
        r'(?<!\w)(?:nous|vous|avec|pour|dans|poste|les|des|une|est|sont|votre|notre|entreprise|stage|'
        r'missions|profil|équipe|développement|recherche|candidature|rejoindre|expérience)(?!\w)',
        re.I,
    )),
    ('sv', re.compile(
        r'(?<!\w)(?:och|att|för|med|på|är|som|har|till|vill|vara|utveckla|tjänst|tjänster|tjänsten|'
        r'söker|vår|våra|vårt|arbete|arbeta|arbetar|erfarenhet|ansökan|ansök|dina|ditt|hos|från|inom|'
        r'genom|eller|inte|även|samt|ska|skulle|kan|kommer|blir|får|gör|göra|kunna|olika|nya|goda|'
        r'flera|tillsammans|kollegor|kunder|företag|verksamhet|avdelning|ansvar|uppgifter|'
        r'arbetsuppgifter|kunskaper|kompetens|utbildning|svenska|sverige|möjlighet|möjligheter|bidra|'
        r'skapa|driva|samarbete|samarbeta|välkommen|anställning|heltid|deltid|tillsvidare|finns|också|'
        r'utan|mellan|efter|mycket|både|krav|meriterande)(?!\w)',
        re.I,
    )),
    ('nl', re.compile(
        r'(?<!\w)(?:wij|voor|met|een|van|het|zijn|onze|jouw|jij|functie|werk|werken|ervaring|'
        r'solliciteer|solliciteren|sollicitatie|vacature|zoeken|binnen|bij|aan|naar|ook|maar|niet|uit|'
        r'hebben|hebt|kunnen|kunt|samen|klanten|collega|organisatie|bedrijf|werkzaamheden|'
        r'verantwoordelijk|ontwikkelen|nieuwe|goede|deze|daarnaast|bieden|vragen|salaris|'
        r'arbeidsvoorwaarden|nederland|nederlands|kennis|samenwerken|ondersteunen|verbeteren|afdeling|'
        r'mogelijkheden|toekomst|waar|hoe|geen|omdat|waarbij|waarin|waarmee)(?!\w)',
        re.I,
    )),
    ('es', re.compile(
        r'(?<!\w)(?:para|con|una|los|las|del|por|que|nuestro|nuestra|equipo|experiencia|puesto|'
        r'empresa|buscamos|requisitos|candidatura)(?!\w)',
        re.I,
    )),
    ('it', re.compile(
        r'(?<!\w)(?:per|con|una|degli|delle|nel|nella|siamo|nostro|nostra|esperienza|ruolo|'
        r'azienda|requisiti|candidatura|lavoro)(?!\w)',
        re.I,
    )),
)
_URL_LANG_QUERY_RE = re.compile(r'[?&](?:l|lang|locale|hl)=(de|en)(?:[-_][a-z]{2})?(?:&|$)', re.I)
_URL_LANG_PATH_RE = re.compile(r'/(de|en)(?:[-_][a-z]{2})?(?:/|$)', re.I)
_DE_TITLE_MARKER_RE = re.compile(r'\(\s*(?:m/w/d|w/m/d|d/m/w|m/w/x|w/m/x|m/w/i)\s*\)', re.I)
_EN_TITLE_MARKER_RE = re.compile(r'\(\s*(?:m/f/d|f/m/d|d/m/f|m/f/x|f/m/x)\s*\)', re.I)
_DE_TITLE_WORDS_RE = re.compile(
    r'(?<!\w)(?:projektleiter|berater|entwickler|kundenberater|quereinsteiger|produktmanager|'
    r'produktmanagement|stellenangebot|ausbildung|werkstudent|praktikum|geschäftsleitung|'
    r'fachinformatiker|sachbearbeiter|mitarbeiter|bildungsreferent|prozessentwickler|prozessmanager)(?!\w)',
    re.I,
)


def _has_exclusive_explicit_language(text: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(text):
        tail_end = min(len(text), match.end() + 40)
        tail_chunk = re.split(r'[.\n;!?]', text[match.end():tail_end], maxsplit=1)[0]
        head_start = max(0, match.start() - 25)
        head_chunk = re.split(r'[.\n;!?]', text[head_start:match.start()])[-1]
        clause = f'{head_chunk}{match.group(0)}{tail_chunk}'
        if not _EXPLICIT_EITHER_LANG_RE.search(clause):
            return True
    return False


def _meaningful_posting_prose(text: str, *, limit: int = _PROSE_SCORE_LIMIT) -> str:
    raw = text or ''
    if '<' in raw and '>' in raw:
        raw = _HTML_BLOCK_TAG_RE.sub('\n', raw)
        raw = _HTML_ANY_TAG_RE.sub(' ', raw)
    prose_lines: list[str] = []
    prose_chars = 0
    for raw_line in raw.splitlines():
        line = ' '.join(raw_line.split()).strip()
        if not line:
            continue
        if prose_chars >= 400 and _FOOTER_STOP_LINE_RE.match(line):
            break
        if _NAV_CHROME_LINE_RE.match(line) or _BARE_URL_LINE_RE.match(line):
            continue
        if len(line.split()) < 4:
            continue
        prose_lines.append(line)
        prose_chars += len(line) + 1
        if prose_chars >= limit:
            break
    if prose_chars >= 200:
        return '\n'.join(prose_lines)[:limit]
    return raw.strip()[:limit]


def _score_language_window(
    sample: str,
    *,
    title: str = '',
    url: str = '',
    include_hints: bool = True,
) -> tuple[int, int, str, int]:
    de_score = len(_DE_WORDS_RE.findall(sample))
    en_score = len(_EN_WORDS_RE.findall(sample))
    foreign_scores = [(code, len(pattern.findall(sample))) for code, pattern in _FOREIGN_WORDS]
    best_foreign_code, best_foreign = max(foreign_scores, key=lambda pair: pair[1])

    if include_hints:
        title_str = title or ''
        if _DE_TITLE_MARKER_RE.search(title_str):
            de_score += 2
        if _EN_TITLE_MARKER_RE.search(title_str):
            en_score += 1
        de_score += len(_DE_TITLE_WORDS_RE.findall(title_str))

        url_str = url or ''
        if url_str and best_foreign < 3:
            match = _URL_LANG_QUERY_RE.search(url_str) or _URL_LANG_PATH_RE.search(url_str)
            if match:
                hint = match.group(1).lower()
                if hint == 'de':
                    de_score += 2
                elif hint == 'en':
                    en_score += 2

    return de_score, en_score, best_foreign_code, best_foreign


def _score_posting_language(
    text: str,
    *,
    title: str = '',
    url: str = '',
) -> tuple[str | None, str | None]:
    combined = f'{title}\n{text}'.strip() if title and text else (text or title or '')
    if _has_exclusive_explicit_language(combined, _EXPLICIT_DE_RE):
        return 'de', None
    if _has_exclusive_explicit_language(combined, _EXPLICIT_EN_RE):
        return 'en', None

    prose = _meaningful_posting_prose(text or '', limit=_PROSE_SCORE_LIMIT)
    scored_text = f'{title}\n{prose}'.strip() if title and prose else (prose or title or '')
    de_score, en_score, best_foreign_code, best_foreign = _score_language_window(
        scored_text, title=title, url=url, include_hints=True,
    )

    best_supported = max(de_score, en_score)
    if best_foreign >= 3 and best_foreign > best_supported:
        return 'other', best_foreign_code

    if best_foreign >= 6 and len(prose) > _LEAD_PROSE_LIMIT:
        lead_text = f'{title}\n{prose[:_LEAD_PROSE_LIMIT]}'.strip() if title else prose[:_LEAD_PROSE_LIMIT]
        lead_de, lead_en, lead_foreign_code, lead_foreign = _score_language_window(
            lead_text, include_hints=False,
        )
        if lead_foreign >= 3 and lead_foreign > max(lead_de, lead_en):
            return 'other', lead_foreign_code

    if de_score >= 2 and de_score >= 2 * max(en_score, best_foreign):
        return 'de', None
    if en_score >= 2 and en_score >= 2 * max(de_score, best_foreign):
        return 'en', None
    if best_foreign == 0:
        if de_score > en_score and en_score == 0 and de_score >= 1:
            return 'de', None
        if en_score > de_score and de_score == 0 and en_score >= 1:
            return 'en', None

    if best_foreign >= 3 and len(prose) > _LEAD_PROSE_LIMIT:
        lead_text = f'{title}\n{prose[:_LEAD_PROSE_LIMIT]}'.strip() if title else prose[:_LEAD_PROSE_LIMIT]
        lead_de, lead_en, lead_foreign_code, lead_foreign = _score_language_window(
            lead_text, include_hints=False,
        )
        if lead_foreign >= 3 and lead_foreign > max(lead_de, lead_en):
            return 'other', lead_foreign_code
    return None, None


def detect_posting_language(posting, *, allow_default: bool = True) -> str | None:
    text = posting or ''
    lang, _detail = _score_posting_language(text)
    if lang in ('de', 'en'):
        return lang
    if lang == 'other':
        return 'en' if allow_default else None
    return 'en' if allow_default else None


def posting_language_with_detail(job: Job) -> tuple[str | None, str | None]:
    raw_meta = job.raw_metadata if isinstance(getattr(job, 'raw_metadata', None), dict) else {}
    url = str(raw_meta.get('apply_url') or getattr(job, 'url', '') or '')
    return _score_posting_language(
        getattr(job, 'description', None) or '',
        title=getattr(job, 'title', None) or '',
        url=url,
    )


def posting_language(job: Job) -> str | None:
    return posting_language_with_detail(job)[0]


def document_language(posting, variants):
    language = detect_posting_language(posting, allow_default=True) or 'en'
    if variants and language not in variants:
        return 'de' if 'de' in variants else 'en'
    return language


def _queue_structured(session, profile, job, language, current):
    if not (profile.cv.variants or {}).get(language, {}).get('document'):
        return False
    if current and not current.get('automatic'):
        return False
    from hiring_scraper.app.application_pipeline import PreparationInput, input_digest

    from hiring_scraper.app import application_documents_v2 as documents
    fields, _ = documents.snapshot_inputs(session, profile.id, job.id, language)
    digest = input_digest(PreparationInput(**fields))
    latest = {kind: documents.latest(session, profile.id, job.id, kind) for kind in documents.KINDS}
    if any(row and row.origin != 'ai' for row in latest.values()):
        return False
    if all(row and row.input_digest == digest and not row.stale_inputs for row in latest.values()):
        return False
    profile_id, job_id = profile.id, job.id
    revisions = {kind: row.revision for kind, row in latest.items() if row}
    session.rollback()
    application_preparation_queue.enqueue_task(
        profile_id, job_id, 'prepare',
        {'job_id': job_id, 'language': language, 'mode': 'full',
         'model': codex_runtime.selected_model() or '',
         'provider': codex_runtime.selected_provider()},
        automatic=True, extra={'base_revisions': revisions, 'top_match': True},
    )
    return True


def prepare_once():
    root = codex_runtime._root()
    codex_runtime._prepare(root)
    fd = os.open(root / 'automatic-preparation.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not codex_runtime.status()['enabled']:
            return False
        quota = codex_runtime.subscription_usage()
        if not quota.get('allowed'):
            return False
        with SessionLocal() as session:
            if application_preparation_queue.active_top_matches(session) >= MAX_ACTIVE_TOP_MATCHES:
                return False

            def status(profile_id, job_id):
                return application_preparation_queue.status(session, profile_id, job_id)

            profiles = session.scalars(select(UserProfile).order_by(UserProfile.id)).all()
            for profile in profiles:
                if not profile.cv or profile_match_index_stale(profile):
                    continue
                rows = canonical_application_states(session, [profile.id])
                rows = sorted((row for row in rows if row.status == 'new'),
                              key=lambda row: (row.match_rank, row.discovered_rank, row.posted_rank, row.id), reverse=True)[:25]
                for row in rows:
                    current = status(profile.id, row.job_id)
                    if current and current.get('kind') not in application_preparation_queue.V2_KINDS:
                        current = None
                    if current and (current['state'] in ('running', 'cancelling', 'cancelled') or
                                    (current['state'] == 'completed' and not current.get('automatic')) or
                                    (current['state'] in ('failed', 'partial') and time.time() - current.get('updated_at', 0) < RETRY_SECONDS)):
                        continue
                    job = session.get(Job, row.job_id)
                    if not job:
                        continue
                    language = posting_language(job)
                    if language not in ('de', 'en'):
                        continue
                    try:
                        if _queue_structured(session, profile, job, language, current):
                            return True
                    except (*http_exception_types(), application_preparation_queue.TaskError) as error:
                        LOG.info('Automatic preparation skipped profile=%s job=%s (%s)',
                                 profile.id, row.job_id, type(error).__name__)
        return False
    finally:
        os.close(fd)
