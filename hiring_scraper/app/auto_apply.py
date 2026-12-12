"""Auto-apply core: settings, sheet import, eligibility, documents, email sending and reminders.

Hard rules (see docs/auto-apply.md):

* Never send the same application twice. A per-job send receipt and ``send_attempted`` are
  committed under the authorise advisory lock before SMTP ``DATA``; an error once ``DATA`` has
  started marks the row ``uncertain`` for the applicant to resolve. Receipts have no profile key and
  cleanup keeps receipted jobs, so they survive profile deletion and pruning.
* Never apply where the applicant is already active (Journey, sheet, active company block), and
  never auto-apply at or above ``manual_score``.
* Nothing reaches an employer unless ``enabled``, ``mode = 'live'`` and ``RADIUS_AUTO_APPLY_LIVE=1``.
* Website automation needs a separate opt-in. Email and website attempts share a daily cap of 25.
* Sheet notes are dropped by the parser and never stored, logged or returned.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import re
import smtplib
import socket
import ssl
import threading
from typing import Any, NamedTuple
from urllib.parse import urlsplit
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, func, not_, or_, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from hiring_scraper.app import (
    application_documents_v2 as documents,
    application_pdf,
    application_preparation_queue,
    apply_session,
    auto_preparation,
    codex_runtime,
)
from hiring_scraper.app.application_deduplication import index_vacancy_identities
from hiring_scraper.app.applications import canonical_application_states_for_jobs
from hiring_scraper.app.board_scope import canonical_vacancy_url, expiry, vacancy_keys
from hiring_scraper.app.database import SessionLocal, dialect_insert
from hiring_scraper.app.job_search import profile_match_index_stale
from hiring_scraper.app.match_compute import current_score_version
from hiring_scraper.documents import editorial
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationDocumentRender,
    ApplicationEmail,
    ApplicationMomentumEvent,
    AutoApplication,
    AutoApplyNotification,
    AutoApplyNotifiedJob,
    AutoApplySendReceipt,
    AutoApplySettings,
    DiscoveryRun,
    ProfileAttachment,
    ExternalApplication,
    Job,
    JobApplication,
    JobFeed,
    JobFilter,
    JobVacancyGroup,
    JobVacancyIdentity,
    MatchDirtyJob,
    ProfileJobMatch,
    ScanRun,
    UserProfile,
    hold_profiles,
    utcnow,
)
from hiring_scraper.auto_apply_sheet import (
    SheetRow,
    company_keys,
    fetch_sheet_csv,
    is_linkedin_url,
    normalize_title,
    normalize_url,
    parse_sheet_csv,
    public_suffix_list,
    registrable_domain,
    resolve_company_name,
    sheet_csv_url,
)

LOG = logging.getLogger(__name__)

LOCK_NAMESPACE = 85793011
AUTHORISE_LOCK_KEY = 12  # also taken by Journey writes (journey.set_job_application)
SHEET_LOCK_KEY = 13

SENDING_LEASE = timedelta(minutes=45)
SHEET_STALE_MIN_AGE = timedelta(hours=6)
SMTP_TIMEOUT_SECONDS = 30
RETRY_BACKOFF = (timedelta(minutes=10), timedelta(hours=1), timedelta(hours=6))
MAX_ATTEMPTS = 3
FORM_READY = 'form_ready'
USER_SKIPPED = 'skipped_by_user'
NOTIFY_BATCH_LIMIT = 20
DIGEST_LEDGER_LIMIT = 100
DIGEST_HIGH_MATCH_LIMIT = 25
DEFAULT_DIGEST_INTERVAL_HOURS = 12
DIGEST_FAILURE_BACKOFF = timedelta(minutes=15)
DIGEST_REPORTABLE_STATES = ('sent', 'failed', 'uncertain', 'needs_manual', 'awaiting_approval')
MAX_NOTIFY_ATTEMPTS = 5
NOTIFY_RETRY_BACKOFF = (timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4))
NOTIFY_LEASE = timedelta(minutes=15)
MAX_LOG_ENTRIES = 60
PLAN_BATCH_LIMIT = 25
MAX_IN_FLIGHT = 5
CIRCUIT_BREAKER_THRESHOLD = 3
COMPANY_COOLDOWN_DAYS = 15
COMPANY_COOLDOWN = timedelta(days=COMPANY_COOLDOWN_DAYS)

ACTIVE_ENGAGEMENT_RADIUS_STATUSES = ('open', 'in_gots_hand', 'interview', 'accepted')
APPLIED_COOLDOWN_RADIUS_STATUSES = ('waiting_for_reply', 'automated_application', 'rejected')
ACTIVE_RADIUS_STATUSES = (*ACTIVE_ENGAGEMENT_RADIUS_STATUSES, 'waiting_for_reply', 'automated_application')
ACTIVE_ENGAGEMENT_SHEET_STATUSES = ('planned', 'interview', 'accepted')
ACTIVE_SHEET_STATUSES = (*ACTIVE_ENGAGEMENT_SHEET_STATUSES, 'applied')
IN_FLIGHT_STATES = ('queued', 'preparing', 'awaiting_approval', 'ready', 'sending')
ALL_LEDGER_STATES = ('queued', 'preparing', 'awaiting_approval', 'ready', 'sending', 'sent',
                     'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain')
TERMINAL_STAGES = frozenset({'rejected', 'closed', 'not_interested'})
# Blocks that clear by themselves: the row waits instead of being skipped.
TRANSIENT_REASONS = frozenset({
    'daily_limit_reached', 'sheet_stale', 'smtp_not_configured', 'profile_match_stale', 'job_match_dirty',
    'company_active_radius', 'company_active_sheet', 'company_active_ledger', 'company_cooldown',
    'circuit_breaker_paused',
})
SMTP_ERROR_CATEGORIES = frozenset({
    'auth_failed', 'connect_failed', 'recipient_refused', 'sender_refused', 'data_error', 'timeout', 'other',
})


def acquire_authorise_lock(session: Session) -> None:
    """The advisory lock serialising send authorisation, Journey writes, sheet publish and the inbox."""
    session.execute(text('SELECT pg_advisory_xact_lock(:ns, :key)'), {'ns': LOCK_NAMESPACE, 'key': AUTHORISE_LOCK_KEY})


# --- Environment: live gate, SMTP and the applicant's own addresses ------------------

def live_mode_allowed() -> bool:
    return (os.environ.get('RADIUS_AUTO_APPLY_LIVE') or '').strip() == '1'


def effective_mode(mode: str | None) -> str:
    return 'live' if mode == 'live' and live_mode_allowed() else 'dry_run'


_ATEXT = r"A-Z0-9!#$%&'*+/=?^_`{|}~-"
_ATEXT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!#$%&'*+-/=?^_`{|}~")
_LOCAL_RE = re.compile(rf'[{_ATEXT}]+(?:\.[{_ATEXT}]+)*', re.I)
_LABEL_RE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')
_IGNORED_EMAIL_DOMAINS = frozenset({'example.com', 'example.org', 'example.net', 'example.invalid', 'test.invalid'})
_IGNORED_LOCAL_PREFIXES = (
    'noreply', 'no-reply', 'donotreply', 'do-not-reply', 'datenschutz', 'privacy', 'impressum', 'legal',
    'dpo', 'gdpr', 'dsgvo', 'abuse', 'postmaster', 'webmaster',
)


def clean_address(value: Any) -> str | None:
    """A syntactically valid ``local@domain`` address (RFC 5322 atext local part), else None."""
    if not isinstance(value, str):
        return None
    address = value.strip()
    if (not address or len(address) > 254 or not address.isascii() or address.count('@') != 1
            or any(ch.isspace() or ch in '<>' for ch in address)):
        return None
    local, domain = address.split('@')
    labels = domain.split('.')
    if len(local) > 64 or not _LOCAL_RE.fullmatch(local) or len(labels) < 2:
        return None
    if not all(_LABEL_RE.fullmatch(label) for label in labels) or not labels[-1].isalpha():
        return None
    return address


def _employer_address(value: Any) -> str | None:
    """An address a job may name for applications (no placeholder, privacy or no-reply mailboxes)."""
    address = clean_address(value)
    if address is None:
        return None
    local, domain = address.rsplit('@', 1)
    if domain.casefold() in _IGNORED_EMAIL_DOMAINS or not registrable_domain(domain):
        return None
    if local.casefold().startswith(_IGNORED_LOCAL_PREFIXES):
        return None
    return address


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str | None
    password: str | None
    from_address: str


def _read_secret(direct_key: str, file_key: str) -> str | None:
    if os.environ.get(direct_key):
        return os.environ[direct_key]
    path = (os.environ.get(file_key) or '').strip()
    if not path:
        return None
    try:
        return Path(path).read_text(encoding='utf-8').rstrip('\r\n') or None
    except OSError:
        return None


def smtp_config() -> SmtpConfig | None:
    """SMTP settings from the environment only (never stored, logged or returned)."""
    host = (os.environ.get('RADIUS_APPLY_SMTP_HOST') or '').strip()
    from_address = clean_address(os.environ.get('RADIUS_APPLY_FROM'))
    if not host or not from_address:
        return None
    try:
        port = int((os.environ.get('RADIUS_APPLY_SMTP_PORT') or '587').strip())
    except ValueError:
        port = 587
    user = (os.environ.get('RADIUS_APPLY_SMTP_USER') or '').strip() or None
    password = _read_secret('RADIUS_APPLY_SMTP_PASSWORD', 'RADIUS_APPLY_SMTP_PASSWORD_FILE')
    if user and not password:
        return None
    return SmtpConfig(host, port if 1 <= port <= 65535 else 587, user, password, from_address)


def smtp_status() -> dict[str, Any]:
    return {'configured': smtp_config() is not None}


def sent_copy_status() -> dict[str, Any]:
    """API-safe status for copying sent application emails to the IMAP Sent folder."""
    from hiring_scraper.auto_apply_inbox import sent_imap_config

    cfg = sent_imap_config()
    return {
        'configured': cfg is not None,
        'folder': cfg.folder if cfg is not None and cfg.folder else None,
    }


def own_addresses(session: Session | None = None) -> frozenset[str]:
    """The applicant's own addresses (casefolded): RADIUS_APPLY_FROM, the aliases and the profile email."""
    found = {(os.environ.get('RADIUS_APPLY_FROM') or '').strip().casefold()}
    found.update(alias.strip().casefold() for alias in (os.environ.get('RADIUS_APPLY_ADDRESS_ALIASES') or '').split(','))
    if session is not None:
        for preferences in session.scalars(select(UserProfile.preferences)):
            details = (preferences or {}).get('application_details') or {}
            email = details.get('email') if isinstance(details, dict) else None
            if isinstance(email, str):
                found.add(email.strip().casefold())
    found.discard('')
    return frozenset(found)


def notify_to_address(session: Session | None = None, *, log: bool = False) -> str | None:
    """``RADIUS_AUTO_APPLY_NOTIFY_TO`` when it is valid and one of the applicant's own addresses."""
    raw = os.environ.get('RADIUS_AUTO_APPLY_NOTIFY_TO')
    if not raw or not raw.strip():
        return None
    address = clean_address(raw)
    if address is None:
        if log:
            LOG.warning('notify_to_invalid')
        return None
    if address.casefold() not in own_addresses(session):
        if log:
            LOG.warning('notify_to_not_owned')
        return None
    return address


def notify_status(session: Session) -> dict[str, Any]:
    """API-safe digest status: booleans and timestamp only, never an address."""
    raw = (os.environ.get('RADIUS_AUTO_APPLY_NOTIFY_TO') or '').strip()
    owned = notify_to_address(session) is not None
    settings = session.get(AutoApplySettings, 1)
    last_sent = settings.digest_last_sent_at.isoformat() if settings and settings.digest_last_sent_at else None
    return {
        'configured': owned and smtp_config() is not None,
        'recipient_configured': bool(raw),
        'recipient_owned': owned,
        'last_sent_at': last_sent,
    }


# --- Settings -----------------------------------------------------------------------

def get_or_create_settings(session: Session, *, for_update: bool = False) -> AutoApplySettings:
    stmt = select(AutoApplySettings).where(AutoApplySettings.id == 1)
    if for_update:
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        session.execute(dialect_insert(session)(AutoApplySettings).values(id=1, updated_at=utcnow())
                        .on_conflict_do_nothing())
        row = session.scalar(stmt)
    return row


def settings_json(row: AutoApplySettings | None) -> dict[str, Any]:
    row = row or AutoApplySettings(enabled=False, mode='dry_run', min_score=60, manual_score=85, daily_limit=25,
                                   form_automation=False, require_approval=False,
                                   digest_interval_hours=DEFAULT_DIGEST_INTERVAL_HOURS,
                                   channels=['email', 'form'], sheet_interval_minutes=30, inbox_enabled=False)
    return {
        'enabled': bool(row.enabled),
        'mode': row.mode,
        'min_score': int(row.min_score),
        'manual_score': int(row.manual_score),
        'daily_limit': int(row.daily_limit),
        'form_automation': bool(row.form_automation),
        'require_approval': bool(getattr(row, 'require_approval', False)),
        'paused_at': row.paused_at.isoformat() if getattr(row, 'paused_at', None) else None,
        'pause_reason': getattr(row, 'pause_reason', None),
        'digest_interval_hours': int(row.digest_interval_hours or DEFAULT_DIGEST_INTERVAL_HOURS),
        'channels': list(row.channels or []),
        'sheet_url': row.sheet_url,
        'sheet_interval_minutes': int(row.sheet_interval_minutes),
        'inbox_enabled': bool(row.inbox_enabled),
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def circuit_breaker_status_json(row: AutoApplySettings | None) -> dict[str, Any]:
    paused_at = getattr(row, 'paused_at', None) if row is not None else None
    pause_reason = getattr(row, 'pause_reason', None) if row is not None else None
    return {
        'paused': paused_at is not None,
        'paused_at': paused_at.isoformat() if paused_at else None,
        'reason': pause_reason,
        'threshold': CIRCUIT_BREAKER_THRESHOLD,
    }


def evaluate_circuit_breaker(session: Session) -> str | None:
    """Pause future live sends after consecutive bounces or uncertain outcomes; caller holds authorise lock."""
    settings = get_or_create_settings(session, for_update=True)
    if settings.paused_at is not None:
        return settings.pause_reason
    since = settings.pause_resumed_at
    filters = [
        AutoApplication.mode == 'live',
        AutoApplication.send_attempted.is_(True),
        or_(
            AutoApplication.state.in_(('sent', 'uncertain')),
            and_(AutoApplication.state == 'needs_manual', AutoApplication.reason == 'bounced'),
        ),
    ]
    if since is not None:
        filters.append(AutoApplication.updated_at > since)
    recent = session.scalars(
        select(AutoApplication)
        .where(*filters)
        .order_by(AutoApplication.updated_at.desc(), AutoApplication.id.desc())
        .limit(CIRCUIT_BREAKER_THRESHOLD)
    ).all()
    if len(recent) < CIRCUIT_BREAKER_THRESHOLD:
        return None
    reason = None
    if all(item.state == 'needs_manual' and item.reason == 'bounced' for item in recent):
        reason = (f'Paused after {CIRCUIT_BREAKER_THRESHOLD} consecutive bounced emails. '
                  f'Inspect mailbox settings and resume when ready.')
    elif all(item.state == 'uncertain' for item in recent):
        reason = (f'Paused after {CIRCUIT_BREAKER_THRESHOLD} consecutive uncertain submissions. '
                  f'Resolve pending outcomes and resume when ready.')
    if reason is not None:
        now = utcnow()
        settings.paused_at, settings.pause_reason, settings.updated_at = now, reason, now
        LOG.warning('Auto-apply circuit breaker tripped: %s', reason)
    return reason


def resume_auto_apply(session: Session) -> AutoApplySettings:
    """Clear an active circuit-breaker pause and reset the streak window."""
    acquire_authorise_lock(session)
    settings = get_or_create_settings(session, for_update=True)
    now = utcnow()
    settings.paused_at = None
    settings.pause_reason = None
    settings.pause_resumed_at = now
    settings.updated_at = now
    return settings


def sheet_status_json(row: AutoApplySettings | None) -> dict[str, Any]:
    if row is None:
        return {'configured': False, 'last_import_at': None, 'last_attempt_at': None, 'last_error': None,
                'row_count': 0}
    return {
        'configured': bool(row.sheet_url),
        'last_import_at': row.sheet_last_import_at.isoformat() if row.sheet_last_import_at else None,
        'last_attempt_at': row.sheet_last_attempt_at.isoformat() if row.sheet_last_attempt_at else None,
        'last_error': row.sheet_last_error,
        'row_count': int(row.sheet_row_count or 0),
    }


def sheet_is_stale(settings: AutoApplySettings, now: datetime | None = None) -> bool:
    """With a sheet configured: never imported, last attempt failed, or older than max(2x interval, 6 h)."""
    if not settings.sheet_url:
        return False
    imported = settings.sheet_last_import_at
    if imported is None or settings.sheet_imported_url != settings.sheet_url or settings.sheet_last_error:
        return True
    if settings.sheet_last_attempt_at is not None and settings.sheet_last_attempt_at > imported:
        return True
    max_age = max(timedelta(minutes=2 * int(settings.sheet_interval_minutes or 30)), SHEET_STALE_MIN_AGE)
    return (now or utcnow()) - imported > max_age


def live_sends_today(session: Session, profile_id: int, *, ignore_ledger_id: int | None = None) -> int:
    """Live email and website attempts since UTC midnight, including uncertain sends."""
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = select(func.count()).select_from(AutoApplication).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.mode == 'live',
        AutoApplication.send_attempted.is_(True),
        func.coalesce(AutoApplication.sent_at, AutoApplication.sending_started_at) >= day_start,
    )
    if ignore_ledger_id is not None:
        stmt = stmt.where(AutoApplication.id != ignore_ledger_id)
    return int(session.scalar(stmt) or 0)


def ledger_counts(session: Session, profile_id: int | None, settings: AutoApplySettings | None) -> dict[str, int]:
    counts = dict.fromkeys(ALL_LEDGER_STATES, 0)
    if profile_id is not None:
        for state, count in session.execute(
            select(AutoApplication.state, func.count())
            .where(AutoApplication.profile_id == profile_id)
            .group_by(AutoApplication.state)
        ).all():
            counts[state] = int(count)
    counts['sent_today'] = live_sends_today(session, profile_id) if profile_id is not None else 0
    counts['daily_limit'] = min(int(settings.daily_limit), 25) if settings is not None else 25
    return counts


def append_log(row: AutoApplication, kind: str, message: str) -> None:
    row.log = [*(row.log or []), {'at': utcnow().isoformat(), 'kind': kind, 'text': str(message)[:500]}][-MAX_LOG_ENTRIES:]


# --- Channel and company -----------------------------------------------------------

def job_company_name(job: Job) -> str | None:
    feed_company = job.feed.company if job.feed is not None else None
    return resolve_company_name(
        job.employer_company.name if job.employer_company is not None else None,
        feed_company.name if feed_company is not None else None,
        feed_company.category if feed_company is not None else None,
        (job.raw_metadata or {}).get('company_name'))


def job_company_keys(job: Job) -> list[str]:
    return company_keys(job_company_name(job))


_EMAIL_RE = re.compile(rf'[{_ATEXT}]+(?:\.[{_ATEXT}]+)*@[A-Z0-9-]+(?:\.[A-Z0-9-]+)*\.[A-Z]{{2,}}', re.I)
_INTENT_RE = re.compile(
    r'\bbewerbung(?:en|sunterlagen)?\b[^.\n!?]{0,100}\b(?:an|per\s+e-?mail(?:\s+an)?|senden\s+sie|schicken\s+sie|richten\s+sie)\b'
    r'|\b(?:senden|schicken|richten)\s+sie\b[^.\n!?]{0,80}\b(?:bewerbung(?:en|sunterlagen)?|lebenslauf|unterlagen)\b[^.\n!?]{0,60}\b(?:an|per\s+e-?mail)\b'
    r'|\bbewerben\s+sie\s+sich\b[^.\n!?]{0,60}\b(?:per\s+e-?mail|an|unter)\b'
    r'|\b(?:per|via|über|ueber)\s+e-?mail\b[^.\n!?]{0,60}\b(?:bewerben|bewerbung(?:en|sunterlagen)?)\b'
    r'|\bsend\s+(?:us\s+)?your\s+(?:application|cv|resume|cover\s+letter)\b[^.\n!?]{0,40}\bto\b'
    r'|\b(?:email|e-mail|submit)\s+(?:your\s+)?(?:application|cv|resume)\b[^.\n!?]{0,40}\bto\b'
    r'|\bapply\s+(?:by|via)\s+e-?mail\b'
    r'|\bapplications?\s+(?:to|via\s+e-?mail|by\s+e-?mail)\b',
    re.I,
)
_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don'?t|never|please\s+do\s+not)\s+(?:send|e-?mail|submit|forward|direct|mail)\b"
    r'|\b(?:not|no)\s+(?:to\s+)?(?:send|e-?mail|submit)\s+(?:your\s+)?(?:applications?|cvs?|resumes?)\b'
    r"|\bapplications?\s+(?:sent|submitted|e-?mailed)\s+to\b[^.;!?\n]{0,80}\b(?:will\s+not|won'?t|cannot|can'?t)\b"
    r'|\bnicht\b[^.;!?\n]{0,80}\b(?:senden|schicken|richten|bewerben|zusenden|einreichen)\b'
    r'|\b(?:senden|schicken|richten)\s+sie\b[^.;!?\n]{0,80}\bnicht\b'
    r'|\bkeine\s+(?:bewerbung(?:en|sunterlagen)?|unterlagen|e-?mail-?bewerbung(?:en)?)\b'
    r'|\bno\s+(?:env(?:í|i)es|env(?:í|i)e|env(?:í|i)en|mandes|mande|manden|enviar|remitas|remita)\b'
    r'|\bno\s+se\s+aceptan\s+(?:candidaturas|solicitudes|curr(?:í|i)culums?)\b'
    r'|\b(?:are|is|will\s+be)\s+not\s+(?:accepted|considered|read|processed|reviewed)\b'
    r'|\bwerden\s+nicht\s+(?:ber(?:ü|ue)cksichtigt|bearbeitet|angenommen|gelesen)\b'
    r'|\bno\s+(?:ser(?:á|a)n|son|se)\s+(?:considerad[oa]s?|aceptad[oa]s?|le(?:í|i)d[oa]s|procesad[oa]s)\b',
    re.I,
)
_CONTACT_SPLIT_RE = re.compile(r'\b(?:fragen|r(?:ü|ue)ckfragen|ansprechpartner(?:in)?|kontakt|questions?|contact)\b', re.I)
# Dots in addresses, URLs, host names and numbers never end a clause.
_CLAUSE_MASK_RE = re.compile(
    _EMAIL_RE.pattern + r'|\bhttps?://\S+|\bwww\.\S+|\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b|\d[.,]\d', re.I,
)


