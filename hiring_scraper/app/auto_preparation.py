from __future__ import annotations

import fcntl
import logging
import os
import re
import time

from fastapi import HTTPException
from sqlalchemy import select

from hiring_scraper.app import (
    application_documents_v2 as documents,
    application_preparation_queue, codex_runtime,
)
from hiring_scraper.app.applications import canonical_application_states
from hiring_scraper.app.database import SessionLocal
from hiring_scraper.app.job_search import profile_match_index_stale
from hiring_scraper.app.models import Job, UserProfile

LOG = logging.getLogger(__name__)
RETRY_SECONDS = 3600


_EXPLICIT_DE_RE = re.compile(
    r'(?:apply|application|cv|resume|cover letter)[^.\n]{0,90}\bin (?:german|deutsch)\b'
    r'|bewerbung[^.\n]{0,90}auf deutsch',
    re.I,
)
_EXPLICIT_EN_RE = re.compile(
    r'(?:apply|application|cv|resume|cover letter)[^.\n]{0,90}\bin english\b'
    r'|bewerbung[^.\n]{0,90}auf englisch',
    re.I,
)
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
        r'(?<!\w)(?:och|att|för|med|på|är|som|har|till|vill|vara|utveckla|tjänst|söker|vår|våra|'
        r'arbete|erfarenhet|ansökan|tjänster)(?!\w)',
        re.I,
    )),
    ('nl', re.compile(
        r'(?<!\w)(?:wij|voor|met|een|van|het|zijn|onze|jouw|functie|werk|ervaring|solliciteer|'
        r'vacature|zoeken|binnen)(?!\w)',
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


def _score_posting_language(
    text: str,
    *,
    title: str = '',
    url: str = '',
) -> tuple[str | None, str | None]:
    combined = f'{title}\n{text}'.strip() if title and text else (text or title or '')
    if _EXPLICIT_DE_RE.search(combined):
        return 'de', None
    if _EXPLICIT_EN_RE.search(combined):
        return 'en', None

    de_score = len(_DE_WORDS_RE.findall(combined))
    en_score = len(_EN_WORDS_RE.findall(combined))

    title_str = title or ''
    if _DE_TITLE_MARKER_RE.search(title_str):
        de_score += 2
    if _EN_TITLE_MARKER_RE.search(title_str):
        en_score += 1
    de_score += len(_DE_TITLE_WORDS_RE.findall(title_str))

    url_str = url or ''
    if url_str:
        match = _URL_LANG_QUERY_RE.search(url_str) or _URL_LANG_PATH_RE.search(url_str)
        if match:
            hint = match.group(1).lower()
            if hint == 'de':
                de_score += 2
            elif hint == 'en':
                en_score += 2

    foreign_scores = [(code, len(pattern.findall(combined))) for code, pattern in _FOREIGN_WORDS]
    best_foreign_code, best_foreign = max(foreign_scores, key=lambda pair: pair[1])
    best_supported = max(de_score, en_score)
    if best_foreign >= 3 and best_foreign > best_supported and best_foreign >= 1.5 * max(best_supported, 1):
        return 'other', best_foreign_code

    if de_score >= 2 and de_score >= 2 * en_score:
        return 'de', None
    if en_score >= 2 and en_score >= 2 * de_score:
        return 'en', None
    if de_score > en_score and en_score == 0 and de_score >= 1:
        return 'de', None
    if en_score > de_score and de_score == 0 and en_score >= 1:
        return 'en', None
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
        automatic=True, extra={'base_revisions': revisions},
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
            if application_preparation_queue.has_active(session):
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
                    except (HTTPException, application_preparation_queue.TaskError) as error:
                        LOG.info('Automatic preparation skipped profile=%s job=%s (%s)',
                                 profile.id, row.job_id, type(error).__name__)
        return False
    finally:
        os.close(fd)
