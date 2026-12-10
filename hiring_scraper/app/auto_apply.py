"""Core auto-apply engine: settings, sheet import, eligibility, documents, email sending and form reminders.

Hard invariants:
1. Never apply twice: unique partial index + durable ``sending`` commit before any
   SMTP send + crash recovery marks ``sending`` as ``uncertain`` (never auto-retried).
2. All eligibility rules are re-checked inside the same transaction that moves a
   ledger row to ``sending`` (serialized with a PostgreSQL advisory lock).
3. Sheet notes / unrecognised columns are discarded at parse time and never stored,
   logged or returned.
4. Default is disabled + dry_run. Dry-run never contacts SMTP. Auto-apply never opens
   employer web pages or submits web forms in v1: form-only jobs go straight to
   ``needs_manual`` (``form_ready``) in both modes with an optional digest reminder email
   to ``RADIUS_AUTO_APPLY_NOTIFY_TO``.
5. SMTP credentials, ``RADIUS_APPLY_FROM`` and ``RADIUS_AUTO_APPLY_NOTIFY_TO`` come only
   from environment variables, never stored, logged or returned by the API.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import make_msgid
import html
import logging
import math
import os
from pathlib import Path
import re
import smtplib
import socket
import ssl
import threading
import time
from typing import Any, NamedTuple
from urllib.parse import urlsplit
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, func, or_, select, text, tuple_, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, joinedload, object_session, selectinload

from hiring_scraper.app import (
    application_documents_v2 as documents,
    application_pdf,
    application_preparation_queue,
    apply_session,
    auto_preparation,
    codex_runtime,
)
from hiring_scraper.app.application_deduplication import (
    index_vacancy_identities,
    reserve_vacancy_identity_writer,
)
from hiring_scraper.app.applications import canonical_application_states_for_jobs
from hiring_scraper.app.board_scope import expiry, vacancy_keys
from hiring_scraper.app.database import SessionLocal, dialect_insert
from hiring_scraper.app.job_search import profile_match_index_stale
from hiring_scraper.app.match_compute import current_score_version
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationMomentumEvent,
    AutoApplication,
    AutoApplyNotification,
    AutoApplyNotifiedJob,
    AutoApplySendReceipt,
    AutoApplySettings,
    Company,
    ExternalApplication,
    Job,
    JobApplication,
    JobFeed,
    JobFilter,
    JobVacancyGroup,
    JobVacancyIdentity,
    MatchDirtyJob,
    ProfileJobMatch,
    UserProfile,
    hold_profiles,
    utcnow,
)
from hiring_scraper.auto_apply_sheet import (
    SheetRow,
    canonicalize_host,
    company_keys,
    fetch_sheet_csv,
    is_linkedin_url,
    normalize_title,
    normalize_url,
    parse_sheet_csv,
    public_suffix_list,
    registrable_domain,
    sheet_csv_url,
)

LOG = logging.getLogger(__name__)

AUTO_APPLY_LOCK_NAMESPACE = 85793011
AUTO_APPLY_AUTHORISE_LOCK_KEY = 12
AUTO_APPLY_SEND_LOCK_KEY = AUTO_APPLY_AUTHORISE_LOCK_KEY
AUTO_APPLY_SHEET_LOCK_KEY = 13

SENDING_LEASE_TIMEOUT = timedelta(minutes=45)
SHEET_MATCH_BATCH_SIZE = 500
_SHEET_IMPORT_INFLIGHT = threading.Lock()
_URL_IN_LOG_RE = re.compile(r'\b(?:https?|wss?)://[^\s<>"\')\]}]+', re.I)

TRANSIENT_BLOCK_REASONS = frozenset({
    'daily_limit_reached',
    'sheet_not_imported',
    'sheet_stale',
    'smtp_not_configured',
    'company_active_radius',
    'company_active_sheet',
    'company_active_ledger',
    'company_active_dry_run',
    'profile_match_stale',
    'job_match_dirty',
})

SHEET_STALE_MIN_AGE = timedelta(hours=6)

ACTIVE_RADIUS_STATUSES = (
    'open', 'in_gots_hand', 'waiting_for_reply', 'automated_application', 'interview', 'accepted',
)
ACTIVE_SHEET_STATUSES = ('planned', 'applied', 'interview', 'accepted')
ACTIVE_LEDGER_STATUSES = ('queued', 'preparing', 'ready', 'sending', 'sent')
IN_FLIGHT_LEDGER_STATUSES = ('queued', 'preparing', 'ready', 'sending')
# Round 5 (2.5): an uncertain send (or needs_manual after a send attempt) blocks its company too.
COMPANY_BLOCKING_LEDGER_STATUSES = (*ACTIVE_LEDGER_STATUSES, 'uncertain', 'needs_manual')
ALL_LEDGER_STATES = (
    'queued', 'preparing', 'ready', 'sending', 'sent',
    'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain',
)

SMTP_ERROR_CATEGORIES = frozenset({
    'auth_failed', 'connect_failed', 'recipient_refused', 'sender_refused',
    'data_error', 'timeout', 'other',
})

RETRY_BACKOFF = (timedelta(minutes=10), timedelta(hours=1), timedelta(hours=6))
MAX_ATTEMPTS = 3
FORM_READY_REASON = 'form_ready'
NOTIFY_BATCH_LIMIT = 20
MAX_NOTIFY_ATTEMPTS = 5
NOTIFY_RETRY_BACKOFF = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=4),
)
NOTIFY_CLAIM_LEASE = timedelta(minutes=15)
NOTIFY_SMTP_TOTAL_TIMEOUT_SECONDS = 60.0
MAX_LOG_ENTRIES = 60
PLAN_BATCH_LIMIT = 25
MAX_QUEUED_BATCH = 5

_SHEET_TO_RADIUS_STAGE = {
    'planned': 'open',
    'applied': 'waiting_for_reply',
    'interview': 'interview',
    'accepted': 'accepted',
    'rejected': 'rejected',
    'closed': 'closed',
}

# Item 9 (round 2): Monotonic stage rank for sheet sync (never lowers inbox- or user-set stages).
STAGE_RANK: dict[str, int] = {
    'new': 0,
    'open': 1,
    'in_gots_hand': 1,
    'waiting_for_reply': 2,
    'automated_application': 2,
    'interview': 3,
    'accepted': 4,
}
TERMINAL_STAGES = frozenset({'rejected', 'closed', 'not_interested'})


def sheet_allowed_source_stages(target_stage: str) -> tuple[str, ...]:
    """Return non-terminal stages from which sheet sync may advance to ``target_stage``."""
    if target_stage in TERMINAL_STAGES:
        # Sheet may set terminal states from any non-terminal stage except accepted.
        return tuple(s for s in STAGE_RANK if s != 'accepted')
    target_rank = STAGE_RANK.get(target_stage)
    if target_rank is None:
        return ()
    return tuple(s for s, rank in STAGE_RANK.items() if rank < target_rank)

# RFC 5322 section 3.2.3 atext set in local parts:
# ! # $ % & ' * + - / = ? ^ _ ` { | } ~ (plus ASCII letters and digits).
_EMAIL_ATEXT = r"A-Z0-9!#$%&'*+/=?^_`{|}~-"
_EMAIL_ATEXT_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!#$%&'*+-/=?^_`{|}~"
)
_EMAIL_LOCAL_FULL_RE = re.compile(rf'^[{_EMAIL_ATEXT}]+(?:\.[{_EMAIL_ATEXT}]+)*$', re.I)
_DOMAIN_LABEL_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$')
_EMAIL_ADDR_PATTERN = rf"[{_EMAIL_ATEXT}]+(?:\.[{_EMAIL_ATEXT}]+)*@[A-Z0-9.-]+\.[A-Z]{{2,}}"
_EMAIL_RE = re.compile(rf"\b{_EMAIL_ADDR_PATTERN}\b", re.I)
_EMAIL_FULL_RE = re.compile(_EMAIL_ADDR_PATTERN, re.I)
_APPLICATION_EMAIL_INTENT_RE = re.compile(
    r'(?:'
    r'\bbewerbung(?:en|sunterlagen)?\b[^.\n!?]{0,100}\b(?:an|per\s+e-?mail(?:\s+an)?|senden\s+sie|schicken\s+sie|richten\s+sie)\b'
    r'|\b(?:senden|schicken|richten)\s+sie\b[^.\n!?]{0,80}\b(?:bewerbung(?:en|sunterlagen)?|lebenslauf|unterlagen)\b[^.\n!?]{0,60}\b(?:an|per\s+e-?mail)\b'
    r'|\bbewerben\s+sie\s+sich\b[^.\n!?]{0,60}\b(?:per\s+e-?mail|an|unter)\b'
    r'|\b(?:per|via|über|ueber)\s+e-?mail\b[^.\n!?]{0,60}\b(?:bewerben|bewerbung(?:en|sunterlagen)?)\b'
    r'|\bsend\s+(?:us\s+)?your\s+(?:application|cv|resume|cover\s+letter)\b[^.\n!?]{0,40}\bto\b'
    r'|\b(?:email|e-mail|submit)\s+(?:your\s+)?(?:application|cv|resume)\b[^.\n!?]{0,40}\bto\b'
    r'|\bapply\s+(?:by|via)\s+e-?mail\b'
    r'|\bapplications?\s+(?:to|via\s+e-?mail|by\s+e-?mail)\b'
    r')',
    re.I,
)
# Round 5 (3.1): a negated application clause rejects the address it names.
_NEGATED_APPLICATION_EMAIL_RE = re.compile(
    r'(?:'
    r"\b(?:do\s+not|don'?t|never|please\s+do\s+not)\s+(?:send|e-?mail|submit|forward|direct|mail)\b"
    r'|\b(?:not|no)\s+(?:to\s+)?(?:send|e-?mail|submit)\s+(?:your\s+)?(?:applications?|cvs?|resumes?)\b'
    r'|\bapplications?\s+(?:sent|submitted|e-?mailed)\s+to\b[^.;!?\n]{0,80}\b(?:will\s+not|won\'?t|cannot|can\'?t)\b'
    r'|\bnicht\b[^.;!?\n]{0,80}\b(?:senden|schicken|richten|bewerben|zusenden|einreichen)\b'
    r'|\b(?:senden|schicken|richten)\s+sie\b[^.;!?\n]{0,80}\bnicht\b'
    r'|\bkeine\s+(?:bewerbung(?:en|sunterlagen)?|unterlagen|e-?mail-?bewerbung(?:en)?)\b'
    r'|\bno\s+(?:env(?:í|i)es|env(?:í|i)e|env(?:í|i)en|mandes|mande|manden|enviar|remitas|remita)\b'
    r'|\bno\s+se\s+aceptan\s+(?:candidaturas|solicitudes|curr(?:í|i)culums?)\b'
    # Round 6 (4): negation after the address ("Applications to … are not accepted",
    # "Bewerbungen an … werden nicht berücksichtigt", "Candidaturas a … no serán consideradas").
    r'|\b(?:are|is|will\s+be)\s+not\s+(?:accepted|considered|read|processed|reviewed)\b'
    r'|\bwerden\s+nicht\s+(?:ber(?:ü|ue)cksichtigt|bearbeitet|angenommen|gelesen)\b'
    r'|\bno\s+(?:ser(?:á|a)n|son|se)\s+(?:consideradas?|considerados?|aceptadas?|aceptados?|le(?:í|i)d[ao]s|procesad[ao]s|tenid[ao]s\s+en\s+cuenta)\b'
    r')',
    re.I,
)
_CONTACT_CLAUSE_SPLIT_RE = re.compile(
    r'\b(?:fragen|r(?:ü|ue)ckfragen|ansprechpartner(?:in)?|kontakt|questions?|contact)\b',
    re.I,
)
_CONTACT_QUESTION_RE = re.compile(
    r'\b(?:fragen|ansprechpartner(?:in)?|rückfragen|rueckfragen|questions?|contact|datenschutz(?:beauftragte[rn]?)?|privacy)\b',
    re.I,
)
_IGNORED_EMAIL_LOCAL_PREFIXES = (
    'noreply', 'no-reply', 'donotreply', 'do-not-reply', 'datenschutz', 'privacy',
    'impressum', 'legal', 'dpo', 'gdpr', 'dsgvo', 'abuse', 'postmaster', 'webmaster',
)
_IGNORED_EMAIL_DOMAINS = {'example.com', 'example.org', 'example.net', 'example.invalid', 'test.invalid'}


def acquire_authorise_lock(session: Session) -> None:
    """Take the shared advisory lock serialising send authorisation, Journey writes, and sheet publish."""
    session.execute(
        text('SELECT pg_advisory_xact_lock(:ns, :key)'),
        {'ns': AUTO_APPLY_LOCK_NAMESPACE, 'key': AUTO_APPLY_AUTHORISE_LOCK_KEY},
    )


def live_mode_allowed() -> bool:
    """Server-side gate: live sends require RADIUS_AUTO_APPLY_LIVE=1 in the server environment."""
    return (os.environ.get('RADIUS_AUTO_APPLY_LIVE') or '').strip() == '1'


def effective_mode(requested_mode: str | None) -> str:
    """Treat every row as dry_run unless RADIUS_AUTO_APPLY_LIVE=1 is set on the server."""
    if requested_mode == 'live' and live_mode_allowed():
        return 'live'
    return 'dry_run'


def live_row_gated_off(row: AutoApplication) -> bool:
    """True when the server gate no longer allows this live row to run (it is left untouched)."""
    return row.mode == 'live' and not live_mode_allowed()


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str | None
    password: str | None
    from_address: str


@dataclass(frozen=True)
class EligibilityResult:
    eligible: bool
    reason: str | None
    channel: str | None = None
    target: str | None = None
    vacancy_key: str | None = None
    company_keys: tuple[str, ...] = ()
    score: int | None = None


# --- SMTP configuration (env only, never logged or returned) ----------------------

def _valid_domain_labels(domain: str) -> bool:
    """Validate domain labels: >= 2 labels, each 1-63 chars of [A-Za-z0-9-], no leading/trailing '-'."""
    if not domain or len(domain) > 253 or not domain.isascii():
        return False
    labels = domain.split('.')
    if len(labels) < 2:
        return False
    return all(_DOMAIN_LABEL_RE.fullmatch(label) is not None for label in labels)


def _valid_notify_address(value: str | None) -> str | None:
    """Validate ``RADIUS_AUTO_APPLY_NOTIFY_TO`` by RFC atext local-part and strict domain-label rules."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 254 or any(ch.isspace() or ch in '\r\n<>' for ch in cleaned):
        return None
    if cleaned.count('@') != 1:
        return None
    local, domain = cleaned.split('@', 1)
    if not local or len(local) > 64 or not local.isascii():
        return None
    if not _EMAIL_LOCAL_FULL_RE.fullmatch(local):
        return None
    if not _valid_domain_labels(domain):
        return None
    return cleaned