def _address_ambiguous(description: str, start: int, end: int, address: str) -> bool:
    """An address glued to surrounding text, or without a known registrable domain, is never guessed.

    ``jobs@acme.de.Send your CV`` matches as ``jobs@acme.de.Send``: an unknown or title-case top-level
    label after lower-case labels means the next sentence was glued on.
    """
    before = description[start - 1] if start > 0 else ''
    after = description[end:end + 2]
    domain = address.rsplit('@', 1)[1]
    labels = domain.split('.')
    glued = labels[-1][:1].isupper() and labels[-1][1:].islower() and any(label.islower() for label in labels[:-1])
    return bool(
        (before and (before in '.@' or before in _ATEXT_CHARS or before.isalpha()))
        or after[:1].isalpha() or (after[:1] == '.' and after[1:2].isalpha())
        or glued or not registrable_domain(domain)
        or public_suffix_list().publicsuffix(domain.lower(), accept_unknown=False) is None
    )


def _clause(description: str, start: int, end: int) -> str:
    """The clause around ``description[start:end]``: same line, between sentence punctuation or contact words."""
    line_start = description.rfind('\n', 0, start) + 1
    line_end = description.find('\n', end)
    line = description[line_start:line_end if line_end != -1 else len(description)]
    rel_start, rel_end = start - line_start, end - line_start
    masked = list(line)
    for match in _CLAUSE_MASK_RE.finditer(line):
        for index in range(match.start(), match.end()):
            if masked[index] in '.;!?':
                masked[index] = '_'
    masked_line = ''.join(masked)
    clause_start = max([m.end() for m in re.finditer(r'[.;!?]+\s*', masked_line[:rel_start])]
                       + [m.start() for m in _CONTACT_SPLIT_RE.finditer(masked_line[:rel_start])] + [0])
    clause_end = len(line)
    if (punct := re.search(r'[.;!?]', masked_line[rel_end:])) is not None:
        clause_end = rel_end + punct.end()
    if (contact := _CONTACT_SPLIT_RE.search(masked_line[rel_end:])) is not None:
        clause_end = min(clause_end, rel_end + contact.start())
    return line[clause_start:clause_end].strip()


def _clause_allows(clause: str) -> bool:
    masked = _EMAIL_RE.sub('ADDRESS', clause)
    return bool(_INTENT_RE.search(masked)) and not _NEGATION_RE.search(masked)


def application_emails(job: Job) -> list[str]:
    """Addresses the posting asks applications to be sent to (intent wording in the same, non-negated clause).

    Any ambiguous address in the description means no email channel at all.
    """
    description = job.description or ''
    found = [(m.start(), m.end(), m.group(0)) for m in _EMAIL_RE.finditer(description)]
    if any(_address_ambiguous(description, start, end, address) for start, end, address in found):
        return []
    accepted: dict[str, str] = {}
    for start, end, address in found:
        candidate = _employer_address(address)
        if candidate and _clause_allows(_clause(description, start, end)):
            accepted.setdefault(candidate.casefold(), candidate)
    meta_email = _employer_address((job.raw_metadata or {}).get('application_email'))
    if meta_email and meta_email.casefold() not in accepted:
        # Metadata counts only with the same evidence in the description.
        return list(accepted.values()) if accepted else []
    return list(accepted.values())


_RECRUITING_EMAIL_LOCAL_RE = re.compile(
    r'^(?:bewerb\w*|karriere|careers?|jobs?|recruit\w*|talent\w*|hr|human\.?resources|personal\w*|people|hiring|application\w*)$',
    re.I,
)
_EMAIL_FORBIDDEN_RE = re.compile(
    r'\b(?:keine\s+(?:bewerbung(?:en|sunterlagen)?|unterlagen|e-?mail-?bewerbung(?:en)?)\s*(?:per|via|über|ueber)?\s*e-?mail'
    r'|bewerbung(?:en|sunterlagen)?\s+per\s+e-?mail[^.;!\n]{0,60}\b(?:nicht|ausgeschlossen|unzulässig|abgelehnt)'
    r'|(?:do\s+not|don\'?t|never|please\s+do\s+not)\s+(?:send|e-?mail|submit)[^.;!\n]{0,60}\b(?:application|cv|resume|by\s+e-?mail|via\s+e-?mail)'
    r'|(?:no|not)\s+(?:applications?|cvs?|resumes?)\s+(?:accepted\s+)?(?:by|via)\s+e-?mail'
    r'|applications?\s+(?:sent|submitted)\s+(?:by|via)\s+e-?mail[^.;!\n]{0,60}\b(?:not\s+(?:accepted|considered|processed)|will\s+not))\b',
    re.I,
)


def _extract_fallback_email_candidates(texts: list[str], own: frozenset[str]) -> str | None:
    accepted: dict[str, str] = {}
    for raw in texts:
        text = str(raw or '')
        if not text:
            continue
        for match in _EMAIL_RE.finditer(text):
            start, end, address = match.start(), match.end(), match.group(0)
            if _address_ambiguous(text, start, end, address):
                continue
            candidate = _employer_address(address)
            if not candidate or candidate.casefold() in own:
                continue
            clause = _clause(text, start, end)
            if _NEGATION_RE.search(_EMAIL_RE.sub('ADDRESS', clause)):
                continue
            accepted.setdefault(candidate.casefold(), candidate)
    values = list(accepted.values())
    if len(values) == 1:
        return values[0]
    if len(values) > 1:
        recruiting = [addr for addr in values if _RECRUITING_EMAIL_LOCAL_RE.match(addr.split('@', 1)[0])]
        if len(recruiting) == 1:
            return recruiting[0]
    return None


def fallback_application_email(
    job: Job,
    *,
    browser_texts: list[str] | tuple[str, ...] = (),
    own: frozenset[str] = frozenset(),
) -> str | None:
    """Resolve an unambiguous employer email to fall back to when a web form did not complete."""
    explicit = [addr for addr in application_emails(job) if addr.casefold() not in own]
    if len(explicit) == 1:
        return explicit[0]
    description = job.description or ''
    if _EMAIL_FORBIDDEN_RE.search(description):
        return None
    meta_email = _employer_address((job.raw_metadata or {}).get('application_email'))
    if meta_email and meta_email.casefold() not in own:
        return meta_email
    if browser_texts:
        found_browser = _extract_fallback_email_candidates(list(browser_texts), own)
        if found_browser is not None:
            return found_browser
    return _extract_fallback_email_candidates([description], own)


def _target_matches_row(row: AutoApplication, check: Eligibility, settings: AutoApplySettings) -> bool:
    if (check.channel, check.target) == (row.channel, row.target):
        return True
    meta = row.documents if isinstance(row.documents, dict) else {}
    fallback = meta.get('email_fallback') if isinstance(meta.get('email_fallback'), dict) else None
    return bool(
        fallback is not None
        and row.channel == 'email'
        and 'email' in (settings.channels or ())
        and fallback.get('target') == row.target
        and check.channel == 'form'
        and fallback.get('from_target') == check.target
    )


class ChannelResolution(NamedTuple):
    channel: str | None
    target: str | None
    reason: str | None = None


def resolve_channel(job: Job, settings: AutoApplySettings, smtp_configured: bool) -> ChannelResolution:
    """One resolver for planning, preparing and the send re-checks."""
    allowed = set(settings.channels or ())
    apply_url = (job.raw_metadata or {}).get('apply_url') or job.url
    if is_linkedin_url(job.url) or is_linkedin_url(apply_url):
        return ChannelResolution(None, None, 'linkedin_excluded')
    emails = application_emails(job)
    single_email = 'email' in allowed and len(emails) == 1
    if single_email and smtp_configured:
        return ChannelResolution('email', emails[0])
    if 'form' in allowed and isinstance(apply_url, str) and apply_session.public_url(apply_url):
        if len(emails) > 1 and not (job.raw_metadata or {}).get('apply_url'):
            return ChannelResolution(None, None, 'ambiguous_channel')
        return ChannelResolution('form', apply_url)
    if single_email:
        return ChannelResolution(None, None, 'smtp_not_configured')
    return ChannelResolution(None, None, 'ambiguous_channel')


def vacancy_scope(session: Session, job: Job) -> tuple[str, set[int], set[str]]:
    """(canonical vacancy key, job ids of the vacancy group, every vacancy key the group may be stored under)."""
    group_ids: set[int] = set()
    group_id = job.vacancy_group_id or session.scalar(
        select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job.id))
    if group_id is not None:
        group_ids.add(int(group_id))
    hashes = sorted({
        hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        for key in vacancy_keys(job) if key[0] != 'retained-vacancy'
    })
    if hashes:
        group_ids.update(session.scalars(
            select(JobVacancyIdentity.vacancy_group_id).where(JobVacancyIdentity.key_hash.in_(hashes))).all())
    job_ids = {int(job.id)}
    if group_ids:
        job_ids.update(session.scalars(
            select(JobVacancyGroup.job_id).where(JobVacancyGroup.vacancy_group_id.in_(sorted(group_ids)))).all())
    canonical = f'vg:{min(group_ids)}' if group_ids else f'job:{job.id}'
    keys = {canonical, *(f'vg:{gid}' for gid in group_ids), *(f'job:{jid}' for jid in job_ids)}
    return canonical, job_ids, keys


def _group_job_ids(session: Session, job_id: int) -> set[int]:
    job = session.get(Job, job_id)
    if job is not None:
        return vacancy_scope(session, job)[1]
    group_id = session.scalar(select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job_id))
    if group_id is None:
        return {int(job_id)}
    return {int(job_id), *session.scalars(
        select(JobVacancyGroup.job_id).where(JobVacancyGroup.vacancy_group_id == group_id)).all()}


# --- Eligibility (one function for planning, preparing and both send re-checks) ----------

@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    reason: str | None
    channel: str | None = None
    target: str | None = None
    vacancy_key: str | None = None
    company_keys: tuple[str, ...] = ()
    score: int | None = None


@dataclass(frozen=True)
class _CompanyBlock:
    reason: str
    source: str
    same_job: bool = False
    recent_job_id: int | None = None
    recent_job_title: str | None = None
    applied_at: datetime | date | None = None
    allow_after: datetime | date | None = None


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _within_company_cooldown_dt(applied_at: datetime | None, now: datetime) -> bool:
    if applied_at is None:
        return False
    return _as_utc(now) - _as_utc(applied_at) < COMPANY_COOLDOWN


def _within_company_cooldown_date(applied_date: date | None, now: datetime) -> bool:
    if applied_date is None:
        return False
    return (_as_utc(now).date() - applied_date) < COMPANY_COOLDOWN


def _same_company(other_job: Job | None, c_keys: set[str], employer_company_id: int | None) -> bool:
    if other_job is None:
        return False
    if c_keys and c_keys.intersection(job_company_keys(other_job)):
        return True
    return employer_company_id is not None and other_job.employer_company_id == employer_company_id


def _block_allow_after_key(block: _CompanyBlock) -> datetime:
    if isinstance(block.allow_after, datetime):
        return _as_utc(block.allow_after)
    if isinstance(block.allow_after, date):
        return datetime(block.allow_after.year, block.allow_after.month, block.allow_after.day, tzinfo=timezone.utc)
    return datetime.max.replace(tzinfo=timezone.utc)


def _pick_stronger_block(current: _CompanyBlock | None, candidate: _CompanyBlock | None) -> _CompanyBlock | None:
    if candidate is None:
        return current
    if current is None:
        return candidate
    if current.allow_after is None:
        return current
    if candidate.allow_after is None:
        return candidate
    return candidate if _block_allow_after_key(candidate) > _block_allow_after_key(current) else current


def _journey_app_company_block(
    app: JobApplication,
    applied_at_event: datetime | None,
    now: datetime,
    *,
    include_drafts: bool = True,
) -> _CompanyBlock | None:
    """Return a company block for a different-job Journey row, or None once the 15-day cooldown passes."""
    title = app.job.title if app.job is not None else None
    active_statuses = ACTIVE_ENGAGEMENT_RADIUS_STATUSES if include_drafts else ('interview', 'accepted')
    if app.status in active_statuses:
        return _CompanyBlock('company_active_radius', 'journey', recent_job_id=app.job_id, recent_job_title=title)
    is_applied = app.status in APPLIED_COOLDOWN_RADIUS_STATUSES or (
        app.status == 'closed'
        and (applied_at_event is not None or app.previous_status in ('waiting_for_reply', 'automated_application', 'interview', 'accepted'))
    )
    if not is_applied:
        return None
    raw_ts = applied_at_event or app.updated_at or app.created_at
    if raw_ts is None:
        return None
    ts = _as_utc(raw_ts)
    if not _within_company_cooldown_dt(ts, now):
        return None
    reason = 'company_active_radius' if app.status in ('waiting_for_reply', 'automated_application') else 'company_cooldown'
    return _CompanyBlock(reason, 'journey', recent_job_id=app.job_id, recent_job_title=title,
                         applied_at=ts, allow_after=ts + COMPANY_COOLDOWN)


def _sheet_row_company_block(
    row: ExternalApplication,
    now: datetime,
    *,
    include_planned: bool = True,
) -> _CompanyBlock | None:
    """Return a company block for a sheet row, allowing a different job 15 days after applying."""
    active_statuses = ACTIVE_ENGAGEMENT_SHEET_STATUSES if include_planned else ('interview', 'accepted')
    if row.status in active_statuses:
        return _CompanyBlock('company_active_sheet', 'sheet', recent_job_id=row.matched_job_id, recent_job_title=row.title)
    if row.status == 'applied':
        if row.event_date is not None:
            if _within_company_cooldown_date(row.event_date, now):
                return _CompanyBlock('company_active_sheet', 'sheet', recent_job_id=row.matched_job_id,
                                     recent_job_title=row.title, applied_at=row.event_date,
                                     allow_after=row.event_date + COMPANY_COOLDOWN)
            return None
        if row.first_seen_at is not None:
            ts = _as_utc(row.first_seen_at)
            if _within_company_cooldown_dt(ts, now):
                return _CompanyBlock('company_active_sheet', 'sheet', recent_job_id=row.matched_job_id,
                                     recent_job_title=row.title, applied_at=ts, allow_after=ts + COMPANY_COOLDOWN)
        return None
    if row.status in ('rejected', 'closed') and row.event_date is not None:
        if _within_company_cooldown_date(row.event_date, now):
            return _CompanyBlock('company_cooldown', 'sheet', recent_job_id=row.matched_job_id,
                                 recent_job_title=row.title, applied_at=row.event_date,
                                 allow_after=row.event_date + COMPANY_COOLDOWN)
    return None


def _ledger_row_company_block(
    row: AutoApplication,
    mode: str,
    now: datetime,
    *,
    include_in_flight: bool = True,
) -> _CompanyBlock | None:
    """Return a company block for a ledger row, allowing a different job 15 days after sending."""
    title = row.job.title if row.job is not None else None
    if row.state in IN_FLIGHT_STATES:
        if include_in_flight and (row.mode == 'live' or row.mode == mode):
            return _CompanyBlock('company_active_ledger', 'auto_apply', recent_job_id=row.job_id, recent_job_title=title)
        if not include_in_flight and row.mode == 'live' and row.state == 'sending':
            return _CompanyBlock('company_active_ledger', 'auto_apply', recent_job_id=row.job_id, recent_job_title=title)
        return None
    if row.mode != 'live':
        return None
    if row.state == 'uncertain':
        return _CompanyBlock('company_active_ledger', 'auto_apply', recent_job_id=row.job_id, recent_job_title=title)
    if row.state == 'needs_manual':
        if not row.send_attempted or row.reason == 'bounced':
            return None
        raw_ts = row.sent_at or row.sending_started_at or row.updated_at or row.created_at
        if raw_ts is None:
            return _CompanyBlock('company_active_ledger', 'auto_apply', recent_job_id=row.job_id, recent_job_title=title)
        ts = _as_utc(raw_ts)
        if _within_company_cooldown_dt(ts, now):
            return _CompanyBlock('company_active_ledger', 'auto_apply', recent_job_id=row.job_id,
                                 recent_job_title=title, applied_at=ts, allow_after=ts + COMPANY_COOLDOWN)
        return None
    if row.state == 'sent':
        raw_ts = row.sent_at or row.sending_started_at or row.updated_at or row.created_at
        if raw_ts is None:
            return _CompanyBlock('company_cooldown', 'auto_apply', recent_job_id=row.job_id, recent_job_title=title)
        ts = _as_utc(raw_ts)
        if _within_company_cooldown_dt(ts, now):
            return _CompanyBlock('company_cooldown', 'auto_apply', recent_job_id=row.job_id,
                                 recent_job_title=title, applied_at=ts, allow_after=ts + COMPANY_COOLDOWN)
    return None


def _applied_timestamps_for_jobs(session: Session, profile_id: int, job_ids: set[int]) -> dict[int, datetime]:
    """Latest 'applied' momentum timestamp for each job_id (matching across vacancy groups)."""
    if not job_ids:
        return {}
    group_rows = session.execute(
        select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id)
        .where(JobVacancyGroup.job_id.in_(sorted(job_ids)))
    ).all()
    group_by_job = {int(jid): int(gid) for jid, gid in group_rows}
    group_ids = set(group_by_job.values())
    all_job_ids = set(job_ids)
    sibling_to_group: dict[int, int] = dict(group_by_job)
    if group_ids:
        for sibling_id, gid in session.execute(
            select(JobVacancyGroup.job_id, JobVacancyGroup.vacancy_group_id)
            .where(JobVacancyGroup.vacancy_group_id.in_(sorted(group_ids)))
        ).all():
            all_job_ids.add(int(sibling_id))
            sibling_to_group[int(sibling_id)] = int(gid)
    events = session.execute(
        select(ApplicationMomentumEvent.job_id, ApplicationMomentumEvent.occurred_at)
        .where(
            ApplicationMomentumEvent.profile_id == profile_id,
            ApplicationMomentumEvent.event_type == 'applied',
            ApplicationMomentumEvent.job_id.in_(sorted(all_job_ids)),
        )
    ).all()
    by_job: dict[int, datetime] = {}
    by_group: dict[int, datetime] = {}
    for ev_job_id, occurred_at in events:
        if ev_job_id is None or occurred_at is None:
            continue
        ts = _as_utc(occurred_at)
        jid = int(ev_job_id)
        if jid not in by_job or ts > by_job[jid]:
            by_job[jid] = ts
        gid = sibling_to_group.get(jid)
        if gid is not None and (gid not in by_group or ts > by_group[gid]):
            by_group[gid] = ts
    result: dict[int, datetime] = {}
    for jid in job_ids:
        ts = by_job.get(jid)
        gid = group_by_job.get(jid)
        gts = by_group.get(gid) if gid is not None else None
        if ts is not None and gts is not None:
            result[jid] = max(ts, gts)
        elif ts is not None:
            result[jid] = ts
        elif gts is not None:
            result[jid] = gts
    return result


def _ledger_row_blocks_company(session: Session, profile_id: int, row: AutoApplication, *,
                               now: datetime | None = None) -> bool:
    """Backward-compatible wrapper around ``_ledger_row_company_block`` for live ledger rows."""
    return _ledger_row_company_block(row, 'live', now or utcnow()) is not None


def _sheet_role_blocks(session: Session, job: Job, job_ids: set[int], c_keys: tuple[str, ...]) -> bool:
    apply_url = (job.raw_metadata or {}).get('apply_url')
    urls = {u for u in (normalize_url(job.url), normalize_url(apply_url)) if u}
    title_key = normalize_title(job.title)
    conditions = [ExternalApplication.matched_job_id.in_(sorted(job_ids))]
    if urls:
        conditions.append(ExternalApplication.url_key.in_(sorted(urls)))
    if c_keys and title_key:
        conditions.append(and_(ExternalApplication.company_keys.overlap(list(c_keys)),
                               ExternalApplication.title_key == title_key))
    return session.scalar(select(ExternalApplication.id).where(or_(*conditions)).limit(1)) is not None


_GENERIC_APPLY_SEGMENTS = frozenset({'apply', 'bewerben', 'bewerbung', 'application', 'form'})


def _dedicated_vacancy_url(url: str | None) -> str | None:
    """Normalized host/path/query/fragment for a dedicated posting page, ignoring generic hubs."""
    canon = canonical_vacancy_url(url)
    if not canon:
        return None
    normalized = normalize_url(canon)
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    last = parsed.path.rstrip('/').rsplit('/', 1)[-1].casefold()
    if last in _GENERIC_APPLY_SEGMENTS and not parsed.query and not parsed.fragment:
        return None
    host = (parsed.hostname or '').removeprefix('www.')
    netloc = f'{host}:{parsed.port}' if parsed.port is not None else host
    query = f'?{parsed.query}' if parsed.query else ''
    fragment = f'#{parsed.fragment}' if parsed.fragment else ''
    return f'{netloc}{parsed.path}{query}{fragment}'


def _job_dedicated_urls(job: Job) -> set[str]:
    apply_url = (job.raw_metadata or {}).get('apply_url')
    return {u for u in (_dedicated_vacancy_url(job.url), _dedicated_vacancy_url(apply_url)) if u}


def _digest_role_keys(job: Job) -> set[str]:
    """Role identity keys for deduplicating digest entries across feeds and vacancy groups."""
    keys = {f'url:{url}' for url in _job_dedicated_urls(job)}
    title_key = normalize_title(job.title)
    if title_key:
        for c_key in job_company_keys(job):
            keys.add(f'role:{c_key}\0{title_key}')
    return keys


def _same_role_as_job(other_job: Job, c_keys: tuple[str, ...], title_key: str, job_urls: set[str]) -> bool:
    """True when ``other_job`` is the same role by dedicated URL or normalized company + title."""
    if job_urls and (_job_dedicated_urls(other_job) & job_urls):
        return True
    if not c_keys or not title_key:
        return False
    other_title = normalize_title(other_job.title)
    if not other_title or other_title != title_key:
        return False
    return bool(set(c_keys).intersection(job_company_keys(other_job)))


def _ledger_row_blocks_vacancy(mode: str):
    """Existing ledger row predicate that blocks planning, preparing, or sending in ``mode``."""
    reconsiderable = and_(
        AutoApplication.state == 'skipped',
        AutoApplication.send_attempted.is_(False),
        AutoApplication.reason.is_distinct_from(USER_SKIPPED),
    )
    return or_(
        and_(AutoApplication.state == 'skipped', AutoApplication.reason == USER_SKIPPED),
        and_(or_(AutoApplication.mode == 'live', AutoApplication.mode == mode), not_(reconsiderable)),
    )


