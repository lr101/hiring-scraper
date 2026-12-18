from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser, HeaderParser
from email.utils import getaddresses, parsedate_to_datetime
import hashlib
import html
import imaplib
import os
from pathlib import Path
import re
import socket
import ssl
from typing import Any, Callable

from hiring_scraper.auto_apply_sheet import _ascii_fold

SNIPPET_MAX_CHARS = 600
IMAP_TIMEOUT_SECONDS = 30
IMAP_BATCH_LIMIT = 50
IMAP_SINCE_DAYS = 30
IMAP_MAX_MESSAGE_BYTES = 5 * 1024 * 1024
EMAIL_KINDS = ('acknowledgement', 'rejection', 'interview', 'bounce', 'other')
IMAP_ERROR_CATEGORIES = frozenset({
    'connect_failed', 'tls_failed', 'auth_failed', 'folder_missing', 'protocol_error', 'timeout', 'db', 'other',
})
_IMAP_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_MESSAGE_ID_RE = re.compile(r'<[^<>\s@]+@[^<>\s@]+>')
_MSGID_TOKEN_RE = re.compile(r'<[^<>\s]+>')
_SIZE_RE = re.compile(rb'RFC822\.SIZE\s+(\d+)', re.I)
_LIST_ENTRY_RE = re.compile(r'^\(([^)]*)\)\s+(?:"((?:\\.|[^"\\])*)"|NIL)\s+(.*)$', re.I | re.S)
_GMX_IMAP_HOSTS = {
    'mail.gmx.net': 'imap.gmx.net',
    'smtp.gmx.net': 'imap.gmx.net',
    'mail.gmx.de': 'imap.gmx.net',
    'smtp.gmx.de': 'imap.gmx.net',
    'mail.gmx.com': 'imap.gmx.com',
    'smtp.gmx.com': 'imap.gmx.com',
}
_AUTO_SAVING_SMTP_HOSTS = frozenset({
    'smtp.gmail.com',
    'smtp.googlemail.com',
    'smtp.office365.com',
    'smtp-mail.outlook.com',
    'smtp.live.com',
})
_SENT_FOLDER_NAMES = (
    'gesendet',
    'sent',
    'sent mail',
    'sent items',
    'sent messages',
    'gesendete objekte',
    'gesendete elemente',
    'gesendete nachrichten',
    'enviados',
    'elementos enviados',
)


class ImapPollError(RuntimeError):
    def __init__(self, category: str = 'other') -> None:
        self.category = category if category in IMAP_ERROR_CATEGORIES else 'other'
        super().__init__(self.category)


@dataclass(frozen=True)
class ImapConfig:
    host: str
    port: int
    user: str
    password: str
    folder: str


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


def imap_config() -> ImapConfig | None:
    host = (os.environ.get('RADIUS_APPLY_IMAP_HOST') or '').strip()
    if not host:
        return None
    try:
        port = int((os.environ.get('RADIUS_APPLY_IMAP_PORT') or '993').strip())
    except ValueError:
        port = 993
    user = ((os.environ.get('RADIUS_APPLY_IMAP_USER') or '').strip()
            or (os.environ.get('RADIUS_APPLY_SMTP_USER') or '').strip())
    password = (_read_secret('RADIUS_APPLY_IMAP_PASSWORD', 'RADIUS_APPLY_IMAP_PASSWORD_FILE')
                or _read_secret('RADIUS_APPLY_SMTP_PASSWORD', 'RADIUS_APPLY_SMTP_PASSWORD_FILE'))
    if not user or not password:
        return None
    folder = ' '.join((os.environ.get('RADIUS_APPLY_IMAP_FOLDER') or 'INBOX').split())[:255] or 'INBOX'
    return ImapConfig(host, port if 1 <= port <= 65535 else 993, user, password, folder)


def _parse_optional_bool(raw: str | None) -> bool | None:
    value = (raw or '').strip().lower()
    if not value:
        return None
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    return None