def _valid_email(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 254 or any(ch.isspace() or ch in '\r\n<>' for ch in cleaned):
        return None
    if not _EMAIL_FULL_RE.fullmatch(cleaned):
        return None
    local, domain = cleaned.rsplit('@', 1)
    if len(local) > 64 or not _valid_domain_labels(domain):
        return None
    if domain.casefold() in _IGNORED_EMAIL_DOMAINS:
        return None
    if not registrable_domain(domain):
        return None
    if local.casefold().startswith(_IGNORED_EMAIL_LOCAL_PREFIXES):
        return None
    return cleaned


def _read_smtp_password() -> str | None:
    direct = os.environ.get('RADIUS_APPLY_SMTP_PASSWORD')
    if direct:
        return direct
    path_str = (os.environ.get('RADIUS_APPLY_SMTP_PASSWORD_FILE') or '').strip()
    if not path_str:
        return None
    try:
        content = Path(path_str).read_text(encoding='utf-8').rstrip('\r\n')
    except OSError:
        return None
    return content or None


def smtp_config() -> SmtpConfig | None:
    """Return SMTP settings from environment variables, or None if unconfigured."""
    host = (os.environ.get('RADIUS_APPLY_SMTP_HOST') or '').strip()
    from_address = _valid_email(os.environ.get('RADIUS_APPLY_FROM'))
    if not host or not from_address:
        return None
    raw_port = (os.environ.get('RADIUS_APPLY_SMTP_PORT') or '587').strip()
    try:
        port = int(raw_port)
        if not 1 <= port <= 65535:
            port = 587
    except ValueError:
        port = 587
    user = (os.environ.get('RADIUS_APPLY_SMTP_USER') or '').strip() or None
    password = _read_smtp_password()
    if user and not password:
        return None
    return SmtpConfig(host=host, port=port, user=user, password=password, from_address=from_address)


def smtp_status() -> dict[str, Any]:
    """API-safe SMTP status: reports only whether configured (never returns any address)."""
    return {'configured': smtp_config() is not None}


def notify_to_address(*, log_invalid: bool = False) -> str | None:
    """Return validated ``RADIUS_AUTO_APPLY_NOTIFY_TO`` address, or None if unset/malformed.

    Never logs the raw address; logs a fixed code when malformed.
    """
    raw = os.environ.get('RADIUS_AUTO_APPLY_NOTIFY_TO')
    if raw is None or not raw.strip():
        return None
    parsed = _valid_notify_address(raw)
    if parsed is None:
        if log_invalid:
            LOG.warning('notify_to_invalid')
        return None
    return parsed


def _profile_email_addresses(session: Session | None) -> frozenset[str]:
    """Casefolded ``application_details.email`` of the (single) profile, when it has one."""
    if session is None:
        return frozenset()
    addrs: set[str] = set()
    for preferences in session.scalars(select(UserProfile.preferences)):
        details = (preferences or {}).get('application_details') or {}
        value = details.get('email') if isinstance(details, dict) else None
        if isinstance(value, str) and value.strip():
            addrs.add(value.strip().casefold())
    return frozenset(addrs)


def notify_owned_addresses(session: Session | None = None) -> frozenset[str]:
    """Round 22 (item 2): the applicant's own addresses a reminder may go to (casefolded).

    ``RADIUS_APPLY_FROM``, every ``RADIUS_APPLY_ADDRESS_ALIASES`` entry, and the profile's own
    ``application_details.email`` if it has one. SMTP/IMAP login names do not count.
    """
    addrs: set[str] = set()
    sender = (os.environ.get('RADIUS_APPLY_FROM') or '').strip().casefold()
    if sender:
        addrs.add(sender)
    for alias in (os.environ.get('RADIUS_APPLY_ADDRESS_ALIASES') or '').split(','):
        value = alias.strip().casefold()
        if value:
            addrs.add(value)
    return frozenset(addrs | _profile_email_addresses(session))


def notify_recipient_owned(address: str | None, session: Session | None = None) -> bool:
    """True when ``address`` equals (case-insensitively) one of the applicant's own addresses."""
    if not address:
        return False
    return address.strip().casefold() in notify_owned_addresses(session)


def owned_notify_to_address(session: Session | None = None, *, log_invalid: bool = False) -> str | None:
    """Return ``RADIUS_AUTO_APPLY_NOTIFY_TO`` only when it is valid AND the applicant's own address.

    A valid but foreign address disables reminders and logs only the fixed code ``notify_to_not_owned``.
    """
    address = notify_to_address(log_invalid=log_invalid)
    if address is None:
        return None
    if not notify_recipient_owned(address, session):
        if log_invalid:
            LOG.warning('notify_to_not_owned')
        return None
    return address


def notify_configured(session: Session | None = None, *, log_invalid: bool = False) -> bool:
    """True when ``RADIUS_AUTO_APPLY_NOTIFY_TO`` is valid and owned and SMTP is configured."""
    return owned_notify_to_address(session, log_invalid=log_invalid) is not None and smtp_config() is not None


def notify_status(session: Session | None = None) -> dict[str, Any]:
    """API-safe notification status: never returns the notify address or credentials."""
    address = notify_to_address()
    has_recipient = address is not None
    owned = has_recipient and notify_recipient_owned(address, session)
    has_smtp = smtp_config() is not None
    return {
        'configured': owned and has_smtp,
        'recipient_configured': has_recipient,
        'recipient_owned': owned,
    }


def form_ready_notification_status(row: AutoApplication) -> str | None:
    """Return notification status for a ``form_ready`` row: sent, skipped, pending, not_configured, or failed."""
    if row.state != 'needs_manual' or row.reason != FORM_READY_REASON:
        return None
    if row.notified_at is not None:
        return 'skipped' if bool(getattr(row, 'notify_skipped', False)) else 'sent'
    if not notify_configured(object_session(row)):
        return 'not_configured'
    if int(row.notify_attempts or 0) >= MAX_NOTIFY_ATTEMPTS:
        return 'failed'
    return 'pending'


def sheet_is_stale(settings: AutoApplySettings, *, now: datetime | None = None) -> bool:
    """True when a sheet URL is configured and never imported, latest attempt failed, or older than max(2*interval, 6h)."""
    if not settings.sheet_url:
        return False
    if settings.sheet_last_import_at is None or settings.sheet_imported_url != settings.sheet_url:
        return True
    if settings.sheet_last_error:
        return True
    if settings.sheet_last_attempt_at is not None and settings.sheet_last_attempt_at > settings.sheet_last_import_at:
        return True
    current = now or utcnow()
    interval = timedelta(minutes=max(5, int(settings.sheet_interval_minutes or 30)))
    max_age = max(interval * 2, SHEET_STALE_MIN_AGE)
    return (current - settings.sheet_last_import_at) > max_age


# --- Settings helpers -------------------------------------------------------------

def default_settings_dict() -> dict[str, Any]:
    return {
        'enabled': False,
        'mode': 'dry_run',
        'min_score': 60,
        'manual_score': 85,
        'daily_limit': 5,
        'channels': ['email', 'form'],
        'sheet_url': None,
        'sheet_interval_minutes': 30,
        'inbox_enabled': False,
        'settings_version': 1,
        'updated_at': None,
    }


def get_or_create_settings(session: Session, *, for_update: bool = False) -> AutoApplySettings:
    stmt = select(AutoApplySettings).where(AutoApplySettings.id == 1)
    if for_update:
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        now = utcnow()
        insert = dialect_insert(session)
        session.execute(insert(AutoApplySettings).values(
            id=1, enabled=False, mode='dry_run', min_score=60, manual_score=85,
            daily_limit=5, channels=['email', 'form'], sheet_url=None,
            sheet_imported_url=None, sheet_generation=0,
            sheet_interval_minutes=30, sheet_row_count=0, inbox_enabled=False,
            settings_version=1, updated_at=now,
        ).on_conflict_do_nothing())
        row = session.scalar(stmt)
    return row


def settings_json(row: AutoApplySettings | None) -> dict[str, Any]:
    if row is None:
        return default_settings_dict()
    return {
        'enabled': bool(row.enabled),
        'mode': row.mode,
        'min_score': int(row.min_score),
        'manual_score': int(row.manual_score),
        'daily_limit': int(row.daily_limit),
        'channels': list(row.channels or []),
        'sheet_url': row.sheet_url,
        'sheet_interval_minutes': int(row.sheet_interval_minutes),
        'inbox_enabled': bool(row.inbox_enabled),
        'settings_version': int(row.settings_version or 1),
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def sheet_status_json(row: AutoApplySettings | None) -> dict[str, Any]:
    if row is None:
        return {
            'configured': False,
            'last_import_at': None,
            'last_attempt_at': None,
            'last_error': None,
            'row_count': 0,
            'generation': 0,
            'imported_current_url': False,
        }
    return {
        'configured': bool(row.sheet_url),
        'last_import_at': row.sheet_last_import_at.isoformat() if row.sheet_last_import_at else None,
        'last_attempt_at': row.sheet_last_attempt_at.isoformat() if row.sheet_last_attempt_at else None,
        'last_error': row.sheet_last_error,
        'row_count': int(row.sheet_row_count or 0),
        'generation': int(row.sheet_generation or 0),
        'imported_current_url': bool(
            row.sheet_url
            and row.sheet_last_import_at is not None
            and row.sheet_imported_url == row.sheet_url
        ),
    }


def ledger_counts(session: Session, profile_id: int | None, settings: AutoApplySettings | None) -> dict[str, int]:
    counts = dict.fromkeys(ALL_LEDGER_STATES, 0)
    sent_today = 0
    if profile_id is not None:
        rows = session.execute(
            select(AutoApplication.state, func.count())
            .where(AutoApplication.profile_id == profile_id)
            .group_by(AutoApplication.state)
        ).all()
        for state, count in rows:
            if state in counts:
                counts[state] = int(count)
        sent_today = live_sends_today(session, profile_id)
    counts['sent_today'] = sent_today
    counts['daily_limit'] = int(settings.daily_limit) if settings is not None else 5
    return counts


# --- Channel & company extraction -------------------------------------------------

def job_company_name(job: Job) -> str | None:
    if job.employer_company is not None and job.employer_company.name:
        return job.employer_company.name
    feed_company = job.feed.company if job.feed is not None else None
    if feed_company is not None and feed_company.name and feed_company.category != 'job_board_source':
        return feed_company.name
    meta_name = (job.raw_metadata or {}).get('company_name')
    if isinstance(meta_name, str) and meta_name.strip():
        return meta_name.strip()
    if feed_company is not None and feed_company.name:
        return feed_company.name
    return None


def job_company_keys(job: Job) -> list[str]:
    return company_keys(job_company_name(job))


class ChannelResolution(NamedTuple):
    channel: str | None
    target: str | None
    reason: str | None = None


_CLAUSE_MASK_RE = re.compile(
    _EMAIL_ADDR_PATTERN
    + r'|\bhttps?://\S+'
    + r'|\bwww\.[^\s]+'
    + r'|\b(?:[a-z0-9-]+\.)+(?:de|com|org|net|io|eu|ch|fr|nl|uk|example|invalid)\b'
    + r'|\d[.,]\d',
    re.I,
)


def _email_boundary_ambiguous(text_value: str, start: int, end: int) -> bool:
    """Round 6 (1) / round 7 (1): whether the start or end of ``text_value[start:end]`` is ambiguous.

    An address is never shortened. When its boundary may be glued to surrounding text, the address
    is ambiguous and the caller drops the email channel instead of guessing:

    * the character directly before the match is an RFC 5322 atext character, a dot, ``@`` or a
      letter (for example ``.jobs@acme.de``, ``a..b@acme.de``, ``+jobs@acme.de``, ``'jobs@acme.de'``);
    * a letter the pattern did not consume follows it directly or after one dot
      (``jobs@acme.de.Über uns``);
    * a proper prefix of the domain is a complete domain under a known public suffix and the next
      label is capitalised (``jobs@acme.de.Send your…`` could be ``jobs@acme.de`` + "Send").
    """
    if start > 0:
        prev = text_value[start - 1]
        if prev == '.' or prev == '@' or prev in _EMAIL_ATEXT_CHARS or prev.isalpha():
            return True
    tail = text_value[end:end + 2]
    if tail[:1].isalpha() or (tail[:1] == '.' and tail[1:2].isalpha()):
        return True
    at = text_value.find('@', start, end)
    if at == -1:
        return True
    labels = text_value[at + 1:end].split('.')
    psl = public_suffix_list()
    for index in range(2, len(labels)):
        if not labels[index][:1].isupper():
            continue
        prefix = '.'.join(labels[:index]).casefold()
        if psl.publicsuffix(prefix, accept_unknown=False) and registrable_domain(prefix):
            return True
    return False


def _iter_emails(text_value: str):
    """Yield ``(start, end, address, ambiguous)`` for each email-like token in ``text_value``.

    Addresses are taken exactly as the pattern matched them (never shortened). ``ambiguous`` is
    true when the boundary is ambiguous (see ``_email_boundary_ambiguous``) or the domain has no
    registrable domain under the Public Suffix List.
    """
    for match in _EMAIL_RE.finditer(text_value):
        address = match.group(0)
        domain = address.rsplit('@', 1)[1]
        ambiguous = (
            not registrable_domain(domain)
            or _email_boundary_ambiguous(text_value, match.start(), match.end())
        )
        yield match.start(), match.end(), address, ambiguous


def _clause_for_span(text_value: str, start: int, end: int) -> str:
    """D7: Return the clause containing ``text_value[start:end]``.

    Splits on line breaks, ``.``, ``;``, ``!``, ``?`` (ignoring dots inside email addresses),
    and immediately before ``Fragen``, ``questions``, ``Rückfragen``, ``Ansprechpartner``,
    ``contact``, or ``Kontakt``.
    """
    line_start = text_value.rfind('\n', 0, start) + 1
    line_end = text_value.find('\n', end)
    if line_end == -1:
        line_end = len(text_value)
    line = text_value[line_start:line_end].replace('\r', ' ')
    rel_start = start - line_start
    rel_end = end - line_start

    # Mask punctuation inside email addresses, URLs, host names and numbers so it never splits
    # clauses; any other ``.;!?`` splits, whether or not whitespace follows (round 5, 3.1).
    masked = list(line)
    for m in _CLAUSE_MASK_RE.finditer(line):
        for idx in range(m.start(), m.end()):
            if masked[idx] in '.;!?':
                masked[idx] = '_'
    masked_line = ''.join(masked)

    clause_start = 0
    for m in re.finditer(r'[.;!?]+\s*', masked_line[:rel_start]):
        if m.end() > clause_start:
            clause_start = m.end()
    for m in _CONTACT_CLAUSE_SPLIT_RE.finditer(masked_line[:rel_start]):
        if m.start() > clause_start:
            clause_start = m.start()

    clause_end = len(line)
    after_punct = re.search(r'[.;!?]', masked_line[rel_end:])
    if after_punct:
        clause_end = min(clause_end, rel_end + after_punct.end())
    after_contact = _CONTACT_CLAUSE_SPLIT_RE.search(masked_line[rel_end:])
    if after_contact:
        clause_end = min(clause_end, rel_end + after_contact.start())
    return line[clause_start:clause_end].strip()


_CLAUSE_ADDRESS_TOKEN = 'ADDRESS'


def _mask_clause_addresses(clause: str) -> str:
    """Round 6 (4): replace every email address with a neutral token before matching wording.

    The dots inside an address otherwise stop the ``[^.]`` spans of the wording patterns, so a
    negation around the address (``nicht an jobs@acme.example senden``) would be missed.
    """
    return _EMAIL_RE.sub(_CLAUSE_ADDRESS_TOKEN, clause)


def clause_is_negated(clause: str) -> bool:
    """Whether ``clause`` tells applicants not to use the address in it (addresses masked)."""
    return bool(clause) and bool(_NEGATED_APPLICATION_EMAIL_RE.search(_mask_clause_addresses(clause)))


def _clause_allows_application_email(clause: str) -> bool:
    """Accept an email only when application-intent wording is in the same clause and is not negated."""
    if not clause:
        return False
    masked = _mask_clause_addresses(clause)
    if _NEGATED_APPLICATION_EMAIL_RE.search(masked):
        return False
    return bool(_APPLICATION_EMAIL_INTENT_RE.search(masked))


def email_has_application_evidence(email_address: str, description: str) -> bool:
    """Check whether ``email_address`` appears in ``description`` in the same clause as application-intent wording."""
    if not email_address or not description:
        return False
    wanted = email_address.strip().casefold()
    for start, end, address, ambiguous in _iter_emails(description):
        if ambiguous:
            return False
        if address.casefold() != wanted:
            continue
        clause = _clause_for_span(description, start, end)
        if _clause_allows_application_email(clause):
            return True
    return False


def _extract_application_email_candidates(job: Job) -> tuple[list[str], bool]:
    """Return ``(accepted_emails, saw_rejected_email)`` for ``job``.

    Round 6 (1): an ambiguous address anywhere in the description means the job has no email
    channel at all (``([], True)``); the address is never shortened to a guess.
    """
    description = job.description or ''
    meta = job.raw_metadata or {}
    if description and any(ambiguous for *_rest, ambiguous in _iter_emails(description)):
        return [], True
    meta_email = _valid_email(meta.get('application_email'))
    accepted: list[str] = []
    seen_lower: set[str] = set()
    saw_rejected = False

    if meta_email:
        if email_has_application_evidence(meta_email, description):
            accepted.append(meta_email)
            seen_lower.add(meta_email.casefold())
        else:
            saw_rejected = True

    if description:
        for start, end, address, _ambiguous in _iter_emails(description):
            candidate = _valid_email(address)
            if not candidate:
                continue
            clause = _clause_for_span(description, start, end)
            if _clause_allows_application_email(clause):
                low = candidate.casefold()
                if low not in seen_lower:
                    accepted.append(candidate)
                    seen_lower.add(low)
            else:
                saw_rejected = True
    return accepted, saw_rejected


def extract_application_email(job: Job) -> str | None:
    """Return an unambiguous evidence-backed application email from ``job``, or None."""
    accepted, _saw_rejected = _extract_application_email_candidates(job)
    if len(accepted) == 1:
        return accepted[0]
    return None


def resolve_channel(
    job: Job,
    settings: AutoApplySettings,
    smtp_configured: bool,
) -> ChannelResolution:
    """D2: Single unified channel resolver used at planning, preparing, and final authorisation."""
    allowed = set(settings.channels or ())
    apply_url = (job.raw_metadata or {}).get('apply_url') or job.url
    if is_linkedin_url(job.url) or is_linkedin_url(apply_url):
        return ChannelResolution(None, None, 'linkedin_excluded')

    accepted_emails, _saw_rejected = _extract_application_email_candidates(job)
    has_single_email = 'email' in allowed and len(accepted_emails) == 1
    if has_single_email and smtp_configured:
        return ChannelResolution('email', accepted_emails[0], None)

    if 'form' in allowed:
        if isinstance(apply_url, str) and apply_session.public_url(apply_url):
            if len(accepted_emails) > 1 and not (job.raw_metadata or {}).get('apply_url'):
                return ChannelResolution(None, None, 'ambiguous_channel')
            return ChannelResolution('form', apply_url, None)

    if has_single_email and not smtp_configured:
        return ChannelResolution(None, None, 'smtp_not_configured')
    return ChannelResolution(None, None, 'ambiguous_channel')


def detect_channel(job: Job, allowed_channels: list[str] | tuple[str, ...]) -> tuple[str, str] | None:
    """Compatibility helper delegating to ``resolve_channel``."""
    dummy = AutoApplySettings(channels=list(allowed_channels or ()))
    resolved = resolve_channel(job, dummy, smtp_configured=True)
    if resolved.channel and resolved.target:
        return (resolved.channel, resolved.target)
    return None


def canonical_vacancy_key(job: Job) -> str:
    group_id = getattr(job, 'vacancy_group_id', None)
    return f'vg:{group_id}' if group_id is not None else f'job:{job.id}'


def _vacancy_group_scope(session: Session, job: Job) -> tuple[str, set[int], set[str]]:
    """Return (canonical_vacancy_key, all job_ids in vacancy group, all possible vacancy_keys)."""
    group_ids: set[int] = set()
    if job.vacancy_group_id is not None:
        group_ids.add(int(job.vacancy_group_id))
    else:
        vg = session.scalar(select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job.id))
        if vg is not None:
            group_ids.add(int(vg))

    # Also resolve via retained vacancy identities in case a copy was indexed earlier.
    import hashlib
    import json
    hashes = sorted({
        hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        for key in vacancy_keys(job) if key[0] != 'retained-vacancy'
    })
    if hashes:
        group_ids.update(session.scalars(
            select(JobVacancyIdentity.vacancy_group_id).where(JobVacancyIdentity.key_hash.in_(hashes))
        ).all())

    job_ids = {int(job.id)}
    if group_ids:
        job_ids.update(session.scalars(
            select(JobVacancyGroup.job_id).where(JobVacancyGroup.vacancy_group_id.in_(sorted(group_ids)))
        ).all())

    canonical = f'vg:{min(group_ids)}' if group_ids else f'job:{job.id}'
    all_keys = {canonical, f'job:{job.id}'}
    all_keys.update(f'vg:{gid}' for gid in group_ids)
    all_keys.update(f'job:{jid}' for jid in job_ids)
    return canonical, job_ids, all_keys


def live_sends_today(session: Session, profile_id: int, *, ignore_ledger_id: int | None = None,
                     now: datetime | None = None) -> int:
    """Count live email send attempts for today (UTC) by send time, regardless of current state (e.g. bounced).

    Round 18 (item 4): counts only ``channel = 'email'`` rows with ``send_attempted = True``;
    manually completed ``form_ready`` rows never count against the live email quota.
    """
    current = now or utcnow()
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    send_time = func.coalesce(
        AutoApplication.sent_at,
        AutoApplication.sending_started_at,
        AutoApplication.created_at,
    )
    stmt = select(func.count()).select_from(AutoApplication).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.mode == 'live',
        AutoApplication.channel == 'email',
        AutoApplication.send_attempted.is_(True),
        send_time >= day_start,
    )
    if ignore_ledger_id is not None:
        stmt = stmt.where(AutoApplication.id != ignore_ledger_id)
    return int(session.scalar(stmt) or 0)


# --- Log helper -------------------------------------------------------------------

def _sanitize_log_text(text_value: str) -> str:
    """C4: Strip any URL path/query from ledger log lines, keeping only the canonical hostname."""
    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            host = canonicalize_host(urlsplit(raw).hostname)
        except ValueError:
            host = ''
        return host or 'redacted-host'

    return _URL_IN_LOG_RE.sub(_replace, str(text_value))


def append_log(row: AutoApplication, kind: str, text_value: str) -> None:
    entries = list(row.log or [])
    entries.append({
        'at': utcnow().isoformat(),
        'kind': kind,
        'text': _sanitize_log_text(text_value)[:500],
    })
    row.log = entries[-MAX_LOG_ENTRIES:]


# --- Eligibility engine -----------------------------------------------------------

def _vacancy_group_job_ids(session: Session, job_id: int) -> set[int]:
    """Return all job IDs in the same vacancy group as ``job_id``."""
    group_id = session.scalar(select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job_id))
    if group_id is None:
        return {int(job_id)}
    ids = set(session.scalars(
        select(JobVacancyGroup.job_id).where(JobVacancyGroup.vacancy_group_id == group_id)
    ).all())
    ids.add(int(job_id))
    return ids


def sent_ledger_row_is_active(session: Session, profile_id: int, row: AutoApplication) -> bool:
    """True when a ``sent`` ledger row's Journey stage is not terminal (works across modes)."""
    if row.state != 'sent':
        return False
    if row.job_id is None:
        return True
    job = session.get(Job, int(row.job_id))
    if job is not None:
        canonical = canonical_application_states_for_jobs(session, profile_id, [job]).get(job.id)
        if canonical is not None and canonical.status in TERMINAL_STAGES:
            return False
        return True
    group_ids = _vacancy_group_job_ids(session, int(row.job_id))
    statuses = set(session.scalars(
        select(JobApplication.status).where(
            JobApplication.profile_id == profile_id,
            JobApplication.job_id.in_(sorted(group_ids)),
        )
    ).all())
    if statuses and statuses.issubset(TERMINAL_STAGES):
        return False
    return True


def ledger_row_company_is_active(session: Session, profile_id: int, row: AutoApplication) -> bool:
    """D1: In-flight live rows block the company; ``sent`` rows block unless Journey stage is terminal.

    Round 5 (2.5): an ``uncertain`` row, or a ``needs_manual`` row with ``send_attempted`` (other than an
    exact bounce, which proves the mail never arrived), blocks its company until the applicant resolves it.
    """
    if row.mode != 'live':
        return False
    if row.state in IN_FLIGHT_LEDGER_STATUSES:
        return True
    if row.state == 'uncertain':
        return True
    if row.state == 'needs_manual':
        # A bounce is a definite non-delivery, not an uncertain send: it releases the company.
        return bool(row.send_attempted) and row.reason != 'bounced'
    return sent_ledger_row_is_active(session, profile_id, row)


def _row_inputs_changed(
    row: AutoApplication,
    current_score: int,
    current_hash: str | None,
    settings_version: int | None = None,
) -> bool:
    """D4: Null-safe check whether score, source_content_hash or (round 5, 4.1) the settings version
    changed since ``row`` was planned. Round 6 (10): a row without a settings version (planned
    before the column existed) counts as older than the current one."""
    if (row.planned_score != int(current_score)) or (row.planned_content_hash != current_hash):
        return True
    if settings_version is None:
        return False
    return row.settings_version is None or row.settings_version != int(settings_version)


def _role_blocker_reason(
    session: Session,
    profile_id: int,
    group_job_ids: set[int],
    all_vacancy_keys: set[str],
    *,
    ignore_ledger_id: int | None = None,
    ignore_claim_token: str | None = None,
) -> str | None:
    """Rule 3 role blockers: Journey applications, send receipts and live ledger rows for this vacancy.

    Round 23 (item 1): shared with the pre-DATA re-check, which excludes its own ledger row
    (``ignore_ledger_id``) and its own receipts (``ignore_claim_token``).
    """
    sorted_group = sorted(group_job_ids)
    tracked_exists = session.scalar(select(JobApplication.id).where(
        JobApplication.profile_id == profile_id,
        JobApplication.job_id.in_(sorted_group),
        JobApplication.status != 'new',
    ).limit(1))
    if tracked_exists is not None:
        return 'already_tracked'

    # Round 19 (item 1) + Round 20 (item 1): per-job send receipts survive profile replacement
    # and vacancy-group merges; refuse the vacancy if any job in its current group has a receipt.
    receipt_stmt = select(AutoApplySendReceipt.id).where(AutoApplySendReceipt.job_id.in_(sorted_group))
    if ignore_claim_token is not None:
        receipt_stmt = receipt_stmt.where(or_(
            AutoApplySendReceipt.claim_token.is_(None),
            AutoApplySendReceipt.claim_token != ignore_claim_token,
        ))
    if session.scalar(receipt_stmt.limit(1)) is not None:
        return 'already_sent_receipt'

    # Live ledger rows in any non-skipped state OR with send_attempted=True block forever.
    live_ledger_stmt = select(AutoApplication.id).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.mode == 'live',
        or_(AutoApplication.state != 'skipped', AutoApplication.send_attempted.is_(True)),
        or_(
            AutoApplication.vacancy_key.in_(sorted(all_vacancy_keys)),
            AutoApplication.job_id.in_(sorted_group),
        ),
    )
    if ignore_ledger_id is not None:
        live_ledger_stmt = live_ledger_stmt.where(AutoApplication.id != ignore_ledger_id)
    if session.scalar(live_ledger_stmt.limit(1)) is not None:
        return 'already_in_live_ledger'
    return None


def _sheet_role_blocks(
    session: Session,
    job: Job,
    apply_url: str | None,
    group_job_ids: set[int],
    c_keys: tuple[str, ...],
) -> bool:
    """Sheet role dedupe: url_key match OR overlapping company_keys + equal title_key (no ILIKE, no cap)."""
    job_norm_urls = {u for u in (normalize_url(job.url), normalize_url(apply_url)) if u}
    job_title_key = normalize_title(job.title)
    sheet_role_conds = [ExternalApplication.matched_job_id.in_(sorted(group_job_ids))]
    if job_norm_urls:
        sheet_role_conds.append(ExternalApplication.url_key.in_(sorted(job_norm_urls)))
    if c_keys and job_title_key:
        sheet_role_conds.append(and_(
            ExternalApplication.company_keys.overlap(list(c_keys)),
            ExternalApplication.title_key == job_title_key,
        ))
    return session.scalar(select(ExternalApplication.id).where(or_(*sheet_role_conds)).limit(1)) is not None