def _find_company_block(
    session: Session,
    profile_id: int,
    c_keys: tuple[str, ...],
    mode: str,
    own_id: int | None,
    *,
    employer_company_id: int | None = None,
    own_claim_token: str | None = None,
    tracked_apps: list[JobApplication] | None = None,
    exclude_job_ids: set[int] | None = None,
    exclude_title_key: str = '',
    exclude_urls: set[str] | None = None,
    include_drafts: bool = True,
    now: datetime | None = None,
) -> _CompanyBlock | None:
    """Find the strongest active engagement or 15-day cooldown block for another job at the same company."""
    key_set = set(c_keys)
    if not key_set and employer_company_id is None:
        return None
    now = _as_utc(now or utcnow())
    excluded_ids = exclude_job_ids or set()
    excluded_urls = exclude_urls or set()
    block: _CompanyBlock | None = None

    def _is_excluded_job(other_job: Job | None, other_job_id: int | None) -> bool:
        if other_job_id is not None and other_job_id in excluded_ids:
            return True
        if other_job is not None and (exclude_title_key or excluded_urls):
            return _same_role_as_job(other_job, c_keys, exclude_title_key, excluded_urls)
        return False

    if tracked_apps is None:
        tracked_apps = session.scalars(
            select(JobApplication)
            .where(JobApplication.profile_id == profile_id, JobApplication.status.notin_(('new', 'not_interested')))
            .options(joinedload(JobApplication.job).joinedload(Job.employer_company),
                     joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company))
        ).unique().all()
    company_apps = [
        app for app in tracked_apps
        if app.status not in ('new', 'not_interested')
        and not _is_excluded_job(app.job, app.job_id)
        and _same_company(app.job, key_set, employer_company_id)
    ]
    if company_apps:
        applied_ts = _applied_timestamps_for_jobs(session, profile_id, {app.job_id for app in company_apps})
        for app in company_apps:
            block = _pick_stronger_block(
                block,
                _journey_app_company_block(app, applied_ts.get(app.job_id), now, include_drafts=include_drafts),
            )

    if c_keys:
        sheet_rows = session.scalars(select(ExternalApplication).where(
            ExternalApplication.company_keys.overlap(list(c_keys)),
        )).all()
        for row in sheet_rows:
            if row.matched_job_id is not None and row.matched_job_id in excluded_ids:
                continue
            if exclude_title_key and row.title_key == exclude_title_key:
                continue
            if excluded_urls and row.url_key and _dedicated_vacancy_url(row.url_key) in excluded_urls:
                continue
            block = _pick_stronger_block(block, _sheet_row_company_block(row, now, include_planned=include_drafts))

    ledger_filters = [
        AutoApplication.profile_id == profile_id,
        AutoApplication.id != (own_id or 0),
        or_(AutoApplication.mode == 'live', AutoApplication.mode == mode),
        AutoApplication.state.in_((*IN_FLIGHT_STATES, 'sent', 'uncertain', 'needs_manual')),
    ]
    company_match = []
    if c_keys:
        company_match.append(AutoApplication.company_keys.overlap(list(c_keys)))
    if employer_company_id is not None:
        company_match.append(AutoApplication.job.has(Job.employer_company_id == employer_company_id))
    others = session.scalars(
        select(AutoApplication)
        .where(*ledger_filters, or_(*company_match))
        .options(joinedload(AutoApplication.job).joinedload(Job.employer_company),
                 joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company))
    ).unique().all()
    for other in others:
        if _is_excluded_job(other.job, other.job_id):
            continue
        block = _pick_stronger_block(
            block,
            _ledger_row_company_block(other, mode, now, include_in_flight=include_drafts),
        )

    receipt_cutoff = now - COMPANY_COOLDOWN
    receipt_stmt = (
        select(AutoApplySendReceipt, Job)
        .join(Job, AutoApplySendReceipt.job_id == Job.id)
        .where(AutoApplySendReceipt.created_at > receipt_cutoff)
        .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company))
    )
    if own_claim_token:
        receipt_stmt = receipt_stmt.where(AutoApplySendReceipt.claim_token.is_distinct_from(own_claim_token))
    for receipt, receipt_job in session.execute(receipt_stmt).unique().all():
        if _is_excluded_job(receipt_job, receipt.job_id):
            continue
        if _same_company(receipt_job, key_set, employer_company_id):
            ts = _as_utc(receipt.created_at)
            if _within_company_cooldown_dt(ts, now):
                block = _pick_stronger_block(
                    block,
                    _CompanyBlock('company_cooldown', 'auto_apply', recent_job_id=receipt_job.id,
                                  recent_job_title=receipt_job.title, applied_at=ts,
                                  allow_after=ts + COMPANY_COOLDOWN),
                )
    return block


def _company_blocker(
    session: Session,
    profile_id: int,
    c_keys: tuple[str, ...],
    mode: str,
    own_id: int | None,
    *,
    employer_company_id: int | None = None,
    own_claim_token: str | None = None,
    tracked_apps: list[JobApplication] | None = None,
    active_apps: list[JobApplication] | None = None,
    now: datetime | None = None,
) -> str | None:
    block = _find_company_block(
        session,
        profile_id,
        c_keys,
        mode,
        own_id,
        employer_company_id=employer_company_id,
        own_claim_token=own_claim_token,
        tracked_apps=tracked_apps if tracked_apps is not None else active_apps,
        now=now,
    )
    return block.reason if block is not None else None


def _format_company_block(block: _CompanyBlock, company_name: str | None, now: datetime) -> dict[str, Any]:
    company_label = company_name or 'this company'
    applied_iso = block.applied_at.isoformat() if block.applied_at is not None else None
    allow_iso = block.allow_after.isoformat() if block.allow_after is not None else None
    days_remaining: int | None = None
    allow_date_str: str | None = None
    applied_date_str: str | None = None
    if isinstance(block.applied_at, datetime):
        applied_date_str = _as_utc(block.applied_at).date().isoformat()
    elif isinstance(block.applied_at, date):
        applied_date_str = block.applied_at.isoformat()
    if isinstance(block.allow_after, datetime):
        remaining_seconds = (_as_utc(block.allow_after) - _as_utc(now)).total_seconds()
        days_remaining = max(1, math.ceil(remaining_seconds / 86400))
        allow_date_str = _as_utc(block.allow_after).date().isoformat()
    elif isinstance(block.allow_after, date):
        days_remaining = max(1, (block.allow_after - _as_utc(now).date()).days)
        allow_date_str = block.allow_after.isoformat()

    role_part = f' ({block.recent_job_title})' if block.recent_job_title else ''
    if block.same_job:
        message = f'You already applied to this role at {company_label}. Radius does not apply to the same job twice.'
    elif allow_date_str is not None:
        date_part = f' on {applied_date_str}' if applied_date_str else ''
        day_word = 'day' if days_remaining == 1 else 'days'
        message = (
            f'You already applied to {company_label}{role_part}{date_part}. '
            f'You can apply to a different role at this company after {allow_date_str} '
            f'({days_remaining} {day_word} remaining of the {COMPANY_COOLDOWN_DAYS}-day company limit).'
        )
    else:
        message = (
            f'You already have an active application with {company_label}{role_part}. '
            f'Wait until it is resolved before applying to another role there.'
        )
    return {
        'blocked': True,
        'reason': block.reason,
        'same_job': block.same_job,
        'company_name': company_name,
        'source': block.source,
        'recent_job_id': block.recent_job_id,
        'recent_job_title': block.recent_job_title,
        'applied_at': applied_iso,
        'allow_after': allow_iso,
        'cooldown_days': COMPANY_COOLDOWN_DAYS,
        'days_remaining': days_remaining,
        'message': message,
    }