def sent_imap_config() -> ImapConfig | None:
    save_flag = _parse_optional_bool(os.environ.get('RADIUS_APPLY_SAVE_SENT'))
    if save_flag is False:
        return None
    explicit_folder = ' '.join((os.environ.get('RADIUS_APPLY_IMAP_SENT_FOLDER') or '').split())[:255]
    smtp_host = (os.environ.get('RADIUS_APPLY_SMTP_HOST') or '').strip().lower()
    imap_host = (os.environ.get('RADIUS_APPLY_IMAP_HOST') or '').strip()
    if imap_host:
        if save_flag is None and not explicit_folder and smtp_host in _AUTO_SAVING_SMTP_HOSTS:
            return None
        try:
            port = int((os.environ.get('RADIUS_APPLY_IMAP_PORT') or '993').strip())
        except ValueError:
            port = 993
    elif smtp_host in _GMX_IMAP_HOSTS:
        imap_host = _GMX_IMAP_HOSTS[smtp_host]
        port = 993
    else:
        return None
    user = ((os.environ.get('RADIUS_APPLY_IMAP_USER') or '').strip()
            or (os.environ.get('RADIUS_APPLY_SMTP_USER') or '').strip())
    password = (_read_secret('RADIUS_APPLY_IMAP_PASSWORD', 'RADIUS_APPLY_IMAP_PASSWORD_FILE')
                or _read_secret('RADIUS_APPLY_SMTP_PASSWORD', 'RADIUS_APPLY_SMTP_PASSWORD_FILE'))
    if not user or not password:
        return None
    return ImapConfig(imap_host, port if 1 <= port <= 65535 else 993, user, password, explicit_folder)


def imap_account_id(cfg: ImapConfig) -> str:
    return hashlib.sha256(f'{cfg.host.lower()}:{int(cfg.port)}:{cfg.user.lower()}'.encode()).hexdigest()[:32]


def classify_imap_error(error: BaseException, phase: str = 'other') -> str:
    if isinstance(error, ImapPollError):
        return error.category
    if isinstance(error, (TimeoutError, socket.timeout)):
        return 'timeout'
    if isinstance(error, ssl.SSLError):
        return 'tls_failed'
    if phase == 'auth' and isinstance(error, imaplib.IMAP4.error):
        return 'auth_failed'
    if phase == 'select' and isinstance(error, imaplib.IMAP4.error):
        return 'folder_missing'
    if isinstance(error, (imaplib.IMAP4.abort, imaplib.IMAP4.error)):
        return 'protocol_error'
    if isinstance(error, OSError):
        return 'connect_failed'
    return 'other'


_IMAP_ERRORS = (ImapPollError, imaplib.IMAP4.error, OSError, EOFError, UnicodeError)


def default_imap_connect(cfg: ImapConfig):
    context = ssl.create_default_context()
    if cfg.port == 143:
        conn = imaplib.IMAP4(cfg.host, cfg.port, timeout=IMAP_TIMEOUT_SECONDS)
        try:
            conn.starttls(ssl_context=context)
        except Exception:
            _logout(conn)
            raise ImapPollError('tls_failed') from None
        return conn
    return imaplib.IMAP4_SSL(cfg.host, cfg.port, ssl_context=context, timeout=IMAP_TIMEOUT_SECONDS)


def _logout(conn) -> None:
    try:
        conn.logout()
    except Exception:
        pass


def _ok(result: Any, category: str = 'protocol_error') -> list:
    typ, data = result
    if typ != 'OK':
        raise ImapPollError(category)
    return list(data or [])


def _uid_list(data: list) -> list[int]:
    return sorted({int(token) for chunk in data if isinstance(chunk, (bytes, str))
                   for token in (chunk.decode('ascii', 'replace') if isinstance(chunk, bytes) else chunk).split()
                   if token.isdigit()})


def _since(day: date) -> str:
    return f'{day.day:02d}-{_IMAP_MONTHS[day.month - 1]}-{day.year}'


def _quote_imap_mailbox(folder: str) -> str:
    return '"' + folder.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _encode_imap_utf7(value: str) -> str:
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        raw = ''.join(buf).encode('utf-16-be')
        b64 = base64.b64encode(raw).decode('ascii').rstrip('=').replace('/', ',')
        out.append(f'&{b64}-')
        buf.clear()

    for ch in value:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush()
            out.append('&-' if ch == '&' else ch)
        else:
            buf.append(ch)
    flush()
    return ''.join(out)


def _unescape_imap_quoted(value: str) -> str:
    return re.sub(r'\\(.)', r'\1', value)


