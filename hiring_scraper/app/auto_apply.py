from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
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
from typing import Any, Iterable, Literal, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, func, not_, or_, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from hiring_scraper.app import (
    application_documents_v2 as documents,
    application_pdf,
    application_preparation_queue,
    apply_session,
    auto_apply_reasons,
    auto_preparation,
    codex_runtime,
)
from hiring_scraper.app.application_deduplication import index_vacancy_identities
from hiring_scraper.app.applications import AUTO_APPLY_NEEDS_YOU, canonical_application_states_for_jobs
from hiring_scraper.app.board_scope import canonical_vacancy_url, expiry, vacancy_keys
from hiring_scraper.app.database import SessionLocal, dialect_insert
from hiring_scraper.app.document_filenames import job_document_filename
from hiring_scraper.app.job_search import profile_match_index_stale
from hiring_scraper.app.match_compute import current_score_version
from hiring_scraper.documents import editorial
from hiring_scraper.app.models import (
    ApplicationApplyUrl,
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
AUTHORISE_LOCK_KEY = 12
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
MAX_AUDIT_FIELDS = 100
PLAN_BATCH_LIMIT = 25
MAX_IN_FLIGHT = 5
MIN_WAITING_LIMIT = 25
CIRCUIT_BREAKER_THRESHOLD = 3
COMPANY_COOLDOWN_DAYS = 15
COMPANY_COOLDOWN = timedelta(days=COMPANY_COOLDOWN_DAYS)
SEND_WINDOW_START_HOUR = 7
SEND_WINDOW_END_HOUR = 22
DEFAULT_SEND_TIMEZONE = 'Europe/Berlin'

ACTIVE_ENGAGEMENT_RADIUS_STATUSES = ('open', 'in_gots_hand', 'interview', 'accepted')
APPLIED_COOLDOWN_RADIUS_STATUSES = ('waiting_for_reply', 'automated_application', 'rejected')
ACTIVE_RADIUS_STATUSES = (*ACTIVE_ENGAGEMENT_RADIUS_STATUSES, 'waiting_for_reply', 'automated_application')
ACTIVE_ENGAGEMENT_SHEET_STATUSES = ('planned', 'interview', 'accepted')
ACTIVE_SHEET_STATUSES = (*ACTIVE_ENGAGEMENT_SHEET_STATUSES, 'applied')
WORKING_STATES = ('queued', 'preparing', 'sending')
WAITING_STATES = ('awaiting_approval', 'ready')
IN_FLIGHT_STATES = (*WORKING_STATES, *WAITING_STATES)
ALL_LEDGER_STATES = ('queued', 'preparing', 'awaiting_approval', 'ready', 'sending', 'sent',
                     'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain')
TERMINAL_STAGES = frozenset({'rejected', 'closed', 'not_interested'})
TRANSIENT_REASONS = frozenset({
    'daily_limit_reached', 'sheet_stale', 'smtp_not_configured', 'profile_match_stale', 'job_match_dirty',
    'company_active_radius', 'company_active_sheet', 'company_active_ledger', 'company_cooldown',
    'circuit_breaker_paused', 'outside_send_window',
})
SMTP_ERROR_CATEGORIES = frozenset({
    'auth_failed', 'connect_failed', 'recipient_refused', 'sender_refused', 'data_error', 'timeout', 'other',
})


def acquire_authorise_lock(session: Session) -> None:
    session.execute(text('SELECT pg_advisory_xact_lock(:ns, :key)'), {'ns': LOCK_NAMESPACE, 'key': AUTHORISE_LOCK_KEY})


def live_mode_allowed() -> bool:
    return (os.environ.get('RADIUS_AUTO_APPLY_LIVE') or '').strip() == '1'


def effective_mode(mode: str | None) -> str:
    return 'live' if mode == 'live' and live_mode_allowed() else 'dry_run'


def send_window_timezone() -> tuple[str, tzinfo]:
    for key in ('RADIUS_AUTO_APPLY_TIMEZONE', 'TZ'):
        raw = (os.environ.get(key) or '').strip()
        if not raw:
            continue
        candidate = raw.lstrip(':') if key == 'TZ' else raw
        try:
            return candidate, ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            LOG.warning('Invalid %s=%r; falling back to %s', key, raw, DEFAULT_SEND_TIMEZONE)
    try:
        return DEFAULT_SEND_TIMEZONE, ZoneInfo(DEFAULT_SEND_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return 'UTC', timezone.utc


def within_send_window(now: datetime | None = None) -> bool:
    _, tz = send_window_timezone()
    local = _as_utc(now or utcnow()).astimezone(tz)
    return SEND_WINDOW_START_HOUR <= local.hour < SEND_WINDOW_END_HOUR


def next_send_window_start(now: datetime | None = None) -> datetime:
    _, tz = send_window_timezone()
    local = _as_utc(now or utcnow()).astimezone(tz)
    target_date = local.date() if local.hour < SEND_WINDOW_START_HOUR else local.date() + timedelta(days=1)
    return datetime(
        target_date.year, target_date.month, target_date.day,
        SEND_WINDOW_START_HOUR, 0, 0, tzinfo=tz,
    ).astimezone(timezone.utc)


def send_window_status_json(now: datetime | None = None) -> dict[str, Any]:
    tz_name, _ = send_window_timezone()
    current = _as_utc(now or utcnow())
    allowed = within_send_window(current)
    return {
        'start_hour': SEND_WINDOW_START_HOUR,
        'end_hour': SEND_WINDOW_END_HOUR,
        'timezone': tz_name,
        'open': allowed,
        'next_open_at': None if allowed else next_send_window_start(current).isoformat(),
    }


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
    from hiring_scraper.auto_apply_inbox import sent_imap_config

    cfg = sent_imap_config()
    return {
        'configured': cfg is not None,
        'folder': cfg.folder if cfg is not None and cfg.folder else None,
    }


def own_addresses(session: Session | None = None) -> frozenset[str]:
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
    """Live applications Radius sent today, plus attempts still in flight so they cannot overshoot the limit."""
    session.flush()
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = select(func.count()).select_from(AutoApplication).where(
        AutoApplication.profile_id == profile_id,
        AutoApplication.mode == 'live',
        AutoApplication.send_attempted.is_(True),
        or_(AutoApplication.state == 'sending', AutoApplication.sent_at.is_not(None)),
        func.coalesce(AutoApplication.sending_started_at, AutoApplication.sent_at) >= day_start,
    )
    if ignore_ledger_id is not None:
        stmt = stmt.where(AutoApplication.id != ignore_ledger_id)
    return int(session.scalar(stmt) or 0)


def ledger_counts(session: Session, profile_id: int | None, settings: AutoApplySettings | None) -> dict[str, int]:
    counts = dict.fromkeys(ALL_LEDGER_STATES, 0)
    if profile_id is not None:
        for state, mode, count in session.execute(
            select(AutoApplication.state, AutoApplication.mode, func.count())
            .where(AutoApplication.profile_id == profile_id)
            .group_by(AutoApplication.state, AutoApplication.mode)
        ).all():
            counts[state] += int(count)
            if state == 'needs_manual':
                counts[f'manual_{mode}'] = int(count)
    counts['used_today'] = live_sends_today(session, profile_id) if profile_id is not None else 0
    counts['daily_limit'] = settings_json(settings)['daily_limit']
    stale = stale_summary(session, profile_id)
    counts['stale_live'] = stale['live']['count']
    counts['stale_dry_run'] = stale['dry_run']['count']
    counts['stale_live_hand_edited'] = stale['live']['hand_edited']
    counts['stale_dry_run_hand_edited'] = stale['dry_run']['hand_edited']
    return counts


def append_log(row: AutoApplication, kind: str, message: str) -> None:
    row.log = [*(row.log or []), {'at': utcnow().isoformat(), 'kind': kind, 'text': str(message)[:500]}][-MAX_LOG_ENTRIES:]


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
_CLAUSE_MASK_RE = re.compile(
    _EMAIL_RE.pattern + r'|\bhttps?://\S+|\bwww\.\S+|\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b|\d[.,]\d', re.I,
)


def _address_ambiguous(description: str, start: int, end: int, address: str) -> bool:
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
    description = job.description or ''
    if _EMAIL_FORBIDDEN_RE.search(description):
        return []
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
        return list(accepted.values()) if accepted else []
    return list(accepted.values())


_RECRUITING_EMAIL_LOCAL_RE = re.compile(
    r'^(?:bewerb\w*|karriere|careers?|jobs?|recruit\w*|talent\w*|hr|human\.?resources|personal\w*|people|hiring|application\w*)$',
    re.I,
)
_GENERIC_NON_RECRUITING_LOCAL_RE = re.compile(
    r'^(?:info|office|mail|hello|hallo|service|support|sales|vertrieb|presse|press|marketing|'
    r'kommunikation|media|pr|empfang|zentrale|buchhaltung|accounting|billing|finance|rechnungen|'
    r'shop|orders?|bestellung\w*|feedback|it|admin|security|compliance|kontakt|contact)$',
    re.I,
)
_CONTACT_EMAIL_CLAUSE_RE = re.compile(
    r'\b(?:ansprechpartner(?:in)?|ansprechperson|kontakt(?:person)?|recruiting|recruiter(?:in)?|'
    r'personal(?:referent(?:in)?|abteilung|wesen)?|talent\s+acquisition|hiring|bewerb\w*|karriere|'
    r'fragen|r(?:ü|ue)ckfragen|questions?|contact(?:\s+person)?|apply)\b',
    re.I,
)
_OBFUSCATED_AT_RE = re.compile(
    r'(?<=[A-Z0-9._%+-])\s*[\(\[]\s*(?:@|at|ät|aet)\s*[\)\]]\s*(?=[A-Z0-9-])',
    re.I,
)
_OBFUSCATED_DOT_RE = re.compile(
    r'(?<=[A-Z0-9-])\s*[\(\[]\s*(?:dot|punkt)\s*[\)\]]\s*(?=[A-Z0-9-])',
    re.I,
)
_MAILTO_LINK_RE = re.compile(r'mailto:([^\s"\'<>?#]+)', re.I)
_REJECTED_CHANNEL_GAP = (
    r'(?:(?!\b(?:nur|only|sondern|but|instead|ohne|without|nach|after|da|weil|denn|because|please|'
    r'\w*bewerbung\w*|\w*unterlagen|\w*mappen?|applications?|postalisch\w*|hard\s+cop\w+)\b)[^.;!?\n]){0,60}'
)
_REJECTED_DE = (
    r'(?:nicht\s+(?:mehr\s+)?(?:be(?:rücksichtig|ruecksichtig|arbeit|antwort|acht)\w*|an(?:genommen|nehmen)?\b|akzeptier\w*|'
    r'entgegen\w*|gelesen|möglich|moeglich|erwünscht|gewünscht|zugelassen|zulässig|gestattet|gewertet)'
    r'|ausgeschlossen|unzulässig|unzulaessig|abgelehnt|unerwünscht)'
)
_REJECTED_EN = (
    r'(?:(?:not|never|cannot|(?:ca|wo)n[\'’]t|(?:are|is)n[\'’]t)\s+(?:be\s+)?'
    r'(?:accepted|considered|processed|reviewed|read|possible|taken\s+into\s+account)|(?:be|are|is)\s+(?:rejected|ignored|discarded))'
)
_EMAIL_FORBIDDEN_RE = re.compile(
    r'\b(?:'
    r'keine\s+(?:\w+\s+)?(?:e-?mail-?bewerbung(?:en)?|(?:bewerbung(?:en|sunterlagen)?|unterlagen)\s+'
    r'(?:(?!\b(?:sondern|bitte|nur)\b)[^.;!?\n]){0,40}\be-?mail)'
    rf'|(?<!vollständige\s)(?:e-?mail-?bewerbung(?:en)?|bewerbung(?:en|sunterlagen)?\b{_REJECTED_CHANNEL_GAP}\be-?mail)\b'
    rf'{_REJECTED_CHANNEL_GAP}\b{_REJECTED_DE}'
    rf'|per\s+e-?mail\s+(?:\w+\s+)?(?:ein|zu|über)\w+\s+bewerbung(?:en|sunterlagen)?\b{_REJECTED_CHANNEL_GAP}\b{_REJECTED_DE}'
    r'|bewerb\w*\b[^.;!?\n]{0,30}\bnicht\s+(?:per|via|über|ueber)\s+(?:(?:post|brief|fax)\s+(?:oder|und)\s+(?:per\s+)?)?e-?mail'
    rf'|(?<!incomplete\s)(?:(?:e-?mail(?:ed)?)\s+applications?|applications?\b{_REJECTED_CHANNEL_GAP}\be-?mail)\b'
    rf'{_REJECTED_CHANNEL_GAP}\b{_REJECTED_EN}'
    r'|(?:not|never|cannot|can[\'’]t|don[\'’]t|won[\'’]t|unable\s+to|no\s+longer)\s+(?:accept|consider|process|review|read)(?:ing)?\s+'
    rf'(?:\w+\s+)?(?:e-?mail(?:ed)?\s+(?:applications?|cvs?|resumes?)|(?:applications?|cvs?|resumes?)\b{_REJECTED_CHANNEL_GAP}\be-?mail)'
    r'|(?:do\s+not|don[\'’]t|never)\s+(?:e-?mail\s+(?:us\s+)?(?:your\s+|any\s+)?(?:applications?|cvs?|resumes?)'
    r'|(?:send|submit|apply|forward)\b(?:(?!\b(?:but|instead|please)\b)[^.;!?\n]){0,60}\b(?:by|via|through|per)\s+'
    r'(?:(?:post|mail|fax)\s+(?:or|and)\s+(?:by\s+|via\s+)?)?e-?mail)'
    r'|(?:no|not)\s+(?:applications?|cvs?|resumes?)\s+(?:accepted\s+)?(?:by|via)\s+(?:(?:post|mail|fax)\s+or\s+)?e-?mail'
    r')\b',
    re.I,
)


_PORTAL_ONLY_RE = re.compile(
    r'\b(?:ausschlie(?:ß|ss)lich|nur)\b[^.;!?\n]{0,60}\b(?:online|portal\w*|karriereportal\w*|bewerbungsportal\w*|\w*formular\w*)\b'
    r'|\bonly\s+(?:accept|consider)\b[^.;!?\n]{0,60}\b(?:online|portal|form)\b'
    r'|\bapply\s+(?:only|exclusively)\b[^.;!?\n]{0,40}\b(?:online|portal|form)\b',
    re.I,
)


def _normalize_text_for_fallback_emails(raw: str) -> str:
    from html import unescape
    from urllib.parse import unquote

    text = unescape(str(raw or ''))
    mailto_hits = [unquote(m.group(1)).strip() for m in _MAILTO_LINK_RE.finditer(text)]
    text = re.sub(r'<[^>]*>', ' ', text)
    text = _OBFUSCATED_AT_RE.sub('@', text)
    text = _OBFUSCATED_DOT_RE.sub('.', text)
    if mailto_hits:
        missing = [addr for addr in mailto_hits if addr and addr.casefold() not in text.casefold()]
        if missing:
            text = text + '\n' + ' '.join(missing)
    return text


@dataclass(frozen=True)
class _PostedAddress:
    address: str
    intent: bool
    contact: bool

    @property
    def local(self) -> str:
        return self.address.split('@', 1)[0]


def _posted_addresses(texts: list[str], own: frozenset[str]) -> list[_PostedAddress]:
    found: dict[str, _PostedAddress] = {}
    for raw in texts:
        text = _normalize_text_for_fallback_emails(raw)
        for match in _EMAIL_RE.finditer(text):
            start, end, address = match.start(), match.end(), match.group(0)
            if _address_ambiguous(text, start, end, address):
                continue
            candidate = _employer_address(address)
            if not candidate or candidate.casefold() in own:
                continue
            clause = _EMAIL_RE.sub('ADDRESS', _clause(text, start, end))
            if _NEGATION_RE.search(clause):
                continue
            key = candidate.casefold()
            known = found.get(key) or _PostedAddress(candidate, False, False)
            found[key] = _PostedAddress(
                known.address,
                known.intent or bool(_INTENT_RE.search(clause)),
                known.contact or bool(_CONTACT_EMAIL_CLAUSE_RE.search(clause)),
            )
    return list(found.values())


def _only_address(candidates: list[_PostedAddress]) -> str | None:
    return candidates[0].address if len(candidates) == 1 else None


@dataclass(frozen=True)
class EmployerIdentity:
    domains: frozenset[str] = frozenset()
    name_keys: tuple[str, ...] = ()

    def owns(self, address: str) -> bool:
        from hiring_scraper.app.auto_apply_inbox import _SHARED_DOMAINS

        domain = registrable_domain(address.rsplit('@', 1)[-1])
        if not domain or domain in _SHARED_DOMAINS:
            return False
        if domain in self.domains:
            return True
        label = domain.split('.', 1)[0].split('-')
        for key in self.name_keys:
            words = key.split()
            if ''.join(words) == ''.join(label):
                return True
            shared = min(len(words), len(label))
            if words[:shared] == label[:shared] and len(''.join(words[:shared])) >= 4:
                return True
        return False


def employer_identity(job: Job) -> EmployerIdentity:
    from hiring_scraper.app.auto_apply_inbox import _SHARED_DOMAINS
    from hiring_scraper.app.company_identity import is_hosted_job_site

    feed_company = job.feed.company if job.feed is not None else None
    posted_on_board = feed_company is not None and feed_company.category == 'job_board_source'
    urls: list[Any] = []
    for company in (job.employer_company, None if posted_on_board else feed_company):
        if company is not None:
            urls.extend((company.website_url, company.career_url, company.domain))
    if not posted_on_board:
        urls.extend((job.url, (job.raw_metadata or {}).get('apply_url')))
    domains: set[str] = set()
    for value in urls:
        if not isinstance(value, str) or not value.strip():
            continue
        url = value if '//' in value else f'https://{value}'
        try:
            domain = '' if is_hosted_job_site(url) else registrable_domain(urlsplit(url).hostname)
        except ValueError:
            continue
        if domain and domain not in _SHARED_DOMAINS:
            domains.add(domain)
    return EmployerIdentity(frozenset(domains), tuple(job_company_keys(job)))


def _extract_fallback_email_candidates(
    texts: list[str],
    own: frozenset[str],
    *,
    employer: EmployerIdentity | None = None,
) -> str | None:
    """Return the one address safe for unattended sending: named for applications, or the employer's recruiting mailbox."""
    posted = _posted_addresses(texts, own)
    explicit = [item for item in posted if item.intent]
    if explicit:
        return _only_address(explicit)
    if employer is None:
        return None
    return _only_address([
        item for item in posted
        if _RECRUITING_EMAIL_LOCAL_RE.match(item.local) and employer.owns(item.address)
    ])


def suggest_email_candidate(texts: list[str], own: frozenset[str]) -> str | None:
    """Return the most likely contact address for a person to review. Never use it for unattended sending."""
    posted = _posted_addresses(texts, own)
    named = [item for item in posted if not _GENERIC_NON_RECRUITING_LOCAL_RE.match(item.local)]
    tiers = (
        posted,
        [item for item in posted if item.intent],
        [item for item in posted if _RECRUITING_EMAIL_LOCAL_RE.match(item.local)],
        [item for item in named if item.contact],
        named,
        [item for item in posted if item.contact],
    )
    return next((address for tier in tiers if (address := _only_address(tier))), None)


def _explicit_application_email(job: Job, own: frozenset[str]) -> str | None:
    explicit = [addr for addr in application_emails(job) if addr.casefold() not in own]
    return explicit[0] if len(explicit) == 1 else None


def _posting_address_texts(job: Job) -> list[str]:
    listed = _employer_address((job.raw_metadata or {}).get('application_email'))
    return [*([listed] if listed else []), job.description or '']


def fallback_application_email(
    job: Job,
    *,
    browser_texts: list[str] | tuple[str, ...] = (),
    own: frozenset[str] = frozenset(),
) -> str | None:
    """Find a verified application address for unattended sending.

    `browser_texts` must quote the employer's page, never the browser assistant's own wording.
    """
    description = job.description or ''
    if _EMAIL_FORBIDDEN_RE.search(description):
        return None
    if explicit := _explicit_application_email(job, own):
        return explicit
    if _PORTAL_ONLY_RE.search(description):
        return None
    employer = employer_identity(job)
    for texts in (list(browser_texts), _posting_address_texts(job)):
        if found := _extract_fallback_email_candidates(texts, own, employer=employer):
            return found
    return None


def suggest_application_email(
    job: Job,
    *,
    browser_texts: list[str] | tuple[str, ...] = (),
    own: frozenset[str] = frozenset(),
) -> str | None:
    """Find a contact address the applicant can review and send to themselves."""
    if verified := fallback_application_email(job, browser_texts=browser_texts, own=own):
        return verified
    description = job.description or ''
    if _EMAIL_FORBIDDEN_RE.search(description):
        return None
    listed = _employer_address((job.raw_metadata or {}).get('application_email'))
    if listed and listed.casefold() not in own:
        return listed
    return suggest_email_candidate(list(browser_texts), own) or suggest_email_candidate([description], own)


def _email_fallback_meta(row: AutoApplication) -> dict[str, Any]:
    fallback = (row.documents or {}).get('email_fallback')
    return {'email_fallback': fallback} if isinstance(fallback, dict) else {}


def _target_matches_row(row: AutoApplication, check: Eligibility, settings: AutoApplySettings) -> bool:
    if (check.channel, check.target) == (row.channel, row.target):
        return True
    fallback = _email_fallback_meta(row).get('email_fallback')
    return bool(
        fallback is not None
        and row.channel == 'email'
        and 'email' in (settings.channels or ())
        and fallback.get('target') == row.target
        and check.channel == 'form'
        and fallback.get('from_target') == check.target
    )


def _follow_resolved_channel(row: AutoApplication, check: Eligibility, settings: AutoApplySettings) -> bool:
    """Move an unsent row between email and website when the preferred route changed."""
    if (row.send_attempted or check.channel is None or check.channel == row.channel
            or _target_matches_row(row, check, settings)):
        return False
    row.channel, row.target = check.channel, check.target
    row.documents = {key: value for key, value in (row.documents or {}).items()
                     if key not in ('approval', 'email_fallback')}
    append_log(row, 'system', f'Application route changed to {"website" if row.channel == "form" else "email"}.')
    return True


def _prepare_for_new_channel(row: AutoApplication, now: datetime) -> None:
    row.state, row.reason, row.next_attempt_at, row.updated_at = 'preparing', None, None, now
    _reset_notification(row)


class ChannelResolution(NamedTuple):
    channel: str | None
    target: str | None
    reason: str | None = None


def _has_known_application_form(
    job: Job,
    *,
    resolved_url: str | None = None,
    url_source: str | None = None,
) -> bool:
    from hiring_scraper.app import apply_urls
    from hiring_scraper.app.company_identity import is_application_system

    if url_source == 'user_browser' and isinstance(resolved_url, str) and apply_session.public_url(resolved_url):
        return True
    explicit_apply = (job.raw_metadata or {}).get('apply_url')
    if (
        isinstance(explicit_apply, str)
        and apply_session.public_url(explicit_apply)
        and not apply_urls.is_arbeitsagentur_url(explicit_apply)
    ):
        return True
    for candidate in (resolved_url, job.url):
        if isinstance(candidate, str) and apply_session.public_url(candidate) and is_application_system(candidate):
            return True
    return False


def _resolve_channel_for_allowed(
    job: Job,
    allowed: set[str],
    smtp_configured: bool,
    *,
    form_automation: bool = False,
    session: Session | None = None,
    profile_id: int | None = None,
    group_job_ids: set[int] | None = None,
    resolved_destination: tuple[str | None, str | None] | None = None,
) -> ChannelResolution:
    """Prefer the website. Email is direct only when no form is known and Radius cannot check the site itself."""
    from hiring_scraper.app import apply_urls

    if resolved_destination is not None:
        resolved_url, url_source = resolved_destination
    else:
        resolved_url, url_source = apply_urls.resolve_job_apply_url(
            job, session, profile_id=profile_id, group_job_ids=group_job_ids,
        )
    apply_url = resolved_url or job.url
    if is_linkedin_url(job.url) or is_linkedin_url(apply_url):
        return ChannelResolution(None, None, 'linkedin_excluded')
    website = 'form' in allowed and isinstance(apply_url, str) and apply_session.public_url(apply_url)
    has_form = _has_known_application_form(job, resolved_url=apply_url, url_source=url_source)
    if website and (form_automation or has_form):
        return ChannelResolution('form', apply_url)
    emails = application_emails(job)
    single_email = 'email' in allowed and len(emails) == 1
    if single_email and smtp_configured:
        return ChannelResolution('email', emails[0])
    if website:
        if len(emails) > 1:
            return ChannelResolution(None, None, 'ambiguous_channel')
        return ChannelResolution('form', apply_url)
    if single_email:
        return ChannelResolution(None, None, 'smtp_not_configured')
    return ChannelResolution(None, None, 'ambiguous_channel')


def resolve_channel(
    job: Job,
    settings: AutoApplySettings,
    smtp_configured: bool,
    *,
    session: Session | None = None,
    profile_id: int | None = None,
    group_job_ids: set[int] | None = None,
    resolved_destination: tuple[str | None, str | None] | None = None,
) -> ChannelResolution:
    allowed = set(settings.channels or ())
    resolved = _resolve_channel_for_allowed(
        job,
        allowed,
        smtp_configured,
        form_automation=bool(settings.form_automation),
        session=session,
        profile_id=profile_id,
        group_job_ids=group_job_ids,
        resolved_destination=resolved_destination,
    )
    if resolved.channel is not None or resolved.reason in ('linkedin_excluded', 'smtp_not_configured'):
        return resolved
    if allowed != {'email', 'form'}:
        unrestricted = _resolve_channel_for_allowed(
            job,
            {'email', 'form'},
            smtp_configured,
            session=session,
            profile_id=profile_id,
            group_job_ids=group_job_ids,
            resolved_destination=resolved_destination,
        )
        if unrestricted.channel is not None or unrestricted.reason == 'smtp_not_configured':
            return ChannelResolution(None, None, 'channel_disabled')
    return resolved


def vacancy_scope(session: Session, job: Job) -> tuple[str, set[int], set[str]]:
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
    return _ledger_row_company_block(row, 'live', now or utcnow()) is not None


def _job_sheet_urls(job: Job, *, extra_url: str | None = None) -> set[str]:
    from hiring_scraper.app import apply_urls

    external_urls = apply_urls.extract_all_external_apply_urls(job.raw_metadata)
    urls: set[str] = set()
    for raw in (job.url, extra_url, *external_urls):
        if not isinstance(raw, str) or not raw.strip():
            continue
        if norm := normalize_url(raw):
            urls.add(norm)
        if apply_urls.is_safe_http_url(raw):
            sanitized = apply_urls.sanitize_url_for_storage(raw)
            if norm_clean := normalize_url(sanitized):
                urls.add(norm_clean)
    return urls


def _escape_like(value: str) -> str:
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


_SHEET_PREFIX_CHUNK = 10
_SHEET_SCAN_PAGE_SIZE = 500
_SHEET_SCAN_MAX_PAGES = 20


def _find_matching_sheet_application(
    session: Session,
    job: Job,
    job_ids: set[int],
    c_keys: tuple[str, ...],
    *,
    extra_url: str | None = None,
    statuses: Iterable[str] | None = None,
) -> ExternalApplication | None:
    urls = _job_sheet_urls(job, extra_url=extra_url)
    title_key = normalize_title(job.title)
    conditions = [ExternalApplication.matched_job_id.in_(sorted(job_ids))]
    if urls:
        conditions.append(ExternalApplication.url_key.in_(sorted(urls)))
    if c_keys and title_key:
        conditions.append(and_(ExternalApplication.company_keys.overlap(list(c_keys)),
                               ExternalApplication.title_key == title_key))
    base_filters = [ExternalApplication.status.in_(tuple(statuses))] if statuses is not None else []
    exact = session.scalar(select(ExternalApplication).where(*base_filters, or_(*conditions)).limit(1))
    if exact is not None:
        return exact
    dedicated = _job_dedicated_urls(job, extra_url=extra_url)
    if not dedicated:
        return None
    prefixes = sorted({d.split('?', 1)[0].split('#', 1)[0] for d in dedicated if d})
    if not prefixes:
        return None
    for offset in range(0, len(prefixes), _SHEET_PREFIX_CHUNK):
        chunk = prefixes[offset:offset + _SHEET_PREFIX_CHUNK]
        like_clauses = [
            ExternalApplication.url_key.ilike(f'%{_escape_like(prefix)}%', escape='\\')
            for prefix in chunk
        ]
        last_id = 0
        for page in range(_SHEET_SCAN_MAX_PAGES):
            filters = [
                *base_filters,
                ExternalApplication.url_key.is_not(None),
                or_(*like_clauses),
            ]
            if last_id > 0:
                filters.append(ExternalApplication.id > last_id)
            candidates = session.scalars(
                select(ExternalApplication)
                .where(*filters)
                .order_by(ExternalApplication.id.asc())
                .limit(_SHEET_SCAN_PAGE_SIZE),
            ).all()
            for row in candidates:
                if row.url_key and _dedicated_vacancy_url(row.url_key) in dedicated:
                    return row
            if len(candidates) < _SHEET_SCAN_PAGE_SIZE:
                break
            next_id = getattr(candidates[-1], 'id', None)
            if not isinstance(next_id, int) or next_id <= last_id:
                return ExternalApplication(
                    row_key='__sheet_scan_ambiguous__',
                    title='Unverified historical spreadsheet application (scan limit reached)',
                    company='',
                    status='applied',
                )
            last_id = next_id
            if page + 1 == _SHEET_SCAN_MAX_PAGES:
                return ExternalApplication(
                    row_key='__sheet_scan_ambiguous__',
                    title='Unverified historical spreadsheet application (scan limit reached)',
                    company='',
                    status='applied',
                )
    return None


def _sheet_role_blocks(
    session: Session,
    job: Job,
    job_ids: set[int],
    c_keys: tuple[str, ...],
    *,
    extra_url: str | None = None,
) -> bool:
    return _find_matching_sheet_application(session, job, job_ids, c_keys, extra_url=extra_url) is not None


_GENERIC_APPLY_SEGMENTS = frozenset({'apply', 'bewerben', 'bewerbung', 'application', 'form'})
_LOCALE_QUERY_KEYS = frozenset({'lang', 'locale', 'language', 'hl'})


def _dedicated_vacancy_url(url: str | None) -> str | None:
    from hiring_scraper.app import apply_urls

    if not isinstance(url, str) or not url.strip():
        return None
    cleaned = apply_urls.sanitize_url_for_storage(url) if apply_urls.is_safe_http_url(url) else url
    if apply_urls.is_generic_without_identity(cleaned):
        return None
    canon = canonical_vacancy_url(cleaned)
    if not canon:
        return None
    normalized = normalize_url(canon)
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.casefold() not in _LOCALE_QUERY_KEYS
    ]
    query_str = urlencode(sorted(filtered_query))
    host = (parsed.hostname or '').removeprefix('www.')
    netloc = f'{host}:{parsed.port}' if parsed.port is not None else host
    query = f'?{query_str}' if query_str else ''
    fragment = f'#{parsed.fragment}' if parsed.fragment else ''
    return f'{netloc}{parsed.path}{query}{fragment}'


def _job_dedicated_urls(
    job: Job,
    *,
    extra_url: str | None = None,
    extra_urls: Iterable[str | None] = (),
) -> set[str]:
    from hiring_scraper.app import apply_urls

    external_urls = apply_urls.extract_all_external_apply_urls(job.raw_metadata)
    return {
        u
        for u in (
            _dedicated_vacancy_url(job.url),
            _dedicated_vacancy_url(extra_url),
            *(_dedicated_vacancy_url(raw) for raw in external_urls),
            *(_dedicated_vacancy_url(raw) for raw in extra_urls),
        )
        if u
    }


def _user_apply_urls_for_jobs(session: Session, profile_id: int | None, job_ids: Iterable[int]) -> dict[int, str]:
    ids = sorted({int(jid) for jid in job_ids if jid is not None})
    if profile_id is None or not ids:
        return {}
    result: dict[int, str] = {}
    batch_size = 500
    for offset in range(0, len(ids), batch_size):
        chunk = ids[offset:offset + batch_size]
        rows = session.execute(
            select(ApplicationApplyUrl.job_id, ApplicationApplyUrl.url).where(
                ApplicationApplyUrl.profile_id == profile_id,
                ApplicationApplyUrl.job_id.in_(chunk),
            ),
        ).all()
        for row in rows:
            if isinstance(row, tuple) or hasattr(row, '__len__'):
                try:
                    jid, raw_url = row[0], row[1]
                except (IndexError, TypeError):
                    continue
                if isinstance(raw_url, str) and raw_url.strip():
                    result[int(jid)] = raw_url.strip()
    return result


def _receipt_form_targets_for_jobs(session: Session, job_ids: Iterable[int]) -> dict[int, set[str]]:
    ids = sorted({int(jid) for jid in job_ids if jid is not None})
    if not ids:
        return {}
    result: dict[int, set[str]] = {}
    batch_size = 500
    for offset in range(0, len(ids), batch_size):
        chunk = ids[offset:offset + batch_size]
        rows = session.execute(
            select(AutoApplySendReceipt.job_id, AutoApplication.target)
            .join(AutoApplication, AutoApplication.id == AutoApplySendReceipt.auto_application_id)
            .where(
                AutoApplySendReceipt.job_id.in_(chunk),
                AutoApplication.channel == 'form',
                AutoApplication.target.is_not(None),
            ),
        ).all()
        for row in rows:
            if isinstance(row, tuple) or hasattr(row, '__len__'):
                try:
                    jid, target = row[0], row[1]
                except (IndexError, TypeError):
                    continue
                if isinstance(target, str) and target.strip():
                    result.setdefault(int(jid), set()).add(target.strip())
    return result


def application_role_keys(c_keys, title_key, urls) -> set[str]:
    keys = {f'url:{url}' for url in urls}
    if title_key:
        for c_key in c_keys:
            keys.add(f'role:{c_key}\0{title_key}')
    return keys


def _digest_role_keys(job: Job, *, extra_urls: Iterable[str | None] = ()) -> set[str]:
    return application_role_keys(
        job_company_keys(job),
        normalize_title(job.title),
        _job_dedicated_urls(job, extra_urls=extra_urls),
    )


def _same_role_as_job(
    other_job: Job,
    c_keys: tuple[str, ...],
    title_key: str,
    job_urls: set[str],
    *,
    other_extra_urls: Iterable[str | None] = (),
) -> bool:
    return not _digest_role_keys(other_job, extra_urls=other_extra_urls).isdisjoint(
        application_role_keys(c_keys, title_key, job_urls),
    )


def _ledger_row_blocks_vacancy(mode: str):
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
    key_set = set(c_keys)
    if not key_set and employer_company_id is None:
        return None
    now = _as_utc(now or utcnow())
    excluded_ids = exclude_job_ids or set()
    excluded_urls = exclude_urls or set()
    block: _CompanyBlock | None = None

    def _is_excluded_job(other_job: Job | None, other_job_id: int | None, other_extra_urls: Iterable[str | None] = ()) -> bool:
        if other_job_id is not None and other_job_id in excluded_ids:
            return True
        if other_job is not None and (exclude_title_key or excluded_urls):
            return _same_role_as_job(other_job, c_keys, exclude_title_key, excluded_urls, other_extra_urls=other_extra_urls)
        return False

    if tracked_apps is None:
        tracked_apps = session.scalars(
            select(JobApplication)
            .where(JobApplication.profile_id == profile_id, JobApplication.status.notin_(('new', 'not_interested')))
            .options(joinedload(JobApplication.job).joinedload(Job.employer_company),
                     joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company))
        ).unique().all()
    tracked_override_urls = _user_apply_urls_for_jobs(session, profile_id, [app.job_id for app in tracked_apps]) if excluded_urls else {}
    company_apps = [
        app for app in tracked_apps
        if app.status not in ('new', 'not_interested')
        and not _is_excluded_job(app.job, app.job_id, (tracked_override_urls.get(app.job_id),))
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


APPLIED_ROLE_STATUSES = ('waiting_for_reply', 'automated_application', 'interview', 'accepted', 'rejected')
APPLIED_SHEET_STATUSES = ('applied', 'interview', 'accepted', 'rejected')


def company_application_limit(
    session: Session,
    profile_id: int,
    job: Job,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    from hiring_scraper.app import apply_urls

    now = _as_utc(now or utcnow())
    _, job_ids, all_keys = vacancy_scope(session, job)
    company_name = job_company_name(job)
    c_keys = tuple(company_keys(company_name))
    title_key = normalize_title(job.title)
    resolved_url = apply_urls.resolve_apply_url(job, session, profile_id=profile_id, group_job_ids=job_ids)
    job_urls = _job_dedicated_urls(job, extra_url=resolved_url)

    tracked_apps = session.scalars(
        select(JobApplication)
        .where(JobApplication.profile_id == profile_id, JobApplication.status.notin_(('new', 'not_interested')))
        .options(
            joinedload(JobApplication.job).joinedload(Job.employer_company),
            joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().all()

    tracked_override_urls = _user_apply_urls_for_jobs(
        session,
        profile_id,
        [app.job_id for app in tracked_apps if app.status in APPLIED_ROLE_STATUSES],
    )
    for app in tracked_apps:
        if app.status not in APPLIED_ROLE_STATUSES:
            continue
        if app.job_id in job_ids or (
            app.job is not None
            and _same_role_as_job(app.job, c_keys, title_key, job_urls, other_extra_urls=(tracked_override_urls.get(app.job_id),))
        ):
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
        receipt_ids = [rj.id for rj in receipt_jobs]
        receipt_overrides = _user_apply_urls_for_jobs(session, profile_id, receipt_ids)
        receipt_targets = _receipt_form_targets_for_jobs(session, receipt_ids)
        for receipt_job in receipt_jobs:
            other_extras = (receipt_overrides.get(receipt_job.id), *receipt_targets.get(receipt_job.id, ()))
            if _same_role_as_job(receipt_job, c_keys, title_key, job_urls, other_extra_urls=other_extras):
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

    same_sheet = _find_matching_sheet_application(
        session,
        job,
        job_ids,
        c_keys,
        extra_url=resolved_url,
        statuses=APPLIED_SHEET_STATUSES,
    )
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


MIN_POSTING_CHARS = 400
POSTING_ABROAD = 'The workplace is outside the country where you are authorised to work.'
POSTING_TOO_SHORT = 'The stored posting is too short to confirm the role and its requirements.'
REVIEW_POSTING = 'Read the posting and apply manually.'


def _workplace_confirmed_abroad(job: Job, countries: set[str]) -> bool:
    from hiring_scraper import places
    from hiring_scraper.app import board_scope
    from hiring_scraper.app.scrape_filter import works_only_abroad

    if not countries or not all(works_only_abroad(job, country) for country in countries):
        return False
    if board_scope.fully_remote(job):
        return True
    feed_company = job.feed.company if job.feed is not None else None
    employer_countries = {board_scope.country_code(company.country_code)
                          for company in (job.employer_company, feed_company) if company is not None}
    for label, code, *_coordinates in board_scope._work_location_text_evidence(job):
        if board_scope._location_text_is_unspecified(label) or board_scope.location_text_countries(label):
            continue
        if code is None or ('DE' in countries and code not in employer_countries and places.parse_places(label)):
            return False
    return True


def posting_readiness(job: Job, *, authorized_country: str | None = None) -> tuple[str, str | None]:
    """Say whether an unattended application is safe: `ready`, `review` (a person decides) or `reject`, with the reason."""
    from hiring_scraper.app.analysis_gate import analysis_country
    from hiring_scraper.app.auto_apply_browser import closed_posting_statement
    from hiring_scraper.app.board_scope import country_code
    from hiring_scraper.app.contact_discovery import posting_lines

    description = '\n'.join(posting_lines(job.description or ''))
    if closed_posting_statement(description):
        return 'reject', 'posting_unavailable'
    countries = {code for code in (country_code(authorized_country), country_code(analysis_country())) if code}
    if _workplace_confirmed_abroad(job, countries):
        return 'review', POSTING_ABROAD
    if len(description) < MIN_POSTING_CHARS:
        return 'review', POSTING_TOO_SHORT
    return 'ready', None


def _posting_concern(profile: UserProfile, job: Job) -> str | None:
    preferences = saved_application_preferences(profile, None)
    country = preferences.get('authorization_country') if preferences.get('authorized_to_work') is not False else None
    readiness, reason = posting_readiness(job, authorized_country=country)
    return reason if readiness == 'review' else None


def _person_finishes(settings: AutoApplySettings, mode: str, channel: str | None) -> bool:
    return (mode == 'live' and settings.require_approval) or (channel == 'form' and not settings.form_automation)


def _hold_posting_for_review(session: Session, row: AutoApplication, concern: str, now: datetime) -> None:
    row.state, row.reason = 'needs_manual', f'{concern} {REVIEW_POSTING}'
    row.next_attempt_at, row.updated_at = None, now
    _reset_notification(row)
    append_log(row, 'system', row.reason)
    ensure_job_in_review(session, row.profile_id, row.job_id, now)


def _match_requires_verification(explanation: dict[str, Any]) -> bool:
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
    if min(score, int(explanation.get('fit_score', score))) < settings.min_score:
        return Eligibility(False, 'score_below_min', score=score)
    detected_lang, lang_detail = auto_preparation.posting_language_with_detail(job)
    if detected_lang == 'other':
        reason = f'posting_language_unsupported:{lang_detail}' if lang_detail else 'posting_language_unsupported'
        return Eligibility(False, reason, score=score)
    readiness, readiness_reason = posting_readiness(job)
    if readiness == 'reject':
        return Eligibility(False, readiness_reason, score=score)

    from hiring_scraper.app import apply_urls

    vacancy_key, job_ids, all_keys = vacancy_scope(session, job)
    if own_row is not None:
        all_keys.add(own_row.vacancy_key)
    own_id = own_row.id if own_row is not None else None
    c_keys = tuple(job_company_keys(job))
    title_key = normalize_title(job.title)
    resolved_destination = apply_urls.resolve_job_apply_url(
        job, session, profile_id=profile.id, group_job_ids=job_ids,
    )
    job_urls = _job_dedicated_urls(job, extra_url=resolved_destination[0])

    tracked_apps = session.scalars(
        select(JobApplication)
        .where(JobApplication.profile_id == profile.id, JobApplication.status != 'new')
        .options(
            joinedload(JobApplication.job).joinedload(Job.employer_company),
            joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
        )
    ).unique().all()
    tracked_overrides = _user_apply_urls_for_jobs(session, profile.id, [app.job_id for app in tracked_apps])
    if any(
        app.job_id in job_ids or (
            app.job is not None
            and _same_role_as_job(app.job, c_keys, title_key, job_urls, other_extra_urls=(tracked_overrides.get(app.job_id),))
        )
        for app in tracked_apps
    ):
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
        receipt_jobs = session.scalars(receipt_jobs_stmt).unique().all()
        receipt_ids = [rj.id for rj in receipt_jobs]
        receipt_overrides = _user_apply_urls_for_jobs(session, profile.id, receipt_ids)
        receipt_targets = _receipt_form_targets_for_jobs(session, receipt_ids)
        if any(
            _same_role_as_job(
                receipt_job,
                c_keys,
                title_key,
                job_urls,
                other_extra_urls=(receipt_overrides.get(receipt_job.id), *receipt_targets.get(receipt_job.id, ())),
            )
            for receipt_job in receipt_jobs
        ):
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
        ledger_overrides = _user_apply_urls_for_jobs(session, profile.id, [other.job_id for other in same_company_rows])
        if any(
            (
                other.job is not None
                and _same_role_as_job(other.job, c_keys, title_key, job_urls, other_extra_urls=(ledger_overrides.get(other.job_id),))
            )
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

    if _sheet_role_blocks(session, job, job_ids, c_keys, extra_url=resolved_destination[0]):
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

    resolved = resolve_channel(
        job,
        settings,
        smtp_configured=mode != 'live' or smtp_config() is not None,
        session=session,
        profile_id=profile.id,
        group_job_ids=job_ids,
        resolved_destination=resolved_destination,
    )
    if resolved.channel is None:
        return Eligibility(False, resolved.reason, vacancy_key=vacancy_key, company_keys=c_keys, score=score)
    if mode == 'live' and (resolved.channel == 'email' or settings.form_automation):
        if sheet_is_stale(settings):
            return Eligibility(False, 'sheet_stale')
        if live_sends_today(session, profile.id, ignore_ledger_id=own_id) >= settings.daily_limit:
            return Eligibility(False, 'daily_limit_reached')
    return Eligibility(True, None, resolved.channel, resolved.target, vacancy_key, c_keys, score)


_SHEET_TO_RADIUS_STAGE = {
    'planned': 'open', 'applied': 'waiting_for_reply', 'interview': 'interview',
    'accepted': 'accepted', 'rejected': 'rejected', 'closed': 'closed',
}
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
        return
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
    from hiring_scraper.app.sheet_matching import match_rows
    return match_rows(session_factory, rows, batch_size)


def _record_sheet_failure(factory, target_url: str, start_generation: int, message: str) -> None:
    try:
        with factory.begin() as session:
            settings = get_or_create_settings(session, for_update=True)
            if settings.sheet_url == target_url and int(settings.sheet_generation or 0) == start_generation:
                settings.sheet_last_attempt_at = settings.updated_at = utcnow()
                settings.sheet_last_error = message
    except Exception:
        LOG.warning('Could not record the sheet import failure')


def import_sheet_now(*, session_factory=None, sheet_url: str | None = None, fetch_fn=None,
                     match_batch_size: int = SHEET_MATCH_BATCH_SIZE) -> dict[str, Any]:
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
        sheet_csv_url(target_url)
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
        except Exception as error:
            message = f'{type(error).__name__}: {str(error)[:400]}'
            _record_sheet_failure(factory, target_url, start_generation, message)
            raise RuntimeError(message) from error
        return {'imported': len(rows), 'matched': sum(job is not None for job in matched.values()),
                'generation': start_generation + 1, 'sheet': payload}
    finally:
        _SHEET_IMPORT_INFLIGHT.release()


def ensure_job_in_review(session: Session, profile_id: int, job_id: int | None, now: datetime) -> None:
    """Ensure a job needing manual auto-apply attention appears in Journey under 'To review'."""
    job = session.get(Job, job_id) if job_id is not None else None
    if job is None:
        return
    canonical_id = _canonical_job_id(session, profile_id, job)
    stmt = dialect_insert(session)(JobApplication).values(
        profile_id=profile_id, job_id=canonical_id, status='new', previous_status=None, auto_created=True,
        created_at=now, updated_at=now,
    )
    session.execute(stmt.on_conflict_do_nothing(index_elements=['profile_id', 'job_id']))


def mark_job_applied_on_sent(session: Session, profile_id: int, job_id: int | None, now: datetime,
                             *, allowed_from: tuple[str, ...] = ('new',)) -> None:
    job = session.get(Job, job_id) if job_id is not None else None
    if job is None:
        return
    canonical_id = _canonical_job_id(session, profile_id, job)
    stmt = dialect_insert(session)(JobApplication).values(
        profile_id=profile_id, job_id=canonical_id, status='automated_application', previous_status=None,
        auto_created=True, created_at=now, updated_at=now,
    )
    session.execute(stmt.on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={
            'status': 'automated_application',
            'previous_status': case((JobApplication.status != 'automated_application', JobApplication.status),
                                    else_=JobApplication.previous_status),
            'auto_created': True,
            'updated_at': now,
        },
        where=JobApplication.status.in_(allowed_from),
    ))
    record_momentum_once_returning_id(session, profile_id, job, 'applied', occurred_at=now)


def _reset_notification(row: AutoApplication) -> None:
    row.notified_at = None
    row.notify_skipped = False
    row.notify_attempts = 0
    row.notify_next_attempt_at = None
    row.notify_claimed_at = None


def record_transient_failure(row: AutoApplication, reason: str, *, fallback_state: str) -> None:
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
    elif reason == 'outside_send_window':
        row.next_attempt_at = next_send_window_start(now)
    else:
        row.next_attempt_at = now + timedelta(minutes=15)
    append_log(row, 'system', f'Deferred ({reason}).')


def _skip(row: AutoApplication, reason: str, now: datetime) -> str:
    row.state, row.reason, row.claim_token, row.updated_at = 'skipped', reason, None, now
    append_log(row, 'system', f'Skipped: {reason}')
    return 'skipped'


def _language(profile: UserProfile, job: Job) -> str | None:
    detected = auto_preparation.posting_language(job)
    return detected if detected in ('de', 'en') else None


def _documents_fresh_digest(session: Session, profile_id: int, job_id: int, language: str) -> str | None:
    try:
        from hiring_scraper.app.application_pipeline import PreparationInput, input_digest
        fields, _ = documents.snapshot_inputs(session, profile_id, job_id, language)
        return input_digest(PreparationInput(**fields))
    except Exception:
        return None


def _render_id(render: Any) -> str:
    created = getattr(render, 'created_at', None)
    return f'{render.version}:{render.template}:{created.isoformat() if created is not None else ""}'


def _pinned_document_meta(meta: Any) -> dict[str, Any] | None:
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
    if not task or task.get('kind') != 'prepare' or (task.get('request') or {}).get('layout_repair'):
        return False
    req_language = (task.get('request') or {}).get('language')
    return not req_language or req_language == language


def _task_is_incomplete_prepare(task: dict[str, Any] | None, language: str) -> bool:
    return _task_matches_prepare(task, language) and task.get('state') in ('failed', 'partial', 'cancelled')


def _task_used_fallback(task: dict[str, Any] | None, language: str, digest: str | None) -> bool:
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


def _is_stale_pdf_check_finding(item: dict[str, Any], render: ApplicationDocumentRender | None) -> bool:
    if item.get('code') != 'review_format':
        return False
    msg = str(item.get('message') or '').strip()
    if msg.startswith('PDF check failed:'):
        return True
    if render is not None and item.get('unit_id') is None:
        checks = {c.get('code'): c.get('status') for c in (render.checks or ()) if isinstance(c, dict)}
        if checks.get('pdfium_control_chars') == 'passed':
            lowered = msg.casefold()
            if 'pdfium' in lowered and ('control' in lowered or 'replacement character' in lowered):
                return True
    return False


def _document_finding_issues(
    kind: str,
    doc: ApplicationDocument,
    *,
    render: ApplicationDocumentRender | None = None,
) -> list[str]:
    label = 'CV' if kind == 'cv' else 'Cover letter'
    findings = [
        item for item in (doc.findings or ())
        if isinstance(item, dict) and not _is_stale_pdf_check_finding(item, render)
    ]
    issues: list[str] = []
    high = [item for item in findings if item.get('severity') == 'high']
    if high:
        codes = ', '.join(dict.fromkeys(str(item.get('code') or 'finding') for item in high[:3]))
        issues.append(f'{label} has {len(high)} high-severity finding(s) ({codes}).')
    blocking_codes = list(dict.fromkeys(
        str(item.get('code')) for item in findings
        if item.get('severity') != 'high' and item.get('code') in application_pdf.LAYOUT_FINDINGS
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
        render = renders[kind]
        issues.extend(_document_finding_issues(kind, docs[kind], render=render))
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


def _layout_targets(latest, renders):
    targets = {}
    for kind, doc in latest.items():
        render = renders[kind]
        codes = {c['code'] for c in render.checks if c.get('status') != 'passed'
                 and c.get('code') in application_pdf.AUTO_APPLY_STRICT_CHECKS}
        if codes - {'page_count', 'entry_pagination', 'overflow'}:
            return {}
        for finding in doc.findings or ():
            if not isinstance(finding, dict) or finding.get('severity') == 'high':
                return {}
            if finding.get('code') in application_pdf.LAYOUT_FINDINGS:
                codes.add(finding['code'])
        if render.pages > application_pdf.PAGE_LIMITS[kind]:
            codes.add('page_count')
        if codes:
            targets[kind] = {'pages': render.pages, 'limit': application_pdf.PAGE_LIMITS[kind],
                             'issues': sorted(codes)}
    return targets


def _enqueue_layout_repair(factory, spec):
    with factory.begin() as session:
        acquire_authorise_lock(session)
        row = session.get(AutoApplication, spec['ledger_id'], with_for_update=True)
        settings = session.get(AutoApplySettings, 1)
        if (row is None or row.state != 'preparing' or row.send_attempted or row.claim_token
                or row.layout_repair_digest == spec['digest'] or not settings or not settings.enabled
                or effective_mode(settings.mode) != row.mode):
            return
        request = {'job_id': row.job_id, 'language': spec['language'], 'mode': 'full',
                   'model': codex_runtime.selected_model() or '',
                   'provider': codex_runtime.selected_provider(), 'layout_repair': spec['layout_repair'],
                   'input_digest': spec['digest']}
        application_preparation_queue.enqueue_repair(
            session, row.profile_id, row.job_id, request, spec['revisions'], spec['task_id'])
        row.layout_repair_digest = spec['digest']
        row.reason = 'Repairing PDF layout'
        append_log(row, 'system', f'Repairing PDF layout for {", ".join(spec["layout_repair"])}.')


def advance_documents(session: Session, profile: UserProfile, job: Job, row: AutoApplication) -> dict | None:
    now = utcnow()
    detected_lang, lang_detail = auto_preparation.posting_language_with_detail(job)
    if detected_lang == 'other':
        reason = f'posting_language_unsupported:{lang_detail}' if lang_detail else 'posting_language_unsupported'
        _skip(row, reason, now)
        return None
    language = detected_lang if detected_lang in ('de', 'en') else None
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
        ensure_job_in_review(session, row.profile_id, row.job_id, now)
        return None

    task = application_preparation_queue.status(session, profile.id, job.id)
    if _task_is_active(task):
        row.state, row.updated_at = 'preparing', now
        return None
    if _task_matches_prepare(task, language):
        failed_id = task.get('id')
        if task.get('state') in ('failed', 'partial') and failed_id and (row.documents or {}).get('failed_task') != failed_id:
            row.state, row.updated_at = 'preparing', now
            row.documents = {**_email_fallback_meta(row), 'failed_task': failed_id}
            label = ('Document preparation incomplete (review failed)' if task.get('state') == 'partial'
                     else 'Document preparation failed')
            record_transient_failure(row, label, fallback_state='preparing')
            if row.state == 'failed':
                ensure_job_in_review(session, row.profile_id, row.job_id, now)
            return None

    meta = verified_documents(
        session, profile, job,
        allow_user_origin=approval_required and has_user_edits,
        allow_editorial_findings=approval_required and has_user_edits,
    )
    if meta is not None:
        if row.channel == 'email' and (email_blocker := _email_posting_blocker(job)):
            row.documents = {**_email_fallback_meta(row), **meta}
            row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', email_blocker, None, now
            _reset_notification(row)
            append_log(row, 'system', email_blocker)
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
            return None
        row.documents = {**_email_fallback_meta(row), **meta}
        if row.channel == 'email' and (issues := application_email_issues(
            profile, job, recipient_email=row.target or '', language=language,
            letter_body=latest['letter'].body if latest['letter'] is not None else None,
        )):
            _hold_email_for_applicant(session, row, profile, issues, now)
            return None
        row.next_attempt_at, row.updated_at = None, now
        if row.channel == 'form' and not (settings and settings.form_automation):
            row.state, row.reason = 'needs_manual', FORM_READY
            _reset_notification(row)
            append_log(row, 'system', 'Documents ready; open the apply link to complete the form.')
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
        elif approval_required:
            concern = _posting_concern(profile, job)
            row.state, row.reason = 'awaiting_approval', f'Review before approving: {concern}' if concern else None
            _reset_notification(row)
            append_log(row, 'system', f'Documents ready ({language}); awaiting your approval before sending.')
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
        else:
            row.state, row.reason = 'ready', None
            append_log(row, 'system', f'Documents ready ({language}).')
        return None

    row.state, row.updated_at = 'preparing', now
    if (row.next_attempt_at is not None and row.next_attempt_at > now
            and (row.reason or '').startswith('PDF render failed for ')):
        return None
    digest = _documents_fresh_digest(session, profile.id, job.id, language)
    if not _task_is_incomplete_prepare(task, language) and all(
        _document_is_current(doc, language, digest, allow_user_origin=approval_required) for doc in latest.values()
    ):
        renders: dict[str, ApplicationDocumentRender] = {}
        for kind, doc in latest.items():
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
                elif row.state == 'failed':
                    ensure_job_in_review(session, row.profile_id, row.job_id, now)
                return None
        if len(renders) == 2:
            issues = _documents_quality_issues(latest, renders, task=task, language=language, digest=digest)
            if issues:
                if (settings and row.mode == effective_mode(settings.mode)
                        and not has_user_edits and not row.send_attempted and not row.claim_token
                        and row.layout_repair_digest != digest and not (task or {}).get('held')
                        and not _task_used_fallback(task, language, digest)
                        and (targets := _layout_targets(latest, renders))
                        and codex_runtime.status().get('enabled')):
                    return {'ledger_id': row.id, 'profile_id': profile.id, 'job_id': job.id,
                            'language': language, 'digest': digest, 'layout_repair': targets,
                            'task_id': (task or {}).get('id'),
                            'revisions': {kind: doc.revision for kind, doc in latest.items()}}
                if approval_required:
                    row.documents = {
                        **_email_fallback_meta(row),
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
                ensure_job_in_review(session, row.profile_id, row.job_id, now)
        return None

    if has_user_edits:
        reason = 'Hand-edited documents are incomplete or stale; review and apply manually.'
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', reason, None, now
        _reset_notification(row)
        append_log(row, 'system', reason)
        ensure_job_in_review(session, row.profile_id, row.job_id, now)
        return None

    if not codex_runtime.status().get('enabled'):
        row.next_attempt_at = now + timedelta(minutes=10)
        return None
    append_log(row, 'system', f'Queueing automatic document preparation ({language}).')
    return {'ledger_id': row.id, 'profile_id': profile.id, 'job_id': job.id, 'language': language,
            'revisions': {kind: doc.revision for kind, doc in latest.items() if doc is not None}}


def _header(value: Any, max_length: int | None = None) -> str:
    collapsed = ' '.join(str(value or '').split())
    return collapsed[:max_length] if max_length else collapsed


def _applicant_name(profile: UserProfile | None) -> str:
    if profile is None:
        return ''
    details = (profile.preferences or {}).get('application_details') or {}
    if not isinstance(details, dict):
        details = {}
    name = ' '.join(p.strip() for p in (details.get('first_name') or '', details.get('last_name') or '') if p.strip())
    return name or (profile.name or '').strip()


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
_REF_CODE = r'((?-i:[A-Z]{1,6} (?=\d))?[A-Z0-9][A-Z0-9._/-]{1,31})\b'
_REF_SEPARATOR = r'\s*(?:\([^)\n]{0,60}\)\s*)?(?::|#|\bis\b|\blautet\b)?\s*'
_POSTING_REF_RE = re.compile(
    r'\b(?:kenn(?:ziffer|zahl|-?nr\.?)|referenz(?:nummer|code|-?nr\.?|-?id)|ref\.?-?nr\.?|ausschreibungsnummer|'
    r'reference\s+(?:number|code|id|no\.?))' + _REF_SEPARATOR + _REF_CODE
    + r'|\b(?:referenz|reference|ref\.?)\s*[:#]\s*' + _REF_CODE,
    re.I,
)
_POSTING_ID_RE = re.compile(
    r'\b(?:stellen-?(?:id|nummer|code)|job-?\s?(?:id|code|nummer))' + _REF_SEPARATOR + _REF_CODE, re.I,
)
_REFERENCE_LABEL = (
    r'(?:kenn(?:ziffer|zahl)|referenz(?:nummer|code|-?nr|-?id)|ref\.?-?nr|ausschreibungsnummer|'
    r'stellen-?(?:id|nummer)|job-?\s?id|reference\s+(?:number|code|id))'
)
_REFERENCE_ASK_RE = re.compile(
    rf'\b(?:angaben?|angeben|geben\s+sie|gib|nennen|nenne|vermerken|betreff|unter|quot(?:e|ing)|mention|stat(?:e|ing)|'
    rf'include|citing)\b[^.!?\n]{{0,60}}\b{_REFERENCE_LABEL}\b'
    rf'|\b{_REFERENCE_LABEL}\b[^.!?\n]{{0,60}}\b(?:an(?:zu)?geben|nennen|vermerken|betreff(?:zeile)?|subject(?:\s+line)?)\b',
    re.I,
)


def _email_posting_blocker(job: Job) -> str | None:
    if _SINGLE_PDF_RE.search(job.description or ''):
        return 'Posting requests a single combined PDF; apply manually.'
    return None


def _extract_posting_reference(description: str | None) -> str | None:
    for pattern in (_POSTING_REF_RE, _POSTING_ID_RE):
        found: dict[str, str] = {}
        for match in pattern.finditer(description or ''):
            code = next(group for group in match.groups() if group).strip('.,;:')
            if any(ch.isdigit() for ch in code):
                found.setdefault(code.casefold(), code)
        if found:
            return next(iter(found.values())) if len(found) == 1 else None
    return None


_SALARY_ASK_RE = re.compile(
    r'\b(?:gehalts(?:vorstellung|wunsch|wünsch|erwartung|forderung|angabe)\w*|wunschgehalt\w*|'
    r'(?:vergütungs|einkommens|lohn)(?:vorstellung|erwartung|wunsch)\w*|'
    r'(?:salary|compensation|pay)\s+(?:expectations?|requirements?)|'
    r'(?:desired|expected)\s+(?:salary|compensation))\b',
    re.I,
)
_START_ASK_RE = re.compile(
    r'\b(?:(?:eintritts|start|einstiegs)(?:termin|datum)\w*|eintrittszeitpunkt\w*|'
    r'frühest(?:möglich)?\w*\s+(?:\w+\s+)?(?:eintritt|start|beginn|arbeitsbeginn|einstieg|verfügbar|termin)\w*|'
    r'verfügbarkeit(?!\s+(?:unser|der\b|des\b|von\b|eine|aller\b))|kündigungsfrist\w*|'
    r'ab\s+wann\s+(?:sie|du)\b[^.!?\n]{0,60}\b(?:anfangen|starten|beginnen|verfügbar|verfügung)|'
    r'earliest\s+(?:possible\s+)?(?:start\w*|joining|entry|availability)|start(?:ing)?\s+date|'
    r'(?:your|current|earliest)\s+(?:\w+\s+)?availability|notice\s+period|'
    r'when\s+you\s+(?:can|could|would\s+be\s+able\s+to|are\s+able\s+to)\s+start)\b',
    re.I,
)
_WEEKLY_HOURS_ASK_RE = re.compile(
    r'\b(?:(?:gewünscht|bevorzugt|ihr|dein)\w*\s+(?:\w+\s+)?(?:stundenumfang|stundenzahl|wochenstunden\w*|'
    r'wochenarbeitszeit|arbeitszeitumfang|arbeitsumfang)|(?:desired|preferred|your)\s+(?:weekly\s+)?(?:working\s+)?hours)\b',
    re.I,
)
_REQUEST_RE = re.compile(
    r'\b(?:angaben?|angeben|anzugeben|gib|geben\s+sie|nenn\w*|teil\w*\s+(?:sie\s+)?uns|mitteil\w*|mitzuteilen|schreib\w*|inkl|'
    r'inklusive|einschließlich|samt|bitte|please|includ(?:e|ing)|indicate|specify|state|tell\s+us|let\s+us\s+know|'
    r'mention|send\w*|schick\w*|unterlagen|bewerbungsunterlagen|lebenslauf|zeugniss\w*|cv|resume|'
    r'gehalts(?:vorstellung|wunsch|erwartung)\w*|wunschgehalt|salary\s+(?:expectation|requirement)\w*)\b',
    re.I,
)
_LIST_ITEM_CONTEXT_RE = re.compile(
    r'\b(?:lebenslauf|anschreiben|zeugniss\w*|gehalts(?:vorstellung|wunsch|erwartung)\w*|wunschgehalt|'
    r'cv|resume|cover\s+letter|salary\s+(?:expectation|requirement)\w*)\b',
    re.I,
)
_POSSESSIVE_LEAD_RE = re.compile(r'\b(?:ihr|dein|eur|your)\w*\s+(?:\w+\s+){0,2}$', re.I)
_DECLINED_LEAD_RE = re.compile(r'\b(?:keine?[nr]?|ohne|no)\s+(?:angaben?\s+)?(?:\w+\s+){0,2}$', re.I)
_DECLINED_TAIL_RE = re.compile(
    r'^[^.!?\n]{0,40}\b(?:nicht\s+(?:nötig|notwendig|erforderlich)|optional|freiwillig|not\s+(?:required|necessary|needed))\b', re.I,
)
_STATED_VALUE_RE = re.compile(
    r'[^\S\n]*(?:\([^)\n]{0,40}\)[^\S\n]*)?(?:range[^\S\n]*|band[^\S\n]*)?(?::|[-–—]|\bist\b|\bis\b|\bof\b)?[^\S\n]*'
    r'(?:(?:ab|zum|der|from|the|ca\.?|as\s+of)[^\S\n]+){0,2}(?:sofort\b|asap\b|as\s+soon\s+as|immediately\b|'
    r'nach\s+(?:vereinbarung|absprache)|€|eur\b|\$|£|\d)'
    r'|[^\S\n]*:?[^\S\n]*\n(?:ab[^\S\n]+)?(?:sofort|asap|nach\s+(?:vereinbarung|absprache)|\d{1,2}\.\d{1,2}\.\d{2,4})[^\S\n]*(?:\n|$)',
    re.I,
)
_POSTING_SENTENCE_BREAK_RE = re.compile(
    r'(?<!\binkl)(?<!\bbzw)(?<!\bggf)(?<!\bevtl)(?<!\bca)(?<!\bz\.B)(?<!\bz\. B)(?<!\bincl)[.!?](?=\s|$)|\n'
)
_ATTACHMENT_ASK_PATTERNS = {
    'work_reference': re.compile(r'\b(?:arbeitszeugnis\w*|reference\s+letters?|letters?\s+of\s+(?:reference|recommendation))\b', re.I),
    'certificate': re.compile(r'\b(?:zeugniss?\w*|zertifikat\w*|abschlusszeugnis\w*|certificates?|transcripts?)\b', re.I),
    'portfolio': re.compile(r'\b(?:arbeitsproben?|portfolio|work\s+samples?)\b', re.I),
}
_ATTACHMENT_REQUEST_RE = re.compile(
    r'\b(?:send\w*|schick\w*|einreich\w*|beifüg\w*|hochladen|bewerbung\s+(?:mit|inkl)|unterlagen|bewerbungsunterlagen|'
    r'lebenslauf|please\s+(?:send|include|attach|submit)|submit|attach|cv|resume)\b',
    re.I,
)


@dataclass(frozen=True)
class PostingApplicationRequirements:
    asks_salary: bool = False
    asks_start_date: bool = False
    reference_code: str | None = None
    asks_reference: bool = False
    asks_weekly_hours: bool = False
    single_pdf_only: bool = False
    requested_attachments: tuple[str, ...] = ()
    email_allowed: bool = True


def _posting_sentence(text: str, start: int, end: int) -> tuple[int, int]:
    left, right = 0, len(text)
    for match in _POSTING_SENTENCE_BREAK_RE.finditer(text):
        if match.end() <= start:
            left = match.end()
        elif match.start() >= end:
            right = match.start()
            break
    return left, right


def _listed_among_requested_items(text: str, line_start: int, sentence: str) -> bool:
    if len(sentence.split()) > 8:
        return False
    for line in reversed(text[:line_start].splitlines()[-6:]):
        if line.endswith(':'):
            return bool(_REQUEST_RE.search(line))
        if len(line.split()) > 8:
            return False
        if _LIST_ITEM_CONTEXT_RE.search(line):
            return True
    return False


def _asks_applicant_for(pattern: re.Pattern[str], text: str, *, self_evident: bool) -> bool:
    for match in pattern.finditer(text):
        left, right = _posting_sentence(text, match.start(), match.end())
        lead, tail = text[left:match.start()], text[match.end():right]
        if _DECLINED_LEAD_RE.search(lead) or _DECLINED_TAIL_RE.search(tail):
            continue
        if _STATED_VALUE_RE.match(text, match.end()):
            continue
        if (self_evident and not match.group(0).casefold().startswith('gehaltsangabe')) or (
            _POSSESSIVE_LEAD_RE.search(lead) or _REQUEST_RE.search(lead) or _REQUEST_RE.search(tail)
            or _listed_among_requested_items(text, left, text[left:right])
        ):
            return True
    return False


def extract_posting_requirements(description: str | None) -> PostingApplicationRequirements:
    """Read what the posting explicitly asks applicants to state or attach."""
    from hiring_scraper.app import contact_discovery

    text = '\n'.join(contact_discovery.posting_lines(description or ''))
    requested = tuple(
        kind for kind, pattern in _ATTACHMENT_ASK_PATTERNS.items()
        if any(
            _ATTACHMENT_REQUEST_RE.search(text[slice(*_posting_sentence(text, match.start(), match.end()))])
            for match in pattern.finditer(text)
        )
    )
    return PostingApplicationRequirements(
        asks_salary=_asks_applicant_for(_SALARY_ASK_RE, text, self_evident=True),
        asks_start_date=_asks_applicant_for(_START_ASK_RE, text, self_evident=False),
        reference_code=_extract_posting_reference(text),
        asks_reference=bool(_REFERENCE_ASK_RE.search(text)),
        asks_weekly_hours=_asks_applicant_for(_WEEKLY_HOURS_ASK_RE, text, self_evident=False),
        single_pdf_only=bool(_SINGLE_PDF_RE.search(text)),
        requested_attachments=requested,
        email_allowed=not _EMAIL_FORBIDDEN_RE.search(text),
    )


_SALARY_MENTION_RE = re.compile(
    r'\b(?:gehalt\w*|jahresgehalt\w*|vergütung\w*|brutto\w*|salary|compensation)\b'
    r'|\d[\d.,]*\s*(?:€|k€|eur\b|euro\b|usd\b)|\$\s*\d[\d.,]*',
    re.I,
)
_START_MENTION_RE = re.compile(
    r'\b(?:frühestens|frühestmöglich\w*|eintritt\w*|verfügbar\s+ab|kündigungsfrist\w*|'
    r'starttermin\w*|available\s+(?:from|starting|as\s+of)|earliest\s+start\w*|start\s+date|'
    r'notice\s+period|can\s+start)\b'
    r'|\b(?:kann|könnte)\b[^\n!?]{0,45}\b(?:ab|am|zum|sofort|\d{1,2}\.\s*(?:jan|feb|mär|apr|mai|jun|jul|aug|sep|okt|nov|dez|\d{1,2}\.))[^\n!?]{0,30}\b(?:beginnen|starten)\b'
    r'|\b(?:ab|am|zum|sofort)\b[^\n!?]{0,35}\bstehe\b[^\n!?]{0,35}\bzur\s+verfügung\b'
    r'|\bstehe\b[^\n!?]{0,35}\b(?:ab|am|zum|sofort)\b[^\n!?]{0,35}\bzur\s+verfügung\b',
    re.I,
)


_EMAIL_ATTACHMENT_MENTION_RE = re.compile(
    r'\b(?:lebenslauf|anschreiben|unterlagen|anhang|angehängt\w*|beigefügt\w*|anbei|'
    r'cv|resum[eé]|cover\s+letter|attach\w*|enclos\w*)\b',
    re.I,
)
_EMAIL_ATTACHMENT_DE_RE = re.compile(
    r'\b(?:lebenslauf|anschreiben|unterlagen|anhang|angehängt\w*|beigefügt\w*|anbei)\b',
    re.I,
)


def _strip_blocked_clauses(sentence: str, blocked: list[re.Pattern[str]], *, preserve_case: bool = True) -> str | None:
    """When a sentence combines attachments with unrequested logistics, preserve the attachment clause."""
    if not _EMAIL_ATTACHMENT_MENTION_RE.search(sentence):
        return None
    clauses = [clause.strip(' ,;:') for clause in re.split(r',\s+(?=[A-Za-zÄÖÜäöüß])', sentence) if clause.strip(' ,;:')]
    safe = [clause for clause in clauses if not any(pattern.search(clause) for pattern in blocked)]
    if safe and any(_EMAIL_ATTACHMENT_MENTION_RE.search(clause) for clause in safe):
        preserved = ', '.join(safe).rstrip('.!?')
        if preserve_case and sentence[:1].isupper() and preserved[:1].islower():
            preserved = preserved[0].upper() + preserved[1:]
        return f'{preserved}.'
    if _EMAIL_ATTACHMENT_DE_RE.search(sentence):
        return 'Meinen Lebenslauf und mein Anschreiben finden Sie im Anhang.'
    if re.search(r'\bcover\s+letter\b', sentence, re.I):
        return 'My CV and cover letter are attached.'
    return 'My application documents are attached.'


def drop_unrequested_terms(body: str, posting: str) -> str:
    """Remove salary or start-date sentences from an email body unless the posting asks for them."""
    requirements = extract_posting_requirements(posting)
    blocked = [pattern for asked, pattern in ((requirements.asks_salary, _SALARY_MENTION_RE),
                                              (requirements.asks_start_date, _START_MENTION_RE)) if not asked]
    if not blocked:
        return body.strip()
    paragraphs = []
    for p_idx, paragraph in enumerate(re.split(r'\n\s*\n', body.strip())):
        kept: list[str] = []
        for s_idx, sentence in enumerate(editorial.sentences(paragraph)):
            if any(pattern.search(sentence) for pattern in blocked):
                preserved = _strip_blocked_clauses(sentence, blocked, preserve_case=not (p_idx == 0 and s_idx == 0))
                if preserved:
                    kept.append(preserved)
            else:
                kept.append(sentence)
        if kept:
            paragraphs.append(' '.join(kept))
    return '\n\n'.join(paragraphs)


_WITHIN_SENTENCE = r'(?:(?!\.\s)[^!?\n]|\bca\.\s)'
_STATED_SALARY_RE = re.compile(
    r'\b(?:gehalts(?:vorstellung|wunsch|erwartung|forderung)\w*|wunschgehalt\w*|\w*jahresgehalt\w*|bruttogehalt\w*|'
    r'(?:vergütungs|einkommens|lohn)(?:vorstellung|erwartung|wunsch)\w*|salary|compensation)\b' + _WITHIN_SENTENCE + r'{0,80}?\d{2}',
    re.I,
)
_START_VALUE = (
    r'(?:\d{1,2}\.\s*(?:\d{1,2}\.|[a-zä]{3,})|\b\d{4}\b|\bsofort\b|\bimmediately\b|\b(?:monat|woche|month|week|quartal)\w*|'
    r'\b(?:januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember|'
    r'january|february|march|may|june|july|october|december)\b)'
)
_STATED_START_RE = re.compile(
    r'\b(?:frühest\w*|(?:eintritts|start)(?:termin|datum)\w*|kündigungsfrist\w*|verfügbar\w*|available|availability|'
    r'earliest|start(?:ing)?\s+date|notice\s+period)\b' + _WITHIN_SENTENCE + r'{0,60}?' + _START_VALUE
    + r'|\b(?:ab|am|zum|from|on|as\s+of)\s+(?:dem\s+|the\s+)?' + _START_VALUE + _WITHIN_SENTENCE
    + r'{0,50}?\b(?:beginnen|starten|anfangen|verfügbar|verfügung|available|start|join)\b'
    + r'|\b(?:beginnen|starten|anfangen|start|join)\b\s+(?:ab|am|zum|from|on|as\s+of)?\s*' + _START_VALUE,
    re.I,
)
_SALARY_PERIODS = {'year': ('pro Jahr', 'per year'), 'month': ('pro Monat', 'per month'), 'hour': ('pro Stunde', 'per hour')}


def saved_application_preferences(profile: UserProfile | None, language: str | None) -> dict[str, Any]:
    preferences = (profile.preferences if profile is not None else None) or {}
    details = preferences.get('application_details')
    saved = details.get('preferences') if isinstance(details, dict) else None
    localized = (preferences.get('localized_content') or {}).get(language or '')
    translated = localized.get('application_preferences') if isinstance(localized, dict) else None
    return {
        **(saved if isinstance(saved, dict) else {}),
        **{key: value for key, value in (translated or {}).items() if value},
    }


def _format_amount(raw: str, german: bool) -> str | None:
    if not re.fullmatch(r'\d+(?:\.\d{1,2})?', raw):
        return None
    whole, _, cents = raw.partition('.')
    text = f'{int(whole):,}' + (f'.{cents.ljust(2, "0")}' if cents.strip('0') else '')
    return text.translate(str.maketrans(',.', '.,')) if german else text


def _start_date_sentence(preferences: dict[str, Any], german: bool, today: date) -> str | None:
    notice = _header(preferences.get('notice_period'), 300).rstrip('.')
    try:
        available = date.fromisoformat(str(preferences.get('available_from') or ''))
    except ValueError:
        available = None
    if available is not None and available > today:
        if german:
            return f'Mein frühestmöglicher Eintrittstermin ist der {available:%d.%m.%Y}.'
        return f'My earliest possible start date is {available.day} {available:%B %Y}.'
    if notice:
        if notice[0].isdigit():
            return f'Meine Kündigungsfrist beträgt {notice}.' if german else f'My notice period is {notice}.'
        return f'Meine Kündigungsfrist: {notice}.' if german else f'My notice period: {notice}.'
    if available is not None:
        return 'Ich bin ab sofort verfügbar.' if german else 'I am available immediately.'
    return None


def requested_fact_sentences(requirements: PostingApplicationRequirements, preferences: dict[str, Any] | None,
                             language: str, *, today: date | None = None) -> dict[str, str]:
    """Phrase the saved profile facts a posting asks for. Facts that are not saved are left out."""
    saved = preferences or {}
    german = language == 'de'
    sentences: dict[str, str] = {}
    amount = _format_amount(str(saved.get('salary_amount') or ''), german)
    if requirements.asks_salary and amount:
        currency = _header(saved.get('salary_currency'), 3)
        period = _SALARY_PERIODS.get(str(saved.get('salary_period') or ''), ('', ''))[0 if german else 1]
        figure = ' '.join(filter(None, (amount, currency, period) if german else (currency, amount, period)))
        sentences['salary'] = (
            f'Meine Gehaltsvorstellung liegt bei {figure}.' if german else f'My salary expectation is {figure}.'
        )
    if requirements.asks_start_date and (start := _start_date_sentence(saved, german, today or utcnow().date())):
        sentences['start_date'] = start
    hours = _header(saved.get('weekly_hours'), 5)
    if requirements.asks_weekly_hours and hours:
        sentences['weekly_hours'] = (
            f'Mein gewünschter Stundenumfang beträgt {hours.replace(".", ",")} Stunden pro Woche.' if german
            else f'My preferred working time is {hours} hours per week.'
        )
    return sentences


def _unstated_fact_sentences(sentences: dict[str, str], stated_text: str) -> list[str]:
    stated = {
        'salary': bool(_STATED_SALARY_RE.search(stated_text)),
        'start_date': bool(_STATED_START_RE.search(stated_text)),
    }
    return [sentence for key, sentence in sentences.items() if not stated.get(key)]


def _with_fact_sentences(body: str, sentences: list[str]) -> str:
    if not sentences:
        return body
    paragraphs = re.split(r'\n\s*\n', body.strip())
    paragraphs.insert(max(1, len(paragraphs) - 1), ' '.join(sentences))
    return '\n\n'.join(paragraphs)


def _letter_field(letter_body: dict | None, key: str) -> str:
    field = letter_body.get(key) if isinstance(letter_body, dict) else None
    return str(field.get('text') or '').strip() if isinstance(field, dict) else ''


def _letter_prose(letter_body: dict | None) -> str:
    paragraphs = letter_body.get('paragraphs') if isinstance(letter_body, dict) else None
    return '\n'.join(str(item.get('text') or '') for item in paragraphs or () if isinstance(item, dict))


def compose_application_email_content(*, job_title: str, language: str, letter_body: dict | None,
                                      applicant_name: str,
                                      job_description: str = '',
                                      company_name: str = '',
                                      raw_metadata: dict[str, Any] | None = None,
                                      recipient_email: str = '',
                                      application_preferences: dict[str, Any] | None = None) -> tuple[str, str]:
    from hiring_scraper.app import contact_discovery

    title = _header(job_title)
    clean_name = _header(applicant_name, 120)
    german = language == 'de'
    requirements = extract_posting_requirements(job_description)
    ref_code = requirements.reference_code
    body = letter_body if isinstance(letter_body, dict) else {}
    letter_subject = _letter_field(body, 'subject')
    generic_subjects = {'bewerbung', 'application', 'anschreiben', 'cover letter'}
    use_letter_subject = bool(
        letter_subject
        and letter_subject.casefold() not in generic_subjects
        and (not title or letter_subject.casefold().startswith(('bewerbung ', 'application')))
    )
    subject_title = _header(letter_subject) if use_letter_subject else title
    subject = _header(
        editorial.format_application_subject(
            subject_title or title, language,
            applicant_name=clean_name, ref_code=ref_code, max_length=200,
        ),
        200,
    )
    salutation = _letter_field(body, 'salutation')
    if not salutation:
        salutation = contact_discovery.discover_salutation(
            job_description,
            company=company_name,
            raw_metadata=raw_metadata,
            language='de' if german else 'en',
            recipient_email=recipient_email,
        )
    email_text = drop_unrequested_terms(str(body.get('email_body') or ''), job_description)
    prose_title = editorial.clean_job_title_for_prose(title) or title
    if german:
        greeting = salutation or 'Liebes Team,'
        closing = 'Mit freundlichen Grüßen'
        opener = 'im' if greeting.rstrip().endswith(',') else 'Im'
        role_phrase = (
            f'den Bereich {prose_title}'
            if editorial.is_german_area_title(prose_title)
            else f'die Stelle als {prose_title}'
        )
        fallback_body = (
            f'{opener} Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen für {role_phrase}.\n\n'
            'Bei eventuellen Rückfragen stehe ich Ihnen gerne zur Verfügung. '
            'Ich freue mich, von Ihnen zu hören und mich persönlich bei Ihnen vorstellen zu können.'
        )
    else:
        greeting = salutation or 'Dear Hiring Team,'
        closing = 'Kind regards,'
        fallback_body = (
            f'I am happy to send you my application for the {prose_title} role.\n\n'
            'My CV and cover letter are attached. '
            'I look forward to telling you more in a conversation.'
        )
    main_body = email_text or fallback_body
    facts = requested_fact_sentences(requirements, application_preferences, 'de' if german else 'en')
    main_body = _with_fact_sentences(
        main_body, _unstated_fact_sentences(facts, f'{main_body}\n{_letter_prose(body)}'),
    )
    signature = '\n'.join(part for part in (closing, clean_name) if part)
    text_body = f'{greeting}\n\n{main_body}\n\n{signature}\n'
    return subject, text_body


SALUTATION_MISMATCH = 'salutation_recipient_mismatch'
MISSING_SALARY = 'missing_requested_salary'
MISSING_START_DATE = 'missing_requested_start_date'
MISSING_REFERENCE = 'missing_posting_reference'
ATTACHMENTS_TOO_LARGE = 'attachments_too_large'
EMAIL_CHECK_REASONS = (
    SALUTATION_MISMATCH, MISSING_SALARY, MISSING_START_DATE, MISSING_REFERENCE, ATTACHMENTS_TOO_LARGE,
)


def check_recipient_salutation_consistency(recipient_email: str, salutation: str, *, job_description: str = '',
                                           raw_metadata: dict[str, Any] | None = None) -> str | None:
    """Return a blocking reason when a personal mailbox belongs to someone other than the person greeted."""
    from hiring_scraper.app import contact_discovery

    matches = contact_discovery.salutation_matches_recipient(
        recipient_email, salutation, description=job_description, raw_metadata=raw_metadata,
    )
    return None if matches else SALUTATION_MISMATCH


def check_requested_items(job_description: str, *, subject: str, body: str, letter_body: dict | None,
                          language: str = '', application_preferences: dict[str, Any] | None = None) -> list[str]:
    """List what the posting explicitly asks for that neither the email nor the letter states."""
    requirements = extract_posting_requirements(job_description)
    outgoing = '\n'.join((_letter_field(letter_body, 'subject'), subject, body, _letter_prose(letter_body)))
    facts = requested_fact_sentences(requirements, application_preferences, language)
    missing = []
    for asked, key, stated, reason in (
        (requirements.asks_salary, 'salary', _STATED_SALARY_RE, MISSING_SALARY),
        (requirements.asks_start_date, 'start_date', _STATED_START_RE, MISSING_START_DATE),
    ):
        if asked and not stated.search(outgoing) and facts.get(key, '\0') not in outgoing:
            missing.append(reason)
    code = requirements.reference_code
    quoted = code.casefold() in outgoing.casefold() if code else _extract_posting_reference(outgoing) is not None
    if requirements.asks_reference and not quoted:
        missing.append(MISSING_REFERENCE)
    return missing


def application_email_issues(profile: UserProfile, job: Job, *, recipient_email: str, language: str,
                             letter_body: dict | None) -> list[str]:
    """Return every reason an unattended application email must wait for the applicant, most important first."""
    description = job.description or ''
    raw_metadata = job.raw_metadata if isinstance(job.raw_metadata, dict) else None
    subject, body = job_email_content(
        profile, job, recipient_email=recipient_email, language=language, letter_body=letter_body,
    )
    greetings = {_letter_field(letter_body, 'salutation'), body.split('\n', 1)[0]}
    issues = [
        reason for greeting in greetings
        if (reason := check_recipient_salutation_consistency(
            recipient_email, greeting, job_description=description, raw_metadata=raw_metadata))
    ][:1]
    issues.extend(check_requested_items(
        description, subject=subject, body=body, letter_body=letter_body, language=language,
        application_preferences=saved_application_preferences(profile, language),
    ))
    if oversized_default_attachments(profile):
        issues.append(ATTACHMENTS_TOO_LARGE)
    return issues


def job_email_content(profile: UserProfile | None, job: Job, *, recipient_email: str, language: str,
                      letter_body: dict | None) -> tuple[str, str]:
    return compose_application_email_content(
        job_title=job.title,
        language=language,
        letter_body=letter_body,
        applicant_name=_applicant_name(profile),
        job_description=job.description or '',
        company_name=job_company_name(job) or '',
        raw_metadata=job.raw_metadata if isinstance(job.raw_metadata, dict) else None,
        recipient_email=recipient_email,
        application_preferences=saved_application_preferences(profile, language),
    )


def _attachment_order(files: dict[str, tuple[str, bytes]]) -> list[str]:
    return [key for key in ('cv', 'cover_letter') if key in files] + [
        key for key in files if key not in ('cv', 'cover_letter')
    ]


def _attachment_manifest(message: EmailMessage, files: dict[str, tuple[str, bytes]]) -> dict[str, str]:
    names = [part.get_filename() or '' for part in message.iter_attachments()]
    return {
        'letter' if key == 'cover_letter' else key: name
        for key, name in zip(_attachment_order(files), names, strict=True)
    }


def build_custom_application_email(*, from_address: str, to_address: str, subject: str,
                                   text_body: str, applicant_name: str,
                                   files: dict[str, tuple[str, bytes]], message_id: str,
                                   sent_at: datetime | None = None) -> EmailMessage:
    clean_from, clean_to, clean_id = _header(from_address), _header(to_address), _header(message_id)
    clean_subject = _header(subject, 200)
    if not clean_from or not clean_to or not clean_id or not clean_subject:
        raise ValueError('From, To, Subject and Message-ID must be set.')
    msg_date = sent_at or utcnow()
    if msg_date.tzinfo is None:
        msg_date = msg_date.replace(tzinfo=timezone.utc)
    clean_name = _header(applicant_name, 120).replace('"', '').replace('<', '').replace('>', '').strip()
    msg = EmailMessage()
    msg['From'] = formataddr((clean_name, clean_from)) if clean_name else clean_from
    msg['Reply-To'] = clean_from
    msg['To'] = clean_to
    msg['Subject'] = clean_subject
    msg['Date'] = format_datetime(msg_date)
    msg['Message-ID'] = clean_id
    body_text = text_body if text_body.endswith('\n') else f'{text_body}\n'
    msg.set_content(body_text, charset='utf-8')
    used_names: set[str] = set()
    for key in _attachment_order(files):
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


def build_application_email(*, from_address: str, to_address: str, job_title: str, language: str,
                            letter_body: dict | None, applicant_name: str,
                            files: dict[str, tuple[str, bytes]], message_id: str,
                            sent_at: datetime | None = None,
                            job_description: str = '',
                            company_name: str = '',
                            raw_metadata: dict[str, Any] | None = None,
                            application_preferences: dict[str, Any] | None = None) -> EmailMessage:
    subject, text_body = compose_application_email_content(
        job_title=job_title, language=language, letter_body=letter_body,
        applicant_name=applicant_name, job_description=job_description,
        company_name=company_name, raw_metadata=raw_metadata, recipient_email=to_address,
        application_preferences=application_preferences,
    )
    return build_custom_application_email(
        from_address=from_address, to_address=to_address, subject=subject,
        text_body=text_body, applicant_name=applicant_name, files=files,
        message_id=message_id, sent_at=sent_at,
    )


MAX_EMAIL_EXTRA_ATTACHMENT_BYTES = 18 * 1024 * 1024


def _split_by_email_limit(rows: list[ProfileAttachment]) -> tuple[list[ProfileAttachment], list[ProfileAttachment]]:
    kept: list[ProfileAttachment] = []
    skipped: list[ProfileAttachment] = []
    total = 0
    for row in rows:
        size = int(row.size_bytes or 0)
        if total + size > MAX_EMAIL_EXTRA_ATTACHMENT_BYTES:
            skipped.append(row)
            continue
        total += size
        kept.append(row)
    return kept, skipped


def _default_attachment_rows(profile: UserProfile | None) -> list[ProfileAttachment]:
    rows = profile.attachments if profile is not None else ()
    return sorted((row for row in rows if row.include_by_default), key=lambda row: row.id)


def oversized_default_attachments(profile: UserProfile | None) -> list[str]:
    """Name the default documents that do not fit into one application email."""
    return [row.filename for row in _split_by_email_limit(_default_attachment_rows(profile))[1]]


def _default_profile_attachments(session: Session, profile_id: int) -> tuple[dict[str, tuple[str, bytes]], dict[str, str]]:
    from hiring_scraper.app.profiles import ATTACHMENT_CATEGORY_NAMES
    rows = session.scalars(
        select(ProfileAttachment)
        .where(ProfileAttachment.profile_id == profile_id, ProfileAttachment.include_by_default.is_(True))
        .order_by(ProfileAttachment.id)
    ).all()
    files: dict[str, tuple[str, bytes]] = {}
    labels: dict[str, str] = {}
    for row in _split_by_email_limit(list(rows))[0]:
        blob = bytes(row.data)
        key = f'attachment_{row.id}'
        cat_en, cat_de = ATTACHMENT_CATEGORY_NAMES.get(row.category, ('Additional document', 'Weitere Unterlagen'))
        files[key] = (row.filename, blob)
        labels[key] = f'{cat_de} / {cat_en}: {row.label} ({row.filename})'
    return files, labels


def _email_snapshot(message: EmailMessage, filenames: dict[str, str]) -> dict[str, Any]:
    text_part = message.get_body(preferencelist=('plain',))
    body_text = text_part.get_content() if text_part is not None else ''
    return {
        'subject': str(message['Subject'] or ''),
        'body': body_text,
        'attachments': dict(filenames),
    }


def _application_message(session: Session, row: AutoApplication, profile: UserProfile, job: Job,
                         from_address: str, *, sent_at: datetime | None = None) -> tuple[EmailMessage, dict[str, str]]:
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
        files[key] = (job_document_filename(kind, language, profile, job), bytes(render.pdf))
    extra_files, _ = _default_profile_attachments(session, row.profile_id)
    files.update(extra_files)
    message = build_application_email(
        from_address=from_address, to_address=row.target, job_title=job.title, language=language,
        letter_body=letter_body, applicant_name=name,
        files=files, message_id=row.message_id or make_msgid(domain=from_address.rsplit('@', 1)[-1]),
        sent_at=sent_at, job_description=job.description or '',
        company_name=job_company_name(job) or '',
        raw_metadata=job.raw_metadata if isinstance(job.raw_metadata, dict) else None,
        application_preferences=saved_application_preferences(profile, language),
    )
    return message, _attachment_manifest(message, files)


def classify_smtp_error(error: BaseException) -> tuple[str, int | None]:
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
    except Exception:
        try:
            server.close()
        except Exception:
            pass


def _smtp_rset(server) -> None:
    try:
        server.rset()
    except Exception:
        pass


class _AbortBeforeData(Exception):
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


def _hold_email_for_applicant(session: Session, row: AutoApplication, profile: UserProfile, issues: list[str],
                              now: datetime) -> None:
    meta = row.documents if isinstance(row.documents, dict) else {}
    row.documents = {key: value for key, value in meta.items() if key != 'approval'}
    row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', issues[0], None, now
    row.message_id = None
    _reset_notification(row)
    summary = '; '.join(auto_apply_reasons.human_reason(issue) or issue for issue in issues)
    if ATTACHMENTS_TOO_LARGE in issues:
        summary += f' ({", ".join(oversized_default_attachments(profile))})'
    append_log(row, 'system', f'Email not sent: {summary}.')
    ensure_job_in_review(session, row.profile_id, row.job_id, now)


def _pinned_email_issues(session: Session, row: AutoApplication, profile: UserProfile, job: Job) -> list[str]:
    meta = row.documents if isinstance(row.documents, dict) else {}
    pinned = _document_meta_entry(meta, 'letter')
    letter = documents.get_version(session, row.profile_id, row.job_id, 'letter', pinned[0]) if pinned else None
    return application_email_issues(
        profile, job, recipient_email=row.target, language=meta.get('language') or 'en',
        letter_body=letter.body if letter is not None else None,
    )


def _recheck_ready_row(session: Session, row: AutoApplication, settings: AutoApplySettings,
                       now: datetime) -> tuple[str | None, UserProfile | None, Job | None]:
    if row.mode == 'live':
        if not live_mode_allowed():
            return 'noop', None, None
        if not settings.enabled or settings.mode != 'live':
            row.next_attempt_at, row.updated_at = now + timedelta(minutes=5), now
            append_log(row, 'system', 'Deferred: auto-apply is off or in dry run.')
            return 'deferred', None, None
        if getattr(settings, 'paused_at', None) is not None:
            _defer(row, 'circuit_breaker_paused', now)
            return 'deferred', None, None
        if not within_send_window(now):
            _defer(row, 'outside_send_window', now)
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
    if _follow_resolved_channel(row, check, settings):
        _prepare_for_new_channel(row, now)
        return 'preparing', None, None
    if not _target_matches_row(row, check, settings) or sorted(check.company_keys) != sorted(row.company_keys or []):
        return _skip(row, 'target_changed', now), None, None
    if row.channel == 'email' and (email_blocker := _email_posting_blocker(job)):
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'needs_manual', email_blocker, None, now
        _reset_notification(row)
        append_log(row, 'system', email_blocker)
        ensure_job_in_review(session, row.profile_id, row.job_id, now)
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
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
            return 'awaiting_approval', None, None
        if row.channel == 'email' and (issues := _pinned_email_issues(session, row, profile, job)):
            _hold_email_for_applicant(session, row, profile, issues, now)
            return 'needs_manual', None, None
        return None, profile, job

    if row.mode == 'live' and getattr(settings, 'require_approval', False):
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'awaiting_approval', None, None, now
        _reset_notification(row)
        append_log(row, 'system', 'Approval mode is enabled; review and approve before sending.')
        ensure_job_in_review(session, row.profile_id, row.job_id, now)
        return 'awaiting_approval', None, None

    if concern := _posting_concern(profile, job):
        _hold_posting_for_review(session, row, concern, now)
        return 'needs_manual', None, None

    pinned = _pinned_document_meta(meta)
    if pinned is None or verified_documents(session, profile, job) != pinned:
        row.state, row.reason, row.next_attempt_at, row.updated_at = 'preparing', 'documents_changed', None, now
        append_log(row, 'system', 'Documents changed before sending; preparing again.')
        return 'preparing', None, None
    if row.channel == 'email' and (issues := _pinned_email_issues(session, row, profile, job)):
        _hold_email_for_applicant(session, row, profile, issues, now)
        return 'needs_manual', None, None
    return None, profile, job


def _blocked_before_data(factory, ledger_id: int, claim_token: str) -> str | None:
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
                if not within_send_window():
                    return 'outside_send_window'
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
                if row.channel == 'email' and (issues := _pinned_email_issues(session, row, profile, job)):
                    return issues[0]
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
    except Exception:
        LOG.warning('Pre-DATA re-check failed for auto_application=%s', ledger_id)
        return 'recheck_failed'


def _send_failed_before_data(factory, ledger_id: int, claim_token: str | None, error: BaseException) -> str:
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
            now = utcnow()
            row.updated_at = now
            if error.reason == 'outside_send_window':
                row.reason = 'outside_send_window'
                row.next_attempt_at = next_send_window_start(now)
                append_log(row, 'system', 'Not sent: outside send window (07:00–22:00); deferred until next window.')
            else:
                row.next_attempt_at = now + timedelta(minutes=5)
                append_log(row, 'system', f'Not sent: {error.reason} changed before DATA; deferred 5 minutes.')
            return 'deferred'
        record_transient_failure(row, format_smtp_error(error), fallback_state='ready')
        if row.state == 'failed':
            ensure_job_in_review(session, row.profile_id, row.job_id, utcnow())
        return row.state


def _save_sent_email_copy(factory, ledger_id: int, raw_message: bytes, *,
                          sent_at: datetime, imap_connect=None) -> str | None:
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
    except Exception:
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
    except Exception:
        LOG.warning('Could not record sent-copy status for auto_application=%s', ledger_id)
    return saved_folder


def execute_email_application(ledger_id: int, *, session_factory=None, smtp_connect=None,
                              imap_connect=None) -> str:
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
            message, manifest = _application_message(session, row, profile, job, from_address, sent_at=now)
            raw_message = message.as_bytes(policy=email_policy.SMTP)
            snapshot = _email_snapshot(message, manifest)
        except Exception as error:
            row.state, row.reason, row.updated_at = 'failed', f'Email construction failed ({type(error).__name__})', now
            append_log(row, 'error', row.reason)
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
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
        row.message_id = message['Message-ID']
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
    except Exception as error:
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
                now = utcnow()
                row.state, row.reason, row.claim_token, row.updated_at = 'uncertain', reason, None, now
                row.documents = {**(row.documents or {}), 'email_snapshot': snapshot}
                _reset_notification(row)
                append_log(row, 'error', f'{reason}; check your sent mail before deciding.')
                ensure_job_in_review(session, row.profile_id, row.job_id, now)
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


class InteractiveEmailError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _save_sent_copy_best_effort(raw_message: bytes, *, sent_at: datetime,
                                imap_connect=None) -> tuple[str | None, str | None]:
    from hiring_scraper.auto_apply_inbox import ImapPollError, append_sent_email, sent_imap_config

    cfg = sent_imap_config()
    if cfg is None:
        return None, None
    try:
        return append_sent_email(cfg, raw_message, sent_at=sent_at, connect=imap_connect), None
    except ImapPollError as error:
        return None, f'imap:{error.category}'
    except Exception:
        return None, 'imap:other'


def _written_email_issues(session: Session, profile: UserProfile, job: Job, *, to_address: str, subject: str,
                          body: str) -> list[str]:
    description = job.description or ''
    mismatch = check_recipient_salutation_consistency(
        to_address, body.split('\n', 1)[0], job_description=description,
        raw_metadata=job.raw_metadata if isinstance(job.raw_metadata, dict) else None,
    )
    missing = check_requested_items(description, subject=subject, body=body, letter_body=None)
    if missing:
        letter = documents.latest(session, profile.id, job.id, 'letter')
        missing = check_requested_items(
            description, subject=subject, body=body, letter_body=letter.body if letter is not None else None,
        )
    return [*([mismatch] if mismatch else []), *missing]


def send_interactive_application_email(
    *,
    profile_id: int,
    job_id: int,
    to_address: str,
    subject: str,
    body: str,
    files: dict[str, tuple[str, bytes]],
    session_factory=None,
    smtp_connect=None,
    imap_connect=None,
    strict_employer_address: bool = False,
) -> dict[str, Any]:
    factory = session_factory or SessionLocal
    connect = smtp_connect or _smtp_connect
    cfg = smtp_config()
    if cfg is None:
        raise InteractiveEmailError(
            422, 'SMTP is not configured on the server. Set RADIUS_APPLY_SMTP_HOST and RADIUS_APPLY_FROM first.'
        )
    clean_to = _employer_address(to_address) if strict_employer_address else clean_address(to_address)
    if not clean_to:
        raise InteractiveEmailError(
            422,
            'This email address is not a valid employer application address.'
            if strict_employer_address else 'Enter a valid recipient email address.',
        )
    clean_subject = _header(subject, 200)
    clean_body = str(body or '').strip()
    if not clean_subject:
        raise InteractiveEmailError(422, 'Enter an email subject before sending.')
    if not clean_body:
        raise InteractiveEmailError(422, 'Enter an email message before sending.')
    if len(clean_body) > 20_000:
        raise InteractiveEmailError(422, 'Email message is too long (maximum 20,000 characters).')

    total_attachment_bytes = sum(len(blob) for _, blob in files.values())
    if total_attachment_bytes > MAX_EMAIL_EXTRA_ATTACHMENT_BYTES + 10 * 1024 * 1024:
        raise InteractiveEmailError(422, 'Selected PDF attachments exceed the 28 MB email limit.')

    now = utcnow()
    with factory() as session:
        profile = session.get(UserProfile, profile_id)
        if profile is None:
            raise InteractiveEmailError(404, 'Profile not found.')
        job = _load_job(session, job_id)
        if job is None:
            raise InteractiveEmailError(404, 'Job not found.')
        own = own_addresses(session)
        if clean_to.casefold() in own:
            raise InteractiveEmailError(422, 'Recipient address cannot be one of your own email addresses.')
        if strict_employer_address:
            if _EMAIL_FORBIDDEN_RE.search(job.description or ''):
                raise InteractiveEmailError(409, 'This posting states that applications by email are not accepted.')
            if blocker := _email_posting_blocker(job):
                raise InteractiveEmailError(422, blocker)
            issues = _written_email_issues(session, profile, job, to_address=clean_to, subject=clean_subject, body=clean_body)
            if issues:
                raise InteractiveEmailError(422, ' '.join(auto_apply_reasons.instruction(issue) for issue in issues))
        limit = company_application_limit(session, profile_id, job, now=now)
        if limit is not None:
            raise InteractiveEmailError(409, limit['message'])
        applicant_name = _applicant_name(profile)
        message_id = make_msgid(domain=cfg.from_address.rsplit('@', 1)[-1])
        message = build_custom_application_email(
            from_address=cfg.from_address,
            to_address=clean_to,
            subject=clean_subject,
            text_body=clean_body,
            applicant_name=applicant_name,
            files=files,
            message_id=message_id,
            sent_at=now,
        )
        raw_message = message.as_bytes(policy=email_policy.SMTP)
        attached_names = [filename for filename, _ in files.values()]
        session.rollback()

    server = None
    claim_token: str | None = None
    data_started = False
    try:
        server = connect(cfg)
        _smtp_envelope(server, cfg.from_address, clean_to)
        with factory.begin() as session:
            session.execute(text('SET LOCAL synchronous_commit = on'))
            acquire_authorise_lock(session)
            job = _load_job(session, job_id)
            if job is None:
                raise InteractiveEmailError(404, 'Job not found.')
            now = utcnow()
            limit = company_application_limit(session, profile_id, job, now=now)
            if limit is not None:
                raise InteractiveEmailError(409, limit['message'])
            claim_token = str(uuid.uuid4())
            session.add_all(
                AutoApplySendReceipt(
                    job_id=vacancy_job_id,
                    claim_token=claim_token,
                    auto_application_id=None,
                    created_at=now,
                )
                for vacancy_job_id in sorted(vacancy_scope(session, job)[1])
            )
        data_started = True
        code, response = server.data(raw_message)
        if code != 250:
            raise smtplib.SMTPDataError(code, response)
    except Exception as error:
        if not data_started:
            if server is not None:
                _smtp_rset(server)
            if claim_token:
                try:
                    with factory.begin() as session:
                        acquire_authorise_lock(session)
                        session.execute(
                            delete(AutoApplySendReceipt).where(AutoApplySendReceipt.claim_token == claim_token)
                        )
                except Exception:
                    LOG.warning('Could not release pre-DATA receipt for job=%s', job_id)
            if isinstance(error, InteractiveEmailError):
                raise
            if isinstance(error, IntegrityError):
                raise InteractiveEmailError(409, 'An application has already been sent for this vacancy.') from None
            reason = format_smtp_error(error)
            raise InteractiveEmailError(502, f'Could not send email ({reason}). Nothing was sent; you can try again.') from None
        reason = format_smtp_error(error)
        LOG.warning('Interactive email send failed after DATA started for job=%s: %s', job_id, reason)
        return {
            'status': 'uncertain',
            'to': clean_to,
            'subject': clean_subject,
            'message_id': message_id,
            'sent_at': None,
            'attachments': attached_names,
            'message': f'{reason}; check your Sent mailbox before deciding whether to retry.',
            'sent_copy_folder': None,
            'sent_copy_error': None,
        }
    finally:
        _smtp_close(server)

    sent_at = utcnow()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        job = session.get(Job, job_id)
        if job is not None:
            _upsert_job_application(
                session, profile_id, _canonical_job_id(session, profile_id, job), 'waiting_for_reply', sent_at
            )
            record_momentum_once_returning_id(session, profile_id, job, 'applied', occurred_at=sent_at)
    try:
        with factory.begin() as session:
            retire_superseded_for_job(session, job_id)
    except Exception:
        LOG.warning('Could not retire auto-apply rows for job=%s; the worker sweep will retry', job_id, exc_info=True)

    saved_folder, copy_error = _save_sent_copy_best_effort(raw_message, sent_at=sent_at, imap_connect=imap_connect)
    if copy_error is not None:
        LOG.warning('Could not save interactive sent email copy for job=%s (%s)', job_id, copy_error)
    return {
        'status': 'sent',
        'to': clean_to,
        'subject': clean_subject,
        'message_id': message_id,
        'sent_at': sent_at.isoformat(),
        'attachments': attached_names,
        'message': f'Application email sent to {clean_to}.',
        'sent_copy_folder': saved_folder,
        'sent_copy_error': copy_error,
    }


def build_form_ready_notification_email(*, from_address: str, to_address: str, items: list[dict[str, Any]],
                                        message_id: str) -> EmailMessage:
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
    from hiring_scraper.app import apply_urls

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
    resolved_url = apply_urls.resolve_apply_url(job, session, profile_id=profile_id, group_job_ids=job_ids)
    job_urls = _job_dedicated_urls(job, extra_url=resolved_url)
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
    tracked_overrides = _user_apply_urls_for_jobs(session, profile_id, [app.job_id for app in tracked_apps])
    if any(
        app.job is not None
        and _same_role_as_job(app.job, c_keys, title_key, job_urls, other_extra_urls=(tracked_overrides.get(app.job_id),))
        for app in tracked_apps
    ):
        return True
    receipt_jobs = session.scalars(
        select(Job)
        .join(AutoApplySendReceipt, AutoApplySendReceipt.job_id == Job.id)
        .options(joinedload(Job.employer_company), joinedload(Job.feed).joinedload(JobFeed.company))
    ).unique().all()
    receipt_ids = [rj.id for rj in receipt_jobs]
    receipt_overrides = _user_apply_urls_for_jobs(session, profile_id, receipt_ids)
    receipt_targets = _receipt_form_targets_for_jobs(session, receipt_ids)
    return any(
        _same_role_as_job(
            receipt_job,
            c_keys,
            title_key,
            job_urls,
            other_extra_urls=(receipt_overrides.get(receipt_job.id), *receipt_targets.get(receipt_job.id, ())),
        )
        for receipt_job in receipt_jobs
    )


def _digest_reason(reason: str | None) -> str:
    if not reason:
        return ''
    if reason == FORM_READY:
        return 'Complete the web form manually.'
    if reason == 'chatgpt_not_connected':
        return 'Waiting for ChatGPT to be connected in Settings.'
    if reason == 'form_automation_off':
        return 'Website automation is turned off.'
    if reason in EMAIL_CHECK_REASONS:
        return auto_apply_reasons.instruction(reason)
    return _header(reason, 300)


def _digest_overview(session: Session, profile_id: int, settings: AutoApplySettings,
                     now: datetime) -> list[tuple[str, str]]:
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
    queue = ' · '.join(
        f'{counts[key]} {label}' for key, label in (
            ('queued', 'queued'), ('preparing', 'preparing'), ('ready', 'ready'),
            ('awaiting_approval', 'awaiting approval'), ('needs_manual', 'needs manual'),
            ('uncertain', 'uncertain'), ('failed', 'failed'),
        ) if counts[key]
    ) or 'empty'
    overview = [
        ('New postings (24h)', f'{discovered} · {active} active · {matched_new} ≥ {settings.min_score} · '
                               f'{high_new} ≥ {settings.manual_score}'),
        ('Checked (24h)', f'{companies_checked} companies · {feeds_scanned} feeds'),
        ('Auto-sent (24h)', f'{sum(sends.values())} · {sends.get("email", 0)} email · {sends.get("form", 0)} website'),
        ('Sent today (UTC)', f'{counts["used_today"]}/{counts["daily_limit"]}'),
        (f'Queue ({settings.mode.replace("_", " ")})', queue),
    ]
    if inbox_counts:
        reply_bits = [f'{inbox_counts[kind]} {kind}' for kind in
                      ('interview', 'acknowledgement', 'rejection', 'bounce', 'other') if inbox_counts.get(kind)]
        overview.append(('Inbox replies (24h)', ' · '.join([str(sum(inbox_counts.values())), *reply_bits])))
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
    overview: list[tuple[str, str]] | None = None,
    ready_matches: list[dict[str, Any]] | None = None,
) -> EmailMessage:
    ready_matches = ready_matches or []
    parts = []
    if ready_matches:
        parts.append(f'{len(ready_matches)} top match{"" if len(ready_matches) == 1 else "es"} ready to apply')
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

    rows: list[tuple[str, dict[str, Any]]] = [
        *(('Ready to apply', item) for item in ready_matches),
        *(('Applied', item) for item in applied),
        *((item.get('status_label') or 'Failed', item) for item in failed),
        *(('Needs attention', item) for item in needs_attention),
        *(('High match', item) for item in high_matches),
    ]
    cell = 'padding:4px 10px 4px 0;border-bottom:1px solid #ddd;vertical-align:top;text-align:left'
    lines = ['Radius job update', '']
    html_rows = []
    for status, item in rows:
        title = _header(item.get('title') or 'Untitled role', 300)
        company = _header(item.get('company') or 'Unknown company', 300)
        location = _header(item.get('location') or '', 120)
        score = str(int(item['score'])) if item.get('score') is not None else '–'
        notes = []
        if item.get('sent_at'):
            notes.append(item['sent_at'].astimezone(timezone.utc).strftime('sent %Y-%m-%d %H:%M UTC'))
        if item.get('channel') and status != 'High match':
            notes.append('website' if item['channel'] == 'form' else str(item['channel']))
        if reason := _digest_reason(item.get('reason')):
            notes.append(reason)
        note = ' · '.join(notes)
        raw_url = str(item.get('url') or '')
        url = raw_url if apply_session.public_url(raw_url) else ''
        where = f'{company}, {location}' if location else company
        lines.append(f'{status:<15} {score:>3}  {title} — {where}')
        if note:
            lines.append(f'{"":<20}{note}')
        if url:
            lines.append(f'{"":<20}{url}')
        role_html = (f'<a href="{html.escape(url, quote=True)}">{html.escape(title)}</a>' if url
                     else html.escape(title))
        html_rows.append(
            f'<tr><td style="{cell}">{html.escape(status)}</td><td style="{cell}">{role_html}</td>'
            f'<td style="{cell}">{html.escape(where)}</td><td style="{cell};text-align:right">{score}</td>'
            f'<td style="{cell}">{html.escape(note)}</td></tr>'
        )
    html_sections = ['<h2>Radius job update</h2>']
    if html_rows:
        head = ''.join(f'<th style="{cell}">{name}</th>' for name in ('Status', 'Role', 'Company', 'Score', 'Note'))
        html_sections.append(f'<table style="border-collapse:collapse"><tr>{head}</tr>{"".join(html_rows)}</table>')
    if overview:
        lines.extend(['', *(f'{label}: {value}' for label, value in overview)])
        html_sections.append(
            '<h3>Last 24 hours</h3><table style="border-collapse:collapse">' + ''.join(
                f'<tr><th style="{cell}">{html.escape(label)}</th><td style="{cell}">{html.escape(value)}</td></tr>'
                for label, value in overview
            ) + '</table>'
        )
    footer = 'Open a role to see its details and Journey status in Radius.'
    lines.extend(['', footer])
    html_sections.append(f'<p>{html.escape(footer)}</p>')
    msg.set_content('\n'.join(lines) + '\n', charset='utf-8')
    msg.add_alternative(f'<!doctype html><html><body>{"".join(html_sections)}</body></html>',
                        subtype='html', charset='utf-8')
    return msg


def radius_job_url(job_id: int | None, profile_id: int | None = None) -> str:
    """Link to the job's page in Radius, or '' when RADIUS_PUBLIC_URL is not a public http(s) URL."""
    base = (os.environ.get('RADIUS_PUBLIC_URL') or '').strip().rstrip('/')
    if job_id is None or not apply_session.public_url(base) or urlsplit(base).query or urlsplit(base).fragment:
        return ''
    query = f'?profile_id={int(profile_id)}' if profile_id is not None else ''
    return f'{base}/jobs/{int(job_id)}{query}'


def _high_match_digest_candidates(
    session: Session,
    profile_id: int,
    settings: AutoApplySettings,
    now: datetime,
    *,
    exclude_job_ids: set[int],
    exclude_role_keys: set[str] | None = None,
    documents_ready_for: UserProfile | None = None,
) -> tuple[list[dict[str, Any]], set[int], datetime | None]:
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
    if documents_ready_for is not None:
        stmt = stmt.where(*(
            select(ApplicationDocumentRender.job_id).where(
                ApplicationDocumentRender.profile_id == profile_id,
                ApplicationDocumentRender.job_id == ProfileJobMatch.job_id,
                ApplicationDocumentRender.kind == kind,
            ).exists() for kind in ('cv', 'letter')
        ))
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
        if documents_ready_for is not None and verified_documents(
                session, documents_ready_for, job, allow_user_origin=True, allow_editorial_findings=True) is None:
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
            'url': radius_job_url(job.id, profile_id),
        })
    return items, notified_ids, oldest_at


def _deliver_notification(cfg, to_address: str, message: EmailMessage, smtp_connect=None) -> Exception | None:
    server = None
    try:
        server = (smtp_connect or _smtp_connect)(cfg)
        _smtp_envelope(server, cfg.from_address, to_address)
        code, response = server.data(message.as_bytes(policy=email_policy.SMTP))
        if code != 250:
            raise smtplib.SMTPDataError(code, response)
        return None
    except Exception as error:
        return error
    finally:
        _smtp_close(server)


def _record_notified_jobs(session: Session, job_ids: set[int], now: datetime) -> None:
    if job_ids:
        session.execute(dialect_insert(session)(AutoApplyNotifiedJob).values(
            [{'job_id': job_id, 'notified_at': now} for job_id in sorted(job_ids)]
        ).on_conflict_do_nothing())


def _notification_backing_off(settings: AutoApplySettings, now: datetime) -> bool:
    attempt, sent = settings.digest_last_attempt_at, settings.digest_last_sent_at
    return (attempt is not None and now - attempt < DIGEST_FAILURE_BACKOFF
            and (sent is None or attempt > sent))


def send_top_match_alert_once(*, session_factory=None, smtp_connect=None) -> int:
    """Email new top matches whose CV and cover letter are ready, without waiting for the digest."""
    cfg = smtp_config()
    if cfg is None:
        return 0
    factory = session_factory or SessionLocal
    now = utcnow()
    with factory.begin() as session:
        acquire_authorise_lock(session)
        settings = session.get(AutoApplySettings, 1)
        to_address = notify_to_address(session, log=True) if settings is not None and settings.enabled else None
        if to_address is None or _notification_backing_off(settings, now):
            return 0
        profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
        if profile is None:
            return 0
        matches, job_ids, _ = _high_match_digest_candidates(
            session, profile.id, settings, now, exclude_job_ids=set(), documents_ready_for=profile)
        if not matches:
            return 0
        message_id = f'<radius-notify.{uuid.uuid4()}@{cfg.from_address.rsplit("@", 1)[1]}>'
        session.add(AutoApplyNotification(message_id=message_id, sent_at=now))
        message = build_update_digest_email(
            from_address=cfg.from_address, to_address=to_address, applied=[], failed=[], needs_attention=[],
            high_matches=[], ready_matches=matches, message_id=message_id,
        )

    error = _deliver_notification(cfg, to_address, message, smtp_connect)
    with factory.begin() as session:
        acquire_authorise_lock(session)
        if error is None:
            _record_notified_jobs(session, job_ids, utcnow())
        elif (settings := session.get(AutoApplySettings, 1)) is not None:
            settings.digest_last_attempt_at = utcnow()
    if error is not None:
        LOG.warning('top_match_alert_failed (%s)', format_smtp_error(error))
        return 0
    return len(matches)


def send_update_digest_once(
    *,
    session_factory=None,
    smtp_connect=None,
    respect_interval: bool = False,
) -> dict[str, int]:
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
            if (row.state in ('needs_manual', 'awaiting_approval', 'failed')
                    and (job is None or not job.is_active or expiry(job)['expired'])):
                row.notified_at, row.notify_skipped = claimed_at, True
                continue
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
            entry = {
                'title': title,
                'company': company,
                'score': score,
                'channel': row.channel,
                'reason': row.reason,
                'location': job.location_text if job else None,
                'url': radius_job_url(job.id, row.profile_id) if job is not None else '',
            }
            if row.state == 'sent':
                entry['sent_at'] = row.sent_at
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
        session.add(AutoApplyNotification(message_id=message_id, sent_at=claimed_at))
        message = build_update_digest_email(
            from_address=cfg.from_address, to_address=to_address,
            applied=applied, failed=failed, needs_attention=needs_attention,
            high_matches=high_matches, message_id=message_id,
            overview=_digest_overview(session, profile.id, settings, claimed_at) if profile else None,
        )

    error = _deliver_notification(cfg, to_address, message, smtp_connect)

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
        if error is None:
            _record_notified_jobs(session, notified_job_ids, now)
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


def reconcile_sending_once(*, session_factory=None) -> int:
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
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
        return len(rows)


USER_SKIPPABLE_STATES = ('uncertain', 'needs_manual', 'awaiting_approval', 'queued', 'preparing', 'ready',
                         'dry_run_done')
SUPERSEDABLE_STATES = ('queued', 'preparing', 'awaiting_approval', 'ready', 'needs_manual', 'dry_run_done')
SUPERSEDE_BATCH_SIZE = 200


JOURNEY_HANDLED_STAGES = TERMINAL_STAGES | {'waiting_for_reply', 'automated_application', 'interview', 'accepted'}


class _RoleIdentity(NamedTuple):
    job_ids: set[int]
    company_keys: tuple[str, ...]
    title_key: str
    urls: set[str]

    def covers(self, app: JobApplication, *, extra_urls: Iterable[str | None] = ()) -> bool:
        return app.job_id in self.job_ids or (
            app.job is not None
            and _same_role_as_job(app.job, self.company_keys, self.title_key, self.urls, other_extra_urls=extra_urls)
        )


def _role_identity(session: Session, job: Job, *, profile_id: int | None = None) -> _RoleIdentity:
    from hiring_scraper.app import apply_urls

    job_ids = vacancy_scope(session, job)[1]
    resolved_url = apply_urls.resolve_apply_url(job, session, profile_id=profile_id, group_job_ids=job_ids)
    return _RoleIdentity(
        job_ids,
        tuple(job_company_keys(job)),
        normalize_title(job.title),
        _job_dedicated_urls(job, extra_url=resolved_url),
    )


def _retire_unclicked_form(session: Session, row: AutoApplication, tracked_apps: list[JobApplication],
                           now: datetime) -> bool:
    if row.job is None:
        return False
    role = _role_identity(session, row.job, profile_id=row.profile_id)
    overrides = _user_apply_urls_for_jobs(session, row.profile_id, [app.job_id for app in tracked_apps])
    stages = {
        app.status
        for app in tracked_apps
        if app.status in JOURNEY_HANDLED_STAGES and role.covers(app, extra_urls=(overrides.get(app.job_id),))
    }
    if not stages:
        return False
    if stages == {'not_interested'}:
        session.execute(delete(AutoApplySendReceipt).where(AutoApplySendReceipt.auto_application_id == row.id))
        row.send_attempted = False
    _skip(row, 'already_tracked', now)
    return True


def _superseded_reason(session: Session, row: AutoApplication, tracked_apps: list[JobApplication]) -> str | None:
    job = row.job
    if job is None:
        return 'job_or_profile_missing'
    if not job.is_active:
        return 'job_inactive'
    if expiry(job)['expired']:
        return 'job_expired'
    role = _role_identity(session, job, profile_id=row.profile_id)
    overrides = _user_apply_urls_for_jobs(session, row.profile_id, [app.job_id for app in tracked_apps])
    if any(role.covers(app, extra_urls=(overrides.get(app.job_id),)) for app in tracked_apps):
        return 'already_tracked'
    if _sheet_role_blocks(session, job, role.job_ids, role.company_keys, extra_url=overrides.get(job.id)):
        return 'already_tracked'
    return None


def retire_superseded_rows(session: Session, *, job_ids: set[int] | None = None) -> int:
    """Skip unsent queue rows whose job closed, vanished or is already handled in Journey or the sheet.

    Runs in the caller's transaction. Rows that may already have reached an employer
    (send attempted, sending, sent, uncertain) are never touched. A blocked website form whose final
    submit was provably never clicked is retired once Journey shows the role as dismissed or applied.
    """
    acquire_authorise_lock(session)
    now = utcnow()
    tracked: dict[int, list[JobApplication]] = {}
    unclicked_form = and_(
        AutoApplication.state == 'needs_manual', AutoApplication.channel == 'form',
        AutoApplication.claim_token.is_(None),
        AutoApplication.documents.contains({'form_outcome': {'submit_clicked': False}}),
    )
    retired = 0
    last_id = 0
    while True:
        stmt = (select(AutoApplication)
                .where(AutoApplication.state.in_(SUPERSEDABLE_STATES),
                       or_(AutoApplication.send_attempted.is_(False), unclicked_form),
                       AutoApplication.id > last_id)
                .order_by(AutoApplication.id)
                .limit(SUPERSEDE_BATCH_SIZE)
                .options(joinedload(AutoApplication.job).joinedload(Job.employer_company),
                         joinedload(AutoApplication.job).joinedload(Job.feed).joinedload(JobFeed.company))
                .with_for_update(of=AutoApplication, skip_locked=True))
        if job_ids is not None:
            scoped = sorted(job_ids)
            if not scoped:
                return 0
            stmt = stmt.where(AutoApplication.job_id.in_(scoped))
        rows = session.scalars(stmt).unique().all()
        if not rows:
            return retired
        for row in rows:
            if row.profile_id not in tracked:
                tracked[row.profile_id] = list(session.scalars(
                    select(JobApplication)
                    .where(JobApplication.profile_id == row.profile_id, JobApplication.status != 'new')
                    .options(
                        joinedload(JobApplication.job).joinedload(Job.employer_company),
                        joinedload(JobApplication.job).joinedload(Job.feed).joinedload(JobFeed.company),
                    )
                ).unique().all())
            if row.send_attempted:
                retired += _retire_unclicked_form(session, row, tracked[row.profile_id], now)
                continue
            reason = _superseded_reason(session, row, tracked[row.profile_id])
            if reason is not None:
                _skip(row, reason, now)
                row.next_attempt_at = None
                retired += 1
        last_id = rows[-1].id
        session.flush()


def retire_superseded_once(*, session_factory=None) -> int:
    factory = session_factory or SessionLocal
    with factory.begin() as session:
        retired = retire_superseded_rows(session)
        _restore_missing_reviews(session)
        return retired


def _restore_missing_reviews(session: Session) -> int:
    """Put jobs that still need the applicant back in To review when their Journey entry is gone."""
    settings = session.get(AutoApplySettings, 1)
    if settings is None:
        return 0
    own, member = aliased(JobVacancyGroup), aliased(JobVacancyGroup)
    tracked = select(1).where(JobApplication.profile_id == AutoApplication.profile_id, or_(
        JobApplication.job_id == AutoApplication.job_id,
        JobApplication.job_id.in_(
            select(member.job_id).join(own, own.vacancy_group_id == member.vacancy_group_id)
            .where(own.job_id == AutoApplication.job_id).correlate(AutoApplication)),
    )).correlate(AutoApplication)
    rows = session.scalars(
        select(AutoApplication).join(Job, Job.id == AutoApplication.job_id)
        .where(AutoApplication.state.in_(sorted(AUTO_APPLY_NEEDS_YOU)), AutoApplication.mode == settings.mode,
               Job.is_active.is_(True), ~tracked.exists())
        .order_by(AutoApplication.id.desc()).limit(SUPERSEDE_BATCH_SIZE)
        .options(joinedload(AutoApplication.job))
    ).all()
    now = utcnow()
    missing = [row for row in rows if not expiry(row.job)['expired']]
    for row in missing:
        ensure_job_in_review(session, row.profile_id, row.job_id, now)
    return len(missing)


def retire_superseded_for_job(session: Session, job_id: int, *, job: Job | None = None) -> int:
    if job is None:
        job = session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .options(
                joinedload(Job.feed).joinedload(JobFeed.company),
                selectinload(Job.locations),
                joinedload(Job.vacancy_group),
            )
        )
    scope = vacancy_scope(session, job)[1] if job is not None else {job_id}
    return retire_superseded_rows(session, job_ids=scope)


def _planner_candidates(session: Session, profile_id: int, settings: AutoApplySettings, mode: str,
                        cursor: tuple[int, int] | None) -> list[tuple[Job, int]]:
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


_CAPTCHA_BLOCKER_PATTERNS = (
    '%captcha%',
    '%turnstile%',
    '%cloudflare%',
    '%verify you are human%',
    '%bestätigen sie, dass sie ein mensch%',
    '%sicherheitsabfrage%',
    '%sicherheitsprüfung%',
    '%anti-roboter%',
)
_CAPTCHA_BLOCKER_TOKENS = tuple(p.strip('%') for p in _CAPTCHA_BLOCKER_PATTERNS)


def manual_blocker():
    reason = AutoApplication.reason
    is_captcha = or_(*(reason.ilike(pattern) for pattern in _CAPTCHA_BLOCKER_PATTERNS))
    return case(
        (reason == 'bounced', 'bounced'),
        (and_(AutoApplication.send_attempted.is_(True), is_captcha), 'captcha'),
        (AutoApplication.send_attempted.is_(True), 'website'),
        (reason == FORM_READY, 'form'),
        (reason == 'ambiguous_channel', 'channel'),
        (reason.in_(EMAIL_CHECK_REASONS), 'documents'),
        (reason.startswith('Prepared documents need manual review: Document preparation fell back'), 'draft'),
        (and_(reason.startswith('Prepared documents need manual review:'),
              reason.contains('high-severity')), 'findings'),
        (reason.startswith('Prepared documents need manual review:'), 'documents'),
        (reason.startswith('No confirmed base CV in '), 'base_cv'),
        (reason.startswith('Could not determine posting language'), 'language'),
        (or_(reason.startswith('Documents for this job were edited by hand'),
             reason.startswith('Hand-edited documents')), 'edits'),
        (reason.startswith('Posting requests a single combined PDF'), 'combined_pdf'),
        else_='other',
    )


RECHECKABLE_BLOCKERS = frozenset({
    'form', 'channel', 'documents', 'draft', 'findings', 'base_cv', 'language', 'edits', 'combined_pdf',
})


def request_manual_recheck(session: Session, mode: str, *, blockers: list[str] | None = None) -> dict:
    acquire_authorise_lock(session)
    settings = get_or_create_settings(session, for_update=True)
    if not settings.enabled or mode != settings.mode or mode != effective_mode(settings.mode):
        raise HTTPException(409, 'Enable auto-apply in the selected mode before re-evaluating applications.')
    if mode == 'live' and settings.paused_at:
        raise HTTPException(409, 'Live sending is paused.')
    current = settings.manual_recheck
    if current and current['running']:
        return current
    profile_id = session.scalar(select(UserProfile.id).order_by(UserProfile.id).limit(1))
    if profile_id is None:
        raise HTTPException(404, 'Profile not found.')
    selected_blockers = sorted({b for b in (blockers or ()) if b in RECHECKABLE_BLOCKERS})
    settings.manual_recheck = {
        'profile_id': profile_id, 'mode': mode, 'started_at': utcnow().isoformat(),
        'running': True, 'after_id': 0, 'checked': 0, 'queued': 0,
        'blockers': selected_blockers or None,
    }
    return settings.manual_recheck


def _recheck_one(
    session: Session,
    settings: AutoApplySettings,
    profile: UserProfile,
    mode: str,
    row: AutoApplication,
    blocker: str,
    reserved: bool,
) -> Literal['queued', 'transient', 'skipped']:
    if (blocker not in RECHECKABLE_BLOCKERS
            or reserved or row.send_attempted or row.claim_token
            or row.sending_started_at or row.sent_at or row.message_id or row.job_id is None
            or (row.documents or {}).get('approval')
            or (blocker == 'form' and not settings.form_automation)):
        return 'skipped'
    job = _load_job(session, row.job_id)
    if job is None:
        return 'skipped'
    check = check_eligibility(session, profile, job, settings, mode=mode, own_row=row)
    if not check.eligible:
        return 'transient' if check.reason in TRANSIENT_REASONS else 'skipped'
    if sorted(row.company_keys or []) != sorted(check.company_keys):
        return 'skipped'
    route_changed = check.channel != row.channel
    if blocker != 'channel' and not route_changed and not _target_matches_row(row, check, settings):
        return 'skipped'
    if check.channel == 'email' and _email_posting_blocker(job):
        return 'skipped'
    language = _language(profile, job)
    variants = (profile.cv.variants or {}) if profile.cv else {}
    if not language or not variants.get(language, {}).get('document'):
        return 'skipped'
    latest = {kind: documents.latest(session, profile.id, job.id, kind) for kind in documents.KINDS}
    if blocker == 'draft' and not _verified_replacement(session, profile.id, job.id, language, latest):
        return 'skipped'
    if not (mode == 'live' and settings.require_approval) and any(
        doc and doc.origin != 'ai' for doc in latest.values()
    ):
        return 'skipped'
    if blocker == 'channel':
        row.channel, row.target = check.channel, check.target
    else:
        _follow_resolved_channel(row, check, settings)
    row.state, row.reason, row.next_attempt_at, row.updated_at = 'queued', None, None, utcnow()
    _reset_notification(row)
    append_log(row, 'user', 'Re-evaluated and queued for fresh document and eligibility checks.')
    session.flush()
    return 'queued'


def recheck_single_application(session: Session, ledger_id: int) -> AutoApplication:
    acquire_authorise_lock(session)
    settings = get_or_create_settings(session, for_update=True)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    if row.state != 'needs_manual':
        raise HTTPException(409, f'Only needs_manual applications can be re-checked (current state: {row.state}).')
    mode = effective_mode(settings.mode)
    if not settings.enabled or row.mode != settings.mode or row.mode != mode:
        raise HTTPException(409, 'Enable auto-apply in this application’s mode before re-checking.')
    if mode == 'live' and settings.paused_at:
        raise HTTPException(409, 'Live sending is paused.')
    profile = session.get(UserProfile, row.profile_id)
    if profile is None:
        raise HTTPException(404, 'Profile not found.')
    blocker = session.scalar(select(manual_blocker()).where(AutoApplication.id == row.id)) or 'other'
    reserved = session.scalar(select(AutoApplySendReceipt.job_id).where(
        AutoApplySendReceipt.auto_application_id == row.id).limit(1)) is not None
    outcome = _recheck_one(session, settings, profile, mode, row, blocker, reserved)
    if outcome == 'transient':
        raise HTTPException(409, 'Temporarily blocked (daily limit, cooldown, or stale index). Try again later.')
    if outcome != 'queued':
        raise HTTPException(409, 'This application still requires manual handling.')
    return row


REGENERABLE_STATES_BY_MODE: dict[str, tuple[str, ...]] = {
    'live': ('awaiting_approval', 'ready', 'needs_manual'),
    'dry_run': ('dry_run_done', 'ready', 'needs_manual'),
}
REGENERATE_BATCH_LIMIT = 200


def _row_is_regenerable_state(row: AutoApplication) -> bool:
    if (
        row.job_id is None
        or row.send_attempted
        or row.claim_token is not None
        or row.sending_started_at is not None
        or row.sent_at is not None
        or row.message_id is not None
    ):
        return False
    if row.state not in REGENERABLE_STATES_BY_MODE.get(row.mode, ()):
        return False
    if row.state == 'needs_manual' and (row.reason or '') == 'bounced':
        return False
    return True


def batch_stale_doc_info(session: Session, rows: list[AutoApplication]) -> dict[int, dict[str, bool]]:
    candidates = [row for row in rows if _row_is_regenerable_state(row)]
    if not candidates:
        return {}
    pairs = sorted({(row.profile_id, int(row.job_id)) for row in candidates if row.job_id is not None})
    latest_by_pair: dict[tuple[int, int], dict[str, dict[str, Any]]] = {}
    if pairs:
        for profile_id, job_id, kind, version, origin, stale_inputs in session.execute(
            select(
                ApplicationDocument.profile_id,
                ApplicationDocument.job_id,
                ApplicationDocument.kind,
                ApplicationDocument.version,
                ApplicationDocument.origin,
                ApplicationDocument.stale_inputs,
            )
            .distinct(ApplicationDocument.profile_id, ApplicationDocument.job_id, ApplicationDocument.kind)
            .where(tuple_(ApplicationDocument.profile_id, ApplicationDocument.job_id).in_(pairs))
            .order_by(
                ApplicationDocument.profile_id,
                ApplicationDocument.job_id,
                ApplicationDocument.kind,
                ApplicationDocument.version.desc(),
            )
        ).all():
            latest_by_pair.setdefault((int(profile_id), int(job_id)), {})[kind] = {
                'version': int(version),
                'origin': origin,
                'stale_inputs': bool(stale_inputs),
            }

    row_ids = [row.id for row in candidates]
    receipted_ids = set(
        session.scalars(
            select(AutoApplySendReceipt.auto_application_id).where(
                AutoApplySendReceipt.auto_application_id.in_(row_ids),
            )
        ).all()
    )

    info: dict[int, dict[str, bool]] = {}
    for row in candidates:
        receipted = row.id in receipted_ids
        latest_docs = latest_by_pair.get((row.profile_id, int(row.job_id)), {})
        meta = row.documents if isinstance(row.documents, dict) else {}
        has_pinned = bool(isinstance(meta.get('cv'), dict) or isinstance(meta.get('letter'), dict))
        latest_stale = any(doc['stale_inputs'] for doc in latest_docs.values())
        pinned_stale = False
        if has_pinned:
            for kind in ('cv', 'letter'):
                pinned = _document_meta_entry(meta, kind)
                if pinned is None:
                    continue
                latest_doc = latest_docs.get(kind)
                if latest_doc is None or latest_doc['version'] != pinned[0] or latest_doc['stale_inputs']:
                    pinned_stale = True
                    break
        has_user_edits = any(doc['origin'] != 'ai' for doc in latest_docs.values())
        stale_inputs = bool(not receipted and (has_pinned or latest_docs) and (latest_stale or pinned_stale))
        info[row.id] = {
            'stale_inputs': stale_inputs,
            'has_user_edits': has_user_edits,
            'receipted': receipted,
        }
    return info


def stale_summary(session: Session, profile_id: int | None) -> dict[str, dict[str, int]]:
    summary = {
        'live': {'count': 0, 'hand_edited': 0},
        'dry_run': {'count': 0, 'hand_edited': 0},
    }
    if profile_id is None:
        return summary
    rows = session.scalars(
        select(AutoApplication)
        .join(Job, Job.id == AutoApplication.job_id)
        .where(
            AutoApplication.profile_id == profile_id,
            AutoApplication.state.in_(('awaiting_approval', 'dry_run_done', 'ready', 'needs_manual')),
            AutoApplication.send_attempted.is_(False),
            AutoApplication.claim_token.is_(None),
            AutoApplication.sending_started_at.is_(None),
            AutoApplication.sent_at.is_(None),
            AutoApplication.message_id.is_(None),
            Job.is_active.is_(True),
            Job.closed_at.is_(None),
        )
    ).all()
    if not rows:
        return summary
    stale_info = batch_stale_doc_info(session, rows)
    for row in rows:
        entry = stale_info.get(row.id)
        if not entry or not entry['stale_inputs']:
            continue
        bucket = summary.get(row.mode)
        if bucket is None:
            continue
        if entry['has_user_edits']:
            bucket['hand_edited'] += 1
        else:
            bucket['count'] += 1
    return summary


def _queue_row_for_regeneration(row: AutoApplication, now: datetime) -> None:
    row.state = 'queued'
    row.reason = None
    row.next_attempt_at = None
    row.layout_repair_digest = None
    row.documents = _email_fallback_meta(row)
    row.updated_at = now
    _reset_notification(row)
    append_log(row, 'user', 'Queued to regenerate documents after profile changes.')


def regenerate_stale_applications(
    session: Session,
    mode: str | None = None,
    *,
    limit: int = REGENERATE_BATCH_LIMIT,
) -> dict[str, Any]:
    acquire_authorise_lock(session)
    settings = get_or_create_settings(session, for_update=True)
    target_mode = mode or effective_mode(settings.mode)
    if not settings.enabled or target_mode != settings.mode or target_mode != effective_mode(settings.mode):
        raise HTTPException(409, 'Enable auto-apply in the selected mode before regenerating applications.')
    if target_mode == 'live' and settings.paused_at:
        raise HTTPException(409, 'Live sending is paused.')
    profile = session.scalars(select(UserProfile).order_by(UserProfile.id).limit(1)).first()
    if profile is None:
        raise HTTPException(404, 'Profile not found.')

    cap = max(1, min(int(limit), REGENERATE_BATCH_LIMIT))
    rows = session.scalars(
        select(AutoApplication)
        .where(
            AutoApplication.profile_id == profile.id,
            AutoApplication.mode == target_mode,
            AutoApplication.state.in_(REGENERABLE_STATES_BY_MODE[target_mode]),
            AutoApplication.send_attempted.is_(False),
            AutoApplication.claim_token.is_(None),
            AutoApplication.sending_started_at.is_(None),
            AutoApplication.sent_at.is_(None),
            AutoApplication.message_id.is_(None),
            AutoApplication.job_id.is_not(None),
        )
        .order_by(AutoApplication.id)
        .with_for_update()
    ).all()
    if not rows:
        return {'queued': 0, 'skipped_hand_edited': 0, 'skipped_inactive': 0, 'remaining': 0, 'total': 0}

    stale_info = batch_stale_doc_info(session, rows)
    active_job_ids = set(
        session.scalars(
            select(Job.id).where(
                Job.id.in_(sorted({int(row.job_id) for row in rows if row.job_id is not None})),
                Job.is_active.is_(True),
                Job.closed_at.is_(None),
            )
        ).all()
    )

    now = utcnow()
    queued = 0
    skipped_hand_edited = 0
    skipped_inactive = 0
    remaining = 0
    for row in rows:
        entry = stale_info.get(row.id)
        if not entry or not entry['stale_inputs']:
            continue
        if row.job_id not in active_job_ids:
            skipped_inactive += 1
            continue
        if entry['has_user_edits']:
            skipped_hand_edited += 1
            continue
        if queued >= cap:
            remaining += 1
            continue
        _queue_row_for_regeneration(row, now)
        queued += 1
    return {
        'queued': queued,
        'skipped_hand_edited': skipped_hand_edited,
        'skipped_inactive': skipped_inactive,
        'remaining': remaining,
        'total': queued + skipped_hand_edited + skipped_inactive + remaining,
    }


def regenerate_single_application(session: Session, ledger_id: int) -> AutoApplication:
    acquire_authorise_lock(session)
    settings = get_or_create_settings(session, for_update=True)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    mode = effective_mode(settings.mode)
    if not settings.enabled or row.mode != settings.mode or row.mode != mode:
        raise HTTPException(409, 'Enable auto-apply in this application’s mode before regenerating.')
    if mode == 'live' and settings.paused_at:
        raise HTTPException(409, 'Live sending is paused.')
    if not _row_is_regenerable_state(row):
        raise HTTPException(409, f'Cannot regenerate application in state {row.state}.')
    receipted = session.scalar(
        select(AutoApplySendReceipt.job_id)
        .where(AutoApplySendReceipt.auto_application_id == row.id)
        .limit(1)
    ) is not None
    if receipted:
        raise HTTPException(409, 'Cannot regenerate an application that already has a send receipt.')
    job = session.get(Job, row.job_id)
    if job is None or not job.is_active or job.closed_at is not None:
        raise HTTPException(409, 'This job is no longer active.')
    entry = batch_stale_doc_info(session, [row]).get(row.id) or {}
    if entry.get('has_user_edits'):
        raise HTTPException(409, 'Documents were edited by hand; open Edit documents to regenerate them.')
    _queue_row_for_regeneration(row, utcnow())
    return row


def rerender_auto_application(session: Session, ledger_id: int) -> AutoApplication:
    acquire_authorise_lock(session)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    if row.job_id is None:
        raise HTTPException(409, 'This job is no longer available.')
    meta = row.documents if isinstance(row.documents, dict) else {}
    if row.send_attempted or isinstance(meta.get('approval'), dict):
        raise HTTPException(409, 'Cannot re-render an application that has already been approved or attempted.')
    if row.state == 'needs_manual':
        blocker = session.scalar(select(manual_blocker()).where(AutoApplication.id == row.id)) or 'other'
        if blocker not in ('documents', 'findings'):
            raise HTTPException(409, 'Re-rendering is only available for document or review-format issues.')
    elif row.state != 'awaiting_approval':
        raise HTTPException(409, f'Cannot re-render application in state {row.state}.')
    enqueued = 0
    for kind in documents.KINDS:
        doc = documents.latest(session, row.profile_id, row.job_id, kind)
        if doc is None:
            continue
        template = documents.render_key(session, row.profile_id, kind, doc.body)
        session.execute(delete(ApplicationDocumentRender).where(
            ApplicationDocumentRender.profile_id == row.profile_id,
            ApplicationDocumentRender.job_id == row.job_id,
            ApplicationDocumentRender.kind == kind,
            ApplicationDocumentRender.version == doc.version,
            ApplicationDocumentRender.template == template,
        ))
        application_preparation_queue.enqueue_render(
            session, row.profile_id, row.job_id, kind, doc.version, template, retry=True,
        )
        enqueued += 1
    if enqueued == 0:
        raise HTTPException(409, 'No prepared documents found to re-render.')
    now = utcnow()
    row.state, row.reason, row.next_attempt_at, row.updated_at = 'preparing', None, None, now
    _reset_notification(row)
    append_log(row, 'user', 'Queued fresh PDF render for verification.')
    return row


def _verified_replacement(session, profile_id, job_id, language, latest):
    task = application_preparation_queue.status(session, profile_id, job_id)
    if not _task_matches_prepare(task, language) or task.get('state') != 'completed':
        return False
    result = task.get('result') or {}
    digest = result.get('input_digest')
    stages = result.get('stage_states') or {}
    published = task.get('published_revisions') or {}
    return (bool(digest) and not _task_used_fallback(task, language, digest)
            and all(stages.get(name) in ('completed', 'resumed') for name in ('cv', 'letter', 'review'))
            and all(doc and doc.revision == published.get(kind) and _document_is_current(doc, language, digest)
                    for kind, doc in latest.items()))


def _recheck_manual_batch(session, settings, profile, mode, budget):
    scan = settings.manual_recheck
    if (not scan or not scan['running'] or scan['mode'] != mode or scan['profile_id'] != profile.id
            or (mode == 'live' and settings.paused_at)):
        return 0
    scan = dict(scan)
    category = manual_blocker()
    filters = [
        AutoApplication.profile_id == profile.id, AutoApplication.mode == mode,
        AutoApplication.state == 'needs_manual', AutoApplication.id > scan['after_id'],
        AutoApplication.updated_at <= datetime.fromisoformat(scan['started_at']),
    ]
    selected_blockers = scan.get('blockers')
    if isinstance(selected_blockers, list) and selected_blockers:
        filters.append(category.in_(selected_blockers))
    rows = session.execute(
        select(AutoApplication, category, select(AutoApplySendReceipt.job_id).where(
            AutoApplySendReceipt.auto_application_id == AutoApplication.id,
        ).exists())
        .where(*filters)
        .order_by(AutoApplication.id).limit(PLAN_BATCH_LIMIT).with_for_update()
    ).all()
    queued = 0
    paused_transient = False
    for row, blocker, reserved in rows:
        outcome = _recheck_one(session, settings, profile, mode, row, blocker, reserved)
        if outcome == 'transient':
            paused_transient = True
            break
        scan['after_id'] = row.id
        scan['checked'] += 1
        if outcome == 'queued':
            queued += 1
            if queued == budget:
                break
    scan['running'] = paused_transient or len(rows) == PLAN_BATCH_LIMIT or bool(rows and scan['after_id'] < rows[-1][0].id)
    scan['queued'] += queued
    settings.manual_recheck = scan
    return queued


def waiting_limit(settings: AutoApplySettings) -> int:
    """How many finished applications may wait for approval or a send slot before planning stops."""
    return max(MIN_WAITING_LIMIT, int(settings.daily_limit or 0))


def _planning_budget(session, settings, profile_id, mode) -> int:
    counts = dict(session.execute(select(AutoApplication.state, func.count()).where(
        AutoApplication.profile_id == profile_id, AutoApplication.mode == mode,
        AutoApplication.state.in_(IN_FLIGHT_STATES)).group_by(AutoApplication.state)).all())
    working = sum(counts.get(state, 0) for state in WORKING_STATES)
    waiting = sum(counts.get(state, 0) for state in WAITING_STATES)
    return min(MAX_IN_FLIGHT - working, waiting_limit(settings) - waiting - working)


def plan_candidates_once(*, session_factory=None) -> int:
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
        budget = _planning_budget(session, settings, profile.id, mode)
        if budget <= 0:
            return 0
        planned = _recheck_manual_batch(session, settings, profile, mode, budget)
        budget -= planned
        if not budget:
            return planned
        cursor = None
        if settings.planner_cursor_score is not None and settings.planner_cursor_job_id is not None:
            cursor = (int(settings.planner_cursor_score), int(settings.planner_cursor_job_id))
        candidates = _planner_candidates(session, profile.id, settings, mode, cursor)
        if not candidates and cursor is not None:
            candidates = _planner_candidates(session, profile.id, settings, mode, None)
        last = None
        if candidates:
            index_vacancy_identities(session, [job.id for job, _ in candidates])
        now = utcnow()
        for job, score in candidates:
            last = (score, job.id)
            result = check_eligibility(session, profile, job, settings, mode=mode)
            concern = (_posting_concern(profile, job)
                       if result.eligible and not _person_finishes(settings, mode, result.channel) else None)
            if concern:
                state = 'needs_manual'
                reason = text_ = f'{concern} {REVIEW_POSTING}'
            elif result.eligible:
                state, reason, text_ = 'queued', None, f'Queued ({mode}, {result.channel}, score {score}).'
            elif result.reason == 'ambiguous_channel':
                state, reason, text_ = 'needs_manual', 'ambiguous_channel', 'No unambiguous email or form; apply manually.'
            else:
                continue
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
                continue
            if state == 'needs_manual':
                ensure_job_in_review(session, profile.id, job.id, now)
            if state == 'queued':
                planned += 1
                budget -= 1
                if budget <= 0:
                    break
        exhausted = not candidates or (len(candidates) < PLAN_BATCH_LIMIT and last == (candidates[-1][1], candidates[-1][0].id))
        settings.planner_cursor_score, settings.planner_cursor_job_id = (None, None) if exhausted else last
    return planned


def advance_preparing_once(*, session_factory=None) -> int:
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
                elif not (_follow_resolved_channel(row, check, settings) or _target_matches_row(row, check, settings)):
                    _skip(row, 'target_changed', now)
                elif not _person_finishes(settings, row.mode, row.channel) and (
                        concern := _posting_concern(profile, job)):
                    _hold_posting_for_review(session, row, concern, now)
                elif (spec := advance_documents(session, profile, job, row)) is not None:
                    to_enqueue.append(spec)
            advanced += (row.state, row.reason) != before
    if to_enqueue and not codex_runtime.subscription_usage().get('allowed'):
        with factory.begin() as session:
            for spec in to_enqueue:
                row = session.get(AutoApplication, spec['ledger_id'], with_for_update=True)
                if row and row.state == 'preparing':
                    row.next_attempt_at = utcnow() + timedelta(minutes=10)
        return advanced
    for spec in to_enqueue:
        try:
            if spec.get('layout_repair'):
                _enqueue_layout_repair(factory, spec)
                continue
            application_preparation_queue.enqueue_task(
                spec['profile_id'], spec['job_id'], 'prepare',
                {'job_id': spec['job_id'], 'language': spec['language'], 'mode': 'full',
                 'model': codex_runtime.selected_model() or '',
                 'provider': codex_runtime.selected_provider()},
                automatic=True, extra={'base_revisions': spec['revisions']},
            )
        except (HTTPException, application_preparation_queue.TaskError) as error:
            LOG.info('Auto-apply preparation enqueue deferred job=%s (%s)', spec['job_id'], type(error).__name__)
    return advanced


def _pinned_form_documents(session: Session, row: AutoApplication, profile: UserProfile, job: Job
                           ) -> tuple[dict[str, tuple[str, bytes]], str, str, str, dict[str, str]]:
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
                or (not allow_editorial and _document_finding_issues(kind, doc, render=render))):
            return {}, '', '', language, {}
        if kind == 'letter':
            letter_text = apply_sessions._letter_text(doc.body)
        else:
            cv_summary = apply_sessions._cv_text(doc.body)
        files[key] = (job_document_filename(kind, language, profile, job), bytes(render.pdf))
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
    final_url = str(raw.get('final_url') or '').strip()[:500] or None
    stopped_without_finish = bool(raw.get('stopped_without_finish'))
    filled_fields = [
        {'label': str(entry.get('label') or '')[:200], 'value': str(entry.get('value') or '')[:300]}
        for entry in (raw.get('filled_fields') or ())[:MAX_AUDIT_FIELDS] if isinstance(entry, dict)
    ]
    return {
        'uploaded_documents': uploaded,
        'filled_fields': filled_fields,
        'confirmation': confirmation,
        'final_url': final_url,
        'stopped_without_finish': stopped_without_finish,
        'actions': actions,
    }


def _form_outcome(result: dict[str, Any]) -> dict[str, Any]:
    from hiring_scraper.app.apply_mcp import FINISH_OUTCOMES

    raw = result.get('form_outcome') if isinstance(result.get('form_outcome'), dict) else {}
    attempted = bool(result.get('attempted', True))
    kind = raw.get('kind') if raw.get('kind') in FINISH_OUTCOMES else None
    if result.get('posting_unavailable') and not attempted:
        kind = 'posting_gone'
    if result.get('submitted') or raw.get('submit_clicked') is True:
        clicked: bool | str = True
    else:
        clicked = 'uncertain' if attempted or raw.get('submit_clicked') == 'uncertain' else False
    return {
        'kind': 'completed' if result.get('submitted') else kind,
        'submit_clicked': clicked,
        'evidence': str(raw.get('evidence') or result.get('unavailable_evidence') or '').strip()[:300],
        'url': (_http_url_or_none(str(raw.get('url') or '')) or '')[:500],
    }


def execute_form_application(ledger_id: int, *, session_factory=None, smtp_connect=None, imap_connect=None) -> str:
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
        files, letter, cv_summary, language, document_labels = _pinned_form_documents(session, row, profile, job)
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
        row.documents = {key: value for key, value in (row.documents or {}).items() if key != 'form_outcome'}
        session.add_all(AutoApplySendReceipt(job_id=job_id, claim_token=claim, auto_application_id=row.id,
                                             created_at=now) for job_id in sorted(vacancy_scope(session, job)[1]))
        append_log(row, 'system', 'Website application reserved; starting automatic completion.')
        browser_args = {'profile_id': profile.id, 'job_id': job.id, 'url': row.target, 'title': job.title,
                        'context': context, 'files': files, 'document_labels': document_labels}

    try:
        result = auto_apply_browser.run_application(
            **browser_args, authorise=lambda: _blocked_before_data(factory, ledger_id, claim))
    except Exception as error:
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
        form_outcome = _form_outcome(result)
        audit = _sanitize_form_audit(result.get('audit'))
        row.documents = {**(row.documents or {}), 'form_outcome': form_outcome,
                         **({'form_audit': audit} if audit is not None else {})}
        if result.get('submitted'):
            row.state, row.sent_at, row.reason = 'sent', now, None
            _reset_notification(row)
            append_log(row, 'system', f'Website application received: {str(result.get("reason") or "")[:400]}')
            mark_job_applied_on_sent(
            session, row.profile_id, row.job_id, now,
            allowed_from=('new', 'open', 'in_gots_hand'),
        )
        elif result.get('attempted', True):
            row.state, row.reason = 'uncertain', str(result.get('reason') or 'Submission outcome unknown.')[:1500]
            _reset_notification(row)
            append_log(row, 'system', row.reason)
            ensure_job_in_review(session, row.profile_id, row.job_id, now)
            evaluate_circuit_breaker(session)
        elif form_outcome['kind'] == 'posting_gone':
            evidence = form_outcome['evidence'] or str(result.get('reason') or '').strip()[:300]
            row.state, row.reason = 'skipped', 'posting_unavailable'
            _reset_notification(row)
            append_log(row, 'system', f'Skipped: posting closed on employer portal ({evidence}).' if evidence
                       else 'Skipped: posting closed on employer portal.')
        else:
            form_reason = str(result.get('reason') or 'Website requires your input.')[:1500]
            settings = get_or_create_settings(session)
            job = _load_job(session, row.job_id)
            fallback_email = suggested_email = None
            if (form_outcome['kind'] == 'form_unavailable'
                    and job is not None and 'email' in (settings.channels or ()) and smtp_config() is not None
                    and not _email_posting_blocker(job)):
                page_texts = [
                    *(address for item in (result.get('fallback_email'), *(result.get('page_emails') or ()))
                      if (address := clean_address(item))),
                    *(str(item) for item in (result.get('page_email_texts') or ())),
                ]
                own = own_addresses(session)
                fallback_email = fallback_application_email(job, browser_texts=page_texts, own=own)
                suggested_email = suggest_application_email(job, browser_texts=page_texts, own=own)
            if fallback_email is not None:
                original_target = row.target
                session.execute(delete(AutoApplySendReceipt).where(AutoApplySendReceipt.claim_token == claim))
                meta = dict(row.documents or {})
                meta['email_fallback'] = {
                    'target': fallback_email,
                    'from_target': original_target,
                    'from_form_reason': form_reason[:400],
                }
                was_approved = meta.pop('approval', None) is not None
                needs_reapproval = row.mode == 'live' and (
                    was_approved or bool(getattr(settings, 'require_approval', False))
                )
                row.documents = meta
                row.channel = 'email'
                row.target = fallback_email
                row.send_attempted = False
                row.sending_started_at = None
                if needs_reapproval:
                    row.state = 'awaiting_approval'
                    row.reason = None
                    row.next_attempt_at = None
                    _reset_notification(row)
                    append_log(
                        row, 'system',
                        f'Web form did not complete ({form_reason[:240]}); switched to email ({fallback_email}) '
                        f'and waiting for your approval.',
                    )
                    ensure_job_in_review(session, row.profile_id, row.job_id, now)
                else:
                    row.state = 'ready'
                    row.reason = None
                    row.next_attempt_at = now
                    append_log(
                        row, 'system',
                        f'Web form did not complete ({form_reason[:240]}); falling back to email ({fallback_email}).',
                    )
                    fallback_to_email = True
            else:
                row.state, row.reason = 'needs_manual', form_reason
                if suggested_email is not None:
                    row.reason += (f' Possible contact: {suggested_email}. The posting does not name it for '
                                   'applications, so check it before you email it.')
                _reset_notification(row)
                append_log(row, 'system', row.reason)
                ensure_job_in_review(session, row.profile_id, row.job_id, now)
        state = row.state
    if fallback_to_email:
        return execute_email_application(
            ledger_id, session_factory=factory, smtp_connect=smtp_connect, imap_connect=imap_connect,
        )
    return state


def send_next_ready_once(*, session_factory=None, smtp_connect=None, imap_connect=None) -> str | None:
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
        if mode == 'live' and not within_send_window(now):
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


def approve_auto_application(session: Session, ledger_id: int) -> AutoApplication:
    acquire_authorise_lock(session)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    meta = row.documents if isinstance(row.documents, dict) else {}
    if row.state == 'ready' and isinstance(meta.get('approval'), dict):
        return row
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
    if check.eligible and _follow_resolved_channel(row, check, settings):
        _prepare_for_new_channel(row, utcnow())
        return row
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
    if row.channel == 'email' and (issues := application_email_issues(
        profile, job, recipient_email=row.target, language=approved_meta.get('language') or 'en',
        letter_body=latest['letter'].body if latest['letter'] is not None else None,
    )):
        raise HTTPException(422, ' '.join(auto_apply_reasons.instruction(issue) for issue in issues))
    allow_user_origin = any(doc is not None and doc.origin != 'ai' for doc in latest.values())
    now = utcnow()
    row.documents = {
        **_email_fallback_meta(row),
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
    if resolution not in ('sent', 'skipped'):
        raise HTTPException(422, 'Resolution must be "sent" or "skipped".')
    acquire_authorise_lock(session)
    row = session.scalar(select(AutoApplication).where(AutoApplication.id == ledger_id).with_for_update())
    if row is None:
        raise HTTPException(404, 'Auto-apply record not found.')
    allowed_states = USER_SKIPPABLE_STATES if resolution == 'skipped' else ('uncertain', 'needs_manual')
    if row.state not in allowed_states:
        raise HTTPException(409, f'Cannot mark {row.state} entry as {resolution}.')
    if resolution == 'skipped' and row.state in ('queued', 'preparing', 'ready', 'dry_run_done') and row.send_attempted:
        raise HTTPException(409, 'This application may already have reached the employer.')
    now = utcnow()
    if resolution == 'sent':
        row.state, row.sent_at, row.claim_token, row.reason, row.updated_at = 'sent', row.sent_at or now, None, None, now
        append_log(row, 'user', 'Marked as sent.')
        if row.job_id is not None:
            session.execute(dialect_insert(session)(AutoApplySendReceipt).values([
                {'job_id': job_id, 'claim_token': None, 'auto_application_id': row.id, 'created_at': now}
                for job_id in sorted(_group_job_ids(session, row.job_id))
            ]).on_conflict_do_nothing())
        mark_job_applied_on_sent(
            session, row.profile_id, row.job_id, now,
            allowed_from=('new', 'open', 'in_gots_hand'),
        )
    elif confirm_not_sent:
        session.execute(delete(AutoApplySendReceipt).where(AutoApplySendReceipt.auto_application_id == row.id))
        row.state, row.send_attempted, row.claim_token, row.reason, row.updated_at = 'skipped', False, None, 'rearmed', now
        row.manual_at = None
        append_log(row, 'user', 'Confirmed it did not go out; the role may be planned again.')
    else:
        row.state, row.claim_token, row.reason, row.updated_at = 'skipped', None, USER_SKIPPED, now
        row.next_attempt_at = None
        append_log(row, 'user', 'Skipped by the applicant.')
        if not row.send_attempted:
            mark_job_not_interested(session, row.profile_id, row.job_id, now)
    return row


def mark_job_not_interested(session: Session, profile_id: int, job_id: int | None, now: datetime) -> None:
    """Mirror an auto-apply skip in Journey, unless the applicant already moved the job there."""
    job = session.get(Job, job_id) if job_id is not None else None
    if job is None:
        return
    canonical = canonical_application_states_for_jobs(session, profile_id, [job]).get(job.id)
    if canonical is not None and canonical.status != 'new':
        return
    target_job_id = canonical.job_id if canonical is not None else job.id
    session.execute(dialect_insert(session)(JobApplication).values(
        profile_id=profile_id, job_id=target_job_id, status='not_interested', previous_status=None,
        auto_created=False, created_at=now, updated_at=now,
    ).on_conflict_do_update(
        index_elements=['profile_id', 'job_id'],
        set_={'status': 'not_interested', 'previous_status': JobApplication.status,
              'auto_created': False, 'updated_at': now},
        where=JobApplication.status == 'new',
    ))


_MANUAL_BLOCKER_PRIORITY = {
    'bounced': 0,
    'form': 1,
    'captcha': 2,
    'website': 3,
    'findings': 4,
    'documents': 5,
    'draft': 6,
    'edits': 7,
    'combined_pdf': 8,
    'channel': 9,
    'language': 10,
    'base_cv': 11,
    'other': 12,
}


def manual_blocker_rank():
    category = manual_blocker()
    return case(*[(category == key, rank) for key, rank in _MANUAL_BLOCKER_PRIORITY.items()], else_=99)


def _http_url_or_none(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if cleaned.startswith(('http://', 'https://')) else None


def batch_document_summaries(
    session: Session,
    rows: list[AutoApplication],
    profile: UserProfile | None = None,
) -> dict[int, dict[str, dict[str, Any] | None]]:
    keys: set[tuple[int, int, str, int, str]] = set()
    row_pins: dict[int, dict[str, tuple[int, str] | None]] = {}
    for row in rows:
        meta = row.documents if isinstance(row.documents, dict) else {}
        pins: dict[str, tuple[int, str] | None] = {}
        for kind in ('cv', 'letter'):
            pinned = _document_meta_entry(meta, kind)
            pins[kind] = pinned
            if pinned is not None and row.job_id is not None:
                keys.add((row.profile_id, row.job_id, kind, pinned[0], pinned[1]))
        row_pins[row.id] = pins

    renders: dict[tuple[int, int, str, int, str], tuple[int, list]] = {}
    if keys:
        for profile_id, job_id, kind, version, template, pages, checks in session.execute(
            select(
                ApplicationDocumentRender.profile_id,
                ApplicationDocumentRender.job_id,
                ApplicationDocumentRender.kind,
                ApplicationDocumentRender.version,
                ApplicationDocumentRender.template,
                ApplicationDocumentRender.pages,
                ApplicationDocumentRender.checks,
            ).where(
                tuple_(
                    ApplicationDocumentRender.profile_id,
                    ApplicationDocumentRender.job_id,
                    ApplicationDocumentRender.kind,
                    ApplicationDocumentRender.version,
                    ApplicationDocumentRender.template,
                ).in_(sorted(keys))
            )
        ).all():
            renders[(profile_id, job_id, kind, version, template)] = (int(pages), list(checks or []))

    summaries: dict[int, dict[str, dict[str, Any] | None]] = {}
    for row in rows:
        meta = row.documents if isinstance(row.documents, dict) else {}
        lang = meta.get('language') if isinstance(meta.get('language'), str) and meta.get('language') else 'en'
        snapshot = meta.get('email_snapshot') if isinstance(meta.get('email_snapshot'), dict) else None
        snapshot_attachments = (
            snapshot.get('attachments') if snapshot and isinstance(snapshot.get('attachments'), dict) else {}
        )
        per_row: dict[str, dict[str, Any] | None] = {'cv': None, 'letter': None}
        for kind in ('cv', 'letter'):
            pinned = row_pins[row.id][kind]
            if pinned is None or row.job_id is None:
                continue
            version, template = pinned
            render_info = renders.get((row.profile_id, row.job_id, kind, version, template))
            pdf_available = render_info is not None
            pages = render_info[0] if render_info is not None else None
            checks = render_info[1] if render_info is not None else []
            pdf_issues = application_pdf.auto_apply_pdf_issues(kind, pages, checks) if pdf_available else []
            pdf_verified = bool(pdf_available and application_pdf.export_verified(checks))
            filename = (
                snapshot_attachments.get(kind)
                if isinstance(snapshot_attachments.get(kind), str) and snapshot_attachments.get(kind)
                else job_document_filename(kind, lang, profile, row.job)
            )
            pdf_url = f'/api/v1/auto-apply/applications/{row.id}/documents/{kind}/pdf' if pdf_available else None
            per_row[kind] = {
                'filename': filename,
                'pages': pages,
                'pdf_available': pdf_available,
                'pdf_verified': pdf_verified,
                'pdf_issues': len(pdf_issues),
                'pdf_url': pdf_url,
                'download_url': f'{pdf_url}?download=true' if pdf_url else None,
            }
        summaries[row.id] = per_row
    return summaries


def _row_blocker_python(row: AutoApplication) -> str | None:
    if row.state != 'needs_manual':
        return None
    reason = row.reason or ''
    if reason == 'bounced':
        return 'bounced'
    if row.send_attempted and any(token in reason.casefold() for token in _CAPTCHA_BLOCKER_TOKENS):
        return 'captcha'
    if row.send_attempted:
        return 'website'
    if reason == FORM_READY:
        return 'form'
    if reason == 'ambiguous_channel':
        return 'channel'
    if reason in EMAIL_CHECK_REASONS:
        return 'documents'
    if reason.startswith('Prepared documents need manual review: Document preparation fell back'):
        return 'draft'
    if reason.startswith('Prepared documents need manual review:') and 'high-severity' in reason:
        return 'findings'
    if reason.startswith('Prepared documents need manual review:'):
        return 'documents'
    if reason.startswith('No confirmed base CV in '):
        return 'base_cv'
    if reason.startswith('Could not determine posting language'):
        return 'language'
    if reason.startswith(('Documents for this job were edited by hand', 'Hand-edited documents')):
        return 'edits'
    if reason.startswith('Posting requests a single combined PDF'):
        return 'combined_pdf'
    return 'other'


def auto_application_json(
    row: AutoApplication,
    notify_configured: bool = False,
    *,
    include_log: bool = True,
    blocker: str | None = None,
    doc_summary: dict[str, dict[str, Any] | None] | None = None,
    stale_info: dict[str, bool] | None = None,
) -> dict[str, Any]:
    job = row.job
    docs = row.documents if isinstance(row.documents, dict) else {}
    resolved_blocker = blocker if blocker is not None else _row_blocker_python(row)
    language = docs.get('language') if isinstance(docs.get('language'), str) and docs.get('language') else None
    has_docs = bool(isinstance(docs.get('cv'), dict) or isinstance(docs.get('letter'), dict))
    pdf_issue_count = sum(
        int(entry.get('pdf_issues') or 0)
        for entry in (doc_summary or {}).values()
        if isinstance(entry, dict)
    )
    stale_inputs = bool((stale_info or {}).get('stale_inputs'))
    has_user_edits = bool((stale_info or {}).get('has_user_edits'))
    receipted = bool((stale_info or {}).get('receipted'))
    log_entries = list(row.log or [])
    last_event = log_entries[-1] if log_entries else None
    has_approval = isinstance(docs.get('approval'), dict)
    can_regenerate = bool(
        _row_is_regenerable_state(row)
        and not receipted
        and stale_inputs
        and not has_user_edits
        and (job is None or (job.is_active and job.closed_at is None))
    )
    can_rerender = bool(
        row.job_id is not None
        and has_docs
        and not stale_inputs
        and not row.send_attempted
        and not has_approval
        and (
            (row.state == 'awaiting_approval' and (pdf_issue_count > 0 or (row.reason or '').startswith('Review before approving:')))
            or (row.state == 'needs_manual' and resolved_blocker in ('documents', 'findings')
                and row.reason not in EMAIL_CHECK_REASONS)
        )
    )
    can_recheck = bool(
        row.state == 'needs_manual'
        and resolved_blocker in RECHECKABLE_BLOCKERS
        and not row.send_attempted
        and not has_approval
        and row.job_id is not None
    )
    apply_url = _http_url_or_none(row.target)
    if apply_url is None and job is not None:
        from hiring_scraper.app import apply_urls
        raw_apply = apply_urls.extract_external_apply_url(job.raw_metadata) or job.url
        apply_url = _http_url_or_none(raw_apply)
    payload: dict[str, Any] = {
        'id': row.id,
        'job_id': row.job_id,
        'job_title': job.title if job is not None else None,
        'company_name': job_company_name(job) if job is not None else None,
        'channel': row.channel,
        'target': row.target,
        'apply_url': apply_url,
        'mode': row.mode,
        'state': row.state,
        'blocker': resolved_blocker,
        'planned_score': int(row.planned_score) if row.planned_score is not None else None,
        'language': language,
        'send_attempted': bool(row.send_attempted),
        'reason': row.reason,
        'reason_code': auto_apply_reasons.reason_code(row.reason),
        'issue': auto_apply_reasons.issue_summary(
            state=row.state,
            channel=row.channel,
            reason=row.reason,
            blocker=resolved_blocker,
            send_attempted=bool(row.send_attempted),
            pdf_issue_count=pdf_issue_count,
            stale_inputs=stale_inputs,
            has_user_edits=has_user_edits,
        ),
        'attempts': int(row.attempts or 0),
        'next_attempt_at': row.next_attempt_at.isoformat() if row.next_attempt_at else None,
        'message_id': row.message_id,
        'has_documents': has_docs,
        'documents_summary': doc_summary,
        'stale_inputs': stale_inputs,
        'has_user_edits': has_user_edits,
        'can_regenerate': can_regenerate,
        'can_rerender': can_rerender,
        'can_recheck': can_recheck,
        'last_event': last_event,
        'created_at': row.created_at.isoformat(),
        'updated_at': row.updated_at.isoformat(),
        'sent_at': row.sent_at.isoformat() if row.sent_at else None,
        'notified_at': row.notified_at.isoformat() if row.notified_at else None,
        'notification_status': notification_status(row, notify_configured),
    }
    if include_log:
        payload['log'] = log_entries
    return payload


def latest_auto_application_for_job(
    session: Session,
    profile_id: int,
    job: Job,
    *,
    scope: tuple[str, set[int], set[str]] | None = None,
) -> AutoApplication | None:
    from sqlalchemy.orm import lazyload

    _canonical, job_ids, all_keys = scope if scope is not None else vacancy_scope(session, job)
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
            joinedload(AutoApplication.job).lazyload(Job.vacancy_group),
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


def _email_attachment_items(row: AutoApplication, profile: UserProfile | None, doc_items: list[dict[str, Any]],
                            snapshot: dict[str, Any] | None) -> list[dict[str, str]]:
    if row.channel != 'email':
        return []
    if snapshot is not None:
        attached = snapshot.get('attachments')
        return [{'key': str(key), 'filename': str(name)} for key, name in attached.items()] if isinstance(attached, dict) else []
    prepared = [{'key': item['kind'], 'filename': item['filename']} for item in doc_items if item['pdf_available']]
    kept, _skipped = _split_by_email_limit(_default_attachment_rows(profile))
    return prepared + [{'key': f'attachment_{item.id}', 'filename': item.filename} for item in kept]


def auto_application_detail_json(session: Session, row: AutoApplication, notify_configured: bool = False) -> dict[str, Any]:
    from hiring_scraper.app import auto_apply_inbox

    stale_info = batch_stale_doc_info(session, [row]).get(row.id)
    base = auto_application_json(row, notify_configured, stale_info=stale_info)
    profile = session.get(UserProfile, row.profile_id)
    job = row.job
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
                    else job_document_filename(kind, effective_lang, profile, job))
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
                'pdf_issues': 0,
                'pdf_issue_details': [],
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
        pdf_issue_details = (
            application_pdf.auto_apply_pdf_issues(kind, int(render_row[0]), render_row[1])
            if render_row is not None else []
        )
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
            'pdf_issues': len(pdf_issue_details),
            'pdf_issue_details': pdf_issue_details,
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
            subject, body_text = job_email_content(
                profile, job, recipient_email=row.target or '', language=effective_lang, letter_body=letter_doc.body,
            )
            email_preview = {
                'to': row.target,
                'subject': subject,
                'body': body_text,
                'message_id': row.message_id,
                'source': 'reconstructed',
            }
        elif job is not None:
            subject, body_text = job_email_content(
                profile, job, recipient_email=row.target or '', language=effective_lang, letter_body=None,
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
    doc_summary = {
        item['kind']: {
            'filename': item['filename'],
            'pages': item['pages'],
            'pdf_available': item['pdf_available'],
            'pdf_verified': item['pdf_verified'],
            'pdf_issues': item['pdf_issues'],
            'pdf_url': item['pdf_url'],
            'download_url': item['download_url'],
        }
        for item in doc_items
        if item.get('version') is not None
    }
    base = auto_application_json(row, notify_configured, include_log=True, doc_summary=doc_summary)
    evidence = {
        'final_url': form_audit.get('final_url') if form_audit else None,
        'confirmation_attempt': form_audit.get('confirmation') if form_audit else None,
        'stopped_without_finish': bool(form_audit.get('stopped_without_finish')) if form_audit else False,
    }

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
        'evidence': evidence,
        'stopped_without_finish': evidence['stopped_without_finish'],
        'approval': approval_info,
        'documents': doc_items,
        'attachments': _email_attachment_items(row, profile, doc_items, snapshot),
        'skipped_attachments': (
            oversized_default_attachments(profile) if row.channel == 'email' and snapshot is None else []
        ),
        'application_requirements': asdict(extract_posting_requirements(job.description)) if job is not None else None,
        'replies': [auto_apply_inbox.application_email_json(email) for email in replies],
    }


def get_auto_application_pdf(session: Session, ledger_id: int, kind: str) -> tuple[bytes, str]:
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
        language = meta.get('language') if isinstance(meta.get('language'), str) and meta.get('language') else 'en'
        filename = job_document_filename(kind, language, profile, row.job)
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