def _company_blocker_reason(
    session: Session,
    profile_id: int,
    c_keys: tuple[str, ...],
    *,
    ignore_ledger_id: int | None = None,
) -> str | None:
    """Rule 4 company blockers (active only; rejected/closed/not-interested do not block)."""
    if not c_keys:
        return None
    c_key_set = set(c_keys)
    # 4a: Active Radius applications
    active_apps = session.scalars(
        select(JobApplication)
        .where(
            JobApplication.profile_id == profile_id,
            JobApplication.status.in_(ACTIVE_RADIUS_STATUSES),
        )
        .options(
            joinedload(JobApplication.job).joinedload(Job.employer_company),
            joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().all()
    for app in active_apps:
        if app.job is not None and c_key_set.intersection(job_company_keys(app.job)):
            return 'company_active_radius'

    # 4b: Active sheet rows
    active_sheet_company = session.scalar(select(ExternalApplication.id).where(
        ExternalApplication.status.in_(ACTIVE_SHEET_STATUSES),
        ExternalApplication.company_keys.overlap(list(c_keys)),
    ).limit(1))
    if active_sheet_company is not None:
        return 'company_active_sheet'

    # 4c: Active live ledger rows (in-flight always block; sent blocks ONLY while Journey stage is active).
    active_ledger_stmt = select(AutoApplication).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.mode == 'live',
        AutoApplication.state.in_(COMPANY_BLOCKING_LEDGER_STATUSES),
        AutoApplication.company_keys.overlap(list(c_keys)),
    )
    if ignore_ledger_id is not None:
        active_ledger_stmt = active_ledger_stmt.where(AutoApplication.id != ignore_ledger_id)
    for ledger_row in session.scalars(active_ledger_stmt).all():
        if ledger_row_company_is_active(session, profile_id, ledger_row):
            return 'company_active_ledger'
    return None


def check_eligibility(
    session: Session,
    profile: UserProfile,
    job: Job,
    settings: AutoApplySettings,
    *,
    mode: str,
    ignore_ledger_id: int | None = None,
    require_smtp_for_live_email: bool = False,
    lock_job_applications: bool = False,
    now: datetime | None = None,
) -> EligibilityResult:
    """Evaluate all eligibility rules. Re-run inside the ``sending`` authorisation transaction."""
    if not job.is_active:
        return EligibilityResult(False, 'job_inactive')
    if expiry(job)['expired']:
        return EligibilityResult(False, 'job_expired')
    apply_url = (job.raw_metadata or {}).get('apply_url') or job.url
    if is_linkedin_url(job.url) or is_linkedin_url(apply_url):
        return EligibilityResult(False, 'linkedin_excluded')

    # Rule 2: current, non-stale ProfileJobMatch with non-null current score_version in [min_score, manual_score).
    if profile_match_index_stale(profile):
        return EligibilityResult(False, 'profile_match_stale')
    if session.get(MatchDirtyJob, job.id) is not None:
        return EligibilityResult(False, 'job_match_dirty')
    if session.get(JobFilter, job.id) is not None:
        return EligibilityResult(False, 'job_filtered')
    match = session.get(ProfileJobMatch, (profile.id, job.id))
    if match is None:
        return EligibilityResult(False, 'no_match')
    if match.match_tier in ('pending', 'unscorable'):
        return EligibilityResult(False, 'match_unscorable')
    if not match.score_version or match.score_version != current_score_version():
        return EligibilityResult(False, 'match_stale_version')

    vacancy_key, group_job_ids, all_vacancy_keys = _vacancy_group_scope(session, job)
    c_keys = tuple(job_company_keys(job))

    if lock_job_applications:
        session.scalars(
            select(JobApplication.id)
            .where(
                JobApplication.profile_id == profile.id,
                JobApplication.job_id.in_(sorted(group_job_ids)),
            )
            .order_by(JobApplication.id)
            .with_for_update()
        ).all()

    # Dry run previews email even without SMTP; live mode resolves channels against the real SMTP state.
    smtp_configured = (mode != 'live') or (smtp_config() is not None)
    channel_res = resolve_channel(job, settings, smtp_configured)
    if match.match_score >= settings.manual_score:
        return EligibilityResult(
            False, 'very_fitting_manual',
            channel=channel_res.channel,
            target=channel_res.target,
            vacancy_key=vacancy_key,
            company_keys=c_keys,
            score=match.match_score,
        )
    if match.match_score < settings.min_score:
        return EligibilityResult(False, 'score_below_min', score=match.match_score)

    # Rule 3: Role dedupe across vacancy group, ledger, and imported sheet rows.
    role_reason = _role_blocker_reason(
        session, profile.id, group_job_ids, all_vacancy_keys, ignore_ledger_id=ignore_ledger_id,
    )
    if role_reason is not None:
        return EligibilityResult(False, role_reason)

    # Dry-run rows do NOT block live runs; reconsider dry_run_done if score or source_content_hash changed.
    if mode == 'dry_run':
        dry_ledger_stmt = select(AutoApplication).where(
            AutoApplication.profile_id == profile.id,
            AutoApplication.mode == 'dry_run',
            AutoApplication.state != 'skipped',
            or_(
                AutoApplication.vacancy_key.in_(sorted(all_vacancy_keys)),
                AutoApplication.job_id.in_(sorted(group_job_ids)),
            ),
        ).order_by(AutoApplication.id.desc())
        if ignore_ledger_id is not None:
            dry_ledger_stmt = dry_ledger_stmt.where(AutoApplication.id != ignore_ledger_id)
        existing_dry_rows = session.scalars(dry_ledger_stmt).all()
        for dry_row in existing_dry_rows:
            if dry_row.state != 'dry_run_done':
                return EligibilityResult(False, 'already_in_dry_run_ledger')
            if not _row_inputs_changed(
                dry_row, match.match_score, job.source_content_hash, settings.settings_version,
            ):
                return EligibilityResult(False, 'already_in_dry_run_ledger')

    # Sheet role dedupe: url_key match OR overlapping company_keys + equal title_key (no ILIKE, no cap).
    if _sheet_role_blocks(session, job, apply_url, group_job_ids, c_keys):
        return EligibilityResult(False, 'in_sheet')

    # Rule 4: Company dedupe (active only; rejected/closed/not-interested do not block).
    if c_keys:
        company_reason = _company_blocker_reason(session, profile.id, c_keys, ignore_ledger_id=ignore_ledger_id)
        if company_reason is not None:
            return EligibilityResult(False, company_reason)

        # In dry_run mode, avoid queuing multiple simultaneous in-flight dry runs for the same company.
        if mode == 'dry_run':
            dry_company_stmt = select(AutoApplication.id).where(
                AutoApplication.profile_id == profile.id,
                AutoApplication.mode == 'dry_run',
                AutoApplication.state.in_(IN_FLIGHT_LEDGER_STATUSES),
                AutoApplication.company_keys.overlap(list(c_keys)),
            )
            if ignore_ledger_id is not None:
                dry_company_stmt = dry_company_stmt.where(AutoApplication.id != ignore_ledger_id)
            if session.scalar(dry_company_stmt.limit(1)) is not None:
                return EligibilityResult(False, 'company_active_dry_run')

    # Live sends require at least one successful import of the currently configured sheet URL.
    if mode == 'live' and settings.sheet_url:
        if settings.sheet_last_import_at is None or settings.sheet_imported_url != settings.sheet_url:
            return EligibilityResult(
                False, 'sheet_not_imported',
                vacancy_key=vacancy_key, company_keys=c_keys, score=match.match_score,
            )

    # Channel resolution via unified resolve_channel (D2).
    if channel_res.channel is None or channel_res.target is None:
        return EligibilityResult(
            False, channel_res.reason or 'ambiguous_channel',
            vacancy_key=vacancy_key, company_keys=c_keys, score=match.match_score,
        )
    channel, target = channel_res.channel, channel_res.target

    # Round 19 (item 2): a stale or failed sheet defers live email.
    if mode == 'live' and channel == 'email' and sheet_is_stale(settings, now=now):
        return EligibilityResult(
            False, 'sheet_stale',
            channel=channel, target=target, vacancy_key=vacancy_key,
            company_keys=c_keys, score=match.match_score,
        )

    # Rule 5 / Round 19 (item 5): Daily limit applies only to the live email channel.
    if mode == 'live' and channel == 'email':
        if live_sends_today(session, profile.id, ignore_ledger_id=ignore_ledger_id) >= settings.daily_limit:
            return EligibilityResult(False, 'daily_limit_reached')

    return EligibilityResult(
        True, None,
        channel=channel, target=target, vacancy_key=vacancy_key,
        company_keys=c_keys, score=match.match_score,
    )


# --- Sheet import & job matching --------------------------------------------------

def _build_sheet_job_match_index(session: Session) -> tuple[dict[str, Job], dict[tuple[str, str], Job]]:
    """Build exact normalized-URL and (company_key, title_key) lookup maps over jobs with no ILIKE or caps."""
    jobs = session.scalars(
        select(Job)
        .options(
            joinedload(Job.employer_company),
            joinedload(Job.feed).joinedload(JobFeed.company),
        )
        .order_by(Job.is_active.desc(), Job.id.asc())
    ).unique().all()
    by_url: dict[str, Job] = {}
    by_company_title: dict[tuple[str, str], Job] = {}
    for job in jobs:
        for raw in (job.url, (job.raw_metadata or {}).get('apply_url')):
            u = normalize_url(raw)
            if u and u not in by_url:
                by_url[u] = job
        tkey = normalize_title(job.title)
        if tkey:
            for ckey in job_company_keys(job):
                pair = (ckey, tkey)
                if pair not in by_company_title:
                    by_company_title[pair] = job
    return by_url, by_company_title


def match_sheet_row_to_job(
    session: Session,
    row: SheetRow,
    *,
    match_index: tuple[dict[str, Job], dict[tuple[str, str], Job]] | None = None,
) -> Job | None:
    """Match a parsed sheet row to a Radius job: exact url_key first, then overlapping company_key + title_key."""
    by_url, by_company_title = match_index if match_index is not None else _build_sheet_job_match_index(session)
    url_key = row.url_key or row.normalized_url
    if url_key and url_key in by_url:
        return by_url[url_key]
    title_key = row.title_key or normalize_title(row.title)
    if title_key and row.company_keys:
        for ckey in row.company_keys:
            job = by_company_title.get((ckey, title_key))
            if job is not None:
                return job
    return None


def record_momentum_once_returning_id(
    session: Session,
    profile_id: int,
    job: Job,
    event_type: str,
    *,
    occurred_at: datetime,
    is_legacy: bool = False,
) -> int | None:
    """Insert a momentum event once per vacancy and return its primary key id (or None if already present)."""
    group_id = job.vacancy_group_id
    if group_id is None:
        group_id = session.scalar(select(JobVacancyGroup.vacancy_group_id).where(JobVacancyGroup.job_id == job.id))
    cond = (ApplicationMomentumEvent.job_id == job.id)
    if group_id is not None:
        cond = or_(
            cond,
            ApplicationMomentumEvent.job_id.in_(
                select(JobVacancyGroup.job_id).where(JobVacancyGroup.vacancy_group_id == group_id)
            ),
        )
    already = session.scalar(select(ApplicationMomentumEvent.id).where(
        ApplicationMomentumEvent.profile_id == profile_id,
        cond,
        ApplicationMomentumEvent.event_type == event_type,
    ).limit(1)) is not None
    if already:
        return None
    event = ApplicationMomentumEvent(
        profile_id=profile_id,
        job_id=job.id,
        event_type=event_type,
        source='radius',
        sheet_row_key=None,
        occurred_at=occurred_at,
        is_legacy=is_legacy,
    )
    session.add(event)
    session.flush()
    return int(event.id)


def _record_momentum_once(
    session: Session,
    profile_id: int,
    job: Job,
    event_type: str,
    *,
    occurred_at: datetime,
    is_legacy: bool = False,
) -> bool:
    return record_momentum_once_returning_id(
        session,
        profile_id,
        job,
        event_type,
        occurred_at=occurred_at,
        is_legacy=is_legacy,
    ) is not None


def _record_sheet_momentum_once(
    session: Session,
    profile_id: int,
    row: SheetRow,
    job: Job | None,
    event_type: str,
    *,
    occurred_at: datetime,
    is_legacy: bool,
) -> bool:
    """Record a sheet momentum event once per sheet_row_key (whether matched now or later)."""
    existing_by_key = session.scalar(select(ApplicationMomentumEvent).where(
        ApplicationMomentumEvent.profile_id == profile_id,
        ApplicationMomentumEvent.event_type == event_type,
        ApplicationMomentumEvent.sheet_row_key == row.row_key,
    ))
    if existing_by_key is not None:
        if existing_by_key.job_id is None and job is not None:
            # Link previously unmatched sheet momentum to the newly matched job without duplicating.
            group_ids = _vacancy_group_job_ids(session, job.id)
            already_for_job = session.scalar(select(ApplicationMomentumEvent.id).where(
                ApplicationMomentumEvent.profile_id == profile_id,
                ApplicationMomentumEvent.job_id.in_(sorted(group_ids)),
                ApplicationMomentumEvent.event_type == event_type,
                ApplicationMomentumEvent.id != existing_by_key.id,
            ).limit(1)) is not None
            if not already_for_job:
                existing_by_key.job_id = job.id
        return False

    if job is not None:
        group_ids = _vacancy_group_job_ids(session, job.id)
        already_for_job = session.scalar(select(ApplicationMomentumEvent.id).where(
            ApplicationMomentumEvent.profile_id == profile_id,
            ApplicationMomentumEvent.job_id.in_(sorted(group_ids)),
            ApplicationMomentumEvent.event_type == event_type,
        ).limit(1)) is not None
        if already_for_job:
            return False

    insert = dialect_insert(session)
    session.execute(insert(ApplicationMomentumEvent).values(
        profile_id=profile_id,
        job_id=job.id if job is not None else None,
        event_type=event_type,
        source='sheet',
        sheet_row_key=row.row_key,
        occurred_at=occurred_at,
        is_legacy=is_legacy,
    ).on_conflict_do_nothing())
    return True


def _upsert_untouched_job_application(
    session: Session,
    profile_id: int,
    target_job_id: int,
    stage: str,
    now: datetime,
) -> None:
    """Atomic upsert that NEVER overwrites an explicit decision (auto_created=False, previous_status!=None, or status!='new')."""
    insert = dialect_insert(session)
    stmt = insert(JobApplication).values(
        profile_id=profile_id,
        job_id=target_job_id,
        status=stage,
        previous_status=None,
        auto_created=True,
        created_at=now,
        updated_at=now,
    ).on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={
            'status': stage,
            'previous_status': case(
                (JobApplication.status != stage, JobApplication.status),
                else_=JobApplication.previous_status,
            ),
            'auto_created': True,
            'updated_at': now,
        },
        where=and_(
            JobApplication.auto_created.is_(True),
            JobApplication.previous_status.is_(None),
            JobApplication.status == 'new',
        ),
    )
    session.execute(stmt)


def sync_sheet_row_momentum(session: Session, profile: UserProfile, row: SheetRow, job: Job | None, now: datetime) -> None:
    """Record sheet momentum events (matched or unmatched) once per sheet_row_key."""
    if row.event_date is not None:
        event_at = datetime(row.event_date.year, row.event_date.month, row.event_date.day, 12, 0, tzinfo=timezone.utc)
        is_legacy = False
    elif job is not None:
        event_at = now
        is_legacy = True
    else:
        # Unmatched dateless rows do not count toward momentum.
        return

    if row.status in ('applied', 'interview', 'rejected', 'accepted'):
        _record_sheet_momentum_once(
            session, profile.id, row, job, 'applied', occurred_at=event_at, is_legacy=is_legacy,
        )
    if row.status == 'interview':
        _record_sheet_momentum_once(
            session, profile.id, row, job, 'interview', occurred_at=event_at, is_legacy=is_legacy,
        )
    if row.status == 'accepted':
        _record_sheet_momentum_once(
            session, profile.id, row, job, 'accepted', occurred_at=event_at, is_legacy=is_legacy,
        )


def _upsert_sheet_job_application(
    session: Session,
    profile_id: int,
    target_job_id: int,
    stage: str,
    now: datetime,
) -> None:
    """Atomic sheet upsert: respects Round-1 explicit decisions AND never moves a stage backwards (Item 9)."""
    allowed_from = sheet_allowed_source_stages(stage)
    insert = dialect_insert(session)
    base = insert(JobApplication).values(
        profile_id=profile_id,
        job_id=target_job_id,
        status=stage,
        previous_status=None,
        auto_created=True,
        created_at=now,
        updated_at=now,
    )
    if not allowed_from:
        session.execute(base.on_conflict_do_nothing(index_elements=['profile_id', 'job_id']))
        return
    stmt = base.on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={
            'status': stage,
            'previous_status': case(
                (JobApplication.status != stage, JobApplication.status),
                else_=JobApplication.previous_status,
            ),
            'auto_created': True,
            'updated_at': now,
        },
        where=and_(
            JobApplication.auto_created.is_(True),
            JobApplication.status.in_(allowed_from),
            or_(JobApplication.status != 'new', JobApplication.previous_status.is_(None)),
        ),
    )
    session.execute(stmt)


def sync_matched_job_from_sheet(session: Session, profile: UserProfile, job: Job, row: SheetRow, now: datetime) -> None:
    """Upsert JobApplication from a matched sheet row without overwriting explicit decisions or lowering rank."""
    mapped_stage = _SHEET_TO_RADIUS_STAGE.get(row.status)
    if mapped_stage:
        canonical = canonical_application_states_for_jobs(session, profile.id, [job]).get(job.id)
        target_job_id = canonical.job_id if canonical is not None else job.id
        _upsert_sheet_job_application(session, profile.id, target_job_id, mapped_stage, now)
    sync_sheet_row_momentum(session, profile, row, job, now)


def _match_sheet_rows_in_batches(
    session_factory,
    rows: list[SheetRow],
    *,
    batch_size: int = SHEET_MATCH_BATCH_SIZE,
) -> dict[str, int | None]:
    """E2: Compute exact sheet-to-job matches outside any lock, in bounded keyset batches."""
    if not rows:
        return {}
    needed_urls: dict[str, list[str]] = {}
    needed_pairs: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        url_key = row.url_key or row.normalized_url
        if url_key:
            needed_urls.setdefault(url_key, []).append(row.row_key)
        title_key = row.title_key or normalize_title(row.title)
        if title_key and row.company_keys:
            for ckey in row.company_keys:
                needed_pairs.setdefault((ckey, title_key), []).append(row.row_key)

    if not needed_urls and not needed_pairs:
        return {row.row_key: None for row in rows}

    url_match: dict[str, tuple[bool, int]] = {}
    pair_match: dict[str, tuple[bool, int]] = {}
    last_id = 0
    step = max(1, int(batch_size))

    while True:
        with session_factory() as session:
            jobs = session.scalars(
                select(Job)
                .where(Job.id > last_id)
                .options(
                    joinedload(Job.employer_company),
                    joinedload(Job.feed).joinedload(JobFeed.company),
                )
                .order_by(Job.id.asc())
                .limit(step)
            ).unique().all()
            if not jobs:
                break
            last_id = int(jobs[-1].id)
            for job in jobs:
                rank = (bool(job.is_active), -int(job.id))
                for raw in (job.url, (job.raw_metadata or {}).get('apply_url')):
                    u = normalize_url(raw)
                    if u and u in needed_urls:
                        for row_key in needed_urls[u]:
                            prev = url_match.get(row_key)
                            if prev is None or rank > prev:
                                url_match[row_key] = rank
                tkey = normalize_title(job.title)
                if tkey and needed_pairs:
                    for ckey in job_company_keys(job):
                        pair = (ckey, tkey)
                        if pair in needed_pairs:
                            for row_key in needed_pairs[pair]:
                                prev = pair_match.get(row_key)
                                if prev is None or rank > prev:
                                    pair_match[row_key] = rank

    matched_job_ids: dict[str, int | None] = {}
    for row in rows:
        if row.row_key in url_match:
            matched_job_ids[row.row_key] = -url_match[row.row_key][1]
        elif row.row_key in pair_match:
            matched_job_ids[row.row_key] = -pair_match[row.row_key][1]
        else:
            matched_job_ids[row.row_key] = None
    return matched_job_ids