def _parse_list_entry(item: Any) -> tuple[frozenset[str], str, str] | None:
    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[0], bytes) and isinstance(item[1], bytes):
        prefix = item[0].decode('ascii', 'replace')
        match = _LIST_ENTRY_RE.match(prefix)
        if match is None:
            return None
        name = item[1].decode('ascii', 'replace')
    elif isinstance(item, (bytes, str)):
        line = item.decode('ascii', 'replace') if isinstance(item, bytes) else item
        match = _LIST_ENTRY_RE.match(line.strip())
        if match is None:
            return None
        raw_name = match.group(3).strip()
        if len(raw_name) >= 2 and raw_name[0] == '"' and raw_name[-1] == '"':
            name = _unescape_imap_quoted(raw_name[1:-1])
        else:
            name = raw_name
    else:
        return None
    flags = frozenset(flag.lower() for flag in match.group(1).split())
    if not name or '\\noselect' in flags or '\\nonexistent' in flags:
        return None
    delimiter = _unescape_imap_quoted(match.group(2)) if match.group(2) is not None else ''
    return flags, delimiter, name


def select_sent_folder(list_data: list[Any]) -> str | None:
    entries = [parsed for item in list_data if (parsed := _parse_list_entry(item)) is not None]
    for flags, _delimiter, name in entries:
        if '\\sent' in flags:
            return name
    for candidate in _SENT_FOLDER_NAMES:
        for _flags, _delimiter, name in entries:
            if name.casefold() == candidate:
                return name
    for candidate in _SENT_FOLDER_NAMES:
        for _flags, delimiter, name in entries:
            leaf = name.rsplit(delimiter, 1)[-1] if delimiter and delimiter in name else name
            if leaf.casefold() == candidate:
                return name
    return None


def append_sent_email(
    cfg: ImapConfig,
    raw_message: bytes,
    *,
    sent_at: datetime | None = None,
    connect: Callable[[ImapConfig], Any] | None = None,
) -> str:
    try:
        conn = (connect or default_imap_connect)(cfg)
    except _IMAP_ERRORS as error:
        raise ImapPollError(classify_imap_error(error, 'connect')) from None
    try:
        try:
            _ok(conn.login(cfg.user, cfg.password), 'auth_failed')
        except _IMAP_ERRORS as error:
            raise ImapPollError(classify_imap_error(error, 'auth')) from None
        if cfg.folder:
            folder = cfg.folder if cfg.folder.isascii() else _encode_imap_utf7(cfg.folder)
        else:
            try:
                listed = _ok(conn.list('', '*'), 'protocol_error')
            except _IMAP_ERRORS as error:
                raise ImapPollError(classify_imap_error(error)) from None
            folder = select_sent_folder(listed)
            if not folder:
                raise ImapPollError('folder_missing')
        dt = sent_at or datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        internal_date = imaplib.Time2Internaldate(dt)
        try:
            typ, data = conn.append(_quote_imap_mailbox(folder), '(\\Seen)', internal_date, raw_message)
        except _IMAP_ERRORS as error:
            raise ImapPollError(classify_imap_error(error)) from None
        if typ != 'OK':
            joined = b' '.join(part for part in (data or []) if isinstance(part, bytes))
            raise ImapPollError('folder_missing' if b'TRYCREATE' in joined.upper() else 'protocol_error')
        return folder
    finally:
        _logout(conn)