def company_application_limit(
    session: Session,
    profile_id: int,
    job: Job,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Check whether applying to ``job`` violates the same-job or 15-day same-company rule."""
    now = _as_utc(now or utcnow())
    _, job_ids, all_keys = vacancy_scope(session, job)
    company_name = job_company_name(job)
    c_keys = tuple(company_keys(company_name))
    title_key = normalize_title(job.title)
    job_urls = _job_dedicated_urls(job)

    tracked_apps = session.scalars(
        select(JobApplication)
        .where(JobApplication.profile_id == profile_id, JobApplication.status.notin_(('new', 'not_interested')))
        .options(
            joinedload(JobApplication.job).joinedload(Job.employer_company),
            joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().all()

    applied_same_job_statuses = ('waiting_for_reply', 'automated_application', 'interview', 'accepted', 'rejected')
    for app in tracked_apps:
        if app.status not in applied_same_job_statuses:
            continue
        if app.job_id in job_ids or (app.job is not None and _same_role_as_job(app.job, c_keys, title_key, job_urls)):
            return _format_company_block(
                _CompanyBlock('already_applied', 'journey', same_job=True, recent_job_id=app.job_id,
                              recent_job_title=app.job.title if app.job is not None else None),
                company_name,
                now,
            )

    if session.scalar(select(AutoApplySendReceipt.job_id).where(
        AutoApplySendReceipt.job_id.in_(sorted(job_ids))
    ).limit(1)) is not None:
        return _format_company_block(
            _CompanyBlock('already_applied', 'auto_apply', same_job=True, recent_job_id=job.id,
                          recent_job_title=job.title),
            company_name,
            now,
        )
    if (c_keys and title_key) or job_urls:
        receipt_jobs = session.scalars(
            select(Job)
            .join(AutoApplySendReceipt, AutoApplySendReceipt.job_id == Job.id)
            .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company))
        ).unique().all()
        for receipt_job in receipt_jobs:
            if _same_role_as_job(receipt_job, c_keys, title_key, job_urls):
                return _format_company_block(
                    _CompanyBlock('already_applied', 'auto_apply', same_job=True, recent_job_id=receipt_job.id,
                                  recent_job_title=receipt_job.title),
                    company_name,
                    now,
                )

    same_vacancy_ledger = session.scalar(select(AutoApplication).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.mode == 'live',
        or_(AutoApplication.vacancy_key.in_(sorted(all_keys)), AutoApplication.job_id.in_(sorted(job_ids))),
        or_(
            AutoApplication.state.in_(('sending', 'sent', 'uncertain')),
            and_(AutoApplication.state == 'needs_manual', AutoApplication.send_attempted.is_(True),
                 AutoApplication.reason.is_distinct_from('bounced')),
        ),
    ).limit(1))
    if same_vacancy_ledger is not None:
        return _format_company_block(
            _CompanyBlock('already_applied', 'auto_apply', same_job=True, recent_job_id=same_vacancy_ledger.job_id,
                          recent_job_title=job.title),
            company_name,
            now,
        )

    apply_url = (job.raw_metadata or {}).get('apply_url')
    sheet_urls = {u for u in (normalize_url(job.url), normalize_url(apply_url)) if u}
    sheet_conds = [ExternalApplication.matched_job_id.in_(sorted(job_ids))]
    if sheet_urls:
        sheet_conds.append(ExternalApplication.url_key.in_(sorted(sheet_urls)))
    if c_keys and title_key:
        sheet_conds.append(and_(ExternalApplication.company_keys.overlap(list(c_keys)),
                                ExternalApplication.title_key == title_key))
    same_sheet = session.scalar(select(ExternalApplication).where(
        ExternalApplication.status.in_(('applied', 'interview', 'accepted', 'rejected')),
        or_(*sheet_conds),
    ).limit(1))
    if same_sheet is not None:
        return _format_company_block(
            _CompanyBlock('already_applied', 'sheet', same_job=True, recent_job_id=same_sheet.matched_job_id,
                          recent_job_title=same_sheet.title, applied_at=same_sheet.event_date),
            company_name,
            now,
        )

    block = _find_company_block(
        session,
        profile_id,
        c_keys,
        'live',
        None,
        employer_company_id=job.employer_company_id,
        tracked_apps=tracked_apps,
        exclude_job_ids=job_ids,
        exclude_title_key=title_key,
        exclude_urls=job_urls,
        include_drafts=False,
        now=now,
    )
    return _format_company_block(block, company_name, now) if block is not None else None


def _match_requires_verification(explanation: dict[str, Any]) -> bool:
    """True when language or work-authorization gates need manual verification."""
    if explanation.get('language_review'):
        return True
    for condition in explanation.get('prerequisite_conditions') or ():
        if (isinstance(condition, dict)
                and condition.get('gate') in ('language', 'eligibility')
                and condition.get('status') in ('unknown', 'fail')):
            return True
    return False


def check_eligibility(
    session: Session,
    profile: UserProfile,
    job: Job,
    settings: AutoApplySettings,
    *,
    mode: str,
    own_row: AutoApplication | None = None,
) -> Eligibility:
    """Every rule a job must pass. ``own_row`` is the ledger row being re-checked (its receipts are its own)."""
    if not job.is_active:
        return Eligibility(False, 'job_inactive')
    if expiry(job)['expired']:
        return Eligibility(False, 'job_expired')
    if is_linkedin_url(job.url) or is_linkedin_url((job.raw_metadata or {}).get('apply_url')):
        return Eligibility(False, 'linkedin_excluded')
    if profile_match_index_stale(profile):
        return Eligibility(False, 'profile_match_stale')
    if session.get(MatchDirtyJob, job.id) is not None:
        return Eligibility(False, 'job_match_dirty')
    if session.get(JobFilter, job.id) is not None:
        return Eligibility(False, 'job_filtered')
    match = session.get(ProfileJobMatch, (profile.id, job.id))
    if match is None or match.match_tier in ('pending', 'unscorable'):
        return Eligibility(False, 'no_match')
    if not match.score_version or match.score_version != current_score_version():
        return Eligibility(False, 'match_stale_version')
    score = int(match.match_score)
    if match.match_tier == 'unlikely':
        return Eligibility(False, 'match_ineligible', score=score)
    explanation = match.explanation if isinstance(match.explanation, dict) else {}
    if explanation.get('eligible') is False:
        return Eligibility(False, 'match_ineligible', score=score)
    if _match_requires_verification(explanation):
        return Eligibility(False, 'match_requires_verification', score=score)
    if score >= settings.manual_score:
        return Eligibility(False, 'very_fitting_manual', score=score)
    if score < settings.min_score:
        return Eligibility(False, 'score_below_min', score=score)

    vacancy_key, job_ids, all_keys = vacancy_scope(session, job)
    if own_row is not None:
        all_keys.add(own_row.vacancy_key)
    own_id = own_row.id if own_row is not None else None
    c_keys = tuple(job_company_keys(job))
    title_key = normalize_title(job.title)
    job_urls = _job_dedicated_urls(job)

    tracked_apps = session.scalars(
        select(JobApplication)
        .where(JobApplication.profile_id == profile.id, JobApplication.status != 'new')
        .options(
            joinedload(JobApplication.job).joinedload(Job.employer_company),
            joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().all()
    if any(app.job_id in job_ids or (app.job is not None and _same_role_as_job(app.job, c_keys, title_key, job_urls))
           for app in tracked_apps):
        return Eligibility(False, 'already_tracked')

    receipts = select(AutoApplySendReceipt.job_id).where(AutoApplySendReceipt.job_id.in_(sorted(job_ids)))
    if own_row is not None and own_row.claim_token:
        receipts = receipts.where(AutoApplySendReceipt.claim_token.is_distinct_from(own_row.claim_token))
    if session.scalar(receipts.limit(1)) is not None:
        return Eligibility(False, 'already_sent')
    if (c_keys and title_key) or job_urls:
        receipt_jobs_stmt = (
            select(Job)
            .join(AutoApplySendReceipt, AutoApplySendReceipt.job_id == Job.id)
            .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company))
        )
        if own_row is not None and own_row.claim_token:
            receipt_jobs_stmt = receipt_jobs_stmt.where(
                AutoApplySendReceipt.claim_token.is_distinct_from(own_row.claim_token))
        if any(_same_role_as_job(receipt_job, c_keys, title_key, job_urls)
               for receipt_job in session.scalars(receipt_jobs_stmt).unique().all()):
            return Eligibility(False, 'already_sent')

    blocking_ledger = _ledger_row_blocks_vacancy(mode)
    same_vacancy = or_(AutoApplication.vacancy_key.in_(sorted(all_keys)), AutoApplication.job_id.in_(sorted(job_ids)))
    if session.scalar(select(AutoApplication.id).where(
        AutoApplication.profile_id == profile.id,
        AutoApplication.id != (own_id or 0),
        same_vacancy,
        blocking_ledger,
    ).limit(1)) is not None:
        return Eligibility(False, 'already_in_ledger')
    if c_keys and (title_key or job_urls):
        same_company_rows = session.scalars(
            select(AutoApplication)
            .where(
                AutoApplication.profile_id == profile.id,
                AutoApplication.id != (own_id or 0),
                AutoApplication.company_keys.overlap(list(c_keys)),
                blocking_ledger,
            )
            .options(
                joinedload(AutoApplication.job).joinedload(Job.employer_company),
                joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
            )
        ).unique().all()
        if any(
            (other.job is not None and _same_role_as_job(other.job, c_keys, title_key, job_urls))
            or (other.channel == 'form' and job_urls and _dedicated_vacancy_url(other.target) in job_urls)
            for other in same_company_rows
        ):
            return Eligibility(False, 'already_in_ledger')
    if job_urls:
        for target in session.scalars(select(AutoApplication.target).where(
            AutoApplication.profile_id == profile.id,
            AutoApplication.id != (own_id or 0),
            AutoApplication.channel == 'form',
            blocking_ledger,
        )):
            if _dedicated_vacancy_url(target) in job_urls:
                return Eligibility(False, 'already_in_ledger')

    if _sheet_role_blocks(session, job, job_ids, c_keys):
        return Eligibility(False, 'in_sheet')
    if (c_keys or job.employer_company_id is not None) and (
        reason := _company_blocker(
            session,
            profile.id,
            c_keys,
            mode,
            own_id,
            employer_company_id=job.employer_company_id,
            own_claim_token=own_row.claim_token if own_row is not None else None,
            tracked_apps=tracked_apps,
        )
    ):
        return Eligibility(False, reason)

    resolved = resolve_channel(job, settings, smtp_configured=mode != 'live' or smtp_config() is not None)
    if resolved.channel is None:
        return Eligibility(False, resolved.reason, vacancy_key=vacancy_key, company_keys=c_keys, score=score)
    if mode == 'live' and (resolved.channel == 'email' or settings.form_automation):
        if sheet_is_stale(settings):
            return Eligibility(False, 'sheet_stale')
        if live_sends_today(session, profile.id, ignore_ledger_id=own_id) >= min(settings.daily_limit, 25):
            return Eligibility(False, 'daily_limit_reached')
    return Eligibility(True, None, resolved.channel, resolved.target, vacancy_key, c_keys, score)


# --- Sheet import -------------------------------------------------------------------

_SHEET_TO_RADIUS_STAGE = {
    'planned': 'open', 'applied': 'waiting_for_reply', 'interview': 'interview',
    'accepted': 'accepted', 'rejected': 'rejected', 'closed': 'closed',
}
# Sheet sync never lowers a stage set in Radius or by the inbox.
STAGE_RANK = {'new': 0, 'open': 1, 'in_gots_hand': 1, 'waiting_for_reply': 2, 'automated_application': 2,
              'interview': 3, 'accepted': 4}
_SHEET_IMPORT_INFLIGHT = threading.Lock()
SHEET_MATCH_BATCH_SIZE = 500


def sheet_allowed_source_stages(target_stage: str) -> tuple[str, ...]:
    if target_stage in TERMINAL_STAGES:
        return tuple(stage for stage in STAGE_RANK if stage != 'accepted')
    rank = STAGE_RANK.get(target_stage)
    return () if rank is None else tuple(stage for stage, value in STAGE_RANK.items() if value < rank)


def record_momentum_once_returning_id(session: Session, profile_id: int, job: Job, event_type: str, *,
                                      occurred_at: datetime, is_legacy: bool = False) -> int | None:
    """Insert a momentum event once per vacancy; return its id, or None when one already existed."""
    if session.scalar(select(ApplicationMomentumEvent.id).where(
        ApplicationMomentumEvent.profile_id == profile_id,
        ApplicationMomentumEvent.job_id.in_(sorted(_group_job_ids(session, job.id))),
        ApplicationMomentumEvent.event_type == event_type,
    ).limit(1)) is not None:
        return None
    event = ApplicationMomentumEvent(profile_id=profile_id, job_id=job.id, event_type=event_type, source='radius',
                                     occurred_at=occurred_at, is_legacy=is_legacy)
    session.add(event)
    session.flush()
    return int(event.id)


def _record_sheet_momentum_once(session: Session, profile_id: int, row: SheetRow, job: Job | None,
                                event_type: str, *, occurred_at: datetime, is_legacy: bool) -> None:
    """Once per sheet row key, whether the row is matched to a Radius job now or later."""
    existing = session.scalar(select(ApplicationMomentumEvent).where(
        ApplicationMomentumEvent.profile_id == profile_id,
        ApplicationMomentumEvent.event_type == event_type,
        ApplicationMomentumEvent.sheet_row_key == row.row_key,
    ))
    job_has_event = job is not None and session.scalar(select(ApplicationMomentumEvent.id).where(
        ApplicationMomentumEvent.profile_id == profile_id,
        ApplicationMomentumEvent.job_id.in_(sorted(_group_job_ids(session, job.id))),
        ApplicationMomentumEvent.event_type == event_type,
        ApplicationMomentumEvent.id != (existing.id if existing is not None else 0),
    ).limit(1)) is not None
    if existing is not None:
        if existing.job_id is None and job is not None and not job_has_event:
            existing.job_id = job.id
        return
    if job_has_event:
        return
    session.execute(dialect_insert(session)(ApplicationMomentumEvent).values(
        profile_id=profile_id, job_id=job.id if job is not None else None, event_type=event_type,
        source='sheet', sheet_row_key=row.row_key, occurred_at=occurred_at, is_legacy=is_legacy,
    ).on_conflict_do_nothing())


def sync_sheet_row_momentum(session: Session, profile: UserProfile, row: SheetRow, job: Job | None,
                            now: datetime) -> None:
    if row.event_date is not None:
        occurred_at = datetime(row.event_date.year, row.event_date.month, row.event_date.day, 12, tzinfo=timezone.utc)
        is_legacy = False
    elif job is not None:
        occurred_at, is_legacy = now, True
    else:
        return  # an unmatched row without a date does not count
    events = []
    if row.status in ('applied', 'interview', 'rejected', 'accepted'):
        events.append('applied')
    if row.status in ('interview', 'accepted'):
        events.append(row.status)
    for event_type in events:
        _record_sheet_momentum_once(session, profile.id, row, job, event_type,
                                    occurred_at=occurred_at, is_legacy=is_legacy)


def _upsert_job_application(session: Session, profile_id: int, job_id: int, stage: str, now: datetime,
                            allowed_from: tuple[str, ...] | None = None) -> None:
    """Upsert an auto-created Journey row; never overwrite an explicit decision.

    An explicit decision is ``auto_created = false``, ``previous_status`` set, or a status other than
    ``new``. With ``allowed_from`` (sheet sync), auto-created rows may also advance from those stages.
    """
    stmt = dialect_insert(session)(JobApplication).values(
        profile_id=profile_id, job_id=job_id, status=stage, previous_status=None, auto_created=True,
        created_at=now, updated_at=now,
    )
    if allowed_from == ():
        session.execute(stmt.on_conflict_do_nothing(index_elements=['profile_id', 'job_id']))
        return
    if allowed_from is None:
        where = and_(JobApplication.auto_created.is_(True), JobApplication.previous_status.is_(None),
                     JobApplication.status == 'new')
    else:
        where = and_(JobApplication.auto_created.is_(True), JobApplication.status.in_(allowed_from),
                     or_(JobApplication.status != 'new', JobApplication.previous_status.is_(None)))
    session.execute(stmt.on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={
            'status': stage,
            'previous_status': case((JobApplication.status != stage, JobApplication.status),
                                    else_=JobApplication.previous_status),
            'auto_created': True,
            'updated_at': now,
        },
        where=where,
    ))


def _canonical_job_id(session: Session, profile_id: int, job: Job) -> int:
    canonical = canonical_application_states_for_jobs(session, profile_id, [job]).get(job.id)
    return canonical.job_id if canonical is not None else job.id


def sync_matched_job_from_sheet(session: Session, profile: UserProfile, job: Job, row: SheetRow, now: datetime) -> None:
    stage = _SHEET_TO_RADIUS_STAGE.get(row.status)
    if stage:
        _upsert_job_application(session, profile.id, _canonical_job_id(session, profile.id, job), stage, now,
                                allowed_from=sheet_allowed_source_stages(stage))
    sync_sheet_row_momentum(session, profile, row, job, now)


def _match_sheet_rows(session_factory, rows: list[SheetRow], batch_size: int) -> dict[str, int | None]:
    """Look up indexed URL/title candidates outside the publication locks."""
    from hiring_scraper.app.sheet_matching import match_rows
    return match_rows(session_factory, rows, batch_size)


def _record_sheet_failure(factory, target_url: str, start_generation: int, message: str) -> None:
    """Record a failed import only if the URL and generation are still the ones this import started with."""
    try:
        with factory.begin() as session:
            settings = get_or_create_settings(session, for_update=True)
            if settings.sheet_url == target_url and int(settings.sheet_generation or 0) == start_generation:
                settings.sheet_last_attempt_at = settings.updated_at = utcnow()
                settings.sheet_last_error = message
    except Exception:  # noqa: BLE001
        LOG.warning('Could not record the sheet import failure')


def import_sheet_now(*, session_factory=None, sheet_url: str | None = None, fetch_fn=None,
                     match_batch_size: int = SHEET_MATCH_BATCH_SIZE) -> dict[str, Any]:
    """Fetch and match without locks, then publish in one short transaction.

    A failure keeps the last good rows. A fetch that started before a newer publish is discarded.
    """
    factory = session_factory or SessionLocal
    if not _SHEET_IMPORT_INFLIGHT.acquire(blocking=False):
        return {'imported': 0, 'matched': 0, 'coalesced': True, 'message': 'import already running'}
    try:
        with factory() as session:
            settings = session.get(AutoApplySettings, 1)
            target_url = sheet_url if sheet_url is not None else (settings.sheet_url if settings else None)
            start_generation = int(settings.sheet_generation or 0) if settings else 0
            previous_count = max(int(settings.sheet_row_count or 0) if settings else 0,
                                 int(session.scalar(select(func.count()).select_from(ExternalApplication)) or 0))
        if not target_url:
            raise ValueError('No Google Sheet URL is configured.')
        sheet_csv_url(target_url)  # validate before any network call
        try:
            rows = parse_sheet_csv((fetch_fn or fetch_sheet_csv)(target_url))
            if not rows and previous_count > 3:
                raise ValueError(f'Sheet returned 0 data rows while the previous good import had {previous_count} rows.')
            matched_ids = _match_sheet_rows(factory, rows, match_batch_size)
            with factory.begin() as session:
                if not session.scalar(text('SELECT pg_try_advisory_xact_lock(:ns, :key)'),
                                      {'ns': LOCK_NAMESPACE, 'key': SHEET_LOCK_KEY}):
                    return {'imported': 0, 'matched': 0, 'coalesced': True, 'message': 'import already running'}
                acquire_authorise_lock(session)
                settings = get_or_create_settings(session, for_update=True)
                if settings.sheet_url != target_url:
                    raise RuntimeError('The Google Sheet link changed during the import; nothing was published.')
                if int(settings.sheet_generation or 0) != start_generation:
                    return {'imported': 0, 'matched': 0, 'discarded': True,
                            'message': 'a newer import was published; this fetch was discarded',
                            'sheet': sheet_status_json(settings)}
                now = utcnow()
                job_ids = sorted({jid for jid in matched_ids.values() if jid is not None})
                jobs = {job.id: job for job in session.scalars(select(Job).where(Job.id.in_(job_ids))).all()}
                if jobs:
                    index_vacancy_identities(session, sorted(jobs))
                existing = {item.row_key: item for item in session.scalars(select(ExternalApplication)).all()}
                stale = set(existing) - {row.row_key for row in rows}
                if stale:
                    session.execute(delete(ExternalApplication).where(ExternalApplication.row_key.in_(sorted(stale))))
                matched: dict[str, Job | None] = {}
                for row in rows:
                    job = jobs.get(matched_ids.get(row.row_key))
                    matched[row.row_key] = job
                    values = {
                        'title': row.title, 'title_key': row.title_key or normalize_title(row.title),
                        'company': row.company, 'company_keys': list(row.company_keys), 'location': row.location,
                        'status': row.status, 'raw_status': row.raw_status, 'event_date': row.event_date,
                        'link': row.link, 'url_key': row.url_key,
                        'matched_job_id': job.id if job is not None else None, 'updated_at': now,
                    }
                    if row.row_key in existing:
                        for key, value in values.items():
                            setattr(existing[row.row_key], key, value)
                    else:
                        session.add(ExternalApplication(row_key=row.row_key, first_seen_at=now, **values))
                profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
                if profile is not None:
                    hold_profiles(session, [profile.id])
                    for row in rows:
                        if matched[row.row_key] is not None:
                            sync_matched_job_from_sheet(session, profile, matched[row.row_key], row, now)
                        else:
                            sync_sheet_row_momentum(session, profile, row, None, now)
                settings.sheet_imported_url = target_url
                settings.sheet_generation = start_generation + 1
                settings.sheet_last_import_at = settings.sheet_last_attempt_at = settings.updated_at = now
                settings.sheet_last_error = None
                settings.sheet_row_count = len(rows)
                payload = sheet_status_json(settings)
        except Exception as error:  # noqa: BLE001 - keep the last good rows, record the failure
            message = f'{type(error).__name__}: {str(error)[:400]}'
            _record_sheet_failure(factory, target_url, start_generation, message)
            raise RuntimeError(message) from error
        return {'imported': len(rows), 'matched': sum(job is not None for job in matched.values()),
                'generation': start_generation + 1, 'sheet': payload}
    finally:
        _SHEET_IMPORT_INFLIGHT.release()


# --- Journey on send, retries ---------------------------------------------------------

def mark_job_applied_on_sent(session: Session, profile_id: int, job_id: int | None, now: datetime) -> None:
    """Journey stage ``automated_application`` (only over an untouched row) plus one applied momentum event."""
    job = session.get(Job, job_id) if job_id is not None else None
    if job is None:
        return
    _upsert_job_application(session, profile_id, _canonical_job_id(session, profile_id, job),
                            'automated_application', now)
    record_momentum_once_returning_id(session, profile_id, job, 'applied', occurred_at=now)


def _reset_notification(row: AutoApplication) -> None:
    """Clear previous notification markers so a new reportable outcome appears in the next batch."""
    row.notified_at = None
    row.notify_skipped = False
    row.notify_attempts = 0
    row.notify_next_attempt_at = None
    row.notify_claimed_at = None


def record_transient_failure(row: AutoApplication, reason: str, *, fallback_state: str) -> None:
    """Retry after 10 min, 1 h, 6 h; ``failed`` after three attempts."""
    now = utcnow()
    row.attempts = int(row.attempts or 0) + 1
    row.reason = reason[:500]
    row.updated_at = now
    if row.attempts >= MAX_ATTEMPTS:
        row.state, row.next_attempt_at = 'failed', None
        _reset_notification(row)
        append_log(row, 'error', f'Failed after {row.attempts} attempts: {reason}')
        return
    delay = RETRY_BACKOFF[min(row.attempts - 1, len(RETRY_BACKOFF) - 1)]
    row.state, row.next_attempt_at = fallback_state, now + delay
    append_log(row, 'retry', f'Attempt {row.attempts} failed ({reason}); retrying in {int(delay.total_seconds() // 60)} min.')


def _defer(row: AutoApplication, reason: str, now: datetime) -> None:
    row.reason = reason
    row.claim_token = None
    row.updated_at = now
    if reason == 'daily_limit_reached':
        row.next_attempt_at = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    else:
        row.next_attempt_at = now + timedelta(minutes=15)
    append_log(row, 'system', f'Deferred ({reason}).')


def _skip(row: AutoApplication, reason: str, now: datetime) -> str:
    row.state, row.reason, row.claim_token, row.updated_at = 'skipped', reason, None, now
    append_log(row, 'system', f'Skipped: {reason}')
    return 'skipped'


# --- Documents ------------------------------------------------------------------------

_BLOCKING_FINDING_CODES = frozenset({
    'extra_page',
    'cv_page_limit',
    'letter_page_limit',
    'overflow',
})


def _language(profile: UserProfile, job: Job) -> str | None:
    return auto_preparation.detect_posting_language(job.description or job.title, allow_default=False)


def _documents_fresh_digest(session: Session, profile_id: int, job_id: int, language: str) -> str | None:
    try:
        from hiring_scraper.app.application_pipeline import PreparationInput, input_digest
        fields, _ = documents.snapshot_inputs(session, profile_id, job_id, language)
        return input_digest(PreparationInput(**fields))
    except Exception:  # noqa: BLE001
        return None


def _render_id(render: Any) -> str:
    created = getattr(render, 'created_at', None)
    return f'{render.version}:{render.template}:{created.isoformat() if created is not None else ""}'


def _pinned_document_meta(meta: Any) -> dict[str, Any] | None:
    """Extract only the pinned document identity fields (ignoring snapshot/audit/approval metadata)."""
    if not isinstance(meta, dict):
        return None
    if not isinstance(meta.get('language'), str) or not isinstance(meta.get('input_digest'), str):
        return None
    if not isinstance(meta.get('cv'), dict) or not isinstance(meta.get('letter'), dict):
        return None
    return {
        'language': meta['language'],
        'input_digest': meta['input_digest'],
        'cv': meta['cv'],
        'letter': meta['letter'],
    }


def _document_is_current(doc: ApplicationDocument | None, language: str, digest: str | None, *,
                         allow_user_origin: bool = False) -> bool:
    allowed_origins = ('ai', 'user') if allow_user_origin else ('ai',)
    return (doc is not None and doc.origin in allowed_origins and not doc.stale_inputs and doc.language == language
            and bool(digest) and doc.input_digest == digest)


def _task_is_active(task: dict[str, Any] | None) -> bool:
    return bool(task and task.get('kind') in application_preparation_queue.V2_KINDS
                and task.get('state') in ('running', 'cancelling'))


def _task_matches_prepare(task: dict[str, Any] | None, language: str) -> bool:
    if not task or task.get('kind') != 'prepare':
        return False
    req_language = (task.get('request') or {}).get('language')
    return not req_language or req_language == language


def _task_is_incomplete_prepare(task: dict[str, Any] | None, language: str) -> bool:
    """True when the latest prepare task for this language did not finish its full pipeline (incl. review)."""
    return _task_matches_prepare(task, language) and task.get('state') in ('failed', 'partial', 'cancelled')


def _task_used_fallback(task: dict[str, Any] | None, language: str, digest: str | None) -> bool:
    """True when the completed prepare task for this digest published a fallback draft."""
    if not _task_matches_prepare(task, language) or task.get('state') != 'completed' or not digest:
        return False
    result = task.get('result') if isinstance(task.get('result'), dict) else {}
    if result.get('input_digest') != digest:
        return False
    stage_states = result.get('stage_states')
    if isinstance(stage_states, dict) and any(state == 'fallback' for state in stage_states.values()):
        return True
    checkpoints = task.get('checkpoints')
    if isinstance(checkpoints, dict):
        for key, value in checkpoints.items():
            if not isinstance(value, dict):
                continue
            if digest not in str(key) and value.get('input_digest') != digest:
                continue
            if value.get('fallback') is True or value.get('state') == 'fallback' or value.get('status') == 'fallback':
                return True
    return False


def _document_finding_issues(kind: str, doc: ApplicationDocument) -> list[str]:
    label = 'CV' if kind == 'cv' else 'Cover letter'
    findings = [item for item in (doc.findings or ()) if isinstance(item, dict)]
    issues: list[str] = []
    high = [item for item in findings if item.get('severity') == 'high']
    if high:
        codes = ', '.join(dict.fromkeys(str(item.get('code') or 'finding') for item in high[:3]))
        issues.append(f'{label} has {len(high)} high-severity finding(s) ({codes}).')
    blocking_codes = list(dict.fromkeys(
        str(item.get('code')) for item in findings
        if item.get('severity') != 'high' and item.get('code') in _BLOCKING_FINDING_CODES
    ))
    if blocking_codes:
        issues.append(f'{label} has blocking layout finding(s) ({", ".join(blocking_codes)}).')
    return issues


def _documents_quality_issues(
    docs: dict[str, ApplicationDocument],
    renders: dict[str, ApplicationDocumentRender],
    *,
    task: dict[str, Any] | None = None,
    language: str = 'en',
    digest: str | None = None,
) -> list[str]:
    issues: list[str] = []
    if _task_used_fallback(task, language, digest):
        issues.append('Document preparation fell back to an unverified draft.')
    for kind in ('cv', 'letter'):
        issues.extend(_document_finding_issues(kind, docs[kind]))
        render = renders[kind]
        issues.extend(application_pdf.auto_apply_pdf_issues(kind, getattr(render, 'pages', None), render.checks))
    return issues


def verified_documents(
    session: Session,
    profile: UserProfile,
    job: Job,
    *,
    allow_user_origin: bool = False,
    allow_editorial_findings: bool = False,
) -> dict[str, Any] | None:
    """Metadata of the current CV and letter with verified PDF renders, or None.

    Unattended auto-apply requires AI-origin reviewed documents passing strict PDF and finding checks.
    Explicit human approval may allow user-edited documents and acknowledged editorial findings,
    while still requiring fresh inputs, no active/incomplete prepare task, and ``export_verified`` PDFs.
    """
    language = _language(profile, job)
    if language is None:
        return None
    task = application_preparation_queue.status(session, profile.id, job.id)
    if _task_is_active(task) or _task_is_incomplete_prepare(task, language):
        return None
    digest = _documents_fresh_digest(session, profile.id, job.id, language)
    meta: dict[str, Any] = {'language': language, 'input_digest': digest}
    docs_map: dict[str, ApplicationDocument] = {}
    renders_map: dict[str, ApplicationDocumentRender] = {}
    for kind in ('cv', 'letter'):
        doc = documents.latest(session, profile.id, job.id, kind)
        if not _document_is_current(doc, language, digest, allow_user_origin=allow_user_origin):
            return None
        template = documents.render_key(session, profile.id, kind, doc.body)
        render = documents.get_render(session, profile.id, job.id, kind, doc.version, template)
        if render is None:
            return None
        pdf_ok = (application_pdf.export_verified(render.checks) if allow_editorial_findings
                  else application_pdf.auto_apply_verified(kind, getattr(render, 'pages', None), render.checks))
        if not pdf_ok:
            return None
        docs_map[kind] = doc
        renders_map[kind] = render
        meta[kind] = {'version': doc.version, 'revision': doc.revision, 'template': template,
                      'render_id': _render_id(render)}
    if not allow_editorial_findings and _documents_quality_issues(
        docs_map, renders_map, task=task, language=language, digest=digest,
    ):
        return None
    return meta


def advance_documents(session: Session, profile: UserProfile, job: Job, row: AutoApplication) -> dict | None:
    """Move verified documents to ready, awaiting_approval, or form_ready.

    Returns a preparation request to enqueue outside this transaction, or None.
    """
    now = utcnow()
    language = _language(profile, job)
    variants = (profile.cv.variants or {}) if profile.cv is not None else {}
    latest = {kind: documents.latest(session, profile.id, job.id, kind) for kind in ('cv', 'letter')}
    settings = session.get(AutoApplySettings, 1)
    approval_required = bool(settings and getattr(settings, 'require_approval', False) and row.mode == 'live')
    has_user_edits = any(doc is not None and doc.origin != 'ai' for doc in latest.values())

    manual_reason = None
    if language is None:
        manual_reason = 'Could not determine posting language unambiguously; apply manually.'
    elif not variants.get(language, {}).get('document'):
        manual_reason = f'No confirmed base CV in {language.upper()} to prepare documents.'
    elif has_user_edits and not approval_required:
        manual_reason = 'Documents for this job were edited by hand; apply manually.'
    if manual_reason:
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', manual_reason, None, now
        _reset_notification(row)
        append_log(row, 'system', manual_reason)
        return None

    # Always inspect an active or failed preparation task before touching rendered documents:
    # `prepare` publishes v1 CV/letter before running the `review` stage, so rendering or
    # sending while the task is running or partial would bypass editorial & grounding review.
    task = application_preparation_queue.status(session, profile.id, job.id)
    if _task_is_active(task):
        row.state, row.updated_at = 'preparing', now
        return None
    if _task_matches_prepare(task, language):
        failed_id = task.get('id')
        if task.get('state') in ('failed', 'partial') and failed_id and (row.documents or {}).get('failed_task') != failed_id:
            row.state, row.updated_at = 'preparing', now
            row.documents = {'failed_task': failed_id}
            label = ('Document preparation incomplete (review failed)' if task.get('state') == 'partial'
                     else 'Document preparation failed')
            record_transient_failure(row, label, fallback_state='preparing')
            return None

    meta = verified_documents(
        session, profile, job,
        allow_user_origin=approval_required and has_user_edits,
        allow_editorial_findings=approval_required and has_user_edits,
    )
    if meta is not None:
        if row.channel == 'email' and (email_blocker := _email_posting_blocker(job)):
            row.documents = meta
            row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', email_blocker, None, now
            _reset_notification(row)
            append_log(row, 'system', email_blocker)
            return None
        row.documents = meta
        row.next_attempt_at, row.updated_at = None, now
        if row.channel == 'form' and not (settings and settings.form_automation):
            row.state, row.reason = 'needs_manual', FORM_READY
            _reset_notification(row)
            append_log(row, 'system', 'Documents ready; open the apply link to complete the form.')
        elif approval_required:
            row.state, row.reason = 'awaiting_approval', None
            _reset_notification(row)
            append_log(row, 'system', f'Documents ready ({language}); awaiting your approval before sending.')
        else:
            row.state, row.reason = 'ready', None
            append_log(row, 'system', f'Documents ready ({language}).')
        return None

    row.state, row.updated_at = 'preparing', now
    if (row.next_attempt_at is not None and row.next_attempt_at > now
            and (row.reason or '').startswith('PDF render failed for ')):
        # Inspect completed PDFs above even during backoff, but do not spend
        # another attempt or enqueue fresh work before the retry is due.
        return None
    digest = _documents_fresh_digest(session, profile.id, job.id, language)
    if not _task_is_incomplete_prepare(task, language) and all(
        _document_is_current(doc, language, digest, allow_user_origin=approval_required) for doc in latest.values()
    ):
        renders: dict[str, ApplicationDocumentRender] = {}
        for kind, doc in latest.items():  # documents are current: make sure both PDFs render
            template = documents.render_key(session, profile.id, kind, doc.body)
            render = documents.get_render(session, profile.id, job.id, kind, doc.version, template)
            if render is not None and application_pdf.export_verified(render.checks):
                renders[kind] = render
                continue
            status = application_preparation_queue.render_status(session, profile.id, job.id, kind, doc.version, template)
            if status is None:
                application_preparation_queue.enqueue_render(session, profile.id, job.id, kind, doc.version, template)
            elif status['state'] == 'failed':
                code = status.get('error_code') or 'render_failed'
                detail = application_preparation_queue.render_failure_detail(code)
                record_transient_failure(row, f'PDF render failed for {kind} ({code}): {detail}',
                                         fallback_state='preparing')
                if row.state == 'preparing':
                    application_preparation_queue.enqueue_render(session, profile.id, job.id, kind, doc.version,
                                                                 template, retry=True)
                return None
        if len(renders) == 2:
            issues = _documents_quality_issues(latest, renders, task=task, language=language, digest=digest)
            if issues:
                if approval_required:
                    # Under approval mode, hold for explicit human review rather than ejecting from the queue.
                    row.documents = {
                        'language': language,
                        'input_digest': digest,
                        **{kind: {'version': latest[kind].version, 'revision': latest[kind].revision,
                                  'template': documents.render_key(session, profile.id, kind, latest[kind].body),
                                  'render_id': _render_id(renders[kind])}
                           for kind in ('cv', 'letter')},
                    }
                    reason = 'Review before approving: ' + ' '.join(issues)[:1200]
                    row.state, row.reason, row.next_attempt_at, row.updated_at = 'awaiting_approval', reason, None, now
                else:
                    reason = 'Prepared documents need manual review: ' + ' '.join(issues)[:1200]
                    row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', reason, None, now
                _reset_notification(row)
                append_log(row, 'system', reason)
        return None

    if has_user_edits:
        # Never overwrite hand-edited documents with an automatic AI prepare run.
        reason = 'Hand-edited documents are incomplete or stale; review and apply manually.'
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', reason, None, now
        _reset_notification(row)
        append_log(row, 'system', reason)
        return None

    if not codex_runtime.status().get('enabled') or not codex_runtime.subscription_usage().get('allowed'):
        row.next_attempt_at = now + timedelta(minutes=10)  # ChatGPT unavailable: wait without burning attempts
        return None
    append_log(row, 'system', f'Queueing automatic document preparation ({language}).')
    return {'profile_id': profile.id, 'job_id': job.id, 'language': language,
            'revisions': {kind: doc.revision for kind, doc in latest.items() if doc is not None}}


# --- Email building and SMTP --------------------------------------------------------------

def _header(value: Any, max_length: int | None = None) -> str:
    """Whitespace and newlines collapsed (no header injection)."""
    collapsed = ' '.join(str(value or '').split())
    return collapsed[:max_length] if max_length else collapsed


def _applicant_name(profile: UserProfile | None) -> str:
    """Display name from profile application details, matching email composition."""
    if profile is None:
        return ''
    details = (profile.preferences or {}).get('application_details') or {}
    if not isinstance(details, dict):
        details = {}
    name = ' '.join(p.strip() for p in (details.get('first_name') or '', details.get('last_name') or '') if p.strip())
    return name or (profile.name or '').strip()


def attachment_filename(kind: str, language: str, applicant_name: str) -> str:
    """Attachment filename used for a prepared CV or cover letter PDF."""
    if kind == 'cv':
        label = 'Lebenslauf' if language == 'de' else 'CV'
    else:
        label = 'Anschreiben' if language == 'de' else 'Cover letter'
    clean_name = _header(applicant_name, 120)
    return _header(f'{label} - {clean_name}.pdf' if clean_name else f'{label}.pdf', 180) or f'{kind}.pdf'


_SINGLE_PDF_RE = re.compile(
    r'\b(?:'
    r'in\s+einer\s+(?:einzigen\s+|gemeinsamen\s+|zusammengeh(?:ö|oe)rigen\s+)?pdf(?:-?datei)?'
    r'|als\s+eine\s+(?:einzige\s+|gemeinsame\s+)?pdf(?:-?datei)?'
    r'|in\s+einem\s+(?:einzigen\s+|gemeinsamen\s+)?pdf'
    r'|in\s+einer\s+(?:einzigen\s+)?datei\s*\(\s*pdf\s*\)'
    r'|(?:as\s+a\s+|in\s+a\s+|in\s+)?(?:single|one)\s+(?:combined\s+|merged\s+)?pdf(?:\s+file)?'
    r')\b',
    re.I,
)
_POSTING_REF_RE = re.compile(
    r'\b(?:kennziffer|referenznummer|ref\.?-?nr\.?|stellen-?(?:id|nummer)|job-?id|reference\s+(?:number|code|id))'
    r'\s*(?::|#|\bis\b|\blautet\b)?\s*([A-Z0-9][A-Z0-9._/-]{1,31})\b',
    re.I,
)


def _email_posting_blocker(job: Job) -> str | None:
    """Return a manual-review reason when the posting has an email instruction auto-apply cannot satisfy."""
    if _SINGLE_PDF_RE.search(job.description or ''):
        return 'Posting requests a single combined PDF; apply manually.'
    return None


def _extract_posting_reference(description: str | None) -> str | None:
    """Extract an unambiguous alphanumeric job reference code (unique match with at least one digit)."""
    found: dict[str, str] = {}
    for match in _POSTING_REF_RE.finditer(description or ''):
        code = match.group(1).strip('.,;:')
        if any(ch.isdigit() for ch in code):
            found.setdefault(code.casefold(), code)
    return next(iter(found.values())) if len(found) == 1 else None


def compose_application_email_content(*, job_title: str, language: str, letter_body: dict | None,
                                      applicant_name: str,
                                      job_description: str = '') -> tuple[str, str]:
    """Deterministic (subject, plain-text body) shared by email sending and sent-application previews."""
    title = _header(job_title)
    clean_name = _header(applicant_name, 120)
    german = language == 'de'
    ref_code = _extract_posting_reference(job_description)
    prefix = 'Bewerbung als ' if german else 'Application for '
    ref_suffix = ''
    if ref_code and ref_code.casefold() not in title.casefold():
        ref_label = f'Kennziffer {ref_code}' if german else f'Ref. {ref_code}'
        ref_suffix = f' ({ref_label})'
    name_suffix = f' – {clean_name}' if clean_name and clean_name.casefold() not in title.casefold() else ''
    # Reserve space for prefix, reference number, and applicant name before truncating the title.
    reserved = len(prefix) + len(ref_suffix) + len(name_suffix)
    title_budget = max(20, 200 - reserved)
    trimmed_title = title[:title_budget].rstrip()
    subject = _header(f'{prefix}{trimmed_title}{ref_suffix}{name_suffix}', 200)
    body = letter_body if isinstance(letter_body, dict) else {}
    salutation = str((body.get('salutation') or {}).get('text') or '').strip() if isinstance(body.get('salutation'), dict) else ''
    email_text = str(body.get('email_body') or '').strip()
    prose_title = editorial.clean_job_title_for_prose(title) or title
    if german:
        greeting = salutation or 'Sehr geehrte Damen und Herren,'
        closing = 'Mit freundlichen Grüßen'
        opener = 'ich' if greeting.rstrip().endswith(',') else 'Ich'
        fallback_body = (
            f'{opener} bewerbe mich um die Stelle als {prose_title}.\n\n'
            'Meinen Lebenslauf und mein Anschreiben finden Sie im Anhang. '
            'Ich freue mich auf ein persönliches Gespräch.'
        )
    else:
        greeting = salutation or 'Dear Hiring Team,'
        closing = 'Kind regards,'
        fallback_body = (
            f'I am applying for the {prose_title} position.\n\n'
            'I have attached my CV and cover letter. '
            'I look forward to discussing the role with you.'
        )
    main_body = email_text or fallback_body
    signature = '\n'.join(part for part in (closing, clean_name) if part)
    text_body = f'{greeting}\n\n{main_body}\n\n{signature}\n'
    return subject, text_body


def build_application_email(*, from_address: str, to_address: str, job_title: str, language: str,
                            letter_body: dict | None, applicant_name: str,
                            files: dict[str, tuple[str, bytes]], message_id: str,
                            sent_at: datetime | None = None,
                            job_description: str = '') -> EmailMessage:
    """Plain-text application email with the CV and cover letter PDFs attached."""
    clean_from, clean_to, clean_id = _header(from_address), _header(to_address), _header(message_id)
    if not clean_from or not clean_to or not clean_id:
        raise ValueError('From, To and Message-ID must be set.')
    subject, text_body = compose_application_email_content(
        job_title=job_title, language=language, letter_body=letter_body,
        applicant_name=applicant_name, job_description=job_description,
    )
    msg_date = sent_at or utcnow()
    if msg_date.tzinfo is None:
        msg_date = msg_date.replace(tzinfo=timezone.utc)
    clean_name = _header(applicant_name, 120).replace('"', '').replace('<', '').replace('>', '').strip()
    msg = EmailMessage()
    msg['From'] = formataddr((clean_name, clean_from)) if clean_name else clean_from
    msg['Reply-To'] = clean_from
    msg['To'] = clean_to
    msg['Subject'] = subject
    msg['Date'] = format_datetime(msg_date)
    msg['Message-ID'] = clean_id
    msg.set_content(text_body, charset='utf-8')
    used_names: set[str] = set()
    ordered_keys = [k for k in ('cv', 'cover_letter') if k in files] + [
        k for k in files if k not in ('cv', 'cover_letter')
    ]
    for key in ordered_keys:
        filename, pdf = files[key]
        clean_filename = _header(filename, 180) or f'{key}.pdf'
        base_lower = clean_filename.casefold()
        if base_lower in used_names:
            stem = Path(clean_filename).stem
            suffix = Path(clean_filename).suffix or '.pdf'
            idx = 2
            while f'{stem}_{idx}{suffix}'.casefold() in used_names:
                idx += 1
            clean_filename = f'{stem}_{idx}{suffix}'
        used_names.add(clean_filename.casefold())
        msg.add_attachment(pdf, maintype='application', subtype='pdf', filename=clean_filename)
    return msg


MAX_EMAIL_EXTRA_ATTACHMENT_BYTES = 18 * 1024 * 1024


def _default_profile_attachments(session: Session, profile_id: int) -> tuple[dict[str, tuple[str, bytes]], dict[str, str]]:
    """Default profile PDF attachments (Arbeitszeugnisse, certificates, etc.) bounded for email/form delivery."""
    from hiring_scraper.app.profiles import ATTACHMENT_CATEGORY_NAMES
    rows = session.scalars(
        select(ProfileAttachment)
        .where(ProfileAttachment.profile_id == profile_id, ProfileAttachment.include_by_default.is_(True))
        .order_by(ProfileAttachment.id)
    ).all()
    files: dict[str, tuple[str, bytes]] = {}
    labels: dict[str, str] = {}
    total = 0
    for row in rows:
        blob = bytes(row.data)
        if total + len(blob) > MAX_EMAIL_EXTRA_ATTACHMENT_BYTES:
            continue
        total += len(blob)
        key = f'attachment_{row.id}'
        cat_en, cat_de = ATTACHMENT_CATEGORY_NAMES.get(row.category, ('Additional document', 'Weitere Unterlagen'))
        files[key] = (row.filename, blob)
        labels[key] = f'{cat_de} / {cat_en}: {row.label} ({row.filename})'
    return files, labels


def _email_snapshot(message: EmailMessage, filenames: dict[str, str]) -> dict[str, Any]:
    """Snapshot of the sent/previewed email (never includes sender or SMTP env values)."""
    text_part = message.get_body(preferencelist=('plain',))
    body_text = text_part.get_content() if text_part is not None else ''
    return {
        'subject': str(message['Subject'] or ''),
        'body': body_text,
        'attachments': dict(filenames),
    }


def _application_message(session: Session, row: AutoApplication, profile: UserProfile, job: Job,
                         from_address: str, *, sent_at: datetime | None = None) -> EmailMessage:
    name = _applicant_name(profile)
    meta = row.documents or {}
    approval = meta.get('approval') if isinstance(meta.get('approval'), dict) else None
    allow_user_origin = bool(approval and approval.get('allow_user_origin'))
    allow_editorial = approval is not None
    allowed_origins = ('ai', 'user') if allow_user_origin else ('ai',)
    language = meta.get('language') or 'en'
    labels = {'cv': 'cv', 'letter': 'cover_letter'}
    files: dict[str, tuple[str, bytes]] = {}
    letter_body = None
    for kind, key in labels.items():
        info = meta.get(kind) or {}
        doc = documents.get_version(session, row.profile_id, row.job_id, kind, int(info['version']))
        render = documents.get_render(session, row.profile_id, row.job_id, kind, int(info['version']), str(info['template']))
        pdf_ok = (render is not None and (
            application_pdf.export_verified(render.checks) if allow_editorial
            else application_pdf.auto_apply_verified(kind, getattr(render, 'pages', None), render.checks)
        ))
        if (doc is None or doc.origin not in allowed_origins or not pdf_ok
                or (not allow_editorial and _document_finding_issues(kind, doc))):
            raise RuntimeError(f'Prepared {kind} is unavailable.')
        letter_body = doc.body if kind == 'letter' else letter_body
        files[key] = (attachment_filename(kind, language, name), bytes(render.pdf))
    extra_files, _ = _default_profile_attachments(session, row.profile_id)
    files.update(extra_files)
    return build_application_email(
        from_address=from_address, to_address=row.target, job_title=job.title, language=language,
        letter_body=letter_body, applicant_name=name,
        files=files, message_id=row.message_id or make_msgid(domain=from_address.rsplit('@', 1)[-1]),
        sent_at=sent_at, job_description=job.description or '',
    )


def classify_smtp_error(error: BaseException) -> tuple[str, int | None]:
    """A fixed category and the numeric SMTP code; server text is never kept."""
    code = getattr(error, 'smtp_code', None)
    code = code if isinstance(code, int) else None
    if isinstance(error, (smtplib.SMTPAuthenticationError, smtplib.SMTPNotSupportedError)):
        return 'auth_failed', code
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return 'recipient_refused', next((v[0] for v in error.recipients.values() if isinstance(v, tuple)), None)
    if isinstance(error, smtplib.SMTPSenderRefused):
        return 'sender_refused', code
    if isinstance(error, smtplib.SMTPDataError):
        return 'data_error', code
    if isinstance(error, (TimeoutError, socket.timeout)):
        return 'timeout', None
    if isinstance(error, (smtplib.SMTPConnectError, smtplib.SMTPHeloError, smtplib.SMTPServerDisconnected, OSError)):
        return 'connect_failed', code
    return 'other', code


def format_smtp_error(error: BaseException) -> str:
    category, code = classify_smtp_error(error)
    return f'smtp:{category} ({code})' if code is not None else f'smtp:{category}'


def _smtp_connect(cfg: SmtpConfig):
    """Connect (TLS), EHLO and one AUTH attempt (PLAIN, else LOGIN). Plain socket timeouts bound every step."""
    context = ssl.create_default_context()
    if cfg.port == 465:
        server = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
    else:
        server = smtplib.SMTP(cfg.host, cfg.port, timeout=SMTP_TIMEOUT_SECONDS)
    try:
        server.ehlo()
        if cfg.port != 465:
            server.starttls(context=context)
            server.ehlo()
        if cfg.user and cfg.password:
            advertised = set(str((server.esmtp_features or {}).get('auth') or '').upper().split())
            mechanism = next((m for m in ('PLAIN', 'LOGIN') if m in advertised), None)
            if mechanism is None:
                raise smtplib.SMTPNotSupportedError('No PLAIN or LOGIN authentication.')
            server.user, server.password = cfg.user, cfg.password
            server.auth(mechanism, getattr(server, f'auth_{mechanism.lower()}'), initial_response_ok=True)
        return server
    except Exception:
        _smtp_close(server)
        raise


def _smtp_envelope(server, from_address: str, to_address: str) -> None:
    code, response = server.mail(from_address)
    if code != 250:
        raise smtplib.SMTPSenderRefused(code, response, from_address)
    code, response = server.rcpt(to_address)
    if code not in (250, 251):
        raise smtplib.SMTPRecipientsRefused({to_address: (code, response)})


def _smtp_close(server) -> None:
    if server is None:
        return
    try:
        server.quit()
    except Exception:  # noqa: BLE001
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass


def _smtp_rset(server) -> None:
    try:
        server.rset()
    except Exception:  # noqa: BLE001
        pass


# --- Email channel ------------------------------------------------------------------------

class _AbortBeforeData(Exception):
    """The read-only re-check right before DATA failed; ``reason`` is a fixed code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _load_job(session: Session, job_id: int | None) -> Job | None:
    if job_id is None:
        return None
    return session.scalars(select(Job).where(Job.id == job_id).options(
        joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company),
        selectinload(Job.locations),
    )).first()