def import_sheet_now(
    *,
    session_factory=None,
    sheet_url: str | None = None,
    fetch_fn=None,
    match_batch_size: int = SHEET_MATCH_BATCH_SIZE,
) -> dict[str, Any]:
    """E2: Fetch without DB locks, match in bounded batches, and publish in one short transaction.

    Uses NO session-level lock and at most one pooled connection at a time. Concurrent imports
    coalesce and return ``{'imported': 0, 'matched': 0, 'coalesced': True, 'message': 'import already running'}``.
    """
    factory = session_factory or SessionLocal
    if not _SHEET_IMPORT_INFLIGHT.acquire(blocking=False):
        return {
            'imported': 0,
            'matched': 0,
            'coalesced': True,
            'message': 'import already running',
        }
    try:
        with factory() as session:
            settings = session.get(AutoApplySettings, 1)
            configured_url = settings.sheet_url if settings is not None else None
            last_row_count = int(settings.sheet_row_count or 0) if settings is not None else 0
            # Round 5 (4.2): remember the generation this fetch builds on; a newer publish wins.
            start_generation = int(settings.sheet_generation or 0) if settings is not None else 0
            existing_count = int(session.scalar(select(func.count()).select_from(ExternalApplication)) or 0)
            prev_good_count = max(last_row_count, existing_count)
        target_url = sheet_url if sheet_url is not None else configured_url
        if not target_url:
            raise ValueError('No Google Sheet URL is configured.')

        # Validate URL before any network call.
        sheet_csv_url(target_url)

        now = utcnow()
        try:
            fetcher = fetch_fn or fetch_sheet_csv
            raw_csv = fetcher(target_url)
            rows = parse_sheet_csv(raw_csv)
            if len(rows) == 0 and prev_good_count > 3:
                raise ValueError(
                    f'Sheet returned 0 data rows while the previous good import had {prev_good_count} rows.'
                )

            # Compute job matches OUTSIDE any lock, in bounded keyset batches.
            matched_job_ids = _match_sheet_rows_in_batches(factory, rows, batch_size=match_batch_size)

            # Short publish transaction: non-blocking xact import lock -> authorise lock -> settings FOR UPDATE.
            with factory.begin() as session:
                import_lock_ok = bool(session.scalar(
                    text('SELECT pg_try_advisory_xact_lock(:ns, :key)'),
                    {'ns': AUTO_APPLY_LOCK_NAMESPACE, 'key': AUTO_APPLY_SHEET_LOCK_KEY},
                ))
                if not import_lock_ok:
                    return {
                        'imported': 0,
                        'matched': 0,
                        'coalesced': True,
                        'message': 'import already running',
                    }

                acquire_authorise_lock(session)
                settings = get_or_create_settings(session, for_update=True)
                # Require settings.sheet_url IS NOT DISTINCT FROM import_url (abort if changed OR cleared!).
                if settings.sheet_url != target_url:
                    raise RuntimeError('Configured Google Sheet URL changed or was cleared during import; publish aborted.')
                if int(settings.sheet_generation or 0) != start_generation:
                    # Round 5 (4.2): another import published while this one fetched; never publish stale rows.
                    LOG.info('Discarded a stale sheet fetch (generation %s, now %s)',
                             start_generation, int(settings.sheet_generation or 0))
                    return {
                        'imported': 0,
                        'matched': 0,
                        'discarded': True,
                        'message': 'a newer import was published; this fetch was discarded',
                        'sheet': sheet_status_json(settings),
                    }

                next_generation = int(settings.sheet_generation or 0) + 1
                profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()

                candidate_job_ids = sorted({jid for jid in matched_job_ids.values() if jid is not None})
                jobs_by_id: dict[int, Job] = {}
                if candidate_job_ids:
                    for job in session.scalars(select(Job).where(Job.id.in_(candidate_job_ids))).all():
                        jobs_by_id[int(job.id)] = job
                present_ids = sorted(jobs_by_id)
                if present_ids:
                    index_vacancy_identities(session, present_ids)

                existing_by_key = {
                    item.row_key: item
                    for item in session.scalars(select(ExternalApplication)).all()
                }
                incoming_keys = {row.row_key for row in rows}
                stale_keys = set(existing_by_key) - incoming_keys
                if stale_keys:
                    session.execute(delete(ExternalApplication).where(
                        ExternalApplication.row_key.in_(sorted(stale_keys))
                    ))

                matched_count = 0
                matched_jobs: dict[str, Job | None] = {}
                for row in rows:
                    jid = matched_job_ids.get(row.row_key)
                    job = jobs_by_id.get(jid) if jid is not None else None
                    matched_jobs[row.row_key] = job
                    if job is not None:
                        matched_count += 1
                    url_key = row.url_key or row.normalized_url
                    title_key = row.title_key or normalize_title(row.title)
                    existing = existing_by_key.get(row.row_key)
                    if existing is None:
                        session.add(ExternalApplication(
                            row_key=row.row_key,
                            title=row.title,
                            title_key=title_key,
                            company=row.company,
                            company_keys=list(row.company_keys),
                            location=row.location,
                            status=row.status,
                            raw_status=row.raw_status,
                            event_date=row.event_date,
                            link=row.link,
                            normalized_url=url_key,
                            url_key=url_key,
                            source_url=target_url,
                            generation=next_generation,
                            matched_job_id=job.id if job is not None else None,
                            first_seen_at=now,
                            updated_at=now,
                        ))
                    else:
                        existing.title = row.title
                        existing.title_key = title_key
                        existing.company = row.company
                        existing.company_keys = list(row.company_keys)
                        existing.location = row.location
                        existing.status = row.status
                        existing.raw_status = row.raw_status
                        existing.event_date = row.event_date
                        existing.link = row.link
                        existing.normalized_url = url_key
                        existing.url_key = url_key
                        existing.source_url = target_url
                        existing.generation = next_generation
                        existing.matched_job_id = job.id if job is not None else None
                        existing.updated_at = now

                if profile is not None:
                    hold_profiles(session, [profile.id])
                    for row in rows:
                        job = matched_jobs[row.row_key]
                        if job is not None:
                            sync_matched_job_from_sheet(session, profile, job, row, now)
                        else:
                            sync_sheet_row_momentum(session, profile, row, None, now)

                settings.sheet_imported_url = target_url
                settings.sheet_generation = next_generation
                settings.sheet_last_import_at = now
                settings.sheet_last_attempt_at = now
                settings.sheet_last_error = None
                settings.sheet_row_count = len(rows)
                settings.updated_at = now
                sheet_payload = sheet_status_json(settings)
        except Exception as error:  # noqa: BLE001 - keep last good set and record failure conditionally
            message = f'{type(error).__name__}: {str(error)[:400]}'
            try:
                with factory.begin() as session:
                    acquire_authorise_lock(session)
                    settings = get_or_create_settings(session, for_update=True)
                    # Round 20 (item 6): only record the failure if sheet URL and generation
                    # still match what this import started with; never overwrite a newer success.
                    if (
                        settings.sheet_url == target_url
                        and int(settings.sheet_generation or 0) == start_generation
                    ):
                        failed_at = utcnow()
                        settings.sheet_last_attempt_at = failed_at
                        settings.sheet_last_error = message
                        settings.updated_at = failed_at
            except Exception:  # noqa: BLE001
                LOG.warning('Could not record manual application sheet import failure')
            raise RuntimeError(message) from error

        return {
            'imported': len(rows),
            'matched': matched_count,
            'generation': next_generation,
            'sheet': sheet_payload,
        }
    finally:
        _SHEET_IMPORT_INFLIGHT.release()


# --- Sync Journey + momentum on sent ----------------------------------------------

def mark_job_applied_on_sent(session: Session, profile_id: int, job_id: int | None, now: datetime) -> None:
    """Set JobApplication stage to automated_application (atomic untouched-row upsert) and record applied momentum."""
    if job_id is None:
        return
    job = session.get(Job, job_id)
    if job is None:
        return
    canonical = canonical_application_states_for_jobs(session, profile_id, [job]).get(job.id)
    target_job_id = canonical.job_id if canonical is not None else job.id
    _upsert_untouched_job_application(session, profile_id, target_job_id, 'automated_application', now)
    _record_momentum_once(session, profile_id, job, 'applied', occurred_at=now, is_legacy=False)


# --- Retry / backoff helper -------------------------------------------------------

def record_transient_failure(row: AutoApplication, reason: str, *, fallback_state: str) -> None:
    """Retry transient failures before ``sending`` with 10m, 1h, 6h backoff; fail after MAX_ATTEMPTS."""
    now = utcnow()
    row.attempts = int(row.attempts or 0) + 1
    row.reason = reason[:500]
    row.updated_at = now
    if row.attempts >= MAX_ATTEMPTS:
        row.state = 'failed'
        row.next_attempt_at = None
        append_log(row, 'error', f'Failed after {row.attempts} attempts: {reason}')
    else:
        delay = RETRY_BACKOFF[min(row.attempts - 1, len(RETRY_BACKOFF) - 1)]
        row.state = fallback_state
        row.next_attempt_at = now + delay
        append_log(row, 'retry', f'Attempt {row.attempts} failed ({reason}); retrying in {int(delay.total_seconds() // 60)} min.')


# --- Document readiness -----------------------------------------------------------

def _documents_fresh_digest(session: Session, profile_id: int, job_id: int, language: str) -> str | None:
    try:
        from hiring_scraper.app.application_pipeline import PreparationInput, input_digest
        fields, _ = documents.snapshot_inputs(session, profile_id, job_id, language)
        return input_digest(PreparationInput(**fields))
    except Exception:  # noqa: BLE001
        return None


def _render_id(render: Any) -> str:
    created = getattr(render, 'created_at', None)
    ts = created.isoformat() if created is not None else ''
    return f'{render.version}:{render.template}:{ts}'


def verify_documents_fresh(
    session: Session,
    profile: UserProfile,
    job: Job,
    row: AutoApplication,
) -> tuple[bool, str | None]:
    """D6: Recompute input digest, revisions, language and render id at authorisation (fail closed)."""
    if row.job_id is None:
        return False, 'job_missing'
    variants = (profile.cv.variants or {}) if profile.cv is not None else {}
    expected_language = auto_preparation.document_language(job.description or job.title, variants)
    docs_meta = row.documents or {}
    stored_language = docs_meta.get('language')
    if not stored_language or stored_language != expected_language:
        return False, 'document_language_changed'

    fresh_digest = _documents_fresh_digest(session, profile.id, job.id, expected_language)
    if not fresh_digest:
        return False, 'document_digest_missing'
    stored_digest = docs_meta.get('input_digest')
    if not stored_digest or stored_digest != fresh_digest:
        return False, 'document_input_digest_changed'

    for kind in ('cv', 'letter'):
        info = docs_meta.get(kind) or {}
        version = info.get('version')
        revision = info.get('revision')
        template = info.get('template')
        expected_render_id = info.get('render_id')
        if not version or not revision or not template or not expected_render_id:
            return False, f'missing_{kind}_metadata'

        latest_doc = documents.latest(session, profile.id, job.id, kind)
        if latest_doc is None or latest_doc.origin != 'ai' or latest_doc.stale_inputs:
            return False, f'{kind}_document_stale'
        if latest_doc.language != expected_language:
            return False, f'{kind}_language_changed'
        if int(latest_doc.version) != int(version) or latest_doc.revision != revision:
            return False, f'{kind}_revision_changed'
        if not latest_doc.input_digest or latest_doc.input_digest != fresh_digest:
            return False, f'{kind}_input_digest_changed'

        expected_template = documents.render_key(session, profile.id, kind, latest_doc.body)
        if expected_template != str(template):
            return False, f'{kind}_render_template_changed'
        render = documents.get_render(session, profile.id, job.id, kind, latest_doc.version, expected_template)
        if render is None or not application_pdf.export_verified(render.checks):
            return False, f'{kind}_render_missing'
        if _render_id(render) != expected_render_id:
            return False, f'{kind}_render_id_changed'
    return True, None


def advance_documents(session: Session, profile: UserProfile, job: Job, row: AutoApplication) -> dict[str, Any] | None:
    """Check or queue AI documents and verified PDF renders.

    Returns an enqueue spec ``dict`` if preparation must be enqueued outside this
    transaction; otherwise mutates ``row`` in place and returns ``None``.
    """
    variants = (profile.cv.variants or {}) if profile.cv is not None else {}
    language = auto_preparation.document_language(job.description or job.title, variants)
    if not profile.cv or not variants.get(language, {}).get('document'):
        row.state = 'needs_manual'
        row.reason = f'No confirmed base CV in {language.upper()} to prepare documents.'
        row.next_attempt_at = None
        row.updated_at = utcnow()
        append_log(row, 'system', row.reason)
        return None

    latest_docs: dict[str, ApplicationDocument | None] = {
        kind: documents.latest(session, profile.id, job.id, kind) for kind in ('cv', 'letter')
    }
    # Never auto-apply with hand-edited documents or overwrite a user's manual edits.
    if any(doc is not None and doc.origin != 'ai' for doc in latest_docs.values()):
        row.state = 'needs_manual'
        row.reason = 'Documents for this job were edited by hand; apply manually.'
        row.next_attempt_at = None
        row.updated_at = utcnow()
        append_log(row, 'system', row.reason)
        return None

    fresh_digest = _documents_fresh_digest(session, profile.id, job.id, language)
    docs_current = bool(fresh_digest) and all(
        doc is not None
        and doc.profile_id == profile.id
        and doc.job_id == job.id
        and doc.origin == 'ai'
        and doc.language == language
        and not doc.stale_inputs
        and doc.input_digest == fresh_digest
        for doc in latest_docs.values()
    )

    if docs_current:
        meta: dict[str, Any] = {'language': language, 'input_digest': fresh_digest}
        missing_render = False
        for kind in ('cv', 'letter'):
            doc = latest_docs[kind]
            assert doc is not None
            template = documents.render_key(session, profile.id, kind, doc.body)
            render = documents.get_render(session, profile.id, job.id, kind, doc.version, template)
            if render is not None and application_pdf.export_verified(render.checks):
                meta[kind] = {
                    'version': doc.version,
                    'revision': doc.revision,
                    'template': template,
                    'render_id': _render_id(render),
                }
                continue
            rstatus = application_preparation_queue.render_status(
                session, profile.id, job.id, kind, doc.version, template,
            )
            if rstatus is None:
                application_preparation_queue.enqueue_render(
                    session, profile.id, job.id, kind, doc.version, template,
                )
                append_log(row, 'system', f'Queued PDF render for {kind} v{doc.version}.')
                missing_render = True
            elif rstatus['state'] == 'failed':
                if row.attempts + 1 < MAX_ATTEMPTS:
                    application_preparation_queue.enqueue_render(
                        session, profile.id, job.id, kind, doc.version, template, retry=True,
                    )
                record_transient_failure(
                    row,
                    f'PDF render failed for {kind} ({rstatus.get("error_code") or "error"})',
                    fallback_state='preparing',
                )
                return None
            else:
                missing_render = True

        if not missing_render:
            row.documents = meta
            row.state = 'ready'
            row.reason = None
            row.next_attempt_at = None
            row.updated_at = utcnow()
            append_log(row, 'system', f'Documents ready ({meta["language"]}).')
        else:
            row.state = 'preparing'
            row.updated_at = utcnow()
        return None

    # Need AI document preparation.
    task = application_preparation_queue.status(session, profile.id, job.id)
    if task and task.get('kind') not in application_preparation_queue.V2_KINDS:
        task = None
    if task and task.get('state') in ('running', 'cancelling'):
        row.state = 'preparing'
        row.updated_at = utcnow()
        return None

    doc_state = dict(row.documents or {})
    if task and task.get('state') in ('failed', 'partial'):
        failed_id = task.get('id')
        if failed_id and doc_state.get('last_failed_prep_id') != failed_id:
            doc_state['last_failed_prep_id'] = failed_id
            row.documents = doc_state
            record_transient_failure(
                row,
                f'Document preparation failed ({task.get("error_code") or task.get("state")})',
                fallback_state='preparing',
            )
            return None

    # Defer without burning attempts if ChatGPT connection/quota is unavailable.
    if not codex_runtime.status().get('enabled') or not codex_runtime.subscription_usage().get('allowed'):
        row.state = 'preparing'
        row.next_attempt_at = utcnow() + timedelta(minutes=10)
        row.updated_at = utcnow()
        return None

    revisions = {kind: doc.revision for kind, doc in latest_docs.items() if doc is not None}
    row.state = 'preparing'
    row.updated_at = utcnow()
    append_log(row, 'system', f'Queueing automatic document preparation ({language}).')
    return {
        'profile_id': profile.id,
        'job_id': job.id,
        'language': language,
        'revisions': revisions,
    }


# --- Email building & sending -----------------------------------------------------

def _normalize_header_value(value: str | None, *, max_length: int | None = None) -> str:
    """Collapse whitespace/newlines in header inputs to prevent header injection."""
    collapsed = ' '.join(str(value or '').split())
    if max_length is not None:
        collapsed = collapsed[:max_length]
    return collapsed


def _letter_opening(body: dict | None) -> tuple[str, str]:
    """Return (salutation, opening_paragraph) from a LetterDocument JSON."""
    if not isinstance(body, dict):
        return '', ''
    salutation = ''
    raw_sal = body.get('salutation')
    if isinstance(raw_sal, dict):
        salutation = str(raw_sal.get('text') or '').strip()
    opening = ''
    paragraphs = body.get('paragraphs')
    if isinstance(paragraphs, list):
        for item in paragraphs:
            if isinstance(item, dict) and str(item.get('text') or '').strip():
                opening = str(item['text']).strip()
                break
    return salutation, opening


def _load_verified_pdfs(session: Session, row: AutoApplication, name: str) -> tuple[dict[str, tuple[str, bytes]], dict | None, str]:
    docs_meta = row.documents or {}
    language = docs_meta.get('language') or 'en'
    labels = {'cv': ('cv', 'Lebenslauf' if language == 'de' else 'CV'),
              'letter': ('cover_letter', 'Anschreiben' if language == 'de' else 'Cover letter')}
    files: dict[str, tuple[str, bytes]] = {}
    letter_body: dict | None = None
    clean_name = _normalize_header_value(name, max_length=120)
    for kind in ('cv', 'letter'):
        info = docs_meta.get(kind) or {}
        version = info.get('version')
        template = info.get('template')
        if not version or not template or row.job_id is None:
            raise RuntimeError(f'Missing prepared {kind} metadata.')
        doc = documents.get_version(session, row.profile_id, row.job_id, kind, int(version))
        if doc is None or doc.origin != 'ai' or doc.job_id != row.job_id:
            raise RuntimeError(f'Prepared {kind} document is unavailable or not AI-origin for this job.')
        if kind == 'letter':
            letter_body = doc.body
        render = documents.get_render(session, row.profile_id, row.job_id, kind, int(version), str(template))
        if render is None or not application_pdf.export_verified(render.checks):
            raise RuntimeError(f'Verified PDF render missing for {kind}.')
        key, label = labels[kind]
        filename = f'{label} - {clean_name}.pdf' if clean_name else f'{label}.pdf'
        files[key] = (filename, bytes(render.pdf))
    return files, letter_body, language


def build_application_email(
    *,
    from_address: str,
    to_address: str,
    job_title: str,
    language: str,
    letter_body: dict | None,
    applicant_name: str,
    applicant_phone: str,
    files: dict[str, tuple[str, bytes]],
    message_id: str,
) -> EmailMessage:
    """Build a plain-text application email with normalized headers and CV/letter PDF attachments."""
    clean_from = _normalize_header_value(from_address)
    clean_to = _normalize_header_value(to_address)
    clean_msgid = _normalize_header_value(message_id)
    if not clean_from or not clean_to or not clean_msgid:
        raise ValueError('From, To, and Message-ID headers must be non-empty.')
    clean_title = _normalize_header_value(job_title)
    raw_subject = f'Bewerbung als {clean_title}' if language == 'de' else f'Application: {clean_title}'
    subject = _normalize_header_value(raw_subject, max_length=200)

    msg = EmailMessage()
    msg['From'] = clean_from
    msg['Reply-To'] = clean_from
    msg['To'] = clean_to
    msg['Subject'] = subject
    msg['Message-ID'] = clean_msgid

    salutation, opening = _letter_opening(letter_body)
    if language == 'de':
        greeting = salutation or 'Sehr geehrte Damen und Herren,'
        fallback_summary = f'hiermit bewerbe ich mich auf die Stelle als {clean_title}.'
        attach_note = 'Meinen Lebenslauf sowie mein Anschreiben finden Sie im Anhang.'
        closing = 'Mit freundlichen Grüßen'
    else:
        greeting = salutation or 'Dear Hiring Team,'
        fallback_summary = f'I am writing to apply for the {clean_title} position.'
        attach_note = 'Please find my CV and cover letter attached.'
        closing = 'Kind regards'

    summary = opening or fallback_summary
    sig_lines = [closing]
    if applicant_name:
        sig_lines.append(applicant_name)
    if applicant_phone:
        sig_lines.append(applicant_phone)
    body_text = f'{greeting}\n\n{summary}\n\n{attach_note}\n\n' + '\n'.join(sig_lines) + '\n'
    msg.set_content(body_text, charset='utf-8')

    for key in ('cv', 'cover_letter'):
        if key in files:
            filename, pdf_bytes = files[key]
            safe_filename = _normalize_header_value(filename, max_length=180) or f'{key}.pdf'
            msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=safe_filename)
    return msg


def _has_timeout_cause_or_context(error: BaseException) -> bool:
    """R9-E2: True when ``error`` or its ``__cause__``/``__context__`` chain is a timeout."""
    seen: set[int] = set()
    stack: list[BaseException | None] = [error]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (TimeoutError, socket.timeout)):
            return True
        stack.append(getattr(current, '__cause__', None))
        stack.append(getattr(current, '__context__', None))
    return False