class ImapMailbox:
    def __init__(self, cfg: ImapConfig, connect: Callable[[ImapConfig], Any] | None = None):
        self.cfg = cfg
        self.connect = connect or default_imap_connect
        self.conn = None
        self.uidvalidity: int | None = None

    def __enter__(self) -> 'ImapMailbox':
        try:
            self.conn = self.connect(self.cfg)
        except _IMAP_ERRORS as error:
            raise ImapPollError(classify_imap_error(error, 'connect')) from None
        try:
            self._open_folder()
        except BaseException:
            _logout(self.conn)
            self.conn = None
            raise
        return self

    def _open_folder(self) -> None:
        try:
            _ok(self.conn.login(self.cfg.user, self.cfg.password), 'auth_failed')
        except _IMAP_ERRORS as error:
            raise ImapPollError(classify_imap_error(error, 'auth')) from None
        quoted = '"' + self.cfg.folder.replace('\\', '\\\\').replace('"', '\\"') + '"'
        try:
            _ok(self.conn.select(quoted, readonly=True), 'folder_missing')
            _code, data = self.conn.response('UIDVALIDITY')
            values = _uid_list(list(data or []))
        except _IMAP_ERRORS as error:
            raise ImapPollError(classify_imap_error(error, 'select')) from None
        if not values:
            raise ImapPollError('protocol_error')
        self.uidvalidity = values[0]

    def __exit__(self, *exc) -> None:
        if self.conn is not None:
            _logout(self.conn)
            self.conn = None

    def _call(self, *args) -> list:
        try:
            return _ok(self.conn.uid(*args))
        except _IMAP_ERRORS as error:
            raise ImapPollError(classify_imap_error(error)) from None

    def uids_after(self, last_uid: int) -> list[int]:
        return [uid for uid in _uid_list(self._call('SEARCH', None, f'UID {int(last_uid) + 1}:*')) if uid > last_uid]

    def uids_since(self, day: date) -> list[int]:
        return _uid_list(self._call('SEARCH', None, 'SINCE', _since(day)))

    def max_uid(self) -> int:
        uids = _uid_list(self._call('SEARCH', None, 'ALL'))
        return uids[-1] if uids else 0

    def fetch(self, uid: int) -> tuple[bytes, bool] | None:
        size_data = self._call('FETCH', str(uid), '(RFC822.SIZE)')
        joined = b' '.join(part if isinstance(part, bytes) else part[0] if isinstance(part, tuple) else b''
                           for part in size_data)
        size = _SIZE_RE.search(joined)
        if size is None:
            return None
        headers_only = int(size.group(1)) > IMAP_MAX_MESSAGE_BYTES
        data = self._call('FETCH', str(uid), '(BODY.PEEK[HEADER])' if headers_only else '(BODY.PEEK[])')
        payload = next((part[1] for part in data if isinstance(part, tuple) and isinstance(part[1], bytes)), None)
        return (payload, headers_only) if payload is not None else None


@dataclass
class ParsedEmail:
    message_id: str | None
    from_address: str
    subject: str
    received_at: datetime
    thread_ids: list[str] = field(default_factory=list)
    automated: bool = False
    body: str = ''
    dsn_permanent: bool = False
    dsn_original_id: str | None = None
    is_dsn: bool = False
    reply_to_address: str = ''

    @property
    def from_domain(self) -> str:
        return self.from_address.rsplit('@', 1)[1].casefold() if '@' in self.from_address else ''

    @property
    def reply_to_domain(self) -> str:
        return self.reply_to_address.rsplit('@', 1)[1].casefold() if '@' in self.reply_to_address else ''


def _headers(msg: Message, name: str) -> list[str]:
    try:
        return [str(value) for value in (msg.get_all(name) or [])]
    except Exception:
        return ['\x00']


def exact_message_id(msg: Message) -> str | None:
    values = _headers(msg, 'Message-ID')
    if len(values) != 1:
        return None
    value = values[0].strip()
    return value if len(value) <= 512 and _MESSAGE_ID_RE.fullmatch(value) else None


_OOO_SUBJECT_RE = re.compile(
    r'\b(?:abwesenheit\w*|out\s+of\s+(?:the\s+)?office|automatic\s+reply|automatische\s+antwort'
    r'|auto[- ]?reply|fuera\s+de\s+la\s+oficina|respuesta\s+automatica)\b', re.I,
)


def is_automated(msg: Message, subject: str, *, dsn: bool = False) -> bool:
    if not dsn and any(value.strip().split(';')[0].strip().casefold() != 'no'
                       for value in _headers(msg, 'Auto-Submitted')):
        return True
    if any(value.strip().casefold() in ('bulk', 'list', 'junk', 'auto_reply') or value == '\x00'
           for value in _headers(msg, 'Precedence')):
        return True
    if any(str(name).casefold().startswith('list-') for name in msg.keys()):
        return True
    if any(value.strip().casefold() not in ('no', 'false')
           for name in ('X-Autoreply', 'X-Autorespond') for value in _headers(msg, name)):
        return True
    return bool(_OOO_SUBJECT_RE.search(_ascii_fold(subject)))


def _dsn_info(msg: Message) -> tuple[bool, str | None] | None:
    if msg.get_content_type() != 'multipart/report' or str(msg.get_param('report-type') or '').lower() != 'delivery-status':
        return None
    status_part = returned = None
    for part in msg.iter_parts():
        ctype = part.get_content_type()
        if ctype == 'message/delivery-status' and status_part is None:
            status_part = part
        elif ctype in ('message/rfc822', 'text/rfc822-headers') and returned is None:
            returned = part
    if status_part is None:
        return False, None
    blocks = [block for block in status_part.get_payload() if isinstance(block, Message)]
    recipients = [block for block in blocks[1:] if block.get('Final-Recipient') or block.get('Action')]
    permanent = bool(recipients) and all(
        str(block.get('Action') or '').strip().lower() == 'failed'
        and re.fullmatch(r'5\.\d{1,3}\.\d{1,3}', str(block.get('Status') or '').strip().split(' ')[0])
        for block in recipients
    )
    original = None
    if returned is not None:
        if returned.get_content_type() == 'message/rfc822':
            payload = returned.get_payload()
            inner = payload[0] if isinstance(payload, list) and payload else None
        else:
            inner = HeaderParser(policy=policy.default).parsestr(returned.get_content())
        original = exact_message_id(inner) if isinstance(inner, Message) else None
    return permanent, original