def _recheck_ready_row(session: Session, row: AutoApplication, settings: AutoApplySettings,
                       now: datetime) -> tuple[str | None, UserProfile | None, Job | None]:
    """Gates, eligibility, reservation, approval and document freshness for a ready application.

    Returns ``(outcome, profile, job)``; an outcome means the row must not be sent now.
    """
    if row.mode == 'live':
        if not live_mode_allowed():
            return 'noop', None, None  # gated off on this server: leave live rows untouched
        if not settings.enabled or settings.mode != 'live':
            row.next_attempt_at, row.updated_at = now + timedelta(minutes=5), now
            append_log(row, 'system', 'Deferred: auto-apply is off or in dry run.')
            return 'deferred', None, None
        if getattr(settings, 'paused_at', None) is not None:
            _defer(row, 'circuit_breaker_paused', now)
            return 'deferred', None, None
    profile = session.get(UserProfile, row.profile_id)
    job = _load_job(session, row.job_id)
    if profile is None or job is None:
        return _skip(row, 'job_or_profile_missing', now), None, None
    check = check_eligibility(session, profile, job, settings, mode=row.mode, own_row=row)
    if not check.eligible:
        if check.reason in TRANSIENT_REASONS:
            _defer(row, check.reason, now)
            return 'deferred', None, None
        return _skip(row, check.reason, now), None, None
    if not _target_matches_row(row, check, settings) or sorted(check.company_keys) != sorted(row.company_keys or []):
        return _skip(row, 'target_changed', now), None, None
    if row.channel == 'email' and (email_blocker := _email_posting_blocker(job)):
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', email_blocker, None, now
        _reset_notification(row)
        append_log(row, 'system', email_blocker)
        return 'needs_manual', None, None

    meta = row.documents if isinstance(row.documents, dict) else {}
    approval = meta.get('approval') if isinstance(meta.get('approval'), dict) else None
    if approval is not None:
        approved_docs = _pinned_document_meta(approval.get('documents'))
        current = verified_documents(
            session, profile, job,
            allow_user_origin=bool(approval.get('allow_user_origin')),
            allow_editorial_findings=True,
        )
        if (current is None or approved_docs is None or current != approved_docs
                or approval.get('target') != row.target or approval.get('channel') != row.channel):
            updated_meta = {k: v for k, v in meta.items() if k != 'approval'}
            row.documents = updated_meta
            row.state = 'awaiting_approval'
            row.reason = 'Application changed after approval; review and approve again.'
            row.next_attempt_at, row.updated_at = None, now
            _reset_notification(row)
            append_log(row, 'system', row.reason)
            return 'awaiting_approval', None, None
        return None, profile, job

    if row.mode == 'live' and getattr(settings, 'require_approval', False):
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'awaiting_approval', None, None, now
        _reset_notification(row)
        append_log(row, 'system', 'Approval mode is enabled; review and approve before sending.')
        return 'awaiting_approval', None, None

    pinned = _pinned_document_meta(meta)
    if pinned is None or verified_documents(session, profile, job) != pinned:
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'preparing', 'documents_changed', None, now
        append_log(row, 'system', 'Documents changed before sending; preparing again.')
        return 'preparing', None, None
    return None, profile, job


def _blocked_before_data(factory, ledger_id: int, claim_token: str) -> str | None:
    """One read-only snapshot right before DATA: gates, our claim, and the full eligibility rules."""
    if not live_mode_allowed():
        return 'live_env_off'
    try:
        with factory() as session:
            try:
                session.connection(execution_options={'isolation_level': 'REPEATABLE READ',
                                                      'postgresql_readonly': True})
                session.execute(text('SET LOCAL statement_timeout = 5000'))
                settings = session.get(AutoApplySettings, 1)
                if settings is None or not settings.enabled or settings.mode != 'live':
                    return 'gate_closed'
                if getattr(settings, 'paused_at', None) is not None:
                    return 'circuit_breaker_paused'
                row = session.get(AutoApplication, ledger_id)
                if row is None or row.state != 'sending' or row.claim_token != claim_token:
                    return 'claim_lost'
                if row.channel == 'form' and not settings.form_automation:
                    return 'form_automation_off'
                profile, job = session.get(UserProfile, row.profile_id), _load_job(session, row.job_id)
                if profile is None or job is None:
                    return 'job_or_profile_missing'
                check = check_eligibility(session, profile, job, settings, mode='live', own_row=row)
                if not check.eligible:
                    return check.reason
                if not _target_matches_row(row, check, settings):
                    return 'target_changed'
                if row.channel == 'email' and _email_posting_blocker(job):
                    return 'email_instruction_unsupported'
                meta = row.documents if isinstance(row.documents, dict) else {}
                approval = meta.get('approval') if isinstance(meta.get('approval'), dict) else None
                if approval is not None:
                    approved_docs = _pinned_document_meta(approval.get('documents'))
                    current = verified_documents(
                        session, profile, job,
                        allow_user_origin=bool(approval.get('allow_user_origin')),
                        allow_editorial_findings=True,
                    )
                    if (current is None or approved_docs is None or current != approved_docs
                            or approval.get('target') != row.target or approval.get('channel') != row.channel):
                        return 'approval_invalidated'
                else:
                    if getattr(settings, 'require_approval', False):
                        return 'approval_required'
                    if row.channel == 'form' and verified_documents(session, profile, job) != _pinned_document_meta(meta):
                        return 'documents_changed'
                return None
            finally:
                session.rollback()
    except Exception:  # noqa: BLE001 - fail closed
        LOG.warning('Pre-DATA re-check failed for auto_application=%s', ledger_id)
        return 'recheck_failed'


def _send_failed_before_data(factory, ledger_id: int, claim_token: str | None, error: BaseException) -> str:
    """Nothing was transmitted: drop this attempt's receipts and put the row back to ``ready``."""
    with factory.begin() as session:
        acquire_authorise_lock(session)
        if claim_token:
            session.execute(delete(AutoApplySendReceipt).where(AutoApplySendReceipt.claim_token == claim_token))
        ours = and_(AutoApplication.state == 'ready', AutoApplication.send_attempted.is_(False))
        if claim_token:
            ours = or_(ours, and_(AutoApplication.state == 'sending', AutoApplication.claim_token == claim_token))
        row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id, ours).with_for_update())
        if row is None:
            return 'noop'
        row.state, row.send_attempted, row.claim_token, row.sending_started_at = 'ready', False, None, None
        if isinstance(error, _AbortBeforeData):
            row.updated_at = utcnow()
            row.next_attempt_at = row.updated_at + timedelta(minutes=5)
            append_log(row, 'system', f'Not sent: {error.reason} changed before DATA; deferred 5 minutes.')
            return 'deferred'
        record_transient_failure(row, format_smtp_error(error), fallback_state='ready')
        return row.state


def _save_sent_email_copy(factory, ledger_id: int, raw_message: bytes, *,
                          sent_at: datetime, imap_connect=None) -> str | None:
    """Best-effort IMAP APPEND into the Sent folder after SMTP accepted the application email.

    Runs outside any database lock and never changes the ``sent`` outcome if IMAP fails.
    """
    from hiring_scraper.auto_apply_inbox import ImapPollError, append_sent_email, sent_imap_config

    cfg = sent_imap_config()
    if cfg is None:
        return None
    saved_folder: str | None = None
    error_category: str | None = None
    try:
        saved_folder = append_sent_email(cfg, raw_message, sent_at=sent_at, connect=imap_connect)
    except ImapPollError as error:
        error_category = error.category
    except Exception:  # noqa: BLE001 - best-effort copy must never fail a completed send
        error_category = 'other'
    if error_category is not None:
        LOG.warning('Could not save sent email copy for auto_application=%s (imap:%s)', ledger_id, error_category)
        log_text = f'Sent copy could not be saved to IMAP Sent folder (imap:{error_category}).'
    else:
        log_text = f'Saved a copy to Sent folder ({saved_folder}).'
    try:
        with factory.begin() as session:
            row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
            if row is not None:
                append_log(row, 'system', log_text)
    except Exception:  # noqa: BLE001 - ledger log update is best-effort
        LOG.warning('Could not record sent-copy status for auto_application=%s', ledger_id)
    return saved_folder