def classify_smtp_error(error: BaseException) -> tuple[str, int | None]:
    """Map an SMTP/network exception to ``(category, numeric_smtp_code)``; never return server text."""
    if isinstance(error, _PreSendSmtpError):
        return error.category, error.code
    if isinstance(error, _NotificationSmtpError):
        return error.category, error.code
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return 'auth_failed', _int_or_none(getattr(error, 'smtp_code', None))
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return 'auth_failed', None
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        code = None
        recipients = getattr(error, 'recipients', None)
        if isinstance(recipients, dict):
            for val in recipients.values():
                if isinstance(val, (tuple, list)) and val:
                    code = _int_or_none(val[0])
                    if code is not None:
                        break
        return 'recipient_refused', code
    if isinstance(error, smtplib.SMTPSenderRefused):
        return 'sender_refused', _int_or_none(getattr(error, 'smtp_code', None))
    if isinstance(error, smtplib.SMTPDataError):
        return 'data_error', _int_or_none(getattr(error, 'smtp_code', None))
    if isinstance(error, (TimeoutError, socket.timeout)):
        return 'timeout', None
    if isinstance(error, smtplib.SMTPServerDisconnected) and _has_timeout_cause_or_context(error):
        return 'timeout', None
    if isinstance(error, (smtplib.SMTPConnectError, smtplib.SMTPHeloError, ssl.SSLError, OSError)):
        return 'connect_failed', _int_or_none(getattr(error, 'smtp_code', None))
    if isinstance(error, smtplib.SMTPResponseException):
        return 'other', _int_or_none(getattr(error, 'smtp_code', None))
    return 'other', None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def format_smtp_error(category: str, code: int | None = None) -> str:
    """Format an SMTP error with ONLY its category and numeric code (never server text)."""
    safe_cat = category if category in SMTP_ERROR_CATEGORIES else 'other'
    if code is not None:
        return f'smtp:{safe_cat} ({int(code)})'
    return f'smtp:{safe_cat}'


class _PreSendSmtpError(Exception):
    """SMTP failure that occurred before any message transmission started."""

    def __init__(self, category: str = 'connect_failed', code: int | None = None):
        self.category = category if category in SMTP_ERROR_CATEGORIES else 'connect_failed'
        self.code = _int_or_none(code)
        super().__init__(format_smtp_error(self.category, self.code))


class _LiveGateClosedBeforeData(Exception):
    """Round 22/23 (item 1): a gate, the email channel, the claim or a manual blocker changed after
    authorisation, before DATA. ``reason`` is a fixed code (never personal data)."""

    def __init__(self, reason: str = 'gate_closed'):
        self.reason = reason
        super().__init__(reason)


# Round 24 (items 1, 2): bound on every statement of a pre-DATA re-check (milliseconds).
PRE_DATA_RECHECK_STATEMENT_TIMEOUT_MS = 5000


@contextmanager
def _pre_data_snapshot_session(factory):
    """Round 24 (items 1, 2): one ``REPEATABLE READ READ ONLY`` transaction for a pre-DATA re-check.

    Every lookup inside sees the same snapshot (taken at the first query), so a commit that lands
    between two lookups is either fully seen or fully unseen. ``SET LOCAL statement_timeout`` bounds
    each statement; a timeout raises (the caller fails closed and aborts before DATA). The
    transaction is always rolled back and never writes.
    """
    with factory() as session:
        try:
            session.connection(execution_options={
                'isolation_level': 'REPEATABLE READ',
                'postgresql_readonly': True,
            })
            session.execute(text(
                f'SET LOCAL statement_timeout = {int(PRE_DATA_RECHECK_STATEMENT_TIMEOUT_MS)}'
            ))
            yield session
        finally:
            session.rollback()


def _is_statement_timeout(exc: BaseException) -> bool:
    """True when ``exc`` is PostgreSQL's ``query_canceled`` (SQLSTATE 57014, e.g. statement_timeout)."""
    orig = getattr(exc, 'orig', None)
    return isinstance(exc, OperationalError) and getattr(orig, 'sqlstate', None) == '57014'


def _email_send_block_reason_before_data(factory, ledger_id: int, claim_token: str | None) -> str | None:
    """Round 23 (item 1): the single read-only re-check right before ``DATA`` -- no locks, no row writes.

    Returns ``None`` when the send may proceed, otherwise a fixed reason code:

    - the live gates: ``RADIUS_AUTO_APPLY_LIVE``, ``settings.enabled``, ``settings.mode == 'live'``;
    - ``'email'`` still in ``settings.channels``;
    - the row's ``claim_token`` is still ours;
    - the manual job/company blockers: Journey applications, sheet rows and active company blocks
      (other live ledger rows, receipts), excluding this row's own reservation and receipts.

    Round 24 (item 1): every lookup runs in one ``REPEATABLE READ READ ONLY`` snapshot bounded by
    ``statement_timeout`` (``_pre_data_snapshot_session``), so a commit landing between two lookups
    is either fully seen or fully unseen; a timeout (``recheck_timeout``) aborts before DATA.

    Any failure to read counts as blocked (the caller then takes the proven pre-DATA abort path).
    The milliseconds between this snapshot and ``DATA`` are an accepted residual risk.
    """
    if not live_mode_allowed():
        return 'live_env_off'
    if claim_token is None:
        return 'claim_lost'
    try:
        with _pre_data_snapshot_session(factory) as session:
            settings = session.get(AutoApplySettings, 1)
            if settings is None or not settings.enabled or settings.mode != 'live':
                return 'gate_closed'
            if 'email' not in (settings.channels or []):
                return 'channel_disabled'
            row = session.get(AutoApplication, ledger_id)
            if row is None or row.claim_token is None or str(row.claim_token) != str(claim_token):
                return 'claim_lost'
            if row.job_id is None:
                return 'job_or_profile_missing'
            job = session.scalars(
                select(Job).where(Job.id == row.job_id).options(
                    joinedload(Job.employer_company),
                    joinedload(Job.feed).joinedload(JobFeed.company),
                    selectinload(Job.locations),
                )
            ).first()
            if job is None:
                return 'job_or_profile_missing'
            _, group_job_ids, all_vacancy_keys = _vacancy_group_scope(session, job)
            all_vacancy_keys = set(all_vacancy_keys)
            if row.vacancy_key:
                all_vacancy_keys.add(row.vacancy_key)
            role_reason = _role_blocker_reason(
                session, row.profile_id, group_job_ids, all_vacancy_keys,
                ignore_ledger_id=row.id, ignore_claim_token=str(claim_token),
            )
            if role_reason is not None:
                return role_reason
            c_keys = tuple(dict.fromkeys([*job_company_keys(job), *(row.company_keys or [])]))
            apply_url = (job.raw_metadata or {}).get('apply_url') or job.url
            if _sheet_role_blocks(session, job, apply_url, group_job_ids, c_keys):
                return 'in_sheet'
            company_reason = _company_blocker_reason(
                session, row.profile_id, c_keys, ignore_ledger_id=row.id,
            )
            if company_reason is not None:
                return company_reason
            return None
    except Exception as exc:  # noqa: BLE001 - fail closed: abort before DATA
        if _is_statement_timeout(exc):
            LOG.warning('Pre-DATA re-check timed out for auto_application=%s; aborting send.', ledger_id)
            return 'recheck_timeout'
        LOG.warning('Pre-DATA re-check failed for auto_application=%s; aborting send.', ledger_id)
        return 'recheck_failed'


class _NotificationSmtpError(Exception):
    """SMTP error during digest notification; ``ambiguous`` is True once DATA has started."""

    def __init__(self, category: str = 'other', code: int | None = None, *, ambiguous: bool = False):
        self.category = category if category in SMTP_ERROR_CATEGORIES else 'other'
        self.code = _int_or_none(code)
        self.ambiguous = bool(ambiguous)
        super().__init__(format_smtp_error(self.category, self.code))


class _NotificationTimeoutError(TimeoutError, _NotificationSmtpError):
    """Timeout during digest notification, distinguishing pre-DATA vs post-DATA ambiguity."""

    def __init__(self, *, ambiguous: bool = False):
        TimeoutError.__init__(self, 'Notification SMTP total timeout exceeded.')
        self.category = 'timeout'
        self.code = None
        self.ambiguous = bool(ambiguous)


SMTP_RCPT_TO_COMMIT_MAX_SECONDS = 30.0
SMTP_RCPT_MIN_REMAINING_SECONDS = 1.0


def _is_db_timeout_error(error: BaseException) -> bool:
    """True when PostgreSQL aborted via transaction_timeout (25P04), lock_timeout (55P03) or statement_timeout (57014)."""
    orig = getattr(error, 'orig', error)
    code = getattr(orig, 'sqlstate', None) or getattr(orig, 'pgcode', None)
    if code in ('25P04', '55P03', '57014'):
        return True
    return type(orig).__name__ in ('TransactionTimeout', 'LockNotAvailable', 'QueryCanceled')


def _smtp_rset(server) -> None:
    if server is None:
        return
    try:
        server.rset()
    except Exception:  # noqa: BLE001
        pass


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


def _smtp_auth_once(
    server,
    user: str,
    password: str,
    *,
    bound_socket_fn=None,
) -> None:
    """Round 20 (item 9): perform a single SMTP AUTH attempt (PLAIN preferred, else LOGIN).

    Never calls ``SMTP.login()``, which loops through multiple mechanisms. Fails definitely when
    neither PLAIN nor LOGIN is advertised by the server.
    """
    features = getattr(server, 'esmtp_features', None) or {}
    raw_auth = features.get('auth') or ''
    advertised = {token.upper() for token in str(raw_auth).split() if token}
    if 'PLAIN' in advertised:
        mechanism = 'PLAIN'

        def authobject(challenge=None):
            return f'\0{user}\0{password}'
    elif 'LOGIN' in advertised:
        mechanism = 'LOGIN'
        step = [0]

        def authobject(challenge=None):
            idx = step[0]
            step[0] += 1
            if idx == 0:
                return user
            if bound_socket_fn is not None:
                bound_socket_fn(server)
            return password
    else:
        raise smtplib.SMTPNotSupportedError('SMTP server does not advertise PLAIN or LOGIN AUTH.')

    if bound_socket_fn is not None:
        bound_socket_fn(server)
    result = server.auth(mechanism, authobject)
    if isinstance(result, tuple) and len(result) >= 1:
        code = _int_or_none(result[0])
        if code is not None and code not in (235, 503):
            raise smtplib.SMTPAuthenticationError(code, result[1] if len(result) > 1 else b'')


def _smtp_connect(cfg: SmtpConfig):
    """Round 7 (7) + Round 8 (4) + Round 20 (9): open and authenticate an SMTP connection before authorisation."""
    server = None
    try:
        if cfg.port == 465:
            server = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=30, context=ssl.create_default_context())
            server.ehlo()
        else:
            server = smtplib.SMTP(cfg.host, cfg.port, timeout=30)
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        if cfg.user and cfg.password:
            _smtp_auth_once(server, cfg.user, cfg.password)
        return server
    except (
        TimeoutError, socket.timeout, OSError, smtplib.SMTPConnectError,
        smtplib.SMTPHeloError, smtplib.SMTPAuthenticationError,
        smtplib.SMTPNotSupportedError, ssl.SSLError,
    ) as error:
        _smtp_close(server)
        cat, code = classify_smtp_error(error)
        raise _PreSendSmtpError(cat, code) from error
    except Exception:
        _smtp_close(server)
        raise


def _smtp_prepare_envelope(server, from_address: str, to_address: str) -> None:
    """Round 8 (4): run MAIL FROM and RCPT TO before the authorising transaction and check reply codes."""
    try:
        mail_code, _mail_resp = server.mail(from_address)
    except Exception as error:  # noqa: BLE001
        cat, code = classify_smtp_error(error)
        raise _PreSendSmtpError(cat, code) from error
    if mail_code != 250:
        raise _PreSendSmtpError('sender_refused', mail_code)

    try:
        rcpt_code, _rcpt_resp = server.rcpt(to_address)
    except Exception as error:  # noqa: BLE001
        cat, code = classify_smtp_error(error)
        raise _PreSendSmtpError(cat, code) from error
    if rcpt_code not in (250, 251):
        raise _PreSendSmtpError('recipient_refused', rcpt_code)


def _smtp_noop_check(
    server,
    *,
    timeout: float | None = None,
    deadline: float | None = None,
    monotonic_fn=None,
) -> None:
    """Round 8 (4) + Round 9 (R8-4a) + Round 11 (R9-E2): run NOOP before the authorising transaction,
    bounded by a socket timeout and an absolute monotonic deadline.

    After the reply arrives or an exception is raised, the deadline is checked first: once passed,
    the result is ``timeout`` regardless of the reply or exception. Only within the deadline is a
    non-250 reply classified as ``connect_failed``.
    """
    mono = monotonic_fn or time.monotonic
    effective_timeout = timeout
    if deadline is not None:
        rem = deadline - mono()
        if rem <= 0:
            raise _PreSendSmtpError('timeout', None)
        effective_timeout = rem if effective_timeout is None else min(effective_timeout, rem)
    sock = getattr(server, 'sock', None)
    prev_timeout = None
    timeout_applied = False
    if effective_timeout is not None and sock is not None and hasattr(sock, 'settimeout'):
        try:
            if hasattr(sock, 'gettimeout'):
                prev_timeout = sock.gettimeout()
            sock.settimeout(max(0.001, float(effective_timeout)))
            timeout_applied = True
        except Exception:  # noqa: BLE001
            pass
    try:
        code, _resp = server.noop()
    except Exception as error:  # noqa: BLE001
        if deadline is not None and mono() >= deadline:
            raise _PreSendSmtpError('timeout', None) from error
        cat, err_code = classify_smtp_error(error)
        raise _PreSendSmtpError(cat, err_code) from error
    finally:
        if timeout_applied and sock is not None:
            try:
                sock.settimeout(prev_timeout)
            except Exception:  # noqa: BLE001
                pass
    if deadline is not None and mono() >= deadline:
        raise _PreSendSmtpError('timeout', None)
    if code != 250:
        raise _PreSendSmtpError('connect_failed', code)


def _smtp_send(cfg: SmtpConfig, message: EmailMessage) -> None:
    """Connect, authenticate, and transmit ``message``; distinguish pre-send connect failures."""
    server = _smtp_connect(cfg)
    try:
        server.send_message(message)
    finally:
        _smtp_close(server)


def _applicant_contact(profile: UserProfile) -> tuple[str, str]:
    details = (profile.preferences or {}).get('application_details') or {}
    name = ' '.join(part.strip() for part in (details.get('first_name') or '', details.get('last_name') or '') if part.strip())
    if not name:
        name = (profile.name or '').strip()
    phone = str(details.get('phone') or '').strip()
    return name, phone


def _next_utc_midnight(now: datetime | None = None) -> datetime:
    current = now or utcnow()
    return current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def _insert_send_receipts(
    session: Session,
    *,
    job_ids: set[int] | list[int],
    row: AutoApplication,
    now: datetime,
    claim_token: str | None,
    ignore_conflicts: bool = False,
) -> None:
    """Round 20 (items 1-3): write one profile-independent receipt per job_id in the vacancy group."""
    sorted_ids = sorted({int(jid) for jid in job_ids})
    if not sorted_ids:
        return
    company_key = row.company_keys[0] if row.company_keys else None
    if ignore_conflicts:
        insert = dialect_insert(session)
        session.execute(
            insert(AutoApplySendReceipt)
            .values([
                {
                    'job_id': jid,
                    'vacancy_key': row.vacancy_key,
                    'company_key': company_key,
                    'channel': row.channel,
                    'first_attempt_at': now,
                    'claim_token': claim_token,
                    'auto_application_id': row.id,
                }
                for jid in sorted_ids
            ])
            .on_conflict_do_nothing(index_elements=['job_id'])
        )
        return
    for jid in sorted_ids:
        session.add(AutoApplySendReceipt(
            job_id=jid,
            vacancy_key=row.vacancy_key,
            company_key=company_key,
            channel=row.channel,
            first_attempt_at=now,
            claim_token=claim_token,
            auto_application_id=row.id,
        ))


def _reservation_matches(row: AutoApplication, check: EligibilityResult) -> bool:
    """Verify recomputed channel, target, and company_keys match the reserved ledger row."""
    if check.channel != row.channel:
        return False
    if check.target != row.target:
        return False
    if sorted(check.company_keys or ()) != sorted(row.company_keys or ()):
        return False
    return True


def _check_ready_email_row(
    session: Session,
    row: AutoApplication,
    settings: AutoApplySettings,
    now: datetime,
) -> tuple[UserProfile | None, Job | None, str | None]:
    """Validate gates, settings, eligibility, reservation and documents for a ready email row."""
    run_mode = row.mode
    # D3: Live and dry-run rows are separate; a worker gated off live leaves live rows alone.
    if run_mode == 'live' and not live_mode_allowed():
        return None, None, 'noop'

    if run_mode == 'live':
        if not settings.enabled or settings.mode != 'live':
            row.next_attempt_at = now + timedelta(minutes=5)
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'Live email deferred: auto-apply disabled or switched to dry_run.')
            return None, None, 'deferred'
        if row.channel not in (settings.channels or []):
            row.state = 'skipped'
            row.reason = 'channel_disabled'
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'Skipped before send: email channel is disabled.')
            return None, None, row.state

    profile = session.get(UserProfile, row.profile_id)
    job = session.scalars(
        select(Job).where(Job.id == row.job_id).options(
            joinedload(Job.employer_company),
            joinedload(Job.feed).joinedload(JobFeed.company),
            selectinload(Job.locations),
        )
    ).first() if row.job_id is not None else None
    if profile is None or job is None:
        row.state = 'skipped'
        row.reason = 'job_or_profile_missing'
        row.claim_token = None
        row.updated_at = now
        return None, None, row.state

    # Re-run ALL eligibility checks (with FOR UPDATE on job_applications).
    check = check_eligibility(
        session, profile, job, settings,
        mode=run_mode,
        ignore_ledger_id=row.id,
        require_smtp_for_live_email=True,
        lock_job_applications=True,
        now=now,
    )
    if not check.eligible:
        if check.reason == 'daily_limit_reached':
            row.next_attempt_at = _next_utc_midnight(now)
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'Daily live limit reached; deferred until next UTC day.')
            return None, None, 'deferred'
        if check.reason == 'smtp_not_configured':
            row.next_attempt_at = now + timedelta(minutes=15)
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'SMTP mailbox not configured; deferred.')
            return None, None, 'deferred'
        if check.reason in ('sheet_not_imported', 'sheet_stale'):
            row.reason = 'sheet_stale'
            row.next_attempt_at = now + timedelta(minutes=15)
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'Configured sheet is missing, stale, or last import failed; deferred.')
            return None, None, 'deferred'
        row.state = 'skipped'
        row.reason = check.reason
        row.claim_token = None
        row.updated_at = now
        append_log(row, 'system', f'Skipped before send: {check.reason}')
        return None, None, row.state

    # Item 3: Require recomputed channel/target/company_keys to equal reservation.
    if not _reservation_matches(row, check):
        row.state = 'skipped'
        row.reason = 'target_changed'
        row.claim_token = None
        row.updated_at = now
        append_log(row, 'system', 'Target, channel, or company changed before send; returned to planning.')
        return None, None, row.state

    # Item 16: Re-verify document digest, revisions, language, and render id.
    docs_ok, stale_reason = verify_documents_fresh(session, profile, job, row)
    if not docs_ok:
        row.state = 'preparing'
        row.reason = stale_reason
        row.claim_token = None
        row.next_attempt_at = None
        row.updated_at = now
        append_log(row, 'system', f'Documents stale before send ({stale_reason}); returning to preparing.')
        return None, None, row.state

    return profile, job, None


def _record_pre_auth_email_failure(factory, ledger_id: int, error: BaseException) -> str:
    if isinstance(error, _PreSendSmtpError):
        category, code = error.category, error.code
    else:
        category, code = classify_smtp_error(error)
    reason = format_smtp_error(category, code)
    with factory.begin() as session:
        acquire_authorise_lock(session)
        row = session.scalar(
            select(AutoApplication)
            .where(
                AutoApplication.id == ledger_id,
                AutoApplication.state == 'ready',
                AutoApplication.send_attempted.is_(False),
            )
            .with_for_update()
        )
        if row is not None:
            row.claim_token = None
            row.sending_started_at = None
            record_transient_failure(row, reason, fallback_state='ready')
            return row.state
    return 'noop'