def html_to_text(value: str) -> str:
    value = re.sub(r'(?is)<(script|style|head)\b.*?</\1\s*>', ' ', value)
    value = re.sub(r'(?i)<br\s*/?>|</(?:p|div|li|tr|h\d)\s*>', '\n', value)
    value = re.sub(r'(?i)<blockquote\b.*?</blockquote\s*>', '\n', value, flags=re.S)
    return html.unescape(re.sub(r'<[^>]+>', ' ', value))


_QUOTE_DIVIDER_RE = re.compile(
    r'^\s*-{2,}\s*(?:original\s+message|ursprungliche\s+nachricht|mensaje\s+original|forwarded\s+message)\s*-{2,}\s*$',
    re.I,
)
_QUOTE_ATTRIBUTION_RE = re.compile(
    r'^\s*(?:on\s+.{3,200}\bwrote\s*:\s*|am\s+.{3,200}\bschrieb\b.{0,120}:\s*|el\s+.{3,200}\bescribio\b.{0,120}:\s*)$',
    re.I,
)
_HEADER_BLOCK_FROM_RE = re.compile(r'^\s*(?:from|von|de)\s*:\s+\S', re.I)
_HEADER_BLOCK_SENT_RE = re.compile(r'^\s*(?:sent|gesendet|date|datum|enviado)\s*:\s+\S', re.I)


def strip_quoted_history(text: str) -> str:
    lines = (text or '').splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        if line.lstrip().startswith('>'):
            continue
        folded = _ascii_fold(line.strip())
        following = _ascii_fold(lines[index + 1].strip()) if index + 1 < len(lines) else ''
        if (_QUOTE_DIVIDER_RE.match(folded) or _QUOTE_ATTRIBUTION_RE.match(folded)
                or (re.match(r'^(?:on|am|el)\s+', folded) and _QUOTE_ATTRIBUTION_RE.match(f'{folded} {following}'))):
            break
        if _HEADER_BLOCK_FROM_RE.match(folded) and any(
                _HEADER_BLOCK_SENT_RE.match(_ascii_fold(nxt.strip())) for nxt in lines[index + 1:index + 4]):
            break
        kept.append(line)
    return '\n'.join(kept).strip()


def _part_text(part: Message) -> str:
    try:
        content = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True)
        if not isinstance(payload, (bytes, bytearray)):
            return ''
        charset = part.get_content_charset() or 'utf-8'
        try:
            content = payload.decode(charset, errors='replace')
        except LookupError:
            content = payload.decode('utf-8', errors='replace')
    text = html_to_text(str(content)) if part.get_content_type() == 'text/html' else str(content)
    return text


def _body_text(msg: Message) -> str:
    if not isinstance(msg, EmailMessage):
        return ''
    try:
        plain = msg.get_body(preferencelist=('plain',))
        if plain is not None:
            text = _part_text(plain)
            if text.strip():
                return text
        html_part = msg.get_body(preferencelist=('html',))
        if html_part is not None:
            return _part_text(html_part)
        return ''
    except Exception:
        return ''