def execute_email_application(ledger_id: int, *, session_factory=None, smtp_connect=None,
                              imap_connect=None) -> str:
    """Send one ready email row (dry run: build only).

    Order: re-check and build -> SMTP connect, AUTH, MAIL, RCPT -> under the authorise lock, re-check
    and commit ``sending`` + ``send_attempted`` + per-job receipts -> one read-only re-check -> DATA
    -> commit ``sent`` -> best-effort IMAP APPEND to the mailbox's Sent folder.
    No network I/O happens while the lock is held.
    """
    factory = session_factory or SessionLocal
    connect = smtp_connect or _smtp_connect
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = get_or_create_settings(session)
        row = session.scalar(select(AutoApplication).where(
            AutoApplication.id == ledger_id, AutoApplication.state == 'ready', AutoApplication.channel == 'email',
        ).with_for_update(skip_locked=True))
        if row is None:
            return 'noop'
        now = utcnow()
        outcome, profile, job = _recheck_ready_row(session, row, settings, now)
        if outcome:
            return outcome
        cfg = smtp_config()
        from_address = cfg.from_address if cfg else 'dry-run@radius.invalid'
        try:
            message = _application_message(session, row, profile, job, from_address, sent_at=now)
            raw_message = message.as_bytes(policy=email_policy.SMTP)
            name = _applicant_name(profile)
            lang = (row.documents or {}).get('language') or 'en'
            snapshot = _email_snapshot(message, {
                'cv': attachment_filename('cv', lang, name),
                'letter': attachment_filename('letter', lang, name),
            })
        except Exception as error:  # noqa: BLE001
            row.state, row.reason, row.updated_at = 'failed', f'Email construction failed ({type(error).__name__})', now
            append_log(row, 'error', row.reason)
            return 'failed'
        if row.mode != 'live':
            row.state, row.updated_at = 'dry_run_done', now
            row.reason = f'Dry run: would send email to {row.target} ({message["Subject"]}).'
            row.documents = {**(row.documents or {}), 'email_snapshot': snapshot}
            append_log(row, 'dry_run', row.reason)
            return 'dry_run_done'
        if cfg is None:
            _defer(row, 'smtp_not_configured', now)
            return 'deferred'
        row.message_id = message['Message-ID']  # persisted before contacting SMTP
        prepared = (row.target, dict(row.documents or {}))

    server = None
    claim_token: str | None = None
    data_started = False
    try:
        server = connect(cfg)
        _smtp_envelope(server, cfg.from_address, prepared[0])
        with factory.begin() as session:
            session.execute(text('SET LOCAL synchronous_commit = on'))
            acquire_authorise_lock(session)
            settings = get_or_create_settings(session)
            row = session.scalar(select(AutoApplication).where(
                AutoApplication.id == ledger_id, AutoApplication.state == 'ready').with_for_update())
            if row is None:
                return 'noop'
            now = utcnow()
            outcome, profile, job = _recheck_ready_row(session, row, settings, now)
            if outcome:
                return outcome
            if (row.target, dict(row.documents or {})) != prepared:
                row.next_attempt_at, row.updated_at = now + timedelta(minutes=1), now
                return 'deferred'
            claim_token = str(uuid.uuid4())
            row.state, row.send_attempted, row.claim_token = 'sending', True, claim_token
            row.sending_started_at = row.updated_at = now
            session.add_all(AutoApplySendReceipt(job_id=job_id, claim_token=claim_token, auto_application_id=row.id,
                                                 created_at=now)
                            for job_id in sorted(vacancy_scope(session, job)[1]))
            append_log(row, 'system', f'Sending email to {row.target} (Message-ID {row.message_id}).')
            profile_id, job_id = row.profile_id, row.job_id
        if (reason := _blocked_before_data(factory, ledger_id, claim_token)) is not None:
            raise _AbortBeforeData(reason)
        data_started = True
        code, response = server.data(raw_message)
        if code != 250:
            raise smtplib.SMTPDataError(code, response)
    except Exception as error:  # noqa: BLE001
        if not data_started:
            if server is not None:
                _smtp_rset(server)
            return _send_failed_before_data(factory, ledger_id, claim_token, error)
        reason = format_smtp_error(error)
        LOG.warning('Email send failed after DATA started for auto_application=%s: %s', ledger_id, reason)
        with factory.begin() as session:
            acquire_authorise_lock(session)
            row = session.scalar(select(AutoApplication).where(
                AutoApplication.id == ledger_id, AutoApplication.claim_token == claim_token).with_for_update())
            if row is not None:
                row.state, row.reason, row.claim_token, row.updated_at = 'uncertain', reason, None, utcnow()
                row.documents = {**(row.documents or {}), 'email_snapshot': snapshot}
                _reset_notification(row)
                append_log(row, 'error', f'{reason}; check your sent mail before deciding.')
                evaluate_circuit_breaker(session)
        return 'uncertain'
    finally:
        _smtp_close(server)

    with factory.begin() as session:
        acquire_authorise_lock(session)
        row = session.scalar(select(AutoApplication).where(
            AutoApplication.id == ledger_id, AutoApplication.claim_token == claim_token).with_for_update())
        now = utcnow()
        if row is not None:
            row.state, row.sent_at, row.reason, row.claim_token, row.updated_at = 'sent', now, None, None, now
            row.documents = {**(row.documents or {}), 'email_snapshot': snapshot}
            _reset_notification(row)
            append_log(row, 'system', 'Email sent.')
        mark_job_applied_on_sent(session, profile_id, job_id, now)
    _save_sent_email_copy(factory, ledger_id, raw_message, sent_at=now, imap_connect=imap_connect)
    return 'sent'


# --- Reminder digests for form-only jobs ------------------------------------------------------

def build_form_ready_notification_email(*, from_address: str, to_address: str, items: list[dict[str, Any]],
                                        message_id: str) -> EmailMessage:
    """Digest to the applicant's own address: title, company, score and apply link only."""
    count = len(items)
    msg = EmailMessage()
    msg['From'] = _header(from_address)
    msg['To'] = _header(to_address)
    msg['Subject'] = f'Radius: {count} application{"" if count == 1 else "s"} to complete'
    msg['Message-ID'] = _header(message_id)
    msg['Auto-Submitted'] = 'auto-generated'
    intro = f'{count} web-form application{" is" if count == 1 else "s are"} waiting for you to open and complete:'
    footer = 'Radius never opens or submits web forms. Complete each one, then mark it as sent in Radius.'
    lines, html_items = [intro, ''], []
    for index, item in enumerate(items, start=1):
        title = _header(item.get('title') or 'Untitled role', 300)
        company = _header(item.get('company') or 'Unknown company', 300)
        score = f' (match score: {int(item["score"])})' if item.get('score') is not None else ''
        url = item.get('apply_url') if apply_session.public_url(str(item.get('apply_url') or '')) else ''
        lines += [f'{index}. {title} — {company}{score}', *([f'   Apply: {url}'] if url else []), '']
        link = f'<br><a href="{html.escape(url, quote=True)}">Apply</a>' if url else ''
        html_items.append(f'<li><strong>{html.escape(title)}</strong> &mdash; {html.escape(company + score)}{link}</li>')
    msg.set_content('\n'.join([*lines, footer]) + '\n', charset='utf-8')
    msg.add_alternative(f'<!doctype html><html><body><p>{html.escape(intro)}</p><ol>{"".join(html_items)}</ol>'
                        f'<p>{html.escape(footer)}</p></body></html>', subtype='html', charset='utf-8')
    return msg


def _already_applied(session: Session, profile_id: int, job_ids: set[int], *, job: Job | None = None) -> bool:
    ids = sorted(job_ids)
    if (session.scalar(select(JobApplication.id).where(
        JobApplication.profile_id == profile_id, JobApplication.job_id.in_(ids), JobApplication.status != 'new',
    ).limit(1)) is not None or session.scalar(select(AutoApplySendReceipt.job_id).where(
        AutoApplySendReceipt.job_id.in_(ids)).limit(1)) is not None):
        return True
    if job is None:
        return False
    c_keys = tuple(job_company_keys(job))
    title_key = normalize_title(job.title)
    job_urls = _job_dedicated_urls(job)
    if not ((c_keys and title_key) or job_urls):
        return False
    tracked_apps = session.scalars(
        select(JobApplication)
        .where(JobApplication.profile_id == profile_id, JobApplication.status != 'new')
        .options(
            joinedload(JobApplication.job).joinedload(Job.employer_company),
            joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().all()
    if any(app.job is not None and _same_role_as_job(app.job, c_keys, title_key, job_urls) for app in tracked_apps):
        return True
    receipt_jobs = session.scalars(
        select(Job)
        .join(AutoApplySendReceipt, AutoApplySendReceipt.job_id == Job.id)
        .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company))
    ).unique().all()
    return any(_same_role_as_job(receipt_job, c_keys, title_key, job_urls) for receipt_job in receipt_jobs)


def _digest_reason(reason: str | None) -> str:
    if not reason:
        return ''
    if reason == FORM_READY:
        return 'Open the apply link to complete manually.'
    if reason == 'chatgpt_not_connected':
        return 'Waiting for ChatGPT to be connected in Settings.'
    if reason == 'form_automation_off':
        return 'Website automation is turned off.'
    return _header(reason, 300)


def _digest_overview(session: Session, profile_id: int, settings: AutoApplySettings, now: datetime) -> list[str]:
    since = now - timedelta(hours=24)
    discovered, active = session.execute(
        select(func.count(), func.count().filter(Job.is_active)).where(Job.first_seen_at.between(since, now))
    ).one()
    matched_new, high_new = session.execute(
        select(
            func.count().filter(ProfileJobMatch.match_score >= settings.min_score),
            func.count().filter(ProfileJobMatch.match_score >= settings.manual_score),
        )
        .select_from(Job)
        .join(ProfileJobMatch, and_(ProfileJobMatch.job_id == Job.id, ProfileJobMatch.profile_id == profile_id))
        .where(
            Job.is_active.is_(True),
            Job.first_seen_at.between(since, now),
            ProfileJobMatch.score_version == current_score_version(),
            ProfileJobMatch.match_tier.notin_(('pending', 'unscorable', 'unlikely')),
        )
    ).one()
    companies_checked = int(session.scalar(
        select(func.count(func.distinct(DiscoveryRun.company_id))).where(
            DiscoveryRun.status != 'running',
            DiscoveryRun.finished_at.between(since, now),
        )
    ) or 0)
    feeds_scanned = int(session.scalar(
        select(func.count(func.distinct(ScanRun.feed_id))).where(
            ScanRun.status != 'running',
            ScanRun.finished_at.between(since, now),
        )
    ) or 0)
    sends = dict(session.execute(
        select(AutoApplication.channel, func.count()).where(
            AutoApplication.profile_id == profile_id, AutoApplication.mode == 'live',
            AutoApplication.state == 'sent', AutoApplication.sent_at.between(since, now),
        ).group_by(AutoApplication.channel)
    ).all())
    inbox_counts = dict(session.execute(
        select(ApplicationEmail.kind, func.count()).where(
            ApplicationEmail.received_at.between(since, now),
        ).group_by(ApplicationEmail.kind)
    ).all())
    counts = ledger_counts(session, profile_id, settings)
    queue_parts = [
        f'{counts["queued"]} queued',
        f'{counts["preparing"]} preparing',
        f'{counts["ready"]} ready',
        f'{counts["awaiting_approval"]} awaiting approval',
        f'{counts["needs_manual"]} needs manual',
    ]
    if counts['uncertain']:
        queue_parts.append(f'{counts["uncertain"]} uncertain')
    if counts['failed']:
        queue_parts.append(f'{counts["failed"]} failed')
    overview = [
        f'New postings in the last 24 hours: {discovered} ({active} still active, '
        f'{matched_new} matching >= {settings.min_score}, {high_new} high matches >= {settings.manual_score})',
        f'Discovery & scans in the last 24 hours: {companies_checked} companies checked, {feeds_scanned} feeds scanned',
        f'Confirmed auto-sends in the last 24 hours: {sum(sends.values())} '
        f'({sends.get("email", 0)} by email, {sends.get("form", 0)} via website)',
        f'Live attempts today (UTC): {counts["sent_today"]}/{counts["daily_limit"]} including uncertain attempts',
        f'Auto-apply ({settings.mode.replace("_", " ")}): {", ".join(queue_parts)}',
    ]
    if inbox_counts:
        labels = (
            ('interview', 'interview', 'interviews'),
            ('acknowledgement', 'acknowledgement', 'acknowledgements'),
            ('rejection', 'rejection', 'rejections'),
            ('bounce', 'bounce', 'bounces'),
            ('other', 'other', 'other'),
        )
        reply_bits = [
            f'{inbox_counts[kind]} {singular if inbox_counts[kind] == 1 else plural}'
            for kind, singular, plural in labels
            if inbox_counts.get(kind)
        ]
        overview.append(
            f'Inbox replies in the last 24 hours: {sum(inbox_counts.values())} ({", ".join(reply_bits)})'
        )
    return overview


def build_update_digest_email(
    *,
    from_address: str,
    to_address: str,
    applied: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    needs_attention: list[dict[str, Any]],
    high_matches: list[dict[str, Any]],
    message_id: str,
    overview: list[str] | None = None,
) -> EmailMessage:
    """Batched job update email to the applicant's own address: applied, failed, attention, high matches."""
    parts = []
    if applied:
        parts.append(f'{len(applied)} applied')
    if failed:
        parts.append(f'{len(failed)} failed/check status')
    if needs_attention:
        parts.append(f'{len(needs_attention)} need{"s" if len(needs_attention) == 1 else ""} attention')
    if high_matches:
        parts.append(f'{len(high_matches)} high match{"" if len(high_matches) == 1 else "es"}')
    summary = ', '.join(parts) or 'updates'

    msg = EmailMessage()
    msg['From'] = _header(from_address)
    msg['To'] = _header(to_address)
    msg['Subject'] = f'Radius job update: {summary}'
    msg['Date'] = format_datetime(utcnow())
    msg['Message-ID'] = _header(message_id)
    msg['Auto-Submitted'] = 'auto-generated'

    sections: list[tuple[str, str, list[dict[str, Any]]]] = [
        ('Applied', 'Applications submitted automatically:', applied),
        ('Failed / Check status', 'Applications that failed or need status verification before retrying:', failed),
        ('Needs your attention', 'Applications paused for your input or manual completion:', needs_attention),
        ('High match scores', 'Strong matches left for you to apply personally:', high_matches),
    ]
    lines = ['Radius job update', '']
    html_sections = ['<h2>Radius job update</h2>']
    if overview:
        lines.extend([*overview, ''])
        html_sections.append('<ul>' + ''.join(f'<li>{html.escape(line)}</li>' for line in overview) + '</ul>')

    for heading, subtitle, items in sections:
        if not items:
            continue
        lines.append(f'{heading} ({len(items)}) — {subtitle}')
        html_items = []
        for index, item in enumerate(items, start=1):
            title = _header(item.get('title') or 'Untitled role', 300)
            company = _header(item.get('company') or 'Unknown company', 300)
            meta_bits = [_header(item['location'], 120)] if item.get('location') else []
            if item.get('sent_at'):
                meta_bits.append(item['sent_at'].astimezone(timezone.utc).strftime('sent %Y-%m-%d %H:%M UTC'))
            if item.get('score') is not None:
                meta_bits.append(f'match score: {int(item["score"])}')
            if item.get('channel'):
                meta_bits.append('website' if item['channel'] == 'form' else str(item['channel']))
            if item.get('status_label'):
                meta_bits.append(str(item['status_label']))
            meta = f' ({", ".join(meta_bits)})' if meta_bits else ''
            reason = _digest_reason(item.get('reason'))
            raw_url = str(item.get('apply_url') or '')
            url = raw_url if apply_session.public_url(raw_url) else ''
            lines.append(f'{index}. {title} — {company}{meta}')
            if reason:
                lines.append(f'   Note: {reason}')
            if url:
                lines.append(f'   Link: {url}')
            detail_html = f'<br><span>{html.escape(reason)}</span>' if reason else ''
            link_html = f'<br><a href="{html.escape(url, quote=True)}">Open link</a>' if url else ''
            html_items.append(
                f'<li><strong>{html.escape(title)}</strong> &mdash; {html.escape(company + meta)}'
                f'{detail_html}{link_html}</li>'
            )
        lines.append('')
        html_sections.append(
            f'<h3>{html.escape(heading)} ({len(items)})</h3>'
            f'<p>{html.escape(subtitle)}</p>'
            f'<ol>{"".join(html_items)}</ol>'
        )

    footer = 'Review details, resolve uncertain items, or adjust your digest schedule in Radius Settings.'
    lines.append(footer)
    html_sections.append(f'<p>{html.escape(footer)}</p>')
    msg.set_content('\n'.join(lines) + '\n', charset='utf-8')
    msg.add_alternative(f'<!doctype html><html><body>{"".join(html_sections)}</body></html>',
                        subtype='html', charset='utf-8')
    return msg


def _public_job_link(job: Job) -> str:
    for candidate in ((job.raw_metadata or {}).get('apply_url'), job.url):
        if isinstance(candidate, str) and apply_session.public_url(candidate.strip()):
            return candidate.strip()
    return ''


def _high_match_digest_candidates(
    session: Session,
    profile_id: int,
    settings: AutoApplySettings,
    now: datetime,
    *,
    exclude_job_ids: set[int],
    exclude_role_keys: set[str] | None = None,
) -> tuple[list[dict[str, Any]], set[int], datetime | None]:
    """Top active, unnotified high-match jobs (>= manual_score) left for the applicant."""
    notified = select(AutoApplyNotifiedJob.job_id).where(AutoApplyNotifiedJob.job_id == ProfileJobMatch.job_id).exists()
    tracked = select(JobApplication.id).where(
        JobApplication.profile_id == profile_id, JobApplication.job_id == ProfileJobMatch.job_id,
        JobApplication.status != 'new',
    ).exists()
    receipted = select(AutoApplySendReceipt.job_id).where(
        AutoApplySendReceipt.job_id == ProfileJobMatch.job_id,
    ).exists()
    stmt = (
        select(Job, ProfileJobMatch.match_score)
        .join(ProfileJobMatch, and_(ProfileJobMatch.job_id == Job.id, ProfileJobMatch.profile_id == profile_id))
        .where(
            Job.is_active.is_(True),
            ProfileJobMatch.match_score >= settings.manual_score,
            ProfileJobMatch.match_tier.notin_(('pending', 'unscorable', 'unlikely')),
            ProfileJobMatch.score_version == current_score_version(),
            not_(notified),
            not_(tracked),
            not_(receipted),
        )
        .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company))
        .order_by(ProfileJobMatch.match_score.desc(), ProfileJobMatch.job_id.desc())
        .limit(DIGEST_HIGH_MATCH_LIMIT * 2)
    )
    items: list[dict[str, Any]] = []
    seen_jobs: set[int] = set(exclude_job_ids)
    seen_roles: set[str] = set(exclude_role_keys or ())
    notified_ids: set[int] = set()
    oldest_at: datetime | None = None
    for job, score in session.execute(stmt).unique().all():
        if len(items) >= DIGEST_HIGH_MATCH_LIMIT:
            break
        if expiry(job)['expired']:
            continue
        if is_linkedin_url(job.url) or is_linkedin_url((job.raw_metadata or {}).get('apply_url')):
            continue
        job_ids = vacancy_scope(session, job)[1]
        role_keys = _digest_role_keys(job)
        if (not job_ids or seen_jobs & job_ids or (role_keys and seen_roles & role_keys)
                or _already_applied(session, profile_id, job_ids, job=job)
                or session.scalar(select(AutoApplyNotifiedJob.job_id).where(
                    AutoApplyNotifiedJob.job_id.in_(sorted(job_ids))).limit(1)) is not None):
            continue
        seen_jobs |= job_ids
        seen_roles |= role_keys
        notified_ids |= job_ids
        ts = job.first_seen_at
        if ts is not None and (oldest_at is None or ts < oldest_at):
            oldest_at = ts
        items.append({
            'title': job.title,
            'company': job_company_name(job),
            'score': int(score),
            'location': job.location_text,
            'apply_url': _public_job_link(job),
        })
    return items, notified_ids, oldest_at