def execute_email_application(
    ledger_id: int,
    *,
    session_factory=None,
    smtp_send_fn=None,
    smtp_connect_fn=None,
    monotonic_fn=None,
) -> str:
    """Execute one ready email ledger row; dry_run never calls SMTP, live commits ``sending`` + lease first.

    Round 8 (4) + Round 10 + Round 11 (R9-E1/R9-E2): before the authorising transaction opens, the
    message is serialised to bytes (``policy=SMTP``), the SMTP connection is opened/authenticated,
    ``MAIL FROM`` and ``RCPT TO`` run with their reply codes checked, and ``_smtp_noop_check`` runs
    outside the DB lock with the absolute 30 s RCPT deadline and clock passed in (checking the
    deadline first after reply or exception so any expiry classifies as ``timeout``). The authorising
    transaction checks out its DB connection first, then immediately before the first ``SET LOCAL``
    computes the remaining time (rolling back and taking the timeout path if under 1 s) and executes
    ``SET LOCAL transaction_timeout`` as its first statement (rounded down in ms, with
    ``lock_timeout`` and ``statement_timeout`` at the same value; SQLSTATE ``25P04`` maps like
    ``55P03``/``57014``). After commit, the wall clock is re-checked before ``DATA``; if the deadline
    has passed, ``DATA`` is not called, SMTP is closed, and a claim-fenced write reverts the row to
    ``ready`` with ``send_attempted=False``. Round 22/23 (item 1): immediately before ``DATA``, one
    short lock-free read (``_email_send_block_reason_before_data``) re-checks the live gates, the email
    channel, the claim token and the manual job/company blockers (Journey, sheet, active company
    blocks; this row's own reservation and receipts excluded); if any fails, the same pre-DATA abort
    runs (receipts deleted by token, row back to ``ready``, deferred 5 minutes). After commit,
    the only network call is ``server.data(bytes)``; any error once ``data()`` has started marks
    ``uncertain``.
    """
    factory = session_factory or SessionLocal
    mono = monotonic_fn or time.monotonic
    claim_token: str | None = None

    # Phase 1: check readiness, build and serialise the message BEFORE opening SMTP or authorising.
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = get_or_create_settings(session, for_update=True)
        row = session.scalar(
            select(AutoApplication)
            .where(AutoApplication.id == ledger_id)
            .with_for_update(skip_locked=True)
        )
        if row is None or row.state != 'ready' or row.channel != 'email':
            return 'noop'
        now = utcnow()
        profile, job, early = _check_ready_email_row(session, row, settings, now)
        if early is not None:
            return early
        assert profile is not None and job is not None

        name, phone = _applicant_contact(profile)
        try:
            files, letter_body, language = _load_verified_pdfs(session, row, name)
        except Exception as error:  # noqa: BLE001
            record_transient_failure(row, str(error), fallback_state='preparing')
            return row.state

        cfg = smtp_config()
        from_address = cfg.from_address if cfg else (_valid_email(os.environ.get('RADIUS_APPLY_FROM')) or 'dry-run@localhost.invalid')
        domain = from_address.rsplit('@', 1)[-1]
        message_id = row.message_id or make_msgid(domain=domain)

        # Item 19 + Round 8 (4): build and serialise inside the row's try block; errors mark failed.
        try:
            message = build_application_email(
                from_address=from_address,
                to_address=row.target,
                job_title=job.title,
                language=language,
                letter_body=letter_body,
                applicant_name=name,
                applicant_phone=phone,
                files=files,
                message_id=message_id,
            )
            raw_message = message.as_bytes(policy=email_policy.SMTP)
        except Exception as error:  # noqa: BLE001
            row.state = 'failed'
            row.reason = f'Email construction failed ({type(error).__name__})'
            row.claim_token = None
            row.next_attempt_at = None
            row.updated_at = now
            append_log(row, 'error', row.reason)
            return row.state

        if row.mode != 'live':
            row.message_id = message_id
            row.state = 'dry_run_done'
            row.claim_token = None
            row.reason = f'Dry run: would send email to {row.target} ({message["Subject"]}).'
            row.updated_at = now
            append_log(row, 'dry_run', row.reason)
            return row.state

        if cfg is None:
            row.next_attempt_at = now + timedelta(minutes=15)
            row.claim_token = None
            row.updated_at = now
            return 'deferred'

        prepared_target = row.target
        prepared_docs = dict(row.documents or {})
        prepared_job_title = job.title
        prepared_from = cfg.from_address

    # Phase 2: connect, EHLO/STARTTLS, login, MAIL FROM, RCPT TO BEFORE the authorising transaction.
    # Any failure here is a normal pre-authorisation retry; send_attempted is NOT set.
    server = None
    rcpt_deadline: float | None = None
    if smtp_send_fn is None:
        connector = smtp_connect_fn or _smtp_connect
        try:
            server = connector(cfg)
            _smtp_prepare_envelope(server, cfg.from_address, prepared_target)
            rcpt_deadline = mono() + SMTP_RCPT_TO_COMMIT_MAX_SECONDS
        except Exception as error:  # noqa: BLE001 - pre-authorisation failure: retry normally
            _smtp_rset(server)
            _smtp_close(server)
            server = None
            return _record_pre_auth_email_failure(factory, ledger_id, error)

    # Round 9 (R8-4a) + Round 11 (R9-E2):
    # Run NOOP BEFORE opening the authorising transaction, passing the absolute deadline and clock
    # into _smtp_noop_check so any post-deadline reply or exception classifies as timeout.
    if smtp_send_fn is None and rcpt_deadline is not None:
        try:
            _smtp_noop_check(server, deadline=rcpt_deadline, monotonic_fn=mono)
        except Exception as error:  # noqa: BLE001
            _smtp_rset(server)
            _smtp_close(server)
            server = None
            return _record_pre_auth_email_failure(factory, ledger_id, error)

    rset_before_close = False
    data_started = False
    try:
        # Phase 3: authorising transaction (checkout first, then budget + transaction_timeout,
        # synchronous_commit = on) right before DATA.
        # Round 9 (R8-4b) + Round 11 (R9-E1): compute the remaining budget AFTER connection
        # checkout and immediately before the first SET LOCAL; under 1 s rolls back and times out.
        with factory.begin() as session:
            if smtp_send_fn is None and rcpt_deadline is not None:
                session.connection()
                tx_remaining = rcpt_deadline - mono()
                if tx_remaining < SMTP_RCPT_MIN_REMAINING_SECONDS:
                    rset_before_close = True
                    raise _PreSendSmtpError('timeout', None)
                db_timeout_ms = max(1, math.floor(tx_remaining * 1000))
                session.execute(text(f"SET LOCAL transaction_timeout = '{db_timeout_ms}ms'"))
                session.execute(text(f"SET LOCAL lock_timeout = '{db_timeout_ms}ms'"))
                session.execute(text(f"SET LOCAL statement_timeout = '{db_timeout_ms}ms'"))
            session.execute(text('SET LOCAL synchronous_commit = on'))
            acquire_authorise_lock(session)
            # Round 21 (item 2): E1 lock order:
            # auto_apply_authorise (85793011, 12) -> vacancy_identity_writer (85793011, 6)
            # -> auto_apply_settings -> auto_applications -> job_applications.
            # The planner and sheet publish already take (12) before (6). Indexer callers take (6)
            # before any job/profile/job_applications row lock and never wait for (12), settings or
            # ledger rows while holding (6) (Journey PUT commits its index before taking (12)).
            # The try-lock never waits, so no deadlock with the indexer is possible: a busy merge
            # defers this row; otherwise (6) is held through final eligibility and receipt commit.
            if not reserve_vacancy_identity_writer(session, wait=False):
                row = session.scalar(
                    select(AutoApplication)
                    .where(AutoApplication.id == ledger_id)
                    .with_for_update(skip_locked=True)
                )
                if row is None or row.state != 'ready' or row.channel != 'email' or row.mode != 'live':
                    rset_before_close = True
                    return 'noop'
                now = utcnow()
                row.reason = 'vacancy_index_busy'
                row.next_attempt_at = now + timedelta(minutes=1)
                row.claim_token = None
                row.updated_at = now
                append_log(row, 'system', 'Vacancy identity index busy; deferred 1 minute without sending.')
                rset_before_close = True
                return 'deferred'
            settings = get_or_create_settings(session, for_update=True)
            row = session.scalar(
                select(AutoApplication)
                .where(AutoApplication.id == ledger_id)
                .with_for_update(skip_locked=True)
            )
            if row is None or row.state != 'ready' or row.channel != 'email' or row.mode != 'live':
                rset_before_close = True
                return 'noop'
            now = utcnow()
            profile, job, early = _check_ready_email_row(session, row, settings, now)
            if early is not None:
                rset_before_close = True
                return early
            assert profile is not None and job is not None

            current_cfg = smtp_config()
            if current_cfg is None:
                row.next_attempt_at = now + timedelta(minutes=15)
                row.claim_token = None
                row.updated_at = now
                rset_before_close = True
                return 'deferred'
            if (
                row.target != prepared_target
                or job.title != prepared_job_title
                or dict(row.documents or {}) != prepared_docs
                or current_cfg.from_address != prepared_from
                or (row.message_id and row.message_id != message_id)
            ):
                row.next_attempt_at = now + timedelta(minutes=1)
                row.claim_token = None
                row.updated_at = now
                append_log(row, 'system', 'Email inputs changed during SMTP connect; retrying without sending.')
                rset_before_close = True
                return 'deferred'

            # HARD INVARIANTS (Items 5 & 6 + Round 19 item 1 + Round 20 items 1 & 3):
            # commit sending + send_attempted + claim_token + sending_started_at +
            # profile-independent per-job send receipts (tagged with claim_token) BEFORE DATA.
            claim_token = str(uuid.uuid4())
            row.message_id = message_id
            row.state = 'sending'
            row.send_attempted = True
            row.claim_token = claim_token
            row.sending_started_at = now
            row.updated_at = now
            _, group_job_ids, _ = _vacancy_group_scope(session, job)
            _insert_send_receipts(
                session,
                job_ids=group_job_ids,
                row=row,
                now=now,
                claim_token=claim_token,
                ignore_conflicts=False,
            )
            append_log(row, 'system', f'Sending email to {row.target} (Message-ID {message_id}).')
            profile_id = row.profile_id
            job_id = row.job_id

        # Phase 4: after commit, re-check wall clock before DATA; the ONLY network call is server.data(raw_message).
        # Round 22/23 (item 1): immediately before DATA, one short lock-free read re-checks the live
        # gates, the email channel, the claim token and the manual job/company blockers. No DB lock is
        # held across network I/O (E1); the window between this read and DATA is an accepted residual.
        if smtp_send_fn is not None:
            block_reason = _email_send_block_reason_before_data(factory, ledger_id, claim_token)
            if block_reason is not None:
                raise _LiveGateClosedBeforeData(block_reason)
            data_started = True
            smtp_send_fn(cfg, message)
        else:
            if rcpt_deadline is not None and mono() > rcpt_deadline:
                rset_before_close = True
                raise _PreSendSmtpError('timeout', None)
            block_reason = _email_send_block_reason_before_data(factory, ledger_id, claim_token)
            if block_reason is not None:
                rset_before_close = True
                raise _LiveGateClosedBeforeData(block_reason)
            data_call = server.data
            data_started = True
            code, resp = data_call(raw_message)
            if code != 250:
                raise smtplib.SMTPDataError(code, resp)
    except Exception as error:  # noqa: BLE001
        # Proven failure BEFORE data() started (including DB transaction/lock/statement timeout,
        # post-commit deadline expiry, lost commit acknowledgement, or _PreSendSmtpError).
        if not data_started and isinstance(error, _LiveGateClosedBeforeData):
            # Round 22/23 (item 1): proven pre-DATA abort for a gate/blocker that changed after authorisation.
            # Close SMTP, delete receipts by claim_token, return the row to ``ready`` with
            # send_attempted=False. A gate change is not a send failure, so no attempt is counted.
            if server is not None:
                _smtp_rset(server)
                _smtp_close(server)
                server = None
            with factory.begin() as session:
                acquire_authorise_lock(session)
                session.execute(
                    delete(AutoApplySendReceipt).where(AutoApplySendReceipt.claim_token == claim_token)
                )
                row = session.scalar(
                    select(AutoApplication)
                    .where(
                        AutoApplication.id == ledger_id,
                        AutoApplication.state == 'sending',
                        AutoApplication.claim_token == claim_token,
                    )
                    .with_for_update()
                )
                if row is None:
                    return 'noop'
                now = utcnow()
                row.state = 'ready'
                row.send_attempted = False
                row.claim_token = None
                row.sending_started_at = None
                row.next_attempt_at = now + timedelta(minutes=5)
                row.updated_at = now
                append_log(
                    row, 'system',
                    f'Pre-DATA re-check failed ({error.reason}); not sent, deferred 5 minutes.',
                )
                return 'deferred'
        if not data_started or (smtp_send_fn is not None and isinstance(error, _PreSendSmtpError)):
            is_timeout = (
                _is_db_timeout_error(error)
                or isinstance(error, (TimeoutError, socket.timeout))
                or (isinstance(error, smtplib.SMTPServerDisconnected) and _has_timeout_cause_or_context(error))
                or (isinstance(error, _PreSendSmtpError) and error.category == 'timeout')
            )
            if server is not None:
                if rset_before_close or is_timeout:
                    _smtp_rset(server)
                _smtp_close(server)
                server = None
            if is_timeout:
                category, code = 'timeout', None
            elif isinstance(error, _PreSendSmtpError):
                category, code = error.category, error.code
            else:
                category, code = classify_smtp_error(error)
            reason = format_smtp_error(category, code)
            if claim_token is not None:
                with factory.begin() as session:
                    acquire_authorise_lock(session)
                    # Round 20 (item 3): proven pre-DATA abort deletes receipts by claim_token
                    # even if the ledger row is already gone (e.g. profile deleted mid-flight).
                    session.execute(
                        delete(AutoApplySendReceipt).where(
                            AutoApplySendReceipt.claim_token == claim_token
                        )
                    )
                    row = session.scalar(
                        select(AutoApplication)
                        .where(
                            AutoApplication.id == ledger_id,
                            AutoApplication.state == 'sending',
                            AutoApplication.claim_token == claim_token,
                        )
                        .with_for_update()
                    )
                    if row is not None:
                        row.send_attempted = False
                        row.claim_token = None
                        row.sending_started_at = None
                        record_transient_failure(row, reason, fallback_state='ready')
                        return row.state
            # Either we failed before committing, or the commit never took effect on PostgreSQL:
            # apply the existing pre-authorisation retry path with send_attempted unchanged (False).
            return _record_pre_auth_email_failure(factory, ledger_id, _PreSendSmtpError(category, code))
        # Once data() has been called, ANY error -> uncertain, never auto-retry!
        category, code = classify_smtp_error(error)
        reason = format_smtp_error(category, code)
        LOG.warning('Email send failed mid-transmission for auto_application=%s: %s', ledger_id, reason)
        with factory.begin() as session:
            acquire_authorise_lock(session)
            row = session.scalar(
                select(AutoApplication)
                .where(
                    AutoApplication.id == ledger_id,
                    AutoApplication.state == 'sending',
                    AutoApplication.claim_token == claim_token,
                )
                .with_for_update()
            )
            if row is not None:
                row.state = 'uncertain'
                row.reason = reason
                row.claim_token = None
                row.updated_at = utcnow()
                append_log(row, 'error', reason)
        return 'uncertain'
    finally:
        if server is not None:
            if rset_before_close:
                _smtp_rset(server)
            _smtp_close(server)

    now = utcnow()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        row = session.scalar(
            select(AutoApplication)
            .where(
                AutoApplication.id == ledger_id,
                AutoApplication.state == 'sending',
                AutoApplication.claim_token == claim_token,
            )
            .with_for_update()
        )
        if row is not None:
            row.state = 'sent'
            row.sent_at = now
            row.reason = None
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'Email sent.')
            mark_job_applied_on_sent(session, profile_id, job_id, now)
            return 'sent'
    return 'noop'


# --- Form reminders (no browser session in v1) ------------------------------------