def _clean(value: Any, limit: int) -> str:
    return ' '.join(re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', ' ', str(value or '')).split())[:limit]


def parse_email(raw: bytes, *, headers_only: bool = False, now: datetime | None = None) -> ParsedEmail:
    now = now or datetime.now(timezone.utc)
    msg = BytesParser(policy=policy.default).parsebytes(raw or b'')
    try:
        subject = _clean(msg.get('Subject'), 500)
    except Exception:
        subject = ''
    try:
        addresses = [address for _, address in getaddresses(_headers(msg, 'From')) if '@' in address]
    except Exception:
        addresses = []
    try:
        reply_to_addresses = [address for _, address in getaddresses(_headers(msg, 'Reply-To')) if '@' in address]
    except Exception:
        reply_to_addresses = []
    try:
        received_at = parsedate_to_datetime(str(msg.get('Date')))
        received_at = received_at if received_at.tzinfo else received_at.replace(tzinfo=timezone.utc)
        received_at = min(received_at, now)
    except Exception:
        received_at = now
    thread_ids = [token for name in ('In-Reply-To', 'References') for value in _headers(msg, name)
                  for token in _MSGID_TOKEN_RE.findall(value)]
    dsn = None if headers_only else _dsn_info(msg)
    body = '' if headers_only or dsn is not None else strip_quoted_history(_body_text(msg))
    return ParsedEmail(
        message_id=exact_message_id(msg),
        from_address=_clean(addresses[0], 320) if len(addresses) == 1 else '',
        subject=subject,
        received_at=received_at,
        thread_ids=thread_ids,
        automated=is_automated(msg, subject, dsn=dsn is not None),
        body=body,
        dsn_permanent=bool(dsn and dsn[0]),
        dsn_original_id=dsn[1] if dsn else None,
        is_dsn=dsn is not None,
        reply_to_address=_clean(reply_to_addresses[0], 320) if len(reply_to_addresses) == 1 else '',
    )


def snippet(parsed: ParsedEmail) -> str:
    return _clean(parsed.body, SNIPPET_MAX_CHARS)


_ACK_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r'\beingangsbestatigung\b',
    r'\bbewerbung(?:sunterlagen)?\s+(?:ist\s+|sind\s+)?(?:bei\s+uns\s+)?(?:erfolgreich\s+)?eingegangen\b',
    r'\bhaben\s+(?:ihre|deine)\s+bewerbung(?:sunterlagen)?\s+(?:dankend\s+)?erhalten\b',
    r'\b(?:vielen\s+)?dank\s+fur\s+(?:ihre|deine)\s+bewerbung\b',
    r'\bbestatigen\s+(?:wir\s+)?den\s+eingang\s+(?:ihrer|deiner)\s+bewerbung\b',
    r'\bthank(?:s|\s+you)\s+for\s+(?:applying|your\s+application|submitting\s+your\s+application)\b',
    r'\bwe\s+(?:have\s+)?received\s+your\s+application\b',
    r'\byour\s+application\s+(?:for\s+.{0,80}\s+)?has\s+been\s+(?:received|submitted)\b',
    r'\bapplication\s+received\b',
    r'\bconfirm(?:ing)?\s+receipt\s+of\s+your\s+application\b',
    r'\bhemos\s+recibido\s+(?:tu|su)\s+(?:candidatura|postulacion|solicitud|cv|curriculum)\b',
    r'\bgracias\s+por\s+(?:postular(?:te)?|aplicar|(?:tu|su)\s+(?:candidatura|postulacion|solicitud))\b',
    r'\bacuse\s+de\s+recibo\b',
))
_REJECTION_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r'\babsage\b',
    r'\bleider\b.{0,140}\b(?:nicht\s+(?:weiter\s+|langer\s+|mehr\s+)?(?:berucksichtigen|berucksichtigt|weiterverfolgen|weiterfuhren|in\s+die\s+engere\s+(?:wahl|auswahl)|in\s+die\s+nachste\s+runde|zusammenpassen|fur\s+(?:sie|dich)\s+entschieden)|absagen|keine\s+(?:zusage|positive\s+(?:ruckmeldung|nachricht|antwort)|erfreuliche\s+(?:nachricht|ruckmeldung)|passende\s+(?:stelle|position)|stelle\s+anbieten)|kein\s+angebot\s+(?:machen|unterbreiten)|anderweitig\s+(?:besetzt|entschieden)|gegen\s+(?:ihre|deine)\s+bewerbung|andere\w*\s+(?:kandidat|bewerber|mitbewerber))\b',
    r'\b(?:mussen|konnen)\s+(?:wir\s+)?(?:ihnen|dir)\s+leider\s+(?:mitteilen|absagen)\b',
    r'\bleider\s+(?:mussen|konnen)\s+wir\s+(?:ihnen|dir)\s+(?:mitteilen|absagen)\b',
    r'\buns\s+fur\s+(?:andere|einen\s+anderen|eine\s+andere)\s+(?:kandidat|bewerber|mitbewerber)',
    r'\b(?:stelle|position)\s+(?:ist\s+|wurde\s+)?(?:bereits\s+|anderweitig\s+)?besetzt\b',
    r'\b(?:ihre|deine)\s+bewerbung\b[^.!?\n]{0,80}\bnicht\s+(?:weiter\s+|langer\s+|mehr\s+)?(?:berucksichtigen|berucksichtigt|weiterverfolgen|weiter\s+verfolgen)\b',
    r'\b(?:ihr|dein)\s+profil\b[^.!?\n]{0,60}\bleider\s+nicht\b',
    r'\bunfortunately\b.{0,140}\b(?:not\s+(?:moving|going|proceeding|progressing)\s+forward|will\s+not\s+be\s+(?:moving|proceeding|progressing)|unable\s+to\s+(?:move\s+forward|proceed|offer)|not\s+selected|cannot\s+offer|won\'?t\s+be\s+(?:moving|proceeding)|regret\s+to\s+inform|other\s+candidates|another\s+candidate|filled|not\s+a\s+match)\b',
    r'\bdecided\s+(?:to\s+pursue|to\s+move\s+forward\s+with|to\s+proceed\s+with)\s+(?:other\s+candidates|another\s+candidate)\b',
    r'\b(?:will\s+not|won\'?t|cannot|can\'?t|unable\s+to)\s+(?:be\s+)?(?:move|moving|go|going|proceed|proceeding|progress|progressing)\s+forward\s+with\s+your\s+(?:application|candidacy)\b',
    r'\bnot\s+(?:be\s+)?(?:moving|going|proceeding|progressing)\s+forward\s+with\s+your\s+(?:application|candidacy)\b',
    r'\bnot\s+progressing\s+(?:with\s+)?your\s+(?:application|candidacy)\b',
    r'\b(?:have|were)\s+not\s+(?:been\s+)?selected\s+(?:for|to\s+(?:move|proceed|advance))\b',
    r'\bunable\s+to\s+offer\s+you\s+(?:the|a|this)\s+(?:position|role|job)\b',
    r'\bposition\s+has\s+(?:already\s+)?been\s+filled\b',
    r'\bregret\s+to\s+inform\s+you\s+that\b',
    r'\bdecided\s+not\s+to\s+(?:proceed|continue|advance|progress|move\s+forward\s+with)\s+(?:with\s+)?your\b',
    r'\bapplication\s+(?:was\s+)?(?:not\s+successful|unsuccessful)\b',
    r'\blamentablemente\b.{0,140}\b(?:no\s+(?:continuaremos|seguiremos|avanzaremos|podemos\s+continuar|hemos\s+seleccionado)|otros\s+candidatos|cubiert[oa]|descartad[oa])\b',
    r'\bno\s+(?:continuaremos|avanzaremos|seguiremos)\s+con\s+(?:tu|su)\s+(?:candidatura|postulacion|proceso)\b',
    r'\bhemos\s+decidido\s+(?:continuar|avanzar|seguir)\s+con\s+otros\s+candidatos\b',
))
_INTERVIEW_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r'\b(?:mochten|wurden)\s+(?:wir\s+)?(?:sie|dich)\b[^.!?\n]{0,90}\b(?:einladen|kennenlernen)\b',
    r'\bladen\s+(?:wir\s+)?(?:sie|dich)\b[^.!?\n]{0,90}\bein\b',
    r'\beinladung\s+(?:zum|zu\s+einem)\s+(?:personlichen\s+)?(?:vorstellungsgesprach|kennenlerngesprach|erstgesprach|bewerbungsgesprach|gesprach|interview|videointerview|telefoninterview|kennenlernen|videogesprach|telefonat)\b',
    r'\btermin(?:vorschlag|vorschlage)?\s+fur\s+(?:ein|das|unser)\s+(?:erstes\s+)?(?:vorstellungsgesprach|kennenlerngesprach|erstgesprach|gesprach|interview|telefonat|videogesprach)\b',
    r'\b(?:would\s+like|we\'?d\s+like|i\'?d\s+like|pleased|happy|delighted)\s+to\s+invite\s+you\b',
    r'\b(?:invite|inviting)\s+you\s+(?:to|for)\s+(?:an?\s+)?(?:interview|call|conversation|chat|screening|meeting|video\s+call|phone\s+screen)\b',
    r'\b(?:would\s+like|we\'?d\s+like|i\'?d\s+like|pleased|happy|love)\s+to\s+(?:interview\s+you|(?:schedule|set\s+up)\s+(?:an?\s+)?(?:interview|intro(?:ductory)?\s+call|screening\s+call|phone\s+screen|video\s+call|call)|speak\s+with\s+you|meet\s+with\s+you)\b',
    r'\bschedule\s+(?:an?\s+)?(?:interview|intro(?:ductory)?\s+call|screening\s+call|phone\s+screen|technical\s+interview|video\s+call)\b',
    r'\bnos\s+gustaria\s+(?:invitar(?:te|le)|conocer(?:te|le)|agendar\s+(?:una\s+)?entrevista|tener\s+una\s+(?:entrevista|llamada))\b',
    r'\b(?:te|le)\s+invitamos\s+a\s+(?:una\s+)?(?:entrevista|llamada|reunion|videollamada|charla)\b',
    r'\binvitacion\s+a\s+(?:una\s+)?entrevista\b',
))
_CONDITIONAL_RE = re.compile(
    r'\bselected\s+candidates?\b|\bshortlisted\s+candidates?\b|\bausgewahlte\w*\s+(?:kandidat|bewerber)\w*'
    r'|\bcandidatos\s+seleccionados\b|\bif\s+(?:your|you\s+are|you\'re|selected|shortlisted|successful)\b'
    r'|\bshould\s+(?:your|you)\b|\bhow\s+to\s+(?:schedule|book|arrange)\b|\bmay\s+include\b'
    r'|\bsollte(?:n)?\b[^.!?\n]{0,80}\bpassen\b|\bsollten\s+wir\b|\bfalls\b|\bim\s+falle?\b|\bwenn\s+(?:ihr|dein)\s+profil\b'
    r'|\bin\s+the\s+event\b|\bin\s+case\b|\bsi\s+(?:tu|su)\s+perfil\b|\ben\s+caso\s+de\b',
    re.I,
)
_NEGATION_RE = re.compile(
    r"\b(?:unable|not|cannot|can't|won't|don't|doesn't|didn't|wouldn't|never|nicht|kein\w*)\b"
    r'|\bno\s+(?:nos|te|le|les|podemos|podremos|es\s+posible|vamos|queremos)\b',
    re.I,
)
_CLAUSE_SPLIT_RE = re.compile(
    r'[;:]|\b(?:but|however|though|even\s+though|although|aber|jedoch|allerdings|wobei|obwohl|pero|sin\s+embargo|aunque)\b',
    re.I,
)
_QUOTE_CHARS = str.maketrans({'‘': "'", '’': "'", '“': '"', '”': '"', '„': '"',
                              ' ': ' ', ' ': ' '})