def send_update_digest_once(
    *,
    session_factory=None,
    smtp_connect=None,
    respect_interval: bool = False,
) -> dict[str, int]:
    """Send ONE batched update email covering applied, failed/uncertain, needs_manual, and high matches.

    When ``respect_interval`` is True (used by the worker), batches are sent at most once every
    ``digest_interval_hours`` (default 12 h) and never fire single-job drip emails immediately.
    """
    empty = {'sent': 0, 'applied': 0, 'failed': 0, 'needs_attention': 0, 'high_matches': 0}
    cfg = smtp_config()
    if cfg is None:
        return empty
    factory = session_factory or SessionLocal
    claimed_at = utcnow()
    claimed_rows: list[int] = []
    notified_job_ids: set[int] = set()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        to_address = notify_to_address(session, log=True) if settings is not None and settings.enabled else None
        if to_address is None:
            return empty
        interval = timedelta(hours=max(1, int(settings.digest_interval_hours or DEFAULT_DIGEST_INTERVAL_HOURS)))
        if respect_interval:
            if settings.digest_last_sent_at is not None and claimed_at - settings.digest_last_sent_at < interval:
                return empty
            if (settings.digest_last_attempt_at is not None
                    and claimed_at - settings.digest_last_attempt_at < DIGEST_FAILURE_BACKOFF):
                return empty

        rows = session.scalars(
            select(AutoApplication).where(
                AutoApplication.state.in_(DIGEST_REPORTABLE_STATES),
                AutoApplication.notified_at.is_(None),
                AutoApplication.notify_attempts < MAX_NOTIFY_ATTEMPTS,
                or_(AutoApplication.notify_next_attempt_at.is_(None), AutoApplication.notify_next_attempt_at <= claimed_at),
                or_(AutoApplication.notify_claimed_at.is_(None), AutoApplication.notify_claimed_at <= claimed_at - NOTIFY_LEASE),
            ).order_by(AutoApplication.created_at, AutoApplication.id).limit(DIGEST_LEDGER_LIMIT)
            .with_for_update(skip_locked=True)
        ).all()

        applied: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        needs_attention: list[dict[str, Any]] = []
        candidate_rows: list[AutoApplication] = []
        seen_form_ready_jobs: set[int] = set()
        seen_section_vacancies: set[tuple[str, str]] = set()
        ledger_job_ids: set[int] = set()
        ledger_role_keys: set[str] = set()
        oldest_pending: datetime | None = None

        for row in rows:
            job = _load_job(session, row.job_id)
            canonical_key, job_ids, _ = vacancy_scope(session, job) if job is not None else (row.vacancy_key, set(), set())
            ledger_job_ids |= job_ids
            if job is not None:
                ledger_role_keys |= _digest_role_keys(job)
            if row.state == 'needs_manual' and row.reason == FORM_READY:
                if (not job_ids or seen_form_ready_jobs & job_ids or _already_applied(session, row.profile_id, job_ids, job=job)
                        or session.scalar(select(AutoApplyNotifiedJob.job_id).where(
                            AutoApplyNotifiedJob.job_id.in_(sorted(job_ids))).limit(1)) is not None):
                    row.notified_at, row.notify_skipped = claimed_at, True
                    continue
                seen_form_ready_jobs |= job_ids
                notified_job_ids |= job_ids

            section_keys = {(row.state, row.vacancy_key), (row.state, canonical_key)}
            if job is not None:
                section_keys.update((row.state, key) for key in _digest_role_keys(job))
            if section_keys & seen_section_vacancies:
                row.notified_at, row.notify_skipped = claimed_at, True
                continue
            seen_section_vacancies |= section_keys

            score = row.planned_score
            if score is None and job is not None:
                score = session.scalar(select(ProfileJobMatch.match_score).where(
                    ProfileJobMatch.profile_id == row.profile_id, ProfileJobMatch.job_id == job.id))
            title = job.title if job is not None else 'Job no longer available'
            company = job_company_name(job) if job is not None else 'Unknown company'
            apply_url = row.target if row.channel == 'form' and apply_session.public_url(row.target) else (
                _public_job_link(job) if job is not None else ''
            )
            entry = {
                'title': title,
                'company': company,
                'score': score,
                'channel': row.channel,
                'reason': row.reason,
                'location': job.location_text if job else None,
                'apply_url': apply_url,
            }
            if row.state == 'sent':
                entry['sent_at'] = row.sent_at
                entry['apply_url'] = ''
                applied.append(entry)
            elif row.state in ('failed', 'uncertain'):
                entry['status_label'] = 'Check status' if row.state == 'uncertain' else 'Failed'
                failed.append(entry)
            else:
                needs_attention.append(entry)
            candidate_rows.append(row)
            row_ts = row.sent_at or row.updated_at or row.created_at
            if row_ts is not None and (oldest_pending is None or row_ts < oldest_pending):
                oldest_pending = row_ts

        profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
        high_matches: list[dict[str, Any]] = []
        high_match_job_ids: set[int] = set()
        if profile is not None:
            high_matches, high_match_job_ids, oldest_high = _high_match_digest_candidates(
                session, profile.id, settings, claimed_at,
                exclude_job_ids=ledger_job_ids, exclude_role_keys=ledger_role_keys,
            )
            if oldest_high is not None and (oldest_pending is None or oldest_high < oldest_pending):
                oldest_pending = oldest_high

        total_items = len(applied) + len(failed) + len(needs_attention) + len(high_matches)
        if total_items == 0:
            return empty
        if respect_interval and settings.digest_last_sent_at is None:
            if oldest_pending is not None and claimed_at - oldest_pending < interval:
                return empty

        for row in candidate_rows:
            row.notify_claimed_at = claimed_at
            claimed_rows.append(row.id)
        notified_job_ids |= high_match_job_ids
        message_id = f'<radius-notify.{uuid.uuid4()}@{cfg.from_address.rsplit("@", 1)[1]}>'
        session.add(AutoApplyNotification(message_id=message_id, sent_at=claimed_at))  # the inbox ignores it
        message = build_update_digest_email(
            from_address=cfg.from_address, to_address=to_address,
            applied=applied, failed=failed, needs_attention=needs_attention,
            high_matches=high_matches, message_id=message_id,
            overview=_digest_overview(session, profile.id, settings, claimed_at) if profile else None,
        )

    server = None
    try:
        server = (smtp_connect or _smtp_connect)(cfg)
        _smtp_envelope(server, cfg.from_address, to_address)
        code, response = server.data(message.as_bytes(policy=email_policy.SMTP))
        if code != 250:
            raise smtplib.SMTPDataError(code, response)
        error = None
    except Exception as exc:  # noqa: BLE001
        error = exc
    finally:
        _smtp_close(server)

    with factory.begin() as session:
        acquire_authorise_lock(session)
        now = utcnow()
        settings = session.get(AutoApplySettings, 1)
        if settings is not None:
            settings.digest_last_attempt_at = now
            if error is None:
                settings.digest_last_sent_at = now
        if claimed_rows:
            rows = session.scalars(select(AutoApplication).where(
                AutoApplication.id.in_(sorted(claimed_rows)), AutoApplication.notify_claimed_at == claimed_at,
                AutoApplication.notified_at.is_(None),
            ).with_for_update()).all()
            for row in rows:
                row.notify_claimed_at = None
                if error is None:
                    row.notified_at, row.notify_skipped = now, False
                else:
                    row.notify_attempts = int(row.notify_attempts or 0) + 1
                    row.notify_next_attempt_at = now + NOTIFY_RETRY_BACKOFF[
                        min(row.notify_attempts, len(NOTIFY_RETRY_BACKOFF)) - 1
                    ]
        if error is None and notified_job_ids:
            session.execute(dialect_insert(session)(AutoApplyNotifiedJob).values(
                [{'job_id': job_id, 'notified_at': now} for job_id in sorted(notified_job_ids)]
            ).on_conflict_do_nothing())
    if error is not None:
        LOG.warning('update_digest_failed (%s)', format_smtp_error(error))
        return empty
    return {
        'sent': total_items,
        'applied': len(applied),
        'failed': len(failed),
        'needs_attention': len(needs_attention),
        'high_matches': len(high_matches),
    }


def send_form_ready_notifications_once(*, session_factory=None, smtp_connect=None,
                                       respect_interval: bool = False) -> int:
    """Send one batched job update digest and return the total items included."""
    return send_update_digest_once(
        session_factory=session_factory, smtp_connect=smtp_connect, respect_interval=respect_interval,
    )['sent']


def notification_status(row: AutoApplication, notify_configured: bool) -> str | None:
    if row.state not in DIGEST_REPORTABLE_STATES:
        return None
    if row.notified_at is not None:
        return 'skipped' if row.notify_skipped else 'sent'
    if not notify_configured:
        return 'not_configured'
    return 'failed' if int(row.notify_attempts or 0) >= MAX_NOTIFY_ATTEMPTS else 'pending'


# --- Worker steps -------------------------------------------------------------------------

def reconcile_sending_once(*, session_factory=None) -> int:
    """``sending`` rows older than 45 minutes become ``uncertain`` (never retried automatically)."""
    factory = session_factory or SessionLocal
    now = utcnow()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        rows = session.scalars(select(AutoApplication).where(
            AutoApplication.state == 'sending',
            func.coalesce(AutoApplication.sending_started_at, AutoApplication.updated_at) <= now - SENDING_LEASE,
        ).with_for_update(skip_locked=True)).all()
        for row in rows:
            row.state, row.claim_token, row.updated_at = 'uncertain', None, now
            row.reason = 'Sending did not finish; check your sent mail before deciding.'
            _reset_notification(row)
            append_log(row, 'system', 'Stale sending row marked uncertain (never retried automatically).')
        return len(rows)


def _planner_candidates(session: Session, profile_id: int, settings: AutoApplySettings, mode: str,
                        cursor: tuple[int, int] | None) -> list[tuple[Job, int]]:
    """Score-band candidates after ``cursor`` (score desc, job id desc) without a blocking ledger row."""
    blocking = select(AutoApplication.id).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.job_id == ProfileJobMatch.job_id,
        _ledger_row_blocks_vacancy(mode),
    ).exists()
    tracked = select(JobApplication.id).where(
        JobApplication.profile_id == profile_id, JobApplication.job_id == ProfileJobMatch.job_id,
        JobApplication.status != 'new',
    ).exists()
    stmt = (
        select(Job, ProfileJobMatch.match_score)
        .join(ProfileJobMatch, and_(ProfileJobMatch.job_id == Job.id, ProfileJobMatch.profile_id == profile_id))
        .where(
            Job.is_active.is_(True),
            ProfileJobMatch.match_score >= settings.min_score,
            ProfileJobMatch.match_score < settings.manual_score,
            ProfileJobMatch.match_tier.notin_(('pending', 'unscorable', 'unlikely')),
            ProfileJobMatch.score_version == current_score_version(),
            ~blocking, ~tracked,
        )
        .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company),
                 selectinload(Job.locations))
        .order_by(ProfileJobMatch.match_score.desc(), ProfileJobMatch.job_id.desc())
        .limit(PLAN_BATCH_LIMIT)
    )
    if cursor is not None:
        stmt = stmt.where(tuple_(ProfileJobMatch.match_score, ProfileJobMatch.job_id) < cursor)
    return [(job, int(score)) for job, score in session.execute(stmt).unique().all()]


def plan_candidates_once(*, session_factory=None) -> int:
    """Queue eligible jobs (at most 5 in flight), walking the score band with a rotating cursor."""
    factory = session_factory or SessionLocal
    planned = 0
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.scalar(select(AutoApplySettings).where(AutoApplySettings.id == 1).with_for_update())
        if settings is None or not settings.enabled:
            return 0
        profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
        if profile is None or profile_match_index_stale(profile):
            return 0
        mode = effective_mode(settings.mode)
        budget = MAX_IN_FLIGHT - int(session.scalar(select(func.count()).select_from(AutoApplication).where(
            AutoApplication.profile_id == profile.id, AutoApplication.mode == mode,
            AutoApplication.state.in_(IN_FLIGHT_STATES))) or 0)
        if budget <= 0:
            return 0
        cursor = None
        if settings.planner_cursor_score is not None and settings.planner_cursor_job_id is not None:
            cursor = (int(settings.planner_cursor_score), int(settings.planner_cursor_job_id))
        candidates = _planner_candidates(session, profile.id, settings, mode, cursor)
        if not candidates and cursor is not None:
            candidates = _planner_candidates(session, profile.id, settings, mode, None)  # wrap around
        last = None
        if candidates:
            index_vacancy_identities(session, [job.id for job, _ in candidates])
        now = utcnow()
        for job, score in candidates:
            last = (score, job.id)
            result = check_eligibility(session, profile, job, settings, mode=mode)
            if result.eligible:
                state, reason, text_ = 'queued', None, f'Queued ({mode}, {result.channel}, score {score}).'
            elif result.reason == 'ambiguous_channel':
                state, reason, text_ = 'needs_manual', 'ambiguous_channel', 'No unambiguous email or form; apply manually.'
            else:
                continue  # not persisted; re-evaluated on a later pass
            try:
                with session.begin_nested():
                    session.add(AutoApplication(
                        profile_id=profile.id, job_id=job.id, vacancy_key=result.vacancy_key or f'job:{job.id}',
                        company_keys=list(result.company_keys), channel=result.channel or 'form',
                        target=result.target or job.url or '', mode=mode, state=state, reason=reason,
                        planned_score=score, log=[{'at': now.isoformat(), 'kind': 'system', 'text': text_}],
                        created_at=now, updated_at=now,
                    ))
            except IntegrityError:
                continue  # the unique live index already holds this vacancy
            if state == 'queued':
                planned += 1
                budget -= 1
                if budget <= 0:
                    break
        exhausted = not candidates or (len(candidates) < PLAN_BATCH_LIMIT and last == (candidates[-1][1], candidates[-1][0].id))
        settings.planner_cursor_score, settings.planner_cursor_job_id = (None, None) if exhausted else last
    return planned


def advance_preparing_once(*, session_factory=None) -> int:
    """Advance up to five queued/preparing rows toward ready (or form_ready)."""
    factory = session_factory or SessionLocal
    now = utcnow()
    to_enqueue: list[dict] = []
    advanced = 0
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.enabled:
            return 0
        due = or_(AutoApplication.next_attempt_at.is_(None), AutoApplication.next_attempt_at <= now)
        filters = [AutoApplication.state.in_(('queued', 'preparing')),
                   or_(due,
                       and_(AutoApplication.state == 'preparing',
                            AutoApplication.reason.startswith('PDF render failed for ')))]
        if not live_mode_allowed():
            filters.append(AutoApplication.mode == 'dry_run')
        rows = session.scalars(select(AutoApplication).where(*filters)
                               # Due work comes first; otherwise rotate PDF checks
                               # by the last visit so waiting rows cannot monopolise a batch.
                               .order_by(case((due, 0), else_=1),
                                         case((due, AutoApplication.created_at), else_=AutoApplication.updated_at),
                                         AutoApplication.id)
                               .limit(5).with_for_update(skip_locked=True)).all()
        for row in rows:
            before = (row.state, row.reason)
            profile, job = session.get(UserProfile, row.profile_id), _load_job(session, row.job_id)
            if profile is None or job is None:
                _skip(row, 'job_or_profile_missing', now)
            else:
                check = check_eligibility(session, profile, job, settings, mode=row.mode, own_row=row)
                if not check.eligible and check.reason in TRANSIENT_REASONS:
                    row.state = 'preparing'
                    _defer(row, check.reason, now)
                elif not check.eligible:
                    _skip(row, check.reason, now)
                elif not _target_matches_row(row, check, settings):
                    _skip(row, 'target_changed', now)
                elif (spec := advance_documents(session, profile, job, row)) is not None:
                    to_enqueue.append(spec)
            advanced += (row.state, row.reason) != before
    for spec in to_enqueue:
        try:
            application_preparation_queue.enqueue_task(
                spec['profile_id'], spec['job_id'], 'prepare',
                {'job_id': spec['job_id'], 'language': spec['language'], 'mode': 'full',
                 'model': codex_runtime.selected_model() or ''},
                automatic=True, extra={'base_revisions': spec['revisions']},
            )
        except (HTTPException, application_preparation_queue.TaskError) as error:
            LOG.info('Auto-apply preparation enqueue deferred job=%s (%s)', spec['job_id'], type(error).__name__)
    return advanced


def _pinned_form_documents(session: Session, row: AutoApplication, applicant_name: str
                           ) -> tuple[dict[str, tuple[str, bytes]], str, str, str, dict[str, str]]:
    """Load the exact verified CV and letter pinned on ``row.documents`` for website submission."""
    from hiring_scraper.app import apply_sessions

    meta = row.documents if isinstance(row.documents, dict) else {}
    approval = meta.get('approval') if isinstance(meta.get('approval'), dict) else None
    allow_user_origin = bool(approval and approval.get('allow_user_origin'))
    allow_editorial = approval is not None
    allowed_origins = ('ai', 'user') if allow_user_origin else ('ai',)
    language = meta.get('language') if isinstance(meta.get('language'), str) and meta.get('language') else 'en'
    files: dict[str, tuple[str, bytes]] = {}
    letter_text = ''
    cv_summary = ''
    for kind, key in (('cv', 'cv'), ('letter', 'cover_letter')):
        pinned = _document_meta_entry(meta, kind)
        if pinned is None or row.job_id is None:
            return {}, '', '', language, {}
        version, template = pinned
        doc = documents.get_version(session, row.profile_id, row.job_id, kind, version)
        render = documents.get_render(session, row.profile_id, row.job_id, kind, version, template)
        pdf_ok = (render is not None and (
            application_pdf.export_verified(render.checks) if allow_editorial
            else application_pdf.auto_apply_verified(kind, getattr(render, 'pages', None), render.checks)
        ))
        if (doc is None or doc.origin not in allowed_origins or not pdf_ok
                or (not allow_editorial and _document_finding_issues(kind, doc))):
            return {}, '', '', language, {}
        if kind == 'letter':
            letter_text = apply_sessions._letter_text(doc.body)
        else:
            cv_summary = apply_sessions._cv_text(doc.body)
        files[key] = (attachment_filename(kind, language, applicant_name), bytes(render.pdf))
    extra_files, extra_labels = _default_profile_attachments(session, row.profile_id)
    files.update(extra_files)
    return files, letter_text, cv_summary, language, extra_labels