def execute_form_application(
    ledger_id: int,
    *,
    session_factory=None,
) -> str:
    """Mark one ready form ledger row as ``needs_manual`` (``form_ready``) without opening any browser.

    Round 18 (item 1): auto-apply no longer runs any browser session or opens employer pages.
    A job whose only channel is a form goes straight to ``needs_manual`` with reason
    ``form_ready`` in both ``dry_run`` and ``live`` modes; nothing is sent to the employer.
    """
    factory = session_factory or SessionLocal
    now = utcnow()
    lease_cutoff = now - SENDING_LEASE_TIMEOUT

    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = get_or_create_settings(session, for_update=True)
        row = session.scalar(
            select(AutoApplication)
            .where(
                AutoApplication.id == ledger_id,
                AutoApplication.state == 'ready',
                AutoApplication.channel == 'form',
                or_(AutoApplication.claim_token.is_(None), AutoApplication.updated_at <= lease_cutoff),
            )
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return 'noop'

        # D3: Live and dry-run rows are separate; gate-off worker leaves live rows alone.
        run_mode = row.mode
        if live_row_gated_off(row):
            return 'noop'

        if run_mode == 'live':
            if not settings.enabled or settings.mode != 'live':
                row.next_attempt_at = now + timedelta(minutes=5)
                row.claim_token = None
                row.updated_at = now
                append_log(row, 'system', 'Live form reminder deferred: auto-apply disabled or switched to dry_run.')
                return 'deferred'
            if row.channel not in (settings.channels or []):
                row.state = 'skipped'
                row.reason = 'channel_disabled'
                row.claim_token = None
                row.updated_at = now
                append_log(row, 'system', 'Skipped: form channel is disabled.')
                return row.state

        profile = session.get(UserProfile, row.profile_id)
        job = session.scalars(
            select(Job).where(Job.id == row.job_id).options(
                joinedload(Job.employer_company),
                joinedload(Job.feed).joinedload(JobFeed.company),
                selectinload(Job.locations),
            )
        ).first() if row.job_id is not None else None
        if profile is None or job is None:
            row.state = 'skipped'
            row.reason = 'job_or_profile_missing'
            row.claim_token = None
            row.updated_at = now
            return row.state

        check = check_eligibility(
            session, profile, job, settings,
            mode=run_mode,
            ignore_ledger_id=row.id,
            lock_job_applications=(run_mode == 'live'),
        )
        if not check.eligible:
            if check.reason == 'daily_limit_reached':
                row.next_attempt_at = _next_utc_midnight(now)
                row.claim_token = None
                row.updated_at = now
                append_log(row, 'system', 'Daily live limit reached; deferred until next UTC day.')
                return 'deferred'
            if check.reason == 'sheet_not_imported':
                row.next_attempt_at = now + timedelta(minutes=5)
                row.claim_token = None
                row.updated_at = now
                append_log(row, 'system', 'Configured sheet has not been imported yet; deferred.')
                return 'deferred'
            row.state = 'skipped'
            row.reason = check.reason
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', f'Skipped before manual handoff: {check.reason}')
            return row.state

        if not _reservation_matches(row, check):
            row.state = 'skipped'
            row.reason = 'target_changed'
            row.claim_token = None
            row.updated_at = now
            append_log(row, 'system', 'Target, channel, or company changed; returned to planning.')
            return row.state

        docs_ok, stale_reason = verify_documents_fresh(session, profile, job, row)
        if not docs_ok:
            row.state = 'preparing'
            row.reason = stale_reason
            row.claim_token = None
            row.next_attempt_at = None
            row.updated_at = now
            append_log(row, 'system', f'Documents stale ({stale_reason}); returning to preparing.')
            return row.state

        row.state = 'needs_manual'
        row.reason = FORM_READY_REASON
        row.claim_token = None
        row.updated_at = now
        append_log(row, 'system', 'Documents ready; open the apply link to complete the form manually.')
        return row.state


# --- Manual form-ready digest notifications ---------------------------------------

def build_form_ready_notification_email(
    *,
    from_address: str,
    to_address: str,
    items: list[dict[str, Any]],
    message_id: str | None = None,
    base_url: str | None = None,
) -> EmailMessage:
    """Build a digest notification email (plain text + simple HTML) for ``form_ready`` rows.

    Includes only job title, company, match score, apply URL, and (when ``base_url`` is given)
    a Radius link. Never includes CV text or sheet notes.
    """
    clean_from = _normalize_header_value(from_address)
    clean_to = _normalize_header_value(to_address)
    if not clean_from or not clean_to:
        raise ValueError('From and To headers must be non-empty.')
    if not items:
        raise ValueError('Notification digest requires at least one item.')
    domain = clean_from.rsplit('@', 1)[-1]
    clean_msgid = _normalize_header_value(message_id or f'<radius-notify.{uuid.uuid4()}@{domain}>')
    count = len(items)
    noun = 'application' if count == 1 else 'applications'
    subject = _normalize_header_value(f'Radius: {count} {noun} to complete', max_length=200)

    clean_base = str(base_url or '').strip().rstrip('/')
    if clean_base and not apply_session.public_url(clean_base):
        clean_base = ''

    msg = EmailMessage()
    msg['From'] = clean_from
    msg['To'] = clean_to
    msg['Subject'] = subject
    msg['Message-ID'] = clean_msgid
    msg['Auto-Submitted'] = 'auto-generated'
    msg['X-Radius-Notification'] = 'form-ready-digest'

    intro = (
        f'{count} web-form {"application is" if count == 1 else "applications are"} '
        'waiting for you to open and complete:'
    )
    plain_lines = [intro, '']
    html_items: list[str] = []

    for index, item in enumerate(items, start=1):
        title = _normalize_header_value(item.get('title') or 'Untitled role', max_length=300)
        company = _normalize_header_value(item.get('company') or 'Unknown company', max_length=300)
        score = item.get('score')
        score_text = f' (match score: {int(score)})' if score is not None else ''
        raw_apply_url = str(item.get('apply_url') or '').strip()
        apply_url = raw_apply_url if apply_session.public_url(raw_apply_url) else ''
        job_id = item.get('job_id')
        radius_url = f'{clean_base}/jobs/{int(job_id)}' if (clean_base and job_id is not None) else ''

        plain_lines.append(f'{index}. {title} — {company}{score_text}')
        if apply_url:
            plain_lines.append(f'   Apply: {apply_url}')
        if radius_url:
            plain_lines.append(f'   Radius: {radius_url}')
        plain_lines.append('')

        esc_title = html.escape(title, quote=True)
        esc_company = html.escape(company, quote=True)
        esc_score = html.escape(score_text, quote=True)
        parts = [f'<strong>{esc_title}</strong> &mdash; {esc_company}{esc_score}']
        links: list[str] = []
        if apply_url:
            esc_apply = html.escape(apply_url, quote=True)
            links.append(f'<a href="{esc_apply}">Apply</a>')
        if radius_url:
            esc_radius = html.escape(radius_url, quote=True)
            links.append(f'<a href="{esc_radius}">Open in Radius</a>')
        if links:
            parts.append('<br>' + ' &middot; '.join(links))
        html_items.append(f'<li>{"".join(parts)}</li>')

    footer = 'Radius does not open or submit web forms automatically. Open each apply link above to complete it, then mark it as sent in Radius.'
    plain_lines.append(footer)
    msg.set_content('\n'.join(plain_lines) + '\n', charset='utf-8')

    html_body = (
        '<!doctype html><html><body>'
        f'<p>{html.escape(intro, quote=True)}</p>'
        f'<ol>{"".join(html_items)}</ol>'
        f'<p>{html.escape(footer, quote=True)}</p>'
        '</body></html>'
    )
    msg.add_alternative(html_body, subtype='html', charset='utf-8')
    return msg


class _NotificationRecheckFailed(Exception):
    """Round 23 (item 3): the reminder recipient or master switch changed before the digest's DATA."""


def _notification_allowed_before_data(factory, to_address: str) -> bool:
    """Round 23 (item 3): read-only, lock-free re-check right before the digest's ``DATA``.

    Re-runs the master switch and the recipient-ownership check (``RADIUS_APPLY_FROM``, the aliases,
    the current profile email) and requires ``RADIUS_AUTO_APPLY_NOTIFY_TO`` to still name the claimed
    recipient. Any failure to read counts as not allowed (fail closed).

    Round 24 (item 2): the master switch and the ownership inputs (the profile email) are read in one
    ``REPEATABLE READ READ ONLY`` snapshot bounded by ``statement_timeout``; a timeout counts as not
    allowed.
    """
    current = notify_to_address()
    if current is None or current.strip().casefold() != to_address.strip().casefold():
        return False
    try:
        with _pre_data_snapshot_session(factory) as session:
            enabled = session.scalar(
                select(AutoApplySettings.enabled).where(AutoApplySettings.id == 1)
            )
            return bool(enabled) and notify_recipient_owned(to_address, session)
    except Exception as exc:  # noqa: BLE001 - fail closed: no DATA
        LOG.warning(
            'form_ready_notify_recheck_timeout' if _is_statement_timeout(exc) else 'form_ready_notify_recheck_failed'
        )
        return False


def _smtp_send_notification(
    cfg: SmtpConfig,
    message: EmailMessage,
    to_address: str,
    *,
    total_timeout: float = NOTIFY_SMTP_TOTAL_TIMEOUT_SECONDS,
    monotonic_fn=None,
    before_data_fn=None,
) -> None:
    """Connect, authenticate, and send a notification strictly to ``to_address`` within a 60 s budget.

    Round 23 (item 3): ``before_data_fn`` runs right before ``DATA``; if it returns False, ``DATA``
    is not sent, SMTP is reset and closed, and ``_NotificationRecheckFailed`` is raised.

    Round 19 (item 6):
    - Before each SMTP command, set the socket timeout to the remaining budget; if none remains, stop.
    - A 250 reply to DATA is delivered, even when it arrives after the budget elapsed.
    - Any error after DATA started raises with ``ambiguous=True`` (retry later; duplicate is acceptable).
    - Any error before DATA started raises with ``ambiguous=False`` (definite failure with backoff).
    """
    mono = monotonic_fn or time.monotonic
    deadline = mono() + float(total_timeout)
    raw_message = message.as_bytes(policy=email_policy.SMTP)
    data_started = False

    def _remaining() -> float:
        rem = deadline - mono()
        if rem <= 0:
            raise _NotificationTimeoutError(ambiguous=data_started)
        return rem

    def _bound_socket(server) -> None:
        rem = _remaining()
        server.timeout = rem
        sock = getattr(server, 'sock', None)
        if sock is not None and hasattr(sock, 'settimeout'):
            sock.settimeout(max(0.001, rem))

    server = None
    try:
        if cfg.port == 465:
            server = smtplib.SMTP_SSL(
                cfg.host, cfg.port, timeout=_remaining(), context=ssl.create_default_context(),
            )
            _bound_socket(server)
            server.ehlo()
        else:
            server = smtplib.SMTP(cfg.host, cfg.port, timeout=_remaining())
            _bound_socket(server)
            server.ehlo()
            _bound_socket(server)
            server.starttls(context=ssl.create_default_context())
            _bound_socket(server)
            server.ehlo()
        if cfg.user and cfg.password:
            _smtp_auth_once(server, cfg.user, cfg.password, bound_socket_fn=_bound_socket)
        _bound_socket(server)
        mail_code, mail_resp = server.mail(cfg.from_address)
        if mail_code != 250:
            raise smtplib.SMTPSenderRefused(mail_code, mail_resp, cfg.from_address)
        _bound_socket(server)
        rcpt_code, rcpt_resp = server.rcpt(to_address)
        if rcpt_code not in (250, 251):
            raise smtplib.SMTPRecipientsRefused({to_address: (rcpt_code, rcpt_resp)})
        if before_data_fn is not None and not before_data_fn():
            _smtp_rset(server)
            raise _NotificationRecheckFailed()
        _bound_socket(server)
        data_started = True
        data_code, data_resp = server.data(raw_message)
        if data_code != 250:
            raise smtplib.SMTPDataError(data_code, data_resp)
        # 250 reply to DATA is delivered, even when it arrives late.
    except (_NotificationSmtpError, _NotificationRecheckFailed):
        raise
    except Exception as error:  # noqa: BLE001
        if (
            isinstance(error, (TimeoutError, socket.timeout))
            or _has_timeout_cause_or_context(error)
            or mono() >= deadline
        ):
            raise _NotificationTimeoutError(ambiguous=data_started) from error
        cat, code = classify_smtp_error(error)
        raise _NotificationSmtpError(cat, code, ambiguous=data_started) from error
    finally:
        if server is not None:
            rem = deadline - mono()
            if rem > 0.25:
                sock = getattr(server, 'sock', None)
                if sock is not None and hasattr(sock, 'settimeout'):
                    try:
                        sock.settimeout(min(2.0, rem))
                    except Exception:  # noqa: BLE001
                        pass
                _smtp_close(server)
            else:
                try:
                    server.close()
                except Exception:  # noqa: BLE001
                    pass


def _should_skip_form_ready_reminder(
    session: Session,
    row: AutoApplication,
    job: Job | None,
    *,
    all_vacancy_keys: set[str],
    group_job_ids: set[int],
    c_keys: tuple[str, ...],
    seen_vacancy_keys: set[str],
    seen_job_ids: set[int],
    active_radius_company_keys_cache: dict[int, set[str]],
) -> str | None:
    """Round 19 (item 4) + Round 20 (items 1 & 4): return skip reason if this ``form_ready`` row should not be reminded."""
    # 1. Deduplicate within the current batch by job_id (falling back to vacancy_key if job_id is absent).
    if group_job_ids and seen_job_ids.intersection(group_job_ids):
        return 'duplicate_vacancy'
    if not group_job_ids and seen_vacancy_keys.intersection(all_vacancy_keys):
        return 'duplicate_vacancy'

    # 1b. Per-job send receipt already exists (e.g. applied via email or form marked sent).
    if group_job_ids and session.scalar(
        select(AutoApplySendReceipt.id)
        .where(AutoApplySendReceipt.job_id.in_(sorted(group_job_ids)))
        .limit(1)
    ) is not None:
        return 'already_sent_receipt'

    # 2. Job now has a Journey application (status != 'new').
    if group_job_ids:
        has_journey = session.scalar(
            select(JobApplication.id)
            .where(
                JobApplication.profile_id == row.profile_id,
                JobApplication.job_id.in_(sorted(group_job_ids)),
                JobApplication.status != 'new',
            )
            .limit(1)
        ) is not None
        if has_journey:
            return 'already_tracked'

    # 3. Job now has a sheet row.
    sheet_role_conds = []
    if group_job_ids:
        sheet_role_conds.append(ExternalApplication.matched_job_id.in_(sorted(group_job_ids)))
    if job is not None:
        apply_url = (job.raw_metadata or {}).get('apply_url') or job.url
        job_norm_urls = {
            u for u in (normalize_url(job.url), normalize_url(apply_url), normalize_url(row.target)) if u
        }
        if job_norm_urls:
            sheet_role_conds.append(ExternalApplication.url_key.in_(sorted(job_norm_urls)))
        job_title_key = normalize_title(job.title)
        if c_keys and job_title_key:
            sheet_role_conds.append(and_(
                ExternalApplication.company_keys.overlap(list(c_keys)),
                ExternalApplication.title_key == job_title_key,
            ))
    elif row.target:
        norm_target = normalize_url(row.target)
        if norm_target:
            sheet_role_conds.append(ExternalApplication.url_key == norm_target)
    if sheet_role_conds and session.scalar(
        select(ExternalApplication.id).where(or_(*sheet_role_conds)).limit(1)
    ) is not None:
        return 'in_sheet'

    # 4. Active company block (Radius, sheet, or live ledger).
    if c_keys:
        c_key_set = set(c_keys)
        radius_keys = active_radius_company_keys_cache.get(row.profile_id)
        if radius_keys is None:
            radius_keys = set()
            active_apps = session.scalars(
                select(JobApplication)
                .where(
                    JobApplication.profile_id == row.profile_id,
                    JobApplication.status.in_(ACTIVE_RADIUS_STATUSES),
                )
                .options(
                    joinedload(JobApplication.job).joinedload(Job.employer_company),
                    joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
                )
            ).unique().all()
            for app in active_apps:
                if app.job is not None:
                    radius_keys.update(job_company_keys(app.job))
            active_radius_company_keys_cache[row.profile_id] = radius_keys
        if c_key_set.intersection(radius_keys):
            return 'company_active_radius'

        active_sheet_company = session.scalar(
            select(ExternalApplication.id)
            .where(
                ExternalApplication.status.in_(ACTIVE_SHEET_STATUSES),
                ExternalApplication.company_keys.overlap(list(c_keys)),
            )
            .limit(1)
        )
        if active_sheet_company is not None:
            return 'company_active_sheet'

        active_ledger_rows = session.scalars(
            select(AutoApplication)
            .where(
                AutoApplication.profile_id == row.profile_id,
                AutoApplication.id != row.id,
                AutoApplication.mode == 'live',
                AutoApplication.state.in_(COMPANY_BLOCKING_LEDGER_STATUSES),
                AutoApplication.company_keys.overlap(list(c_keys)),
            )
        ).all()
        for ledger_row in active_ledger_rows:
            if ledger_row_company_is_active(session, row.profile_id, ledger_row):
                return 'company_active_ledger'

    return None


def send_form_ready_notifications_once(
    *,
    session_factory=None,
    smtp_send_fn=None,
    now: datetime | None = None,
    now_fn=None,
    monotonic_fn=None,
    batch_limit: int = NOTIFY_BATCH_LIMIT,
) -> int:
    """Claim up to 20 un-notified ``form_ready`` rows with a fenced 15-minute lease and send one digest email.

    Round 19:
    - Requires the master switch (``settings.enabled``), plus an owned ``RADIUS_AUTO_APPLY_NOTIFY_TO`` and SMTP.
      Does NOT require live mode or ``RADIUS_AUTO_APPLY_LIVE``.
    - At claim time, skips rows whose job now has a Journey application, a sheet row, or an active
      company block, and deduplicates by ``vacancy_key`` across modes (one reminder per vacancy ever).
    - Round 23 (item 3): right before the digest's ``DATA``, re-checks the master switch and the
      recipient ownership; on a mismatch, no ``DATA``, SMTP is closed and the reservations are released
      by token without a backoff penalty.
    - Records the generated digest ``Message-ID`` in ``auto_apply_notifications`` so the inbox ignores
      only our own digests. Pre-DATA errors are definite failures with backoff; post-DATA errors are
      ambiguous and retried later (keeping the digest ID recorded); a 250 reply to DATA is delivered
      even if it arrives late.
    """
    to_address = notify_to_address(log_invalid=True)
    if to_address is None:
        return 0
    cfg = smtp_config()
    if cfg is None:
        return 0

    def _current_time() -> datetime:
        if now_fn is not None:
            return now_fn()
        return now if now is not None else utcnow()

    factory = session_factory or SessionLocal
    claimed_at = _current_time()
    lease_cutoff = claimed_at - NOTIFY_CLAIM_LEASE
    claim_token = str(uuid.uuid4())
    limit = max(1, min(int(batch_limit), NOTIFY_BATCH_LIMIT))
    domain = cfg.from_address.rsplit('@', 1)[-1]
    digest_message_id = f'<radius-notify.{uuid.uuid4()}@{domain}>'

    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.enabled:
            return 0
        # Round 22 (item 2): the reminder recipient must be the applicant's own address
        # (RADIUS_APPLY_FROM, an alias, or the profile's email); otherwise reminders are disabled.
        if not notify_recipient_owned(to_address, session):
            LOG.warning('notify_to_not_owned')
            return 0

        # Round 20 (item 4): expire stale 'reserved' reminder leases before claiming so ambiguous
        # failures or crashed claims can be re-sent once the 15-minute lease elapses.
        session.execute(
            delete(AutoApplyNotifiedJob).where(
                AutoApplyNotifiedJob.state == 'reserved',
                AutoApplyNotifiedJob.reserved_at <= lease_cutoff,
            )
        )

        rows = session.scalars(
            select(AutoApplication)
            .where(
                AutoApplication.state == 'needs_manual',
                AutoApplication.reason == FORM_READY_REASON,
                AutoApplication.notified_at.is_(None),
                AutoApplication.notify_attempts < MAX_NOTIFY_ATTEMPTS,
                or_(
                    AutoApplication.notify_next_attempt_at.is_(None),
                    AutoApplication.notify_next_attempt_at <= claimed_at,
                ),
                or_(
                    AutoApplication.notify_claim_token.is_(None),
                    AutoApplication.notify_claimed_at.is_(None),
                    AutoApplication.notify_claimed_at <= lease_cutoff,
                ),
            )
            .order_by(AutoApplication.created_at.asc(), AutoApplication.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        if not rows:
            return 0

        job_ids = sorted({int(row.job_id) for row in rows if row.job_id is not None})
        jobs_by_id: dict[int, Job] = {}
        if job_ids:
            for job in session.scalars(
                select(Job)
                .where(Job.id.in_(job_ids))
                .options(
                    joinedload(Job.employer_company),
                    joinedload(Job.feed).joinedload(JobFeed.company),
                )
            ).unique().all():
                jobs_by_id[int(job.id)] = job

        claimed_ids: list[int] = []
        items: list[dict[str, Any]] = []
        seen_vacancy_keys: set[str] = set()
        seen_job_ids: set[int] = set()
        active_radius_company_keys_cache: dict[int, set[str]] = {}
        insert = dialect_insert(session)

        for row in rows:
            job = jobs_by_id.get(int(row.job_id)) if row.job_id is not None else None
            if job is not None:
                _canonical_vk, group_job_ids, all_vkeys = _vacancy_group_scope(session, job)
                all_vkeys = set(all_vkeys) | {row.vacancy_key}
                c_keys = tuple(sorted(set(row.company_keys or ()) | set(job_company_keys(job))))
            else:
                group_job_ids = _vacancy_group_job_ids(session, int(row.job_id)) if row.job_id is not None else set()
                all_vkeys = {row.vacancy_key}
                c_keys = tuple(sorted(set(row.company_keys or ())))

            skip_reason = _should_skip_form_ready_reminder(
                session,
                row,
                job,
                all_vacancy_keys=all_vkeys,
                group_job_ids=group_job_ids,
                c_keys=c_keys,
                seen_vacancy_keys=seen_vacancy_keys,
                seen_job_ids=seen_job_ids,
                active_radius_company_keys_cache=active_radius_company_keys_cache,
            )
            if skip_reason is not None:
                row.notified_at = claimed_at
                row.notify_skipped = True
                row.notify_next_attempt_at = None
                row.notify_claim_token = None
                row.notify_claimed_at = None
                append_log(row, 'system', f'Skipped form-ready reminder at claim time ({skip_reason}).')
                continue

            # Round 20 (item 4): insert per-job reservations into auto_apply_notified_jobs with
            # ON CONFLICT DO NOTHING. Any conflict skips the job (permanently if 'notified',
            # deferred until lease expiry if 'reserved').
            if group_job_ids:
                sorted_gids = sorted(group_job_ids)
                reserved_ok = False
                with session.begin_nested() as sp:
                    inserted_ids = list(session.scalars(
                        insert(AutoApplyNotifiedJob)
                        .values([
                            {
                                'job_id': jid,
                                'claim_token': claim_token,
                                'state': 'reserved',
                                'reserved_at': claimed_at,
                            }
                            for jid in sorted_gids
                        ])
                        .on_conflict_do_nothing(index_elements=['job_id'])
                        .returning(AutoApplyNotifiedJob.job_id)
                    ).all())
                    if len(inserted_ids) == len(sorted_gids):
                        reserved_ok = True
                    else:
                        sp.rollback()
                if not reserved_ok:
                    existing = session.scalars(
                        select(AutoApplyNotifiedJob).where(AutoApplyNotifiedJob.job_id.in_(sorted_gids))
                    ).all()
                    if any(rec.state == 'notified' for rec in existing):
                        row.notified_at = claimed_at
                        row.notify_skipped = True
                        row.notify_next_attempt_at = None
                        row.notify_claim_token = None
                        row.notify_claimed_at = None
                        append_log(row, 'system', 'Skipped form-ready reminder at claim time (already_notified_job).')
                    else:
                        max_reserved = max((rec.reserved_at for rec in existing), default=claimed_at)
                        row.notify_next_attempt_at = max(
                            claimed_at + timedelta(minutes=1),
                            max_reserved + NOTIFY_CLAIM_LEASE,
                        )
                        row.notify_claim_token = None
                        row.notify_claimed_at = None
                    continue

            seen_vacancy_keys.update(all_vkeys)
            seen_job_ids.update(group_job_ids)
            claimed_ids.append(int(row.id))
            title = (job.title if job is not None and job.title else None) or (
                f'Job #{row.job_id}' if row.job_id is not None else row.vacancy_key
            )
            company = (job_company_name(job) if job is not None else None) or 'Unknown company'
            score = row.planned_score
            if score is None and row.job_id is not None:
                score = session.scalar(
                    select(ProfileJobMatch.match_score).where(
                        ProfileJobMatch.profile_id == row.profile_id,
                        ProfileJobMatch.job_id == row.job_id,
                    )
                )
            apply_url = row.target if apply_session.public_url(row.target or '') else (
                job.url if job is not None and apply_session.public_url(job.url or '') else ''
            )
            items.append({
                'id': int(row.id),
                'job_id': int(row.job_id) if row.job_id is not None else None,
                'title': title,
                'company': company,
                'score': int(score) if score is not None else None,
                'apply_url': apply_url,
            })
            row.notify_claim_token = claim_token
            row.notify_claimed_at = claimed_at

        if not claimed_ids:
            return 0

        message = build_form_ready_notification_email(
            from_address=cfg.from_address,
            to_address=to_address,
            items=items,
            message_id=digest_message_id,
        )
        session.add(AutoApplyNotification(
            message_id=digest_message_id,
            sent_at=claimed_at,
            row_count=len(claimed_ids),
        ))

    def _before_data() -> bool:
        return _notification_allowed_before_data(factory, to_address)

    try:
        if smtp_send_fn is not None:
            if not _before_data():
                raise _NotificationRecheckFailed()
            smtp_send_fn(cfg, message)
        else:
            _smtp_send_notification(
                cfg, message, to_address, monotonic_fn=monotonic_fn, before_data_fn=_before_data,
            )
    except _NotificationRecheckFailed:
        # Round 23 (item 3): recipient no longer owned or master switch off before DATA. A definite
        # non-send without backoff penalty: release the reservations by token and the digest ID;
        # the rows are re-claimed once the configuration is valid again.
        with factory.begin() as session:
            acquire_authorise_lock(session)
            session.execute(
                delete(AutoApplyNotifiedJob).where(AutoApplyNotifiedJob.claim_token == claim_token)
            )
            session.execute(
                delete(AutoApplyNotification).where(AutoApplyNotification.message_id == digest_message_id)
            )
            for row in session.scalars(
                select(AutoApplication)
                .where(
                    AutoApplication.id.in_(claimed_ids),
                    AutoApplication.notify_claim_token == claim_token,
                    AutoApplication.notified_at.is_(None),
                )
                .order_by(AutoApplication.id.asc())
                .with_for_update()
            ).all():
                row.notify_claim_token = None
                row.notify_claimed_at = None
        LOG.warning('form_ready_notify_recipient_changed')
        return 0
    except Exception as error:  # noqa: BLE001
        failed_at = _current_time()
        ambiguous = bool(isinstance(error, _NotificationSmtpError) and error.ambiguous)
        category, code = classify_smtp_error(error)
        safe_err = format_smtp_error(category, code)
        gave_up = False
        with factory.begin() as session:
            acquire_authorise_lock(session)
            failed_rows = session.scalars(
                select(AutoApplication)
                .where(
                    AutoApplication.id.in_(claimed_ids),
                    AutoApplication.notify_claim_token == claim_token,
                    AutoApplication.notified_at.is_(None),
                )
                .order_by(AutoApplication.id.asc())
                .with_for_update()
            ).all()
            for row in failed_rows:
                row.notify_attempts = int(row.notify_attempts or 0) + 1
                row.notify_claim_token = None
                row.notify_claimed_at = None
                if row.notify_attempts >= MAX_NOTIFY_ATTEMPTS:
                    row.notify_next_attempt_at = None
                    gave_up = True
                else:
                    delay = NOTIFY_RETRY_BACKOFF[min(row.notify_attempts - 1, len(NOTIFY_RETRY_BACKOFF) - 1)]
                    next_at = failed_at + delay
                    if ambiguous:
                        # Ambiguous failure keeps the reservation until the lease expires.
                        next_at = max(next_at, claimed_at + NOTIFY_CLAIM_LEASE)
                    row.notify_next_attempt_at = next_at
            if not ambiguous:
                # Proven pre-DATA failure: delete per-job reservations by token (even if ledger rows
                # are gone) and remove the unused digest Message-ID.
                session.execute(
                    delete(AutoApplyNotifiedJob).where(AutoApplyNotifiedJob.claim_token == claim_token)
                )
                session.execute(
                    delete(AutoApplyNotification).where(AutoApplyNotification.message_id == digest_message_id)
                )
        if gave_up:
            LOG.warning('form_ready_notify_gave_up (%s)', safe_err)
        elif ambiguous:
            LOG.warning('form_ready_notify_ambiguous (%s)', safe_err)
        else:
            LOG.warning('form_ready_notify_failed (%s)', safe_err)
        return 0

    sent_at = _current_time()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        # Round 20 (item 4): transition per-job reservations to 'notified' by token, independent
        # of whether the ledger rows still exist (e.g. profile deleted while SMTP was in flight).
        session.execute(
            update(AutoApplyNotifiedJob)
            .where(AutoApplyNotifiedJob.claim_token == claim_token)
            .values(state='notified')
        )
        notif = session.scalar(
            select(AutoApplyNotification).where(AutoApplyNotification.message_id == digest_message_id)
        )
        if notif is not None:
            notif.sent_at = sent_at
        sent_rows = session.scalars(
            select(AutoApplication)
            .where(
                AutoApplication.id.in_(claimed_ids),
                AutoApplication.notify_claim_token == claim_token,
                AutoApplication.notified_at.is_(None),
            )
            .order_by(AutoApplication.id.asc())
            .with_for_update()
        ).all()
        for row in sent_rows:
            row.notified_at = sent_at
            row.notify_skipped = False
            row.notify_next_attempt_at = None
            row.notify_claim_token = None
            row.notify_claimed_at = None
    return len(sent_rows)


# --- Reconciliation & Candidate Planning ------------------------------------------

def reconcile_sending_once(*, session_factory=None, now: datetime | None = None) -> int:
    """A4: Mark ONLY ``sending`` rows older than 45 minutes as ``uncertain`` (never auto-retried)."""
    factory = session_factory or SessionLocal
    current = now or utcnow()
    stale_before = current - SENDING_LEASE_TIMEOUT
    with factory.begin() as session:
        acquire_authorise_lock(session)
        rows = session.scalars(
            select(AutoApplication)
            .where(
                AutoApplication.state == 'sending',
                func.coalesce(AutoApplication.sending_started_at, AutoApplication.updated_at) <= stale_before,
            )
            .order_by(AutoApplication.id)
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            row.state = 'uncertain'
            row.claim_token = None
            row.reason = 'Sending lease expired (>45 min); verify in your mailbox before taking action.'
            row.updated_at = current
            append_log(row, 'system', 'Recovered stale sending row (>45 min); marked uncertain (never auto-retried).')
        return len(rows)


def _fetch_planner_candidates(
    session: Session,
    profile_id: int,
    settings: AutoApplySettings,
    run_mode: str,
    *,
    cursor: tuple[int, int] | None,
    limit: int,
) -> list[tuple[Job, int]]:
    """Fetch up to ``limit`` candidate ``(Job, match_score)`` pairs after ``cursor`` in score-desc, job_id-desc order."""
    # D4: Null-safe input comparisons (IS NOT DISTINCT FROM) and explicit rearmed_at reconsideration.
    # Round 5 (4.1): a save that changed min_score, manual_score or channels bumps settings_version,
    # so skipped and dry_run_done rows planned under the old settings are reconsidered.
    same_inputs = and_(
        AutoApplication.planned_score.is_not_distinct_from(ProfileJobMatch.match_score),
        AutoApplication.planned_content_hash.is_not_distinct_from(Job.source_content_hash),
        # Round 6 (10): NULL (planned before the column existed) is older than the current version.
        AutoApplication.settings_version == int(settings.settings_version or 1),
    )
    last_attempt_at = func.coalesce(AutoApplication.sending_started_at, AutoApplication.created_at)
    not_rearmed = or_(
        AutoApplication.rearmed_at.is_(None),
        AutoApplication.rearmed_at <= last_attempt_at,
    )
    blocking_ledger = select(AutoApplication.id).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.job_id == ProfileJobMatch.job_id,
        or_(
            and_(
                AutoApplication.mode == 'live',
                or_(AutoApplication.state != 'skipped', AutoApplication.send_attempted.is_(True)),
            ),
            and_(
                AutoApplication.mode == run_mode,
                AutoApplication.state.in_(('queued', 'preparing', 'ready', 'sending', 'sent', 'uncertain', 'needs_manual', 'failed')),
            ),
            and_(
                AutoApplication.mode == run_mode,
                AutoApplication.state == 'dry_run_done',
                not_rearmed,
                same_inputs,
            ),
            and_(
                AutoApplication.mode == run_mode,
                AutoApplication.state == 'skipped',
                AutoApplication.send_attempted.is_(False),
                AutoApplication.reason.is_distinct_from('target_changed'),
                not_rearmed,
                same_inputs,
            ),
        ),
    ).exists()
    already_tracked = select(JobApplication.id).where(
        JobApplication.profile_id == profile_id,
        JobApplication.job_id == ProfileJobMatch.job_id,
        JobApplication.status != 'new',
    ).exists()
    stmt = (
        select(Job, ProfileJobMatch.match_score)
        .join(ProfileJobMatch, and_(
            ProfileJobMatch.job_id == Job.id,
            ProfileJobMatch.profile_id == profile_id,
        ))
        .where(
            Job.is_active.is_(True),
            ProfileJobMatch.match_score >= settings.min_score,
            ProfileJobMatch.match_tier.notin_(('pending', 'unscorable')),
            ProfileJobMatch.score_version == current_score_version(),
            ~blocking_ledger,
            ~already_tracked,
        )
        .options(
            joinedload(Job.employer_company),
            joinedload(Job.feed).joinedload(JobFeed.company),
            selectinload(Job.locations),
        )
        .order_by(ProfileJobMatch.match_score.desc(), ProfileJobMatch.job_id.desc())
        .limit(limit)
    )
    if cursor is not None:
        stmt = stmt.where(
            tuple_(ProfileJobMatch.match_score, ProfileJobMatch.job_id) < cursor
        )
    rows = session.execute(stmt).unique().all()
    return [(job, int(score)) for job, score in rows]


def plan_candidates_once(*, session_factory=None) -> int:
    """Item 15 / D4 / E1: Plan a bounded batch using a rotating keyset cursor over the score band."""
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

        run_mode = effective_mode(settings.mode)
        settings_version = int(settings.settings_version or 1)
        in_flight_total = int(session.scalar(select(func.count()).select_from(AutoApplication).where(
            AutoApplication.profile_id == profile.id,
            AutoApplication.mode == run_mode,
            AutoApplication.state.in_(IN_FLIGHT_LEDGER_STATUSES),
        )) or 0)
        in_flight_email = int(session.scalar(select(func.count()).select_from(AutoApplication).where(
            AutoApplication.profile_id == profile.id,
            AutoApplication.mode == run_mode,
            AutoApplication.channel == 'email',
            AutoApplication.state.in_(IN_FLIGHT_LEDGER_STATUSES),
        )) or 0)
        total_budget = max(0, MAX_QUEUED_BATCH - in_flight_total)
        email_budget = max(0, min(settings.daily_limit, MAX_QUEUED_BATCH) - in_flight_email)

        cursor: tuple[int, int] | None = None
        if settings.planner_cursor_score is not None and settings.planner_cursor_job_id is not None:
            cursor = (int(settings.planner_cursor_score), int(settings.planner_cursor_job_id))

        candidates = _fetch_planner_candidates(
            session, profile.id, settings, run_mode, cursor=cursor, limit=PLAN_BATCH_LIMIT,
        )
        wrapped = False
        if not candidates and cursor is not None:
            # Reached end of score band -> wrap around to the top.
            wrapped = True
            cursor = None
            settings.planner_cursor_score = None
            settings.planner_cursor_job_id = None
            candidates = _fetch_planner_candidates(
                session, profile.id, settings, run_mode, cursor=None, limit=PLAN_BATCH_LIMIT,
            )

        if not candidates:
            settings.planner_cursor_score = None
            settings.planner_cursor_job_id = None
            return 0

        index_vacancy_identities(session, [job.id for job, _ in candidates])
        now = utcnow()
        last_evaluated: tuple[int, int] | None = None

        for job, match_score in candidates:
            result = check_eligibility(
                session, profile, job, settings,
                mode=run_mode, require_smtp_for_live_email=True,
            )
            if not result.eligible:
                last_evaluated = (match_score, job.id)
                if result.reason == 'very_fitting_manual' and result.vacancy_key and result.channel and result.target:
                    exists_same = session.scalar(select(AutoApplication.id).where(
                        AutoApplication.profile_id == profile.id,
                        AutoApplication.vacancy_key == result.vacancy_key,
                        AutoApplication.mode == run_mode,
                        AutoApplication.state == 'skipped',
                        AutoApplication.reason == 'very_fitting_manual',
                        AutoApplication.planned_score.is_not_distinct_from(result.score),
                        AutoApplication.planned_content_hash.is_not_distinct_from(job.source_content_hash),
                        AutoApplication.settings_version.is_not_distinct_from(settings_version),
                    ).limit(1)) is not None
                    if not exists_same:
                        session.add(AutoApplication(
                            profile_id=profile.id,
                            job_id=job.id,
                            vacancy_key=result.vacancy_key,
                            company_keys=list(result.company_keys),
                            channel=result.channel,
                            target=result.target,
                            mode=run_mode,
                            state='skipped',
                            reason='very_fitting_manual',
                            planned_score=result.score,
                            planned_content_hash=job.source_content_hash,
                            settings_version=settings_version,
                            log=[{'at': now.isoformat(), 'kind': 'system',
                                  'text': f'Score {result.score} >= {settings.manual_score}; left for manual application.'}],
                            created_at=now,
                            updated_at=now,
                        ))
                elif result.reason == 'ambiguous_channel' and result.vacancy_key:
                    # Item 10: neither email nor form channel is unambiguous -> mark needs_manual.
                    exists_manual = session.scalar(select(AutoApplication.id).where(
                        AutoApplication.profile_id == profile.id,
                        AutoApplication.vacancy_key == result.vacancy_key,
                        AutoApplication.mode == run_mode,
                        AutoApplication.state == 'needs_manual',
                    ).limit(1)) is not None
                    if not exists_manual:
                        try:
                            with session.begin_nested():
                                session.add(AutoApplication(
                                    profile_id=profile.id,
                                    job_id=job.id,
                                    vacancy_key=result.vacancy_key,
                                    company_keys=list(result.company_keys),
                                    channel='form',
                                    target=job.url or '',
                                    mode=run_mode,
                                    state='needs_manual',
                                    reason='ambiguous_channel',
                                    planned_score=result.score,
                                    planned_content_hash=job.source_content_hash,
                                    settings_version=settings_version,
                                    log=[{'at': now.isoformat(), 'kind': 'system',
                                          'text': 'Neither email nor form channel is unambiguous; apply manually.'}],
                                    created_at=now,
                                    updated_at=now,
                                ))
                                session.flush()
                        except IntegrityError:
                            pass
                # Transient rejections (company blocked, daily limit, sheet_not_imported, smtp_not_configured)
                # are NOT persisted.
                continue

            if total_budget <= 0:
                # Stop advancing cursor before eligible jobs we did not have budget to queue.
                break
            # Round 20 (item 8): advance the cursor past email-capacity skips so lower-scoring
            # form candidates are reached; the wrap revisits skipped email rows later.
            last_evaluated = (match_score, job.id)
            if result.channel == 'email' and email_budget <= 0:
                continue
            try:
                with session.begin_nested():
                    row = AutoApplication(
                        profile_id=profile.id,
                        job_id=job.id,
                        vacancy_key=result.vacancy_key or canonical_vacancy_key(job),
                        company_keys=list(result.company_keys),
                        channel=result.channel or 'form',
                        target=result.target or job.url,
                        mode=run_mode,
                        state='queued',
                        planned_score=result.score,
                        planned_content_hash=job.source_content_hash,
                        settings_version=settings_version,
                        log=[{'at': now.isoformat(), 'kind': 'system',
                              'text': f'Queued ({run_mode}, {result.channel}, score {result.score}).'}],
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                    session.flush()
                planned += 1
                total_budget -= 1
                if result.channel == 'email':
                    email_budget -= 1
            except IntegrityError:
                # Unique partial index prevented a duplicate live row.
                continue

        # Advance or wrap the rotating keyset cursor.
        if len(candidates) < PLAN_BATCH_LIMIT and last_evaluated == (candidates[-1][1], candidates[-1][0].id):
            settings.planner_cursor_score = None
            settings.planner_cursor_job_id = None
        elif last_evaluated is not None:
            settings.planner_cursor_score = last_evaluated[0]
            settings.planner_cursor_job_id = last_evaluated[1]
        elif wrapped:
            settings.planner_cursor_score = None
            settings.planner_cursor_job_id = None
    return planned


def advance_preparing_once(*, session_factory=None) -> int:
    """Advance up to 5 ``queued`` / ``preparing`` ledger rows toward ``ready`` (D3, D5, E1)."""
    factory = session_factory or SessionLocal
    now = utcnow()
    to_enqueue: list[dict[str, Any]] = []
    advanced = 0

    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.enabled:
            return 0
        filters = [
            AutoApplication.state.in_(('queued', 'preparing')),
            or_(AutoApplication.next_attempt_at.is_(None), AutoApplication.next_attempt_at <= now),
        ]
        # D3: When gated off live, leave live rows untouched.
        if not live_mode_allowed():
            filters.append(AutoApplication.mode == 'dry_run')
        rows = session.scalars(
            select(AutoApplication)
            .where(*filters)
            .order_by(AutoApplication.created_at.asc(), AutoApplication.id.asc())
            .limit(5)
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            profile = session.get(UserProfile, row.profile_id)
            job = session.scalars(
                select(Job).where(Job.id == row.job_id).options(
                    joinedload(Job.employer_company),
                    joinedload(Job.feed).joinedload(JobFeed.company),
                    selectinload(Job.locations),
                )
            ).first() if row.job_id is not None else None
            if profile is None or job is None:
                row.state = 'skipped'
                row.reason = 'job_or_profile_missing'
                row.updated_at = now
                advanced += 1
                continue
            run_mode = row.mode
            check = check_eligibility(session, profile, job, settings, mode=run_mode, ignore_ledger_id=row.id)
            if not check.eligible:
                if check.reason in TRANSIENT_BLOCK_REASONS:
                    # D5: Transient block keeps row in 'preparing' with a defer time; never turns into 'skipped'.
                    row.state = 'preparing'
                    row.reason = check.reason
                    if check.reason == 'daily_limit_reached':
                        row.next_attempt_at = _next_utc_midnight(now)
                    elif check.reason in ('sheet_not_imported', 'sheet_stale'):
                        row.next_attempt_at = now + timedelta(minutes=15)
                    else:
                        row.next_attempt_at = now + timedelta(minutes=15)
                    row.updated_at = now
                    append_log(row, 'system', f'Deferred while preparing ({check.reason}).')
                    continue
                row.state = 'skipped'
                row.reason = check.reason
                row.updated_at = now
                append_log(row, 'system', f'Skipped while preparing: {check.reason}')
                advanced += 1
                continue
            before_state = row.state
            enqueue_spec = advance_documents(session, profile, job, row)
            if enqueue_spec is not None:
                to_enqueue.append(enqueue_spec)
                advanced += 1
            elif row.state != before_state:
                advanced += 1

    # Enqueue preparation tasks outside our ledger transaction.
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


def send_next_ready_once(*, session_factory=None, smtp_send_fn=None) -> str | None:
    """D3: Send at most one ``ready`` application for the current effective mode; never consume live rows when gated off."""
    factory = session_factory or SessionLocal
    now = utcnow()
    lease_cutoff = now - SENDING_LEASE_TIMEOUT
    # Round 5 (4.3): E1 lock order — the advisory lock comes before any ledger row lock.
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        if settings is None or not settings.enabled:
            return None
        run_mode = effective_mode(settings.mode)
        row = session.scalars(
            select(AutoApplication)
            .where(
                AutoApplication.state == 'ready',
                AutoApplication.mode == run_mode,
                or_(AutoApplication.next_attempt_at.is_(None), AutoApplication.next_attempt_at <= now),
                or_(AutoApplication.claim_token.is_(None), AutoApplication.updated_at <= lease_cutoff),
            )
            .order_by(AutoApplication.created_at.asc(), AutoApplication.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if row is None:
            return None
        ledger_id, channel = row.id, row.channel

    if channel == 'email':
        return execute_email_application(ledger_id, session_factory=factory, smtp_send_fn=smtp_send_fn)
    return execute_form_application(ledger_id, session_factory=factory)


# --- Resolution & serialization ---------------------------------------------------

def resolve_auto_application(
    session: Session,
    ledger_id: int,
    *,
    resolution: str,
    reason: str | None = None,
    confirm_not_sent: bool = False,
) -> AutoApplication:
    if resolution not in {'sent', 'skipped'}:
        raise ValueError('Resolution must be "sent" or "skipped".')
    acquire_authorise_lock(session)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    if row.state not in {'uncertain', 'needs_manual'}:
        raise HTTPException(409, f'Only uncertain or needs_manual entries can be resolved (current state: {row.state}).')
    now = utcnow()
    if resolution == 'sent':
        receipt_token = row.claim_token or str(uuid.uuid4())
        row.state = 'sent'
        row.sent_at = row.sent_at or now
        row.claim_token = None
        row.reason = reason[:500] if reason else None
        row.updated_at = now
        append_log(row, 'user', 'Resolved as sent by applicant.')
        # Round 20 (item 2): resolving a form_ready (or uncertain) row as sent writes
        # profile-independent per-job receipts in the same transaction.
        if row.job_id is not None:
            job = session.get(Job, row.job_id)
            if job is not None:
                _, group_job_ids, _ = _vacancy_group_scope(session, job)
            else:
                group_job_ids = _vacancy_group_job_ids(session, int(row.job_id))
            _insert_send_receipts(
                session,
                job_ids=group_job_ids,
                row=row,
                now=row.sent_at or now,
                claim_token=receipt_token,
                ignore_conflicts=True,
            )
        mark_job_applied_on_sent(session, row.profile_id, row.job_id, now)
    else:
        was_uncertain_or_attempted = bool(row.send_attempted)
        row_claim_token = row.claim_token
        row.state = 'skipped'
        row.claim_token = None
        row.updated_at = now
        if confirm_not_sent:
            # D4 + Round 20 (item 3): explicit "allow again" clears send_attempted, deletes
            # receipts by claim_token (and ledger id), and sets rearmed_at > last attempt.
            row.send_attempted = False
            tokens = {
                tok for tok in session.scalars(
                    select(AutoApplySendReceipt.claim_token).where(
                        AutoApplySendReceipt.auto_application_id == row.id,
                        AutoApplySendReceipt.claim_token.is_not(None),
                    )
                ).all()
                if tok is not None
            }
            if row_claim_token is not None:
                tokens.add(row_claim_token)
            delete_conds = [AutoApplySendReceipt.auto_application_id == row.id]
            if tokens:
                delete_conds.append(AutoApplySendReceipt.claim_token.in_(sorted(tokens)))
            session.execute(delete(AutoApplySendReceipt).where(or_(*delete_conds)))
            attempt_times = [dt for dt in (row.sending_started_at, row.sent_at, row.created_at) if dt is not None]
            last_attempt = max(attempt_times) if attempt_times else now
            row.rearmed_at = max(now, last_attempt + timedelta(microseconds=1))
            row.reason = (reason[:500] if reason else 'Applicant confirmed not sent — allowed again.')
            append_log(row, 'user', 'Applicant confirmed application did not go out; cleared send_attempted and rearmed.')
        elif was_uncertain_or_attempted:
            # Item 6: keep send_attempted=True so role stays deduped unless explicitly confirmed!
            row.reason = (reason[:500] if reason else 'Marked as skipped (send attempt preserved; role stays deduped).')
            append_log(row, 'user', 'Resolved as skipped without not-sent confirmation; send_attempted preserved.')
        else:
            row.reason = (reason[:500] if reason else 'Marked as skipped by applicant.')
            append_log(row, 'user', 'Resolved as skipped by applicant.')
    return row


def auto_application_json(row: AutoApplication) -> dict[str, Any]:
    job = row.job
    return {
        'id': row.id,
        'profile_id': row.profile_id,
        'job_id': row.job_id,
        'job_title': job.title if job is not None else None,
        'company_name': job_company_name(job) if job is not None else None,
        'job_url': job.url if job is not None else None,
        'vacancy_key': row.vacancy_key,
        'company_keys': list(row.company_keys or []),
        'channel': row.channel,
        'target': row.target,
        'mode': row.mode,
        'state': row.state,
        'send_attempted': bool(row.send_attempted),
        'rearmed_at': row.rearmed_at.isoformat() if row.rearmed_at else None,
        'reason': row.reason,
        'attempts': int(row.attempts or 0),
        'next_attempt_at': row.next_attempt_at.isoformat() if row.next_attempt_at else None,
        'message_id': row.message_id,
        'documents': row.documents or {},
        'log': list(row.log or []),
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
        'sent_at': row.sent_at.isoformat() if row.sent_at else None,
        'notified_at': row.notified_at.isoformat() if row.notified_at else None,
        'notify_skipped': bool(getattr(row, 'notify_skipped', False)),
        'notify_attempts': int(row.notify_attempts or 0),
        'notification_status': form_ready_notification_status(row),
    }


def external_application_json(row: ExternalApplication) -> dict[str, Any]:
    """API projection for imported sheet rows (notes column never exists or leaves the parser)."""
    return {
        'id': row.id,
        'row_key': row.row_key,
        'title': row.title,
        'company': row.company,
        'company_keys': list(row.company_keys or []),
        'location': row.location,
        'status': row.status,
        'raw_status': row.raw_status,
        'event_date': row.event_date.isoformat() if row.event_date else None,
        'link': row.link,
        'matched_job_id': row.matched_job_id,
        'first_seen_at': row.first_seen_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
    }