def _prose(text: str) -> str:
    paragraphs = re.split(r'\n[ \t]*\n', (text or '').translate(_QUOTE_CHARS).replace('\r', ''))
    return '\n'.join(' '.join(line.strip() for line in p.splitlines() if line.strip()) for p in paragraphs)


def _unguarded(patterns: tuple[re.Pattern[str], ...], text: str, *, negation: bool) -> tuple[bool, bool]:
    guarded = False
    for pattern in patterns:
        for match in pattern.finditer(text):
            start = max((m.end() for m in re.finditer(r'[.!?\n]+', text[:match.start()])), default=0)
            end_match = re.search(r'[.!?\n]', text[match.end():])
            end = match.end() + end_match.start() if end_match else len(text)
            clause_start = max((m.end() for m in _CLAUSE_SPLIT_RE.finditer(text, start, match.start())), default=start)
            after = _CLAUSE_SPLIT_RE.search(text, match.end(), end)
            clause = text[clause_start:after.start() if after else end]
            if _CONDITIONAL_RE.search(clause) or (negation and _NEGATION_RE.search(clause)):
                guarded = True
            else:
                return True, guarded
    return False, guarded


@dataclass(frozen=True)
class Classification:
    kind: str
    clear: bool


def classify(parsed: ParsedEmail) -> Classification:
    if parsed.is_dsn:
        return Classification('bounce', True) if parsed.dsn_permanent else Classification('other', False)
    text = _ascii_fold(_prose(f'{parsed.subject}\n\n{parsed.body}'))
    rejection, rejection_guarded = _unguarded(_REJECTION_PATTERNS, text, negation=False)
    interview, interview_guarded = _unguarded(_INTERVIEW_PATTERNS, text, negation=True)
    if rejection and interview:
        return Classification('other', False)
    if rejection or interview:
        return Classification('rejection' if rejection else 'interview', True)
    if rejection_guarded or interview_guarded or any(p.search(text) for p in _ACK_PATTERNS):
        return Classification('acknowledgement', False)
    return Classification('other', False)