def _sanitize_form_audit(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    uploaded = [str(item)[:40] for item in (raw.get('uploaded_documents') or ()) if isinstance(item, str)][:10]
    confirmation = str(raw.get('confirmation') or '').strip()[:500] or None
    actions: list[dict[str, str]] = []
    for entry in (raw.get('actions') or ())[-60:]:
        if not isinstance(entry, dict):
            continue
        actions.append({
            'at': str(entry.get('at') or '')[:40],
            'kind': str(entry.get('kind') or '')[:24],
            'text': str(entry.get('text') or '')[:400],
        })
    return {'uploaded_documents': uploaded, 'confirmation': confirmation, 'actions': actions}


def execute_form_application(ledger_id: int, *, session_factory=None, smtp_connect=None, imap_connect=None) -> str:
    """Reserve one website attempt before opening Chromium; never retry an ambiguous outcome.

    When the web form did not complete before submission (``attempted=False``) and an unambiguous
    employer email is available (and not forbidden by the posting), falls back to sending via email.
    """
    from hiring_scraper.app import apply_sessions, auto_apply_browser

    factory = session_factory or SessionLocal
    with factory.begin() as session:
        session.execute(text('SET LOCAL synchronous_commit = on'))
        acquire_authorise_lock(session)
        settings = get_or_create_settings(session)
        row = session.scalar(select(AutoApplication).where(
            AutoApplication.id == ledger_id, AutoApplication.state == 'ready', AutoApplication.channel == 'form',
        ).with_for_update(skip_locked=True))
        if row is None or not settings.form_automation:
            return 'noop'
        now = utcnow()
        outcome, profile, job = _recheck_ready_row(session, row, settings, now)
        if outcome:
            return outcome
        if row.mode != 'live':
            row.state, row.updated_at = 'dry_run_done', now
            row.reason = 'Dry run: would complete the website application, including required account and terms. No website opened.'
            append_log(row, 'dry_run', row.reason)
            return 'dry_run_done'
        if not codex_runtime.status()['enabled']:
            _defer(row, 'chatgpt_not_connected', now)
            return 'deferred'
        name = _applicant_name(profile)
        files, letter, cv_summary, language, document_labels = _pinned_form_documents(session, row, name)
        if not {'cv', 'cover_letter'}.issubset(files):
            row.state, row.reason = 'preparing', 'documents_changed'
            return 'preparing'
        context = {
            **apply_sessions._context(profile, job, letter, cv_text=cv_summary, language=language),
            'locale': 'de-DE' if language == 'de' else 'en-GB',
        }
        claim = str(uuid.uuid4())
        row.state, row.send_attempted, row.claim_token = 'sending', True, claim
        row.sending_started_at = row.updated_at = now
        session.add_all(AutoApplySendReceipt(job_id=job_id, claim_token=claim, auto_application_id=row.id,
                                             created_at=now) for job_id in sorted(vacancy_scope(session, job)[1]))
        append_log(row, 'system', 'Website application reserved; starting automatic completion.')
        browser_args = {'profile_id': profile.id, 'job_id': job.id, 'url': row.target, 'title': job.title,
                        'context': context, 'files': files, 'document_labels': document_labels}

    try:
        result = auto_apply_browser.run_application(
            **browser_args, authorise=lambda: _blocked_before_data(factory, ledger_id, claim))
    except Exception as error:  # noqa: BLE001 - a crashed browser may already have submitted
        result = {'submitted': False, 'attempted': True,
                  'reason': f'Browser stopped ({type(error).__name__}); check the employer portal before retrying.'}
    fallback_to_email = False
    with factory.begin() as session:
        acquire_authorise_lock(session)
        row = session.scalar(select(AutoApplication).where(
            AutoApplication.id == ledger_id, AutoApplication.state == 'sending',
            AutoApplication.claim_token == claim).with_for_update())
        if row is None:
            return 'noop'
        now = utcnow()
        row.updated_at, row.claim_token = now, None
        audit = _sanitize_form_audit(result.get('audit'))
        if audit is not None:
            row.documents = {**(row.documents or {}), 'form_audit': audit}
        if result.get('submitted'):
            row.state, row.sent_at, row.reason = 'sent', now, None
            _reset_notification(row)
            append_log(row, 'system', f'Website application received: {str(result.get("reason") or "")[:400]}')
            mark_job_applied_on_sent(session, row.profile_id, row.job_id, now)
        elif result.get('attempted', True):
            row.state, row.reason = 'uncertain', str(result.get('reason') or 'Submission outcome unknown.')[:1500]
            _reset_notification(row)
            append_log(row, 'system', row.reason)
            evaluate_circuit_breaker(session)
        else:
            form_reason = str(result.get('reason') or 'Website requires your input.')[:1500]
            settings = get_or_create_settings(session)
            job = _load_job(session, row.job_id)
            fallback_email = None
            if (job is not None and 'email' in (settings.channels or ()) and smtp_config() is not None
                    and not _email_posting_blocker(job)):
                browser_texts = [
                    form_reason,
                    *(str(item) for item in (result.get('page_emails') or ())),
                    *(str(a.get('text') or '') for a in (audit or {}).get('actions', ()) if a.get('kind') == 'agent'),
                ]
                fallback_email = fallback_application_email(
                    job, browser_texts=browser_texts, own=own_addresses(session),
                )
            if fallback_email is not None:
                original_target = row.target
                session.execute(delete(AutoApplySendReceipt).where(AutoApplySendReceipt.claim_token == claim))
                meta = dict(row.documents or {})
                meta['email_fallback'] = {
                    'target': fallback_email,
                    'from_target': original_target,
                    'from_form_reason': form_reason[:400],
                }
                if isinstance(meta.get('approval'), dict):
                    meta['approval'] = {**meta['approval'], 'channel': 'email', 'target': fallback_email}
                row.documents = meta
                row.channel = 'email'
                row.target = fallback_email
                row.state = 'ready'
                row.reason = None
                row.send_attempted = False
                row.sending_started_at = None
                row.next_attempt_at = now
                append_log(row, 'system', f'Web form did not complete ({form_reason[:240]}); falling back to email ({fallback_email}).')
                fallback_to_email = True
            else:
                # Keep the durable reservation even for known blockers. Arbitrary sites may
                # save an application on a step or upload before their final submit button.
                row.state, row.reason = 'needs_manual', form_reason
                _reset_notification(row)
                append_log(row, 'system', row.reason)
        state = row.state
    if fallback_to_email:
        return execute_email_application(
            ledger_id, session_factory=factory, smtp_connect=smtp_connect, imap_connect=imap_connect,
        )
    return state


def send_next_ready_once(*, session_factory=None, smtp_connect=None, imap_connect=None) -> str | None:
    """Send at most one ready application of the current effective mode."""
    factory = session_factory or SessionLocal
    now = utcnow()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.enabled:
            return None
        mode = effective_mode(settings.mode)
        if mode == 'live' and getattr(settings, 'paused_at', None) is not None:
            return None
        ready = AutoApplication.state == 'ready'
        if settings.form_automation and not (mode == 'live' and getattr(settings, 'require_approval', False)):
            ready = or_(ready, and_(AutoApplication.state == 'needs_manual', AutoApplication.reason == FORM_READY,
                                    AutoApplication.send_attempted.is_(False)))
        row = session.scalar(select(AutoApplication).where(
            ready,
            AutoApplication.channel.in_(['email', 'form'] if settings.form_automation else ['email']),
            AutoApplication.mode == mode,
            or_(AutoApplication.next_attempt_at.is_(None), AutoApplication.next_attempt_at <= now),
        ).order_by(AutoApplication.created_at, AutoApplication.id).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        ledger_id, channel = row.id, row.channel
        if row.state != 'ready':
            row.state, row.reason = 'ready', None
            _reset_notification(row)
    if channel == 'form':
        return execute_form_application(
            ledger_id, session_factory=factory, smtp_connect=smtp_connect, imap_connect=imap_connect,
        )
    return execute_email_application(ledger_id, session_factory=factory, smtp_connect=smtp_connect,
                                     imap_connect=imap_connect)


def rerun_dry_run_in_live(session: Session) -> dict[str, Any]:
    """Queue eligible dry-run ledger entries in live mode without erasing dry-run history."""
    acquire_authorise_lock(session)
    if not live_mode_allowed():
        raise HTTPException(409, 'Live mode requires RADIUS_AUTO_APPLY_LIVE=1 on the server.')
    settings = get_or_create_settings(session, for_update=True)
    if not settings.enabled or settings.mode != 'live':
        raise HTTPException(409, 'Enable auto-apply and switch to Live mode before rerunning dry-run applications.')
    if getattr(settings, 'paused_at', None) is not None:
        raise HTTPException(409, 'Resume auto-apply from the circuit-breaker pause before rerunning dry-run applications.')
    profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
    if profile is None:
        raise HTTPException(404, 'Profile not found.')
    if profile_match_index_stale(profile):
        raise HTTPException(409, 'Profile matches are refreshing; try again once matching finishes.')

    dry_rows = session.scalars(
        select(AutoApplication)
        .where(
            AutoApplication.profile_id == profile.id,
            AutoApplication.mode == 'dry_run',
            or_(
                AutoApplication.state == 'dry_run_done',
                and_(AutoApplication.state == 'needs_manual', AutoApplication.reason == FORM_READY),
            ),
        )
        .order_by(AutoApplication.created_at.asc(), AutoApplication.id.asc())
    ).all()

    now = utcnow()
    queued = 0
    skipped = 0
    reasons: dict[str, int] = {}
    seen_vacancies: set[str] = set()
    for dry in dry_rows:
        if dry.vacancy_key in seen_vacancies:
            continue
        seen_vacancies.add(dry.vacancy_key)
        job = _load_job(session, dry.job_id)
        if job is None:
            skipped += 1
            reasons['job_missing'] = reasons.get('job_missing', 0) + 1
            continue
        result = check_eligibility(session, profile, job, settings, mode='live')
        if not result.eligible:
            reason = result.reason or 'ineligible'
            skipped += 1
            reasons[reason] = reasons.get(reason, 0) + 1
            continue
        if result.channel == 'form' and not settings.form_automation:
            skipped += 1
            reasons['form_automation_off'] = reasons.get('form_automation_off', 0) + 1
            continue
        try:
            with session.begin_nested():
                session.add(AutoApplication(
                    profile_id=profile.id,
                    job_id=job.id,
                    vacancy_key=result.vacancy_key or f'job:{job.id}',
                    company_keys=list(result.company_keys),
                    channel=result.channel or 'form',
                    target=result.target or job.url or '',
                    mode='live',
                    state='queued',
                    reason=None,
                    planned_score=result.score if result.score is not None else dry.planned_score,
                    log=[{'at': now.isoformat(), 'kind': 'user',
                          'text': f'Re-queued from dry run #{dry.id} into live mode ({result.channel}).'}],
                    created_at=now,
                    updated_at=now,
                ))
        except IntegrityError:
            skipped += 1
            reasons['already_in_ledger'] = reasons.get('already_in_ledger', 0) + 1
            continue
        queued += 1
    return {'queued': queued, 'skipped': skipped, 'total': queued + skipped, 'reasons': reasons}


# --- Applicant approval, resolution and JSON ----------------------------------------------

def approve_auto_application(session: Session, ledger_id: int) -> AutoApplication:
    """Atomically approve an ``awaiting_approval`` live row and pin its exact document snapshot.

    Never sends directly; the background worker still enforces every live gate, daily limit,
    eligibility check, and durable vacancy receipt before transmission.
    """
    acquire_authorise_lock(session)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    meta = row.documents if isinstance(row.documents, dict) else {}
    if row.state == 'ready' and isinstance(meta.get('approval'), dict):
        return row  # idempotent repeat click
    if row.state != 'awaiting_approval':
        raise HTTPException(409, f'Only awaiting_approval entries can be approved (current state: {row.state}).')
    if row.mode != 'live':
        raise HTTPException(409, 'Only live auto-apply entries can be approved for sending.')
    settings = get_or_create_settings(session)
    profile = session.get(UserProfile, row.profile_id)
    job = _load_job(session, row.job_id)
    if profile is None or job is None:
        raise HTTPException(409, 'The job or profile is no longer available.')
    if row.channel == 'form' and not settings.form_automation:
        raise HTTPException(409, 'Enable website automation in settings before approving website applications.')
    check = check_eligibility(session, profile, job, settings, mode='live', own_row=row)
    if not check.eligible and check.reason not in TRANSIENT_REASONS:
        raise HTTPException(409, f'This application is no longer eligible ({check.reason}).')
    if check.eligible and not _target_matches_row(row, check, settings):
        raise HTTPException(409, 'The application target changed; re-check this posting before sending.')
    if row.channel == 'email' and (email_blocker := _email_posting_blocker(job)):
        raise HTTPException(422, email_blocker)
    approved_meta = verified_documents(
        session, profile, job, allow_user_origin=True, allow_editorial_findings=True,
    )
    if approved_meta is None:
        raise HTTPException(422, 'Prepared CV and cover letter PDFs must be current and verified before approving.')
    latest = {kind: documents.latest(session, profile.id, job.id, kind) for kind in ('cv', 'letter')}
    allow_user_origin = any(doc is not None and doc.origin != 'ai' for doc in latest.values())
    now = utcnow()
    row.documents = {
        **approved_meta,
        'approval': {
            'approved_at': now.isoformat(),
            'target': row.target,
            'channel': row.channel,
            'documents': approved_meta,
            'allow_user_origin': allow_user_origin,
        },
    }
    row.state, row.reason, row.next_attempt_at, row.updated_at = 'ready', None, None, now
    append_log(row, 'user', 'Approved prepared application for sending.')
    return row


def resolve_auto_application(session: Session, ledger_id: int, *, resolution: str,
                             confirm_not_sent: bool = False) -> AutoApplication:
    """Mark an uncertain/needs_manual/awaiting_approval row as sent (writes receipts) or skipped.

    Skipping keeps ``send_attempted`` and the receipts unless the applicant confirms nothing went out.
    """
    if resolution not in ('sent', 'skipped'):
        raise HTTPException(422, 'Resolution must be "sent" or "skipped".')
    acquire_authorise_lock(session)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    allowed_states = ('uncertain', 'needs_manual', 'awaiting_approval') if resolution == 'skipped' else ('uncertain', 'needs_manual')
    if row.state not in allowed_states:
        raise HTTPException(409, f'Cannot mark {row.state} entry as {resolution}.')
    now = utcnow()
    if resolution == 'sent':
        row.state, row.sent_at, row.claim_token, row.reason, row.updated_at = 'sent', row.sent_at or now, None, None, now
        append_log(row, 'user', 'Marked as sent.')
        if row.job_id is not None:
            session.execute(dialect_insert(session)(AutoApplySendReceipt).values([
                {'job_id': job_id, 'claim_token': None, 'auto_application_id': row.id, 'created_at': now}
                for job_id in sorted(_group_job_ids(session, row.job_id))
            ]).on_conflict_do_nothing())
        mark_job_applied_on_sent(session, row.profile_id, row.job_id, now)
    elif confirm_not_sent:
        session.execute(delete(AutoApplySendReceipt).where(AutoApplySendReceipt.auto_application_id == row.id))
        row.state, row.send_attempted, row.claim_token, row.reason, row.updated_at = 'skipped', False, None, 'rearmed', now
        append_log(row, 'user', 'Confirmed it did not go out; the role may be planned again.')
    else:
        row.state, row.claim_token, row.reason, row.updated_at = 'skipped', None, USER_SKIPPED, now
        append_log(row, 'user', 'Skipped by the applicant.')
    return row


def auto_application_json(row: AutoApplication, notify_configured: bool = False) -> dict[str, Any]:
    job = row.job
    docs = row.documents if isinstance(row.documents, dict) else {}
    return {
        'id': row.id,
        'job_id': row.job_id,
        'job_title': job.title if job is not None else None,
        'company_name': job_company_name(job) if job is not None else None,
        'channel': row.channel,
        'target': row.target,
        'mode': row.mode,
        'state': row.state,
        'send_attempted': bool(row.send_attempted),
        'reason': row.reason,
        'attempts': int(row.attempts or 0),
        'next_attempt_at': row.next_attempt_at.isoformat() if row.next_attempt_at else None,
        'message_id': row.message_id,
        'has_documents': bool(isinstance(docs.get('cv'), dict) or isinstance(docs.get('letter'), dict)),
        'log': list(row.log or []),
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
        'sent_at': row.sent_at.isoformat() if row.sent_at else None,
        'notified_at': row.notified_at.isoformat() if row.notified_at else None,
        'notification_status': notification_status(row, notify_configured),
    }


def latest_auto_application_for_job(session: Session, profile_id: int, job: Job) -> AutoApplication | None:
    """Most relevant non-skipped (or send-attempted) ledger row for a job's vacancy group."""
    _canonical, job_ids, all_keys = vacancy_scope(session, job)
    state_priority = case(
        (AutoApplication.state == 'sent', 0),
        (AutoApplication.state == 'uncertain', 1),
        (AutoApplication.state == 'sending', 2),
        (AutoApplication.state == 'needs_manual', 3),
        (AutoApplication.state == 'awaiting_approval', 4),
        (AutoApplication.state == 'ready', 5),
        (AutoApplication.state == 'preparing', 6),
        (AutoApplication.state == 'queued', 7),
        (AutoApplication.state == 'failed', 8),
        (AutoApplication.state == 'dry_run_done', 9),
        else_=10,
    )
    mode_priority = case((AutoApplication.mode == 'live', 0), else_=1)
    return session.scalars(
        select(AutoApplication)
        .options(
            joinedload(AutoApplication.job).joinedload(Job.employer_company),
            joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
        .where(
            AutoApplication.profile_id == profile_id,
            or_(AutoApplication.job_id.in_(sorted(job_ids)), AutoApplication.vacancy_key.in_(sorted(all_keys))),
            or_(AutoApplication.state != 'skipped', AutoApplication.send_attempted.is_(True)),
        )
        .order_by(mode_priority, state_priority, AutoApplication.created_at.desc(), AutoApplication.id.desc())
        .limit(1)
    ).unique().first()


def _document_meta_entry(meta: dict[str, Any], kind: str) -> tuple[int, str] | None:
    info = meta.get(kind)
    if not isinstance(info, dict):
        return None
    version = info.get('version')
    template = info.get('template')
    if not isinstance(version, int) or version <= 0 or not isinstance(template, str) or not template:
        return None
    return version, template


def auto_application_detail_json(session: Session, row: AutoApplication, notify_configured: bool = False) -> dict[str, Any]:
    """Full inspection view of an auto-application: email preview, exact PDF attachments, receipt and replies.

    Reconstructs the exact email retroactively from the pinned document version when no snapshot was stored.
    Never exposes server environment addresses or SMTP credentials.
    """
    from hiring_scraper.app import auto_apply_inbox

    base = auto_application_json(row, notify_configured)
    profile = session.get(UserProfile, row.profile_id)
    job = row.job
    name = _applicant_name(profile)
    meta = row.documents if isinstance(row.documents, dict) else {}
    language = meta.get('language') if isinstance(meta.get('language'), str) and meta.get('language') else None
    effective_lang = language or 'en'
    snapshot = meta.get('email_snapshot') if isinstance(meta.get('email_snapshot'), dict) else None
    snapshot_attachments = snapshot.get('attachments') if snapshot and isinstance(snapshot.get('attachments'), dict) else {}

    receipt_recorded = session.scalar(
        select(AutoApplySendReceipt.job_id)
        .where(AutoApplySendReceipt.auto_application_id == row.id)
        .limit(1)
    ) is not None

    letter_doc: ApplicationDocument | None = None
    doc_items: list[dict[str, Any]] = []
    for kind, label in (('cv', 'CV'), ('letter', 'Cover letter')):
        pinned = _document_meta_entry(meta, kind)
        filename = (snapshot_attachments.get(kind)
                    if isinstance(snapshot_attachments.get(kind), str) and snapshot_attachments.get(kind)
                    else attachment_filename(kind, effective_lang, name))
        if pinned is None or row.job_id is None:
            doc_items.append({
                'kind': kind,
                'label': label,
                'filename': filename,
                'version': None,
                'template': None,
                'available': False,
                'pdf_available': False,
                'pdf_verified': False,
                'pages': None,
                'size_bytes': None,
                'pdf_url': None,
                'download_url': None,
            })
            continue
        version, template = pinned
        doc = documents.get_version(session, row.profile_id, row.job_id, kind, version)
        if kind == 'letter':
            letter_doc = doc
        render_row = session.execute(
            select(
                ApplicationDocumentRender.pages,
                ApplicationDocumentRender.checks,
                func.octet_length(ApplicationDocumentRender.pdf),
            ).where(
                ApplicationDocumentRender.profile_id == row.profile_id,
                ApplicationDocumentRender.job_id == row.job_id,
                ApplicationDocumentRender.kind == kind,
                ApplicationDocumentRender.version == version,
                ApplicationDocumentRender.template == template,
            )
        ).one_or_none()
        pdf_available = render_row is not None
        pdf_verified = bool(render_row is not None and application_pdf.export_verified(render_row[1]))
        pdf_url = f'/api/v1/auto-apply/applications/{row.id}/documents/{kind}/pdf' if pdf_available else None
        doc_items.append({
            'kind': kind,
            'label': label,
            'filename': filename,
            'version': version,
            'template': template,
            'available': doc is not None,
            'pdf_available': pdf_available,
            'pdf_verified': pdf_verified,
            'pages': int(render_row[0]) if render_row is not None else None,
            'size_bytes': int(render_row[2]) if render_row is not None and render_row[2] is not None else None,
            'pdf_url': pdf_url,
            'download_url': f'{pdf_url}?download=true' if pdf_url else None,
        })

    email_preview: dict[str, Any] | None = None
    if row.channel == 'email':
        if snapshot is not None and isinstance(snapshot.get('subject'), str) and isinstance(snapshot.get('body'), str):
            email_preview = {
                'to': row.target,
                'subject': snapshot['subject'],
                'body': snapshot['body'],
                'message_id': row.message_id,
                'source': 'snapshot',
            }
        elif job is not None and letter_doc is not None:
            subject, body_text = compose_application_email_content(
                job_title=job.title,
                language=effective_lang,
                letter_body=letter_doc.body,
                applicant_name=name,
                job_description=job.description or '',
            )
            email_preview = {
                'to': row.target,
                'subject': subject,
                'body': body_text,
                'message_id': row.message_id,
                'source': 'reconstructed',
            }
        elif job is not None:
            subject, body_text = compose_application_email_content(
                job_title=job.title,
                language=effective_lang,
                letter_body=None,
                applicant_name=name,
                job_description=job.description or '',
            )
            email_preview = {
                'to': row.target,
                'subject': subject,
                'body': body_text,
                'message_id': row.message_id,
                'source': 'fallback',
            }
        else:
            email_preview = {
                'to': row.target,
                'subject': None,
                'body': None,
                'message_id': row.message_id,
                'source': 'unavailable',
            }

    form_audit = _sanitize_form_audit(meta.get('form_audit')) if row.channel == 'form' else None
    raw_approval = meta.get('approval') if isinstance(meta.get('approval'), dict) else None
    approval_info = ({
        'approved_at': raw_approval.get('approved_at'),
        'allow_user_origin': bool(raw_approval.get('allow_user_origin')),
    } if raw_approval is not None else None)

    reply_filters = [ApplicationEmail.auto_application_id == row.id]
    if row.job_id is not None:
        reply_filters.append(ApplicationEmail.job_id == row.job_id)
    replies = session.scalars(
        select(ApplicationEmail)
        .options(
            joinedload(ApplicationEmail.job).joinedload(Job.employer_company),
            joinedload(ApplicationEmail.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
        .where(or_(*reply_filters))
        .order_by(ApplicationEmail.received_at.desc(), ApplicationEmail.id.desc())
        .limit(20)
    ).unique().all()

    return {
        **base,
        'profile_id': row.profile_id,
        'planned_score': int(row.planned_score) if row.planned_score is not None else None,
        'sending_started_at': row.sending_started_at.isoformat() if row.sending_started_at else None,
        'receipt_recorded': receipt_recorded,
        'language': language,
        'email': email_preview,
        'form_audit': form_audit,
        'approval': approval_info,
        'documents': doc_items,
        'replies': [auto_apply_inbox.application_email_json(email) for email in replies],
    }


def get_auto_application_pdf(session: Session, ledger_id: int, kind: str) -> tuple[bytes, str]:
    """Return ``(pdf_bytes, filename)`` for the exact document version pinned by an auto-application."""
    row = session.get(AutoApplication, ledger_id)
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    meta = row.documents if isinstance(row.documents, dict) else {}
    pinned = _document_meta_entry(meta, kind)
    if pinned is None or row.job_id is None:
        raise HTTPException(404, 'No prepared PDF is recorded for this application.')
    version, template = pinned
    render = documents.get_render(session, row.profile_id, row.job_id, kind, version, template)
    if render is None:
        raise HTTPException(404, 'The exact PDF attached to this application is no longer stored.')
    snapshot = meta.get('email_snapshot') if isinstance(meta.get('email_snapshot'), dict) else None
    snapshot_attachments = snapshot.get('attachments') if snapshot and isinstance(snapshot.get('attachments'), dict) else {}
    saved_name = snapshot_attachments.get(kind)
    if isinstance(saved_name, str) and saved_name.strip():
        filename = _header(saved_name, 180)
    else:
        profile = session.get(UserProfile, row.profile_id)
        name = _applicant_name(profile)
        language = meta.get('language') if isinstance(meta.get('language'), str) and meta.get('language') else 'en'
        filename = attachment_filename(kind, language, name)
    return bytes(render.pdf), filename


def _score_band(score: int | None) -> str:
    if score is None:
        return 'unknown'
    if score < 70:
        return '60-69'
    if score < 80:
        return '70-79'
    return '80+'


def auto_apply_scorecard(session: Session, *, days: int = 30) -> dict[str, Any]:
    """Read-only outcome scorecard over distinct live auto-applications, inbox replies, and Journey stages."""
    window_days = max(7, min(365, int(days)))
    now = utcnow()
    cutoff = now - timedelta(days=window_days)
    profile_id = session.scalar(select(UserProfile.id).order_by(UserProfile.id).limit(1))

    rows = (session.scalars(
        select(AutoApplication).where(
            AutoApplication.profile_id == profile_id,
            AutoApplication.mode == 'live',
            AutoApplication.created_at >= cutoff,
        )
    ).all() if profile_id is not None else [])

    totals = {'sent': 0, 'uncertain': 0, 'needs_manual': 0, 'awaiting_approval': 0, 'failed': 0, 'bounced': 0}
    by_channel = {
        'email': {'sent': 0, 'uncertain': 0, 'needs_manual': 0, 'bounced': 0},
        'form': {'sent': 0, 'uncertain': 0, 'needs_manual': 0, 'bounced': 0},
    }
    by_band: dict[str, dict[str, int]] = {
        band: {'sent': 0, 'bounced': 0, 'interviews': 0, 'rejections': 0}
        for band in ('60-69', '70-79', '80+')
    }

    row_by_id: dict[int, AutoApplication] = {}
    row_by_job: dict[int, AutoApplication] = {}
    for row in rows:
        row_by_id[row.id] = row
        if row.job_id is not None:
            row_by_job.setdefault(row.job_id, row)
        is_bounced = row.state == 'needs_manual' and row.reason == 'bounced'
        if row.state in totals:
            totals[row.state] += 1
        if is_bounced:
            totals['bounced'] += 1
        ch = by_channel.get(row.channel)
        if ch is not None:
            if row.state in ch:
                ch[row.state] += 1
            if is_bounced:
                ch['bounced'] += 1
        band = _score_band(row.planned_score)
        if band in by_band:
            if row.state == 'sent':
                by_band[band]['sent'] += 1
            if is_bounced:
                by_band[band]['bounced'] += 1

    # Distinct inbox replies linked to these live auto-applications (deduplicated per application + kind).
    confirmed_replies: dict[str, set[int]] = {k: set() for k in ('acknowledgement', 'interview', 'rejection', 'bounce')}
    suggested_replies: dict[str, set[int]] = {k: set() for k in ('acknowledgement', 'interview', 'rejection', 'bounce')}
    if row_by_id:
        email_filters = [ApplicationEmail.auto_application_id.in_(sorted(row_by_id))]
        if row_by_job:
            email_filters.append(ApplicationEmail.job_id.in_(sorted(row_by_job)))
        emails = session.scalars(select(ApplicationEmail).where(or_(*email_filters))).all()
        for msg in emails:
            target_row = (row_by_id.get(msg.auto_application_id) if msg.auto_application_id else None) or (
                row_by_job.get(msg.job_id) if msg.job_id else None
            )
            if target_row is None or msg.kind not in confirmed_replies:
                continue
            if msg.state == 'applied' or (msg.kind == 'acknowledgement' and msg.state == 'info'):
                confirmed_replies[msg.kind].add(target_row.id)
                band = _score_band(target_row.planned_score)
                if band in by_band:
                    if msg.kind == 'interview':
                        by_band[band]['interviews'] += 1
                    elif msg.kind == 'rejection':
                        by_band[band]['rejections'] += 1
            elif msg.state == 'suggested':
                suggested_replies[msg.kind].add(target_row.id)

    # Distinct Journey outcomes in the same window comparing auto-applied vs manually applied jobs.
    auto_job_ids = set(row_by_job)
    journey = {
        'auto_applied': {'applied': 0, 'interview': 0, 'accepted': 0, 'rejected': 0},
        'manual': {'applied': 0, 'interview': 0, 'accepted': 0, 'rejected': 0},
    }
    if profile_id is not None:
        apps = session.scalars(select(JobApplication).where(
            JobApplication.profile_id == profile_id,
            JobApplication.updated_at >= cutoff,
            JobApplication.status.in_(('waiting_for_reply', 'automated_application', 'interview', 'accepted', 'rejected')),
        )).all()
        for app in apps:
            bucket = 'auto_applied' if (app.job_id in auto_job_ids or app.status == 'automated_application') else 'manual'
            journey[bucket]['applied'] += 1
            if app.status in ('interview', 'accepted', 'rejected'):
                journey[bucket][app.status] += 1

    return {
        'window_days': window_days,
        'since': cutoff.isoformat(),
        'totals': totals,
        'by_channel': by_channel,
        'by_score_band': by_band,
        'inbox_replies': {
            'confirmed': {k: len(v) for k, v in confirmed_replies.items()},
            'suggested': {k: len(v) for k, v in suggested_replies.items()},
        },
        'journey_comparison': journey,
    }
