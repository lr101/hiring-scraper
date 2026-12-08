"""Server-side apply sessions: Codex fills an employer's form in a Radius-owned browser.

One session = one headless Chromium page on a dedicated asyncio thread. The user
watches a JPEG screencast in Radius and can take over with mouse and keyboard.
Codex runs as ``codex exec`` with a single MCP server (``apply_mcp``) that forwards
its tool calls over a private Unix socket to the session. Every action goes through
these tools, so the session can log it and enforce the invariants:

* Radius never submits. ``click`` refuses final-submit controls on a filled form and,
  while Codex drives, non-GET navigations (classic form posts) are aborted unless they
  directly follow a click or key press the guard approved (multi-step forms post between
  steps); the next tool call closes that window again.
* The browser only reaches public hosts (no SSRF into the deployment network).
* Consent, account creation, passwords and CAPTCHAs are left to the user.

Sessions live in memory in the API process (it runs a single uvicorn process) and
end after ``IDLE_SECONDS`` without a viewer. Nothing here touches the database.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urldefrag, urljoin, urlsplit

from hiring_scraper.auto_apply_sheet import canonicalize_host, is_linkedin_url
from hiring_scraper.auto_apply_sheet import registrable_domain as sheet_registrable_domain

LOG = logging.getLogger(__name__)

MAX_SESSIONS = 2
IDLE_SECONDS = 20 * 60
AGENT_SECONDS = 25 * 60
POST_AFTER_CLICK_SECONDS = 10
FIRST_POST_ELIGIBILITY_TIMEOUT_SECONDS = 10.0
TEXT_CHUNK = 6000
VIEWPORT = {'width': 1280, 'height': 860}
MAX_LOG = 400
MAX_FIELDS = 220

_SESSIONS: dict[str, 'ApplySession'] = {}
_REGISTRY_LOCK = threading.Lock()


class SessionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# --- Final-submit guard ------------------------------------------------------------

_SUBMIT_WORDS = re.compile(
    r'\b(submit|send|apply|absenden|abschicken|senden|einreichen|bewerben|übermitteln|uebermitteln|'
    r'finish|complete|abschlie(?:ß|ss)en|fertigstellen|confirm|bestätigen|bestaetigen)\b', re.I)
_STEP_WORDS = re.compile(
    r'\b(next|weiter|continue|fortfahren|nächste[rn]?|naechste[rn]?|back|zurück|zurueck|add|hinzufügen|'
    r'hinzufuegen|upload|hochladen|cookie|cookies|akzeptieren|accept|ablehnen|reject|decline|'
    r'save draft|entwurf|speichern und weiter|save and continue)\b', re.I)


_CONSENT_WORDS = re.compile(
    r'(datenschutz|privacy|consent|einwillig|zustimm|stimme .* zu|agree|terms|agb|nutzungsbedingungen|'
    r'talent ?pool|talentpool|newsletter|marketing|job ?alert|kontaktier)', re.I)
_FORBIDDEN_AUTONOMOUS_CONSENT = re.compile(
    r'(talent ?pool|talentpool|bewerberpool|kandidatenpool|newsletter|marketing|job ?alert|'
    r'werbung|werbe|weitere stellen|ähnliche stellen|aehnliche stellen|andere stellen|'
    r'future opportunit|further opportunit|similar role|other position|stay in touch)', re.I)
_DATA_PROCESSING_CONSENT = re.compile(
    r'(datenschutz|privacy|data processing|datenverarbeitung|dsgvo|gdpr|'
    r'einwillig|processing of .*data|bewerbungsprozess|application process)', re.I)
# Round 5 (2.7): confirmation needs application-specific wording (application, Bewerbung or
# candidatura) together with a success verb; a bare "successfully submitted" is not enough.
_CONFIRMATION_RE = re.compile(
    r'(?:'
    r'\b(?:vielen\s+)?dank\s+f(?:ü|ue)r\s+(?:ihre|deine)\s+bewerbung\b'
    r'|\bbewerbung\s+(?:ist\s+|wurde\s+)?(?:erfolgreich\s+)?(?:eingegangen|erhalten|(?:ü|ue)bermittelt|versendet|gesendet|abgeschickt|eingereicht)\b'
    r'|\bwir\s+haben\s+(?:ihre|deine)\s+bewerbung\s+(?:erfolgreich\s+)?erhalten\b'
    r'|\bthank\s+you\s+for\s+(?:your\s+application|applying)\b'
    r'|\bthanks\s+for\s+(?:your\s+application|applying)\b'
    r'|\bapplication\s+(?:has\s+been\s+|was\s+)?(?:successfully\s+)?(?:received|submitted|sent)\b'
    r'|\bwe\s+have\s+(?:successfully\s+)?received\s+your\s+application\b'
    r'|\bhemos\s+recibido\s+(?:tu|su)\s+candidatura\b'
    r'|\b(?:tu|su)\s+candidatura\s+(?:ha\s+sido\s+)?(?:recibida|enviada|registrada)\b'
    r'|\bgracias\s+por\s+(?:tu|su)\s+candidatura\b'
    r')',
    re.I,
)
_CONFIRMATION_NEGATION_RE = re.compile(
    r"(?:\bunsuccessful\w*|\bnicht\s+erfolgreich\b|\bnot\s+(?:been\s+)?(?:successful|submitted|received|sent)\b|"
    r"\bcould\s+not\b|\bcouldn'?t\b|\bcan\s*not\b|\bcan'?t\b|\bunable\s+to\b|\bkonnte\s+nicht\b|"
    r"\bnicht\s+(?:gesendet|(?:ü|ue)bermittelt|abgeschickt|eingegangen|gespeichert)\b|"
    r"\berrors?\b|\bfehler\w*|\bfailed\b|\bfailure\b|\bfehlgeschlagen\b|\brequired\b|\bpflichtfeld\w*|"
    r"\binvalid\b|\bung(?:ü|ue)ltig\w*|\bno\s+se\s+pudo\b|\btry\s+again\b|\berneut\s+versuchen\b)",
    re.I,
)
# A document or file upload succeeding is not an application confirmation.
_DOCUMENT_ONLY_SUCCESS_RE = re.compile(
    r'(?:'
    r'\b(?:documents?|files?|attachments?|uploads?|cv|resume|r(?:é|e)sum(?:é|e)|lebenslauf|dokument(?:e)?|datei(?:en)?|'
    r'anschreiben|anh(?:ä|ae)nge?|documentos?|archivos?)\b[^.!?\n]{0,40}'
    r'\b(?:successfully\s+)?(?:submitted|uploaded|received|saved|attached|added|hochgeladen|gespeichert|'
    r'(?:ü|ue)bermittelt|eingereicht|subidos?|cargados?|enviados?)\b'
    r'|\b(?:successfully|erfolgreich)\s+(?:uploaded|hochgeladen)\b'
    r'|\bupload\w*\s+(?:complete|erfolgreich|abgeschlossen)\b'
    r')',
    re.I,
)

_MULTI_TENANT_ATS_SUFFIXES = frozenset({
    'myworkdayjobs.com',
    'workday.com',
    'greenhouse.io',
    'lever.co',
    'personio.de',
    'personio.com',
    'softgarden.io',
    'softgarden.de',
    'dvinci-easy.com',
    'smartrecruiters.com',
    'recruitee.com',
    'join.com',
    'workable.com',
    'ashbyhq.com',
})
_SUCCESSFACTORS_HOST_RE = re.compile(r'(?:^|\.)successfactors\.[a-z0-9-]+$', re.I)
_DRY_RUN_ACTION_ATTRIBUTION_SECONDS = 3.0
_MAX_AUTONOMOUS_REDIRECT_HOPS = 10
# Round 6 (2): in autonomous sessions every request goes through the hop-checked fetch path.
# ``route.continue_()`` is never used for http(s): the pinned Playwright does not call the route
# handler again for redirect hops after it (nor after fulfilling a 3xx), so those hops would go
# unchecked. Media and event streams are aborted outright (a form needs neither, and buffering
# them is unbounded). Responses over 10 MB are aborted.
_ABORTED_AUTONOMOUS_RESOURCE_TYPES = frozenset({'media', 'eventsource'})
_MAX_AUTONOMOUS_RESPONSE_BYTES = 10 * 1024 * 1024
_CREDENTIAL_HEADERS = frozenset({'authorization', 'proxy-authorization'})
_SAFE_CROSS_ORIGIN_HOP_HEADERS = frozenset({'accept', 'accept-language', 'user-agent'})
_DEFAULT_PORTS = {'http': 80, 'https': 443, 'ws': 80, 'wss': 443}
_HTTP_SCHEMES = frozenset({'http', 'https'})
_NETWORK_SCHEMES = frozenset({'http', 'https', 'ws', 'wss'})
_LOCAL_SCHEMES = frozenset({'data', 'blob', 'about'})
# Round 13 (F3b): the start URL's redirect chain is at most this many GET requests.
_MAX_START_URL_HOPS = 5


def _url_scheme(url: str | None) -> str:
    """Round 13 (F3a): the parsed, lowercased scheme of ``url`` ('' when it does not parse).

    Every scheme test uses this instead of a case-sensitive ``startswith`` prefix check.
    """
    try:
        return (urlsplit(str(url or '')).scheme or '').lower()
    except ValueError:
        return ''


def _start_chain_key(url: str) -> str | None:
    """Round 13 (F3b): the fragment-free canonical network URL of one start-chain hop.

    Scheme and host are canonicalised and a default port is dropped, so the same resource spelled
    differently is still recognised as already requested. ``None`` when the URL does not parse.
    """
    try:
        parts = urlsplit(urldefrag(str(url or '')).url)
        scheme = (parts.scheme or '').lower()
        host = canonicalize_host(parts.hostname)
        port = parts.port
    except ValueError:
        return None
    if not scheme or not host:
        return None
    netloc = f'[{host}]' if ':' in host else host
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc = f'{netloc}:{port}'
    query = f'?{parts.query}' if parts.query else ''
    return f'{scheme}://{netloc}{parts.path or "/"}{query}'

# Round 14 (F3b): path tokens a client may decode or normalise differently from ``urlsplit``.
_AMBIGUOUS_PATH_TOKEN_RE = re.compile(r'\\|%2f|%5c|%00', re.IGNORECASE)
_PERCENT_DOT_RE = re.compile('%2e', re.IGNORECASE)


# Round 16 (F2): ASCII control characters (C0 and DEL). A start-chain URL or ``Location`` that
# contains one after stripping leading/trailing whitespace is invalid.
_CONTROL_CHAR_RE = re.compile(r'[\x00-\x1f\x7f]')
# WHATWG "ASCII whitespace": the only characters stripped from either end before that check.
_ASCII_WHITESPACE = ' \t\n\f\r'


def _has_control_char(value: str) -> bool:
    """Round 16 (F2): ``True`` when ``value`` (stripped of ASCII whitespace at both ends) contains
    an ASCII control character (``\\x00``-``\\x1f`` or ``\\x7f``)."""
    return bool(_CONTROL_CHAR_RE.search(str(value or '').strip(_ASCII_WHITESPACE)))


def _start_chain_path_ambiguous(url: str) -> bool:
    """Round 14 (F3b) + Round 16 (F3): ``True`` when the path of a start-chain URL is ambiguous.

    A path is ambiguous when any segment is ``.`` or ``..`` after case-insensitive decoding of
    ``%2e``, or when it contains a backslash, ``%2f``, ``%5c`` or ``%00``. Round 16 (F3): a path
    or query containing a non-ASCII character or a literal space is ambiguous too (the client may
    encode it differently); percent-encoded forms stay allowed. The client's own normalisation is
    not replicated: such a URL simply stops the chain. A URL that does not parse counts as
    ambiguous.
    """
    try:
        parts = urlsplit(str(url or ''))
    except ValueError:
        return True
    path = parts.path
    for component in (path, parts.query):
        if ' ' in component or not component.isascii():
            return True
    if _AMBIGUOUS_PATH_TOKEN_RE.search(path):
        return True
    return any(_PERCENT_DOT_RE.sub('.', segment) in {'.', '..'} for segment in path.split('/'))


def _start_chain_redirect_target(base_url: str, headers: dict) -> str | None:
    """Round 14 (F3c): the resolved ``Location`` of a start-chain 3xx, or ``None`` when invalid.

    Invalid: a missing, empty or whitespace-only ``Location``; one that contains an ASCII control
    character after stripping leading/trailing whitespace (Round 16, F2); one
    ``urljoin``/``urlsplit`` rejects; or one without a hostname (or a parsable canonical form)
    after resolution.
    """
    location = headers.get('location')
    if location is None:
        location = headers.get('Location')
    location = str(location if location is not None else '').strip(_ASCII_WHITESPACE)
    if not location or _has_control_char(location):
        return None
    try:
        # Round 15 (F3c): judge the raw Location before joining. ``urljoin`` turns a same-scheme
        # ``http:///apply`` (or a network-path ``///apply``) into a path on the current host.
        raw = urlsplit(location)
        if (raw.scheme or location.startswith('//')) and not raw.hostname:
            return None
        target = urljoin(base_url, location)
        if not urlsplit(target).hostname:
            return None
    except ValueError:
        return None
    if _start_chain_key(target) is None:
        return None
    return target


_LOGIN_PAGE_RE = re.compile(
    r'\b(create\s+(?:an?\s+)?account|register\s+(?:an?\s+)?account|sign\s+up|sign\s+in|log\s+in|'
    r'konto\s+erstellen|benutzerkonto\s+erstellen|registrieren|anmelden|passwort\s+erstellen|'
    r'new\s+user\s+registration|already\s+have\s+an?\s+account|forgot\s+your\s+password)\b', re.I)


_AUTONOMOUS_INIT_SCRIPT = r"""
(bridgeToken) => {
  const noopBeacon = () => false;
  try {
    Object.defineProperty(Navigator.prototype, 'sendBeacon', {
      value: noopBeacon, configurable: false, writable: false,
    });
  } catch {}
  try {
    Object.defineProperty(navigator, 'sendBeacon', {
      value: noopBeacon, configurable: false, writable: false,
    });
  } catch {}
  try {
    if (navigator.serviceWorker) {
      Object.defineProperty(navigator.serviceWorker, 'register', {
        value: () => Promise.reject(new DOMException('Service workers are disabled', 'SecurityError')),
        configurable: false, writable: false,
      });
    }
  } catch {}

  // Round 8 (5) + Round 9 (R8-5a): intercept plain-GET form submissions (submit event in capture phase,
  // form.submit(), requestSubmit()) using native IDL method semantics. Network-boundary enforcement
  // in _route (R8-5b) is the guarantee; this helper only adds an earlier dry-run stop.
  try {
    const nativeSubmit = HTMLFormElement.prototype.submit;
    const nativeRequestSubmit = HTMLFormElement.prototype.requestSubmit;
    const nativeGetAttr = HTMLFormElement.prototype.getAttribute;
    const nativeHasAttr = HTMLFormElement.prototype.hasAttribute;
    const nativeSetAttr = HTMLFormElement.prototype.setAttribute;
    const nativeRemoveAttr = HTMLFormElement.prototype.removeAttribute;
    const elemHasAttr = Element.prototype.hasAttribute;
    const formMethodGetter = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, 'method')?.get;
    const btnFormMethodGetter = Object.getOwnPropertyDescriptor(HTMLButtonElement.prototype, 'formMethod')?.get;
    const inpFormMethodGetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'formMethod')?.get;

    const effectiveMethod = (form, submitter) => {
      try {
        if (submitter && elemHasAttr.call(submitter, 'formmethod')) {
          let sm = '';
          if (btnFormMethodGetter && submitter instanceof HTMLButtonElement) {
            sm = btnFormMethodGetter.call(submitter) || '';
          } else if (inpFormMethodGetter && submitter instanceof HTMLInputElement) {
            sm = inpFormMethodGetter.call(submitter) || '';
          } else if (typeof submitter.formMethod === 'string') {
            sm = submitter.formMethod;
          }
          if (sm) return String(sm).toLowerCase();
        }
      } catch {}
      try {
        const fm = formMethodGetter ? formMethodGetter.call(form) : form.method;
        if (typeof fm === 'string' && fm) return fm.toLowerCase();
      } catch {}
      return 'get';
    };

    const effectiveAction = (form, submitter) => {
      let raw = '';
      try {
        if (submitter && typeof submitter.getAttribute === 'function') {
          raw = submitter.getAttribute('formaction') || '';
        }
      } catch {}
      if (!raw) {
        try {
          raw = nativeGetAttr.call(form, 'action') || '';
        } catch {}
      }
      try {
        return new URL(String(raw || '').trim() || window.location.href, document.baseURI).href;
      } catch {
        return window.location.href;
      }
    };

    const buildGetFormUrl = (form, submitter) => {
      const action = effectiveAction(form, submitter);
      try {
        const url = new URL(action, document.baseURI);
        const params = new URLSearchParams();
        let fd = null;
        try {
          fd = submitter ? new FormData(form, submitter) : new FormData(form);
        } catch {
          try { fd = new FormData(form); } catch {}
        }
        if (fd) {
          for (const [k, v] of fd.entries()) {
            params.append(k, typeof v === 'string' ? v : (v && typeof v.name === 'string' ? v.name : ''));
          }
        }
        url.search = params.toString();
        return { actionUrl: action, fullUrl: url.href };
      } catch {
        return { actionUrl: action, fullUrl: action };
      }
    };

    const performNativeGetSubmit = (form, submitter) => {
      let tempInput = null;
      let hadAction = false;
      let prevAction = null;
      let changedAction = false;
      let hadMethod = false;
      let prevMethod = null;
      try {
        hadMethod = nativeHasAttr.call(form, 'method');
        prevMethod = nativeGetAttr.call(form, 'method');
        nativeSetAttr.call(form, 'method', 'get');
        if (submitter && typeof submitter.getAttribute === 'function') {
          const fa = submitter.getAttribute('formaction');
          if (fa) {
            hadAction = nativeHasAttr.call(form, 'action');
            prevAction = nativeGetAttr.call(form, 'action');
            nativeSetAttr.call(form, 'action', fa);
            changedAction = true;
          }
          const sname = submitter.getAttribute('name');
          if (sname) {
            tempInput = document.createElement('input');
            tempInput.type = 'hidden';
            tempInput.name = sname;
            tempInput.value = submitter.value || '';
            form.appendChild(tempInput);
          }
        }
        nativeSubmit.call(form);
      } finally {
        if (tempInput && tempInput.parentNode) tempInput.parentNode.removeChild(tempInput);
        if (changedAction) {
          if (hadAction && prevAction !== null) nativeSetAttr.call(form, 'action', prevAction);
          else nativeRemoveAttr.call(form, 'action');
        }
        if (hadMethod && prevMethod !== null) nativeSetAttr.call(form, 'method', prevMethod);
        else nativeRemoveAttr.call(form, 'method');
      }
    };

    const handleGetSubmit = (form, submitter) => {
      const { actionUrl, fullUrl } = buildGetFormUrl(form, submitter);
      const notify = window.__radiusGetFormSubmit;
      if (typeof notify !== 'function') return;
      Promise.resolve(notify(bridgeToken, actionUrl, fullUrl))
        .then((allowed) => {
          if (allowed === true) {
            performNativeGetSubmit(form, submitter);
          }
        })
        .catch(() => {});
    };

    window.addEventListener('submit', (event) => {
      if (event.defaultPrevented) return;
      const form = event.target;
      if (!form || form.tagName !== 'FORM') return;
      const submitter = event.submitter || null;
      if (effectiveMethod(form, submitter) !== 'get') return;
      event.preventDefault();
      form.__radiusSubmitHandled = true;
      handleGetSubmit(form, submitter);
    }, true);

    HTMLFormElement.prototype.submit = function() {
      if (effectiveMethod(this, null) === 'get') {
        handleGetSubmit(this, null);
        return;
      }
      return nativeSubmit.apply(this, arguments);
    };

    if (typeof nativeRequestSubmit === 'function') {
      HTMLFormElement.prototype.requestSubmit = function(submitter) {
        if (effectiveMethod(this, submitter || null) === 'get') {
          const noVal = !!this.noValidate || !!(submitter && submitter.formNoValidate);
          if (!noVal && typeof this.reportValidity === 'function' && !this.reportValidity()) {
            return;
          }
          let evt;
          try {
            evt = new SubmitEvent('submit', { bubbles: true, cancelable: true, submitter: submitter || null });
          } catch {
            evt = new Event('submit', { bubbles: true, cancelable: true });
          }
          this.__radiusSubmitHandled = false;
          const notCancelled = this.dispatchEvent(evt);
          if (notCancelled && !evt.defaultPrevented && !this.__radiusSubmitHandled) {
            handleGetSubmit(this, submitter || null);
          }
          return;
        }
        return nativeRequestSubmit.apply(this, arguments);
      };
    }
  } catch {}
}
"""


def is_consent(label: str) -> bool:
    """Checkboxes whose label asks for consent belong to the applicant alone."""
    return bool(_CONSENT_WORDS.search(' '.join(str(label or '').split())))


def autonomous_consent_allowed(label: str, *, required: bool, checked: bool) -> bool:
    """Autonomous sessions may tick only required employer data-processing consent."""
    cleaned = ' '.join(str(label or '').split())
    if not checked or not required:
        return False
    if _FORBIDDEN_AUTONOMOUS_CONSENT.search(cleaned):
        return False
    return bool(_DATA_PROCESSING_CONSENT.search(cleaned))


TOOL_ERROR_MESSAGES = {
    'timeout': 'timeout: the page or element did not respond in time. Call observe and try another way.',
    'tool_error': 'tool_error: the browser action failed. Call observe and try another way.',
}

# Round 7 (6): every ToolRefused returned to the agent uses a fixed code plus fixed English text
# and never includes page-derived labels (such as consent checkbox text).
TOOL_REFUSAL_MESSAGES = {
    'unknown_ref': 'unknown_ref: Unknown element ref. Call observe again to get current refs.',
    'claim_token_lost': 'claim_token_lost: Claim token is no longer current; session stopped.',
    'applicant_takeover': 'applicant_takeover: The applicant has taken over. Stop and call finish.',
    'invalid_key': 'invalid_key: Use a key name such as Enter, Tab, Escape, ArrowDown.',
    'submit_enter_refused': 'submit_enter_refused: Enter here could submit the application. Radius never submits; call finish.',
    'disallowed_url': 'disallowed_url: Only public http(s) URLs can be opened.',
    'navigation_blocked': 'navigation_blocked: Blocked autonomous navigation to a disallowed host.',
    'invalid_tab': 'invalid_tab: Requested tab index is out of range. Call observe to list open tabs.',
    'missing_text': 'missing_text: Give the visible text to click.',
    'document_unavailable': 'document_unavailable: Requested PDF document is not available.',
    'unknown_tool': 'unknown_tool: Unknown tool name.',
    'consent_requires_applicant': (
        'consent_requires_applicant: This is a consent, talent-pool or marketing choice. '
        'Only the applicant decides it; leave it as it is and list it in needs_user.'
    ),
    'forbidden_consent': 'forbidden_consent: Talent-pool, newsletter, marketing and job-alert checkboxes must stay unticked.',
    'optional_consent': (
        'optional_consent: Only required employer data-processing consent may be ticked automatically; '
        'leave optional or non-privacy consents unticked.'
    ),
    'forbidden_consent_checked': (
        'forbidden_consent_checked: Refused to submit because a non-required or forbidden consent checkbox is ticked. '
        'Untick it or call finish.'
    ),
    'submit_not_autonomous': 'submit_not_autonomous: submit_application is only available in autonomous sessions. Radius never submits here.',
    'submit_already_called': 'submit_already_called: submit_application was already called in this session.',
    'submit_host_disallowed': 'submit_host_disallowed: Blocked submit on a disallowed host.',
    'submit_host_mismatch': 'submit_host_mismatch: Submission destination does not match the reserved application host.',
    'login_page': 'login_page: Page or form frame is a login or account-creation page; call finish instead of submitting.',
    'submit_control_ambiguous': (
        'submit_control_ambiguous: Could not unambiguously locate a visible final-submit control in the currently filled form.'
    ),
    'submit_use_tool': (
        'submit_use_tool: Do not use click on the final submit button. '
        'Verify every field is complete, then call submit_application.'
    ),
    'submit_refused': (
        'submit_refused: This control would submit the application. Radius never submits. '
        'Make sure everything is filled, then call finish.'
    ),
    'text_not_found': 'text_not_found: No visible element matched that text. Scroll, observe or try a shorter text.',
    'refused': 'refused: Action refused by Radius.',
}


def tool_refusal_message(code: str) -> str:
    """Return the fixed refusal message for ``code``, never carrying page-derived text."""
    return TOOL_REFUSAL_MESSAGES.get(code, TOOL_REFUSAL_MESSAGES['refused'])


def tool_error_code(error: BaseException) -> str:
    """Round 6 (9): the fixed message the tool bridge returns for an unexpected tool exception."""
    is_timeout = isinstance(error, (TimeoutError, asyncio.TimeoutError)) or type(error).__name__ == 'TimeoutError'
    return TOOL_ERROR_MESSAGES['timeout' if is_timeout else 'tool_error']


_MARK_CONFIRMATION_REGION_JS = r"""
({ref, attr}) => {
  const control = document.querySelector(`[data-radius-submit-ref="${CSS.escape(ref)}"]`);
  if (!control) return 0;
  const form = control.form || control.closest('form') || control;
  let node = form.parentElement;
  let depth = 1;
  while (node && node !== document.body && node !== document.documentElement) {
    node.setAttribute(attr, String(depth));
    node = node.parentElement;
    depth += 1;
  }
  return depth;
}
"""

_CONFIRMATION_REGION_TEXT_JS = r"""
({attr}) => {
  const body = document.body;
  if (!body) return '';
  if (attr) {
    let best = null;
    let bestDepth = Infinity;
    for (const el of document.querySelectorAll(`[${attr}]`)) {
      const depth = Number(el.getAttribute(attr));
      if (el.isConnected && depth < bestDepth) { best = el; bestDepth = depth; }
    }
    if (best) return best.innerText || '';
  }
  return body.innerText || '';
}
"""


def _norm_line(line: str) -> str:
    return ' '.join(str(line or '').split()).casefold()


def confirmation_region(pre_text: str, post_text: str) -> str:
    """Round 5 (2.7): the content that is new after the click in the form's frame.

    That is the element that replaced the form, a message added next to it, or the page that a
    navigation opened. Lines that were already on screen before the click (navigation, footers, the
    form itself) are not part of the region.
    """
    before = {_norm_line(line) for line in str(pre_text or '').splitlines() if line.strip()}
    new_lines = [
        ' '.join(line.split()) for line in str(post_text or '').splitlines()
        if line.strip() and _norm_line(line) not in before
    ]
    return '\n'.join(new_lines)


def region_confirms_application(region: str) -> bool:
    """A region confirms only with application wording and no error, negation or document-only success."""
    text = str(region or '')
    if not text.strip():
        return False
    if _CONFIRMATION_NEGATION_RE.search(text) or _DOCUMENT_ONLY_SUCCESS_RE.search(text):
        return False
    return bool(_CONFIRMATION_RE.search(text))


def has_submission_confirmation(text: str, url: str = '') -> bool:
    """Return True when ``text`` as one region confirms the application (no error, negation or document-only success)."""
    return region_confirms_application(text or '')


def detect_submission_confirmation(
    pre_text: str,
    pre_url: str,
    post_text: str,
    post_url: str,
) -> bool:
    """Require a navigation or DOM change whose new content confirms the application (round 5, 2.7)."""
    norm_pre = ' '.join(str(pre_text or '').split())
    norm_post = ' '.join(str(post_text or '').split())
    navigated = (post_url or '').strip() != (pre_url or '').strip()
    dom_changed = norm_post != norm_pre
    if not navigated and not dom_changed:
        return False
    region = confirmation_region(pre_text, post_text)
    if not region_confirms_application(region):
        return False
    # The confirmation wording itself must be new, not text that was already on screen.
    pre_lower = norm_pre.casefold()
    return any(
        ' '.join(match.group(0).split()).casefold() not in pre_lower
        for match in _CONFIRMATION_RE.finditer(region)
    )


def is_multi_tenant_ats_host(host: str | None) -> bool:
    """Return True for shared/multi-tenant ATS domains where different hosts mean different employers."""
    canon = canonicalize_host(host)
    if not canon:
        return False
    if canon in _MULTI_TENANT_ATS_SUFFIXES or any(canon.endswith('.' + s) for s in _MULTI_TENANT_ATS_SUFFIXES):
        return True
    return bool(_SUCCESSFACTORS_HOST_RE.search(canon))


def registrable_domain(host: str | None) -> str:
    """Registrable domain for same-site submit validation (Public Suffix List, private suffixes included)."""
    return sheet_registrable_domain(host)


def host_allowed_for_submit(candidate_url: str, target_url: str) -> bool:
    """Verify submit destination (frame URL or form action URL) matches the reserved target host.

    Both must be public, non-LinkedIn http(s) URLs. On multi-tenant ATS domains, the canonical host
    must match the reserved host *exactly*; otherwise equal host or same registrable domain is required.
    """
    if not public_url(candidate_url) or is_linkedin_url(candidate_url):
        return False
    if not public_url(target_url) or is_linkedin_url(target_url):
        return False
    candidate_host = canonicalize_host(urlsplit(candidate_url).hostname)
    target_host = canonicalize_host(urlsplit(target_url).hostname)
    if not candidate_host or not target_host:
        return False
    if not _public_host(candidate_host):
        return False
    if is_multi_tenant_ats_host(candidate_host) or is_multi_tenant_ats_host(target_host):
        return candidate_host == target_host
    if candidate_host == target_host:
        return True
    candidate_site = registrable_domain(candidate_host)
    return bool(candidate_site) and candidate_site == registrable_domain(target_host)


def is_login_or_account_page(page_text: str, *, has_password_input: bool = False, url: str = '') -> bool:
    """Return True when the current page appears to be an account-creation or login wall."""
    if has_password_input:
        return True
    path = (urlsplit(url or '').path or '').casefold()
    if re.search(r'/(?:login|signin|sign-in|signup|sign-up|register|create-account|anmelden|registrieren)(?:/|$)', path):
        return True
    text_sample = ' '.join(str(page_text or '').split())[:4000]
    if _LOGIN_PAGE_RE.search(text_sample) and not _CONFIRMATION_RE.search(text_sample):
        # Avoid false positives when a normal form merely has a header "Sign in" link:
        # require account-creation / password phrasing when no password input is present.
        if re.search(
            r'\b(create\s+(?:an?\s+)?account|konto\s+erstellen|benutzerkonto\s+erstellen|'
            r'new\s+user\s+registration|passwort\s+erstellen|please\s+(?:log|sign)\s+in\s+to\s+(?:apply|continue)|'
            r'bitte\s+melde(?:n\s+sie)?\s+(?:sich|dich)\s+an)\b',
            text_sample,
            re.I,
        ):
            return True
    return False


def find_forbidden_checked_consents(checkboxes: list[dict]) -> list[str]:
    """Return labels of checked checkboxes that are non-required or forbidden consents."""
    bad: list[str] = []
    for box in checkboxes or ():
        if not box.get('checked'):
            continue
        label = ' '.join(str(box.get('label') or '').split())
        if _FORBIDDEN_AUTONOMOUS_CONSENT.search(label):
            bad.append(label or 'forbidden consent')
            continue
        if is_consent(label) and not autonomous_consent_allowed(
            label, required=bool(box.get('required')), checked=True,
        ):
            bad.append(label or 'optional consent')
    return bad


def pick_final_submit_candidate(candidates: list[dict]) -> dict | None:
    """Pick the single visible final-submit control in the currently filled form."""
    matches = [
        cand for cand in (candidates or ())
        if cand.get('visible')
        and not cand.get('disabled')
        and cand.get('in_filled_form')
        and is_final_submit(cand)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        explicit_submits = [cand for cand in matches if cand.get('type') == 'submit']
        if len(explicit_submits) == 1:
            return explicit_submits[0]
        return None
    return None


def _is_blocked_dry_run_request(request) -> bool:
    """In autonomous dry_run, abort every non-GET request and every WebSocket upgrade."""
    method = (getattr(request, 'method', None) or 'GET').upper()
    if method != 'GET':
        return True
    resource_type = (getattr(request, 'resource_type', None) or '').casefold()
    if resource_type == 'websocket':
        return True
    if _url_scheme(getattr(request, 'url', None)) in {'ws', 'wss'}:
        return True
    headers = getattr(request, 'headers', None) or {}
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).casefold() == 'upgrade' and str(value).casefold() == 'websocket':
                return True
    return False


def _origin(url: str | None) -> tuple[str, str, int | None]:
    try:
        parts = urlsplit(str(url or ''))
        scheme = (parts.scheme or '').casefold()
        port = parts.port or _DEFAULT_PORTS.get(scheme)
        return scheme, canonicalize_host(parts.hostname), port
    except ValueError:
        return '', '', None


def same_origin(url_a: str | None, url_b: str | None) -> bool:
    """Scheme, canonical host and port are equal (default ports filled in)."""
    a, b = _origin(url_a), _origin(url_b)
    return bool(a[0] and a[1]) and a == b


def post_destination_allowed(url: str | None, reserved_url: str | None) -> bool:
    """Round 5 (2.1): a live non-GET request (or one with a body) may only go to the reserved destination:
    the exact reserved host, or its registrable domain when it is not a multi-tenant ATS."""
    return host_allowed_for_submit(str(url or ''), str(reserved_url or ''))


def check_autonomous_egress_url(url: str | None) -> str | None:
    """Return 'linkedin' or 'private_host' if ``url`` is forbidden for autonomous sessions."""
    if not isinstance(url, str) or not url.strip():
        return None
    cleaned = url.strip()
    if is_linkedin_url(cleaned):
        return 'linkedin'
    if _url_scheme(cleaned) in _NETWORK_SCHEMES:
        try:
            host = canonicalize_host(urlsplit(cleaned).hostname)
        except ValueError:
            return 'private_host'
        if not host or not _public_host(host):
            return 'private_host'
    return None


def _diagnostic_host(url_or_host: str | None) -> str:
    """Extract canonical hostname only (never URL path or query) for guard/egress diagnostics."""
    if not isinstance(url_or_host, str) or not url_or_host.strip():
        return ''
    raw = url_or_host.strip()
    if '://' in raw:
        try:
            return canonicalize_host(urlsplit(raw).hostname)
        except ValueError:
            return ''
    return canonicalize_host(raw.split('/', 1)[0].split('?', 1)[0].split('#', 1)[0])


def is_final_submit(control: dict) -> bool:
    """Decide whether clicking ``control`` could send the application.

    ``control`` holds the element's visible ``text``, ``type`` and the number of
    applicant-filled fields in its form (``filled``). An "Apply" button on a posting
    page opens the form and is allowed; the same word on a filled form submits it.
    """
    text = ' '.join(str(control.get('text') or '').split())[:200]
    if control.get('filled', 0) < 2:
        return False
    if _STEP_WORDS.search(text) and not re.search(r'\b(absenden|abschicken|submit|send application)\b', text, re.I):
        return False
    if _SUBMIT_WORDS.search(text):
        return True
    # A nameless submit control on a filled form is treated as the final submit.
    return control.get('type') == 'submit' and not text


# --- Network guard -----------------------------------------------------------------

_HOST_CACHE: dict[str, bool] = {}


def _public_host(host: str) -> bool:
    # Development and tests only: lets the browser reach fixture servers on localhost.
    if os.environ.get('RADIUS_APPLY_ALLOW_PRIVATE') == '1':
        return True
    canon = canonicalize_host(host)
    if not canon:
        return False
    if canon in _HOST_CACHE:
        return _HOST_CACHE[canon]
    try:
        try:
            addresses = [ipaddress.ip_address(canon)]
        except ValueError:
            addresses = [ipaddress.ip_address(info[4][0].split('%', 1)[0])
                         for info in socket.getaddrinfo(canon, None, type=socket.SOCK_STREAM)]
        allowed = bool(addresses) and all(address.is_global for address in addresses)
    except (OSError, ValueError):
        allowed = False
    if len(_HOST_CACHE) > 2000:
        _HOST_CACHE.clear()
    _HOST_CACHE[canon] = allowed
    return allowed


def public_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in {'http', 'https'} and bool(parts.hostname) and not parts.username and not parts.password


# --- Page inspection -----------------------------------------------------------------

# Tags interactive elements with stable ``data-radius-ref`` ids and describes them.
_OBSERVE_JS = r"""
([prefix, maxFields]) => {
  const clean = (t, n = 160) => (t || '').replace(/\s+/g, ' ').trim().slice(0, n);
  window.__radiusRefs = window.__radiusRefs || 0;
  const sel = 'input,textarea,select,button,a,summary,[onclick],[role=button],[role=link],[role=menuitem],' +
    '[role=checkbox],[role=radio],[role=combobox],[role=option],[role=switch],[role=tab],' +
    '[contenteditable=""],[contenteditable=true]';
  const shown = (el) => {
    if (el.closest('[hidden],[aria-hidden="true"]')) return false;
    const s = getComputedStyle(el);
    if (s.visibility === 'hidden' || s.display === 'none') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const labelVisible = (el) => [...(el.labels || [])].some(shown);
  const textOf = (id) => clean(document.getElementById(id)?.innerText || '');
  const labelFor = (el) => {
    const parts = [];
    const own = (node) => {
      // A wrapping <label> also contains the control (and a select's options); drop them.
      const copy = node.cloneNode(true);
      copy.querySelectorAll('select,option,textarea,input').forEach((child) => child.remove());
      return copy.textContent;
    };
    if (el.labels && el.labels.length) parts.push([...el.labels].map(own).join(' '));
    const by = el.getAttribute('aria-labelledby');
    if (by) parts.push(by.split(/\s+/).map(textOf).join(' '));
    if (el.getAttribute('aria-label')) parts.push(el.getAttribute('aria-label'));
    if (!clean(parts.join(' ')) && el.placeholder) parts.push(el.placeholder);
    if (!clean(parts.join(' ')) && el.title) parts.push(el.title);
    if (!clean(parts.join(' ')) && /^(input|select|textarea)$/i.test(el.tagName)) {
      for (let p = el.parentElement, i = 0; p && i < 4; p = p.parentElement, i++) {
        const t = clean(p.innerText, 220);
        if (t) { parts.push(t); break; }
      }
    }
    return clean(parts.join(' '));
  };
  const groupFor = (el) => {
    const set = el.closest('fieldset');
    if (set && set.querySelector('legend')) return clean(set.querySelector('legend').innerText);
    const group = el.closest('[role=radiogroup],[role=group]');
    if (group) return clean(group.getAttribute('aria-label') || (group.getAttribute('aria-labelledby') || '')
      .split(/\s+/).map(textOf).join(' '));
    return '';
  };
  const filledIn = (scope) => [...scope.querySelectorAll('input,textarea,select')].filter((f) =>
    !/^(hidden|submit|button|search|checkbox|radio|file)$/i.test(f.type || '') && f.value && f.value.trim()).length;
  const fields = [], buttons = [], links = [];
  for (const el of document.querySelectorAll(sel)) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') continue;
    const choice = tag === 'input' && (type === 'checkbox' || type === 'radio');
    const file = tag === 'input' && type === 'file';
    if (!(shown(el) || file || (choice && (labelVisible(el) || shown(el.parentElement))))) continue;
    if (!el.dataset.radiusRef) el.dataset.radiusRef = prefix + (++window.__radiusRefs);
    const ref = el.dataset.radiusRef;
    const role = el.getAttribute('role') || '';
    const href = tag === 'a' ? (el.getAttribute('href') || '').trim() : '';
    const scriptLink = tag === 'a' && (!href || href === '#' || /^javascript:/i.test(href));
    const isButton = tag === 'button' || role === 'button' || role === 'tab' || role === 'menuitem' ||
      (tag === 'input' && /^(submit|button|reset|image)$/.test(type)) || scriptLink ||
      role === 'link' ||
      (!/^(input|select|textarea|a)$/.test(tag) && (tag === 'summary' || el.hasAttribute('onclick')));
    if (tag === 'a' && !role && !scriptLink) {
      const text = clean(el.innerText || el.getAttribute('aria-label') || el.title || '', 80);
      if (text || /bewerb|apply|career|karriere|job/i.test(href))
        links.push({ref, text, href: clean(el.href || href, 200)});
      continue;
    }
    if (isButton) {
      const scope = el.form || el.closest('form') || document;
      buttons.push({ref, text: clean(el.innerText || el.value || el.getAttribute('aria-label') || el.title, 80),
                    type: tag === 'button' ? (type || (el.form ? 'submit' : 'button')) : type,
                    disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
                    filled: filledIn(scope)});
      continue;
    }
    const item = {ref, kind: role || (tag === 'input' ? (type || 'text') : tag), label: labelFor(el)};
    const group = groupFor(el); if (group && group !== item.label) item.group = group;
    if (file || item.label.length < 3 || /^(datei|file|upload|hochladen|ausw|choose|browse|select)/i.test(item.label)) {
      // Upload widgets often label the button only; the question sits on the container.
      for (let p = el.parentElement, i = 0; p && i < 4; p = p.parentElement, i++) {
        const t = clean(p.innerText, 160);
        if (t && t !== item.label) { item.context = t; break; }
      }
    }
    if (el.name) item.name = clean(el.name, 80);
    if (el.required || el.getAttribute('aria-required') === 'true') item.required = true;
    if (el.disabled || el.readOnly) item.disabled = true;
    if (choice || role === 'checkbox' || role === 'radio' || role === 'switch') {
      item.checked = choice ? el.checked : el.getAttribute('aria-checked') === 'true';
      if (choice && el.value && el.value !== 'on') item.value = clean(el.value, 80);
    } else if (tag === 'select') {
      item.options = [...el.options].slice(0, 80).map((o) => clean(o.label || o.text, 80));
      item.value = clean(el.selectedOptions[0]?.label || '', 80);
      if (el.multiple) item.multiple = true;
    } else if (file) {
      item.accept = el.accept || '';
      item.files = [...(el.files || [])].map((f) => f.name);
    } else if (type === 'password') {
      item.value = el.value ? '(set)' : '';
    } else if (el.isContentEditable) {
      item.value = clean(el.innerText, 300);
    } else {
      item.value = clean(el.value, 300);
      if (el.maxLength > 0) item.max_length = el.maxLength;
      if (role === 'combobox' || el.getAttribute('aria-autocomplete')) item.autocomplete = true;
    }
    const message = el.validationMessage || (el.getAttribute('aria-invalid') === 'true' ? 'invalid' : '');
    if (message && (item.value || item.checked || el.dataset.radiusTouched)) item.error = clean(message, 120);
    if (fields.length < maxFields) fields.push(item);
  }
  // Application entry points first, so a long navigation menu never hides them.
  const key = /bewerb|apply|application|karriere|career|stelle|job|position|kontakt|contact|mailto:/i;
  const rank = (item) => key.test((item.text || '') + ' ' + (item.href || '')) ? 0 : 1;
  links.sort((a, b) => rank(a) - rank(b));
  buttons.sort((a, b) => rank(a) - rank(b));
  return {fields, buttons: buttons.slice(0, 150), links: links.slice(0, 150)};
}
"""

_CLICK_INFO_JS = r"""
(el) => {
  el = el.closest('button,a,summary,[role=button],[role=link],[role=menuitem],input,[onclick]') || el;
  const form = el.form || el.closest('form');
  const scope = form || document;
  const filled = [...scope.querySelectorAll('input,textarea,select')].filter((f) =>
    !/^(hidden|submit|button|search|checkbox|radio|file)$/i.test(f.type || '') && f.value && f.value.trim()).length;
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  const rawAction = el.getAttribute('formaction') || (form ? HTMLFormElement.prototype.getAttribute.call(form, 'action') : null);
  let formAction = window.location.href;
  if (rawAction && rawAction.trim()) {
    try { formAction = new URL(rawAction.trim(), document.baseURI).href; } catch { formAction = ''; }
  }
  return {text: (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').trim(),
          type: tag === 'button' ? (type || (el.form ? 'submit' : 'button')) : type,
          filled,
          frame_url: window.location.href,
          form_action: formAction};
}
"""

_INSPECT_AUTONOMOUS_SUBMIT_JS = r"""
(prefix) => {
  const clean = (t, n = 200) => (t || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const shown = (el) => {
    if (!el || el.closest('[hidden],[aria-hidden="true"]')) return false;
    const s = getComputedStyle(el);
    if (s.visibility === 'hidden' || s.display === 'none') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const filledIn = (scope) => [...scope.querySelectorAll('input,textarea,select,[contenteditable=""],[contenteditable="true"]')].filter((f) => {
    const t = (f.getAttribute('type') || '').toLowerCase();
    if (/^(hidden|submit|button|search|checkbox|radio|file)$/i.test(t)) return false;
    const val = f.isContentEditable ? f.innerText : f.value;
    return !!(val && String(val).trim());
  }).length;
  const hasPassword = [...document.querySelectorAll('input[type="password"]')].some(shown);
  const checkedConsents = [];
  for (const el of document.querySelectorAll('input[type="checkbox"],[role="checkbox"],[role="switch"]')) {
    const isNative = el.tagName.toLowerCase() === 'input';
    const checked = isNative ? !!el.checked : el.getAttribute('aria-checked') === 'true';
    if (!checked) continue;
    const label = clean(
      [...(el.labels || [])].map((l) => l.textContent).join(' ') + ' ' +
      (el.getAttribute('aria-label') || '') + ' ' +
      (el.closest('label')?.textContent || '') + ' ' +
      (el.innerText || ''),
      300,
    );
    const required = !!(
      el.required ||
      el.getAttribute('aria-required') === 'true' ||
      el.closest('[aria-required="true"]') ||
      /\*/.test(el.closest('label,div,li,p')?.textContent || '') ||
      /\*/.test(label)
    );
    checkedConsents.push({label, required, checked: true});
  }
  let seq = 0;
  const candidates = [];
  const controls = document.querySelectorAll('button,input[type="submit"],input[type="button"],input[type="image"],[role="button"]');
  for (const el of controls) {
    const visible = shown(el);
    if (!visible) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const form = el.form || el.closest('form');
    const scope = form || document;
    const filled = filledIn(scope);
    const inFilledForm = filled >= 2;
    const rawAction = el.getAttribute('formaction') || (form ? HTMLFormElement.prototype.getAttribute.call(form, 'action') : null);
    let formAction = window.location.href;
    if (rawAction && rawAction.trim()) {
      try { formAction = new URL(rawAction.trim(), document.baseURI).href; } catch { formAction = ''; }
    }
    const ref = prefix + 's' + (++seq);
    el.dataset.radiusSubmitRef = ref;
    candidates.push({
      ref,
      text: clean(el.innerText || el.value || el.getAttribute('aria-label') || el.title || '', 160),
      type: tag === 'button' ? (type || (el.form ? 'submit' : 'button')) : type,
      filled,
      in_filled_form: inFilledForm,
      visible: true,
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      frame_url: window.location.href,
      form_action: formAction,
    });
  }
  return {has_password_input: hasPassword, checked_consents: checkedConsents, candidates};
}
"""


def _extract_set_cookie_headers(resp) -> dict[str, str]:
    """Extract Set-Cookie headers from a Playwright APIResponse (preserving multiple cookies)."""
    cookies: list[str] = []
    headers_array = getattr(resp, 'headers_array', None)
    if isinstance(headers_array, list):
        for item in headers_array:
            if isinstance(item, dict) and str(item.get('name') or '').lower() == 'set-cookie':
                val = str(item.get('value') or '')
                if val:
                    cookies.append(val)
    else:
        headers = getattr(resp, 'headers', None) or {}
        if isinstance(headers, dict):
            for key, value in headers.items():
                if str(key).lower() == 'set-cookie' and value:
                    cookies.append(str(value))
    if not cookies:
        return {}
    return {'set-cookie': '\n'.join(cookies)}


async def _dispose_response(resp) -> None:
    dispose = getattr(resp, 'dispose', None) if resp is not None else None
    if callable(dispose):
        try:
            await dispose()
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


class ApplySession:
    def __init__(self, *, profile_id: int, job_id: int, url: str, title: str, context: dict,
                 files: dict[str, tuple[str, bytes]], autostart: bool = True,
                 autonomous: bool = False, autonomous_mode: str = 'dry_run',
                 authorised: bool = False, check_claim=None, on_before_submit=None):
        self.id = secrets.token_urlsafe(18)
        self.profile_id, self.job_id, self.start_url, self.job_title = profile_id, job_id, url, title
        self.context, self.files, self.autostart = context, files, autostart
        self.autonomous = bool(autonomous)
        self.autonomous_mode = autonomous_mode if autonomous_mode in {'dry_run', 'live'} else 'dry_run'
        # A2 + Round 8 (6): Every autonomous session starts with posting held (no_post), even
        # when live + authorised. The first non-GET request (or GET-form submission) pauses in the
        # route handler to run the eligibility re-check before unlocking post_allowed.
        self._authorised = bool(self.autonomous and self.autonomous_mode == 'live' and authorised)
        self._post_mode = 'no_post'
        self._post_gate_failed = False
        self.first_request_rejected = False
        self.submission_consumed = False
        self._post_gate_lock: asyncio.Lock | None = None
        self._post_gate_lock_loop: asyncio.AbstractEventLoop | None = None
        self._first_post_check_timeout = FIRST_POST_ELIGIBILITY_TIMEOUT_SECONDS
        self._bridge_token = secrets.token_hex(16)
        self._pending_get_form_urls: list[tuple[str, tuple[str, str, int, str], float]] = []
        self._dry_run_get_form_blocked = False
        self._get_form_submissions = 0
        # Round 12 (F3): the initial load is identified by request identity. ``_initial_request``
        # is the first main-frame document request (recorded synchronously in ``_route``); a later
        # request belongs to the initial load only if its ``redirected_from`` chain reaches that
        # exact object. The exemption closes for good when the initial ``page.goto()`` returns or
        # raises (``_initial_load_closed``).
        self._initial_request = None
        self._initial_load_closed = False
        # The start URL's redirect chain is resolved before ``goto`` (see ``_resolve_start_url``);
        # the final response is served to the recorded initial request without a second fetch.
        # Round 13 (F3c): it is the only way the initial request is ever answered.
        self._prefetched_initial_response = None
        # Round 12 (F2b): set synchronously by a stop path whose reason needs an await to settle.
        self._stop_pending = False
        self._check_claim = check_claim
        self._claim_lost = False
        self._on_before_submit = on_before_submit
        self.autonomous_outcome: str | None = None
        self.autonomous_reason: str | None = None
        self._submit_called = False
        self._submit_committed = bool(self._authorised)
        self.non_get_requests = 0
        # Round 5 (2.4): WebSockets are blocked in every autonomous session, so none ever leaves.
        self.websocket_attempts = 0
        self.websockets_left = 0
        self._live_blocked_other = 0
        self._step_number = 1
        self._dry_run_step_blocked_post = False
        self._dry_run_blocked_other = 0
        self._last_action_at = 0.0
        self._last_action_hosts: set[str] = set()
        self._egress_blocked = False
        self._browser_started = False
        self._browser_error: str | None = None
        self.state = 'starting'
        self.message = 'Opening the application page.'
        self.summary = ''
        self.needs_user: list[str] = []
        self.page_url = url
        self.page_title = ''
        self.created = self.touched = time.monotonic()
        self.viewers = 0
        self._log: list[dict] = []
        self._seq = 0
        self._lock = threading.Lock()
        self.frame: bytes | None = None
        self.frame_seq = 0
        self.frame_size = (VIEWPORT['width'], VIEWPORT['height'])
        self.loop: asyncio.AbstractEventLoop | None = None
        self._closing = threading.Event()
        self._agent_process: subprocess.Popen | None = None
        self._agent_thread: threading.Thread | None = None
        self._agent_active = False
        self._refs: dict[str, object] = {}
        self._post_allowed_until = 0.0
        self._folder = Path(tempfile.mkdtemp(prefix='radius-apply-', dir='/tmp' if os.path.isdir('/tmp') else None))
        self._folder.chmod(0o700)
        self.socket_path = str(self._folder / 'tools.sock')
        self._thread = threading.Thread(target=self._run, name=f'apply-{self.id[:6]}', daemon=True)

    def authorize_live_posting(self) -> None:
        """Switch an autonomous live session from no_post to post_allowed."""
        if self.autonomous and self.autonomous_mode == 'live':
            self._authorised = True
            self._post_mode = 'post_allowed'
            self._submit_committed = True

    def _in_no_post_mode(self) -> bool:
        return self.autonomous and (self.autonomous_mode != 'live' or self._post_mode != 'post_allowed')

    def _can_live_post(self) -> bool:
        return self.autonomous and self.autonomous_mode == 'live' and self._authorised

    def _is_terminal_or_closing(self) -> bool:
        """Round 11 (R9-F2b): True once the session is terminal or closing."""
        return bool(
            self._closing.is_set()
            or self._stop_pending
            or self._egress_blocked
            or self._post_gate_failed
            or self._claim_lost
            or self.autonomous_outcome is not None
            or getattr(self, '_finished', False)
        )

    def _record_initial_request(self, request, is_main_doc: bool) -> None:
        """Round 12 (F3): remember the first main-frame document request (synchronous, no await)."""
        if is_main_doc and self._initial_request is None and not self._initial_load_closed:
            self._initial_request = request

    def _is_initial_load_request(self, request) -> bool:
        """Round 12 (F3): True only while the initial ``goto`` is pending and ``request`` is the
        recorded initial request or its ``redirected_from`` chain reaches that exact object."""
        initial = self._initial_request
        if initial is None or self._initial_load_closed:
            return False
        current = request
        hops = 0
        while current is not None and hops <= _MAX_AUTONOMOUS_REDIRECT_HOPS:
            if current is initial:
                return True
            current = getattr(current, 'redirected_from', None)
            hops += 1
        return False

    async def _close_initial_load(self) -> None:
        """Round 12 (F3): close the initial-load exemption permanently (synchronously, first), then
        dispose of an unused prefetched start response."""
        self._initial_load_closed = True
        resp, self._prefetched_initial_response = self._prefetched_initial_response, None
        await _dispose_response(resp)

    @staticmethod
    def _url_origin_path(url: str) -> tuple[str, str, int, str]:
        parsed = urlsplit(str(url or ''))
        scheme = (parsed.scheme or '').lower()
        host = canonicalize_host(parsed.hostname)
        port = parsed.port if parsed.port is not None else _DEFAULT_PORTS.get(scheme, 0)
        return (scheme, host, port, parsed.path or '/')

    def _consume_pending_get_form_url(self, url: str) -> bool:
        now = time.monotonic()
        self._pending_get_form_urls = [entry for entry in self._pending_get_form_urls if entry[2] >= now]
        raw_url = str(url or '')
        target_origin_path = self._url_origin_path(raw_url)
        for index, (full_url, origin_path, _expires) in enumerate(self._pending_get_form_urls):
            if raw_url == full_url or target_origin_path == origin_path:
                self._pending_get_form_urls.pop(index)
                return True
        return False

    async def _run_eligibility_recheck(self, *, timeout: float | None = None) -> bool:
        """Run ``self._on_before_submit`` on a worker thread with a bounded timeout; fail closed."""
        if self._on_before_submit is None:
            return True
        limit = self._first_post_check_timeout if timeout is None else timeout
        loop = asyncio.get_running_loop()
        try:
            still_eligible = await asyncio.wait_for(
                loop.run_in_executor(None, self._on_before_submit),
                timeout=limit,
            )
        except Exception:  # noqa: BLE001 - timeout or DB error: fail closed
            return False
        return still_eligible is True

    async def _acquire_live_submission_slot(self, url: str = '', *, is_get_submit: bool = False) -> bool:
        """Round 8 (6) + Round 10 (R9-F2) + Round 11 (R9-F2b, R9-F2c): enforce one possibly-submitting
        request per live session.

        The route hold is always armed: the first possibly-submitting request ALWAYS pauses behind
        the eligibility hold (even when the pre-click check already passed) and re-checks stop flags
        after the await before consuming ``submission_consumed``. Any later possibly-submitting
        request is aborted and ends the session (``uncertain``).
        """
        if not self._can_live_post() or self._is_terminal_or_closing():
            return False
        loop = asyncio.get_running_loop()
        if self._post_gate_lock is None or self._post_gate_lock_loop is not loop:
            self._post_gate_lock = asyncio.Lock()
            self._post_gate_lock_loop = loop
        async with self._post_gate_lock:
            if self._is_terminal_or_closing():
                return False
            if self.submission_consumed:
                self._stop_session('submission_already_consumed', url)
                return False
            passed = await self._run_eligibility_recheck(timeout=self._first_post_check_timeout)
            # Round 11 (R9-F2b): re-check stop flags after the await before consuming the slot.
            if self._is_terminal_or_closing():
                return False
            if not passed:
                self._post_gate_failed = True
                self.first_request_rejected = True
                self._stop_session('eligibility_changed')
                return False
            self._post_mode = 'post_allowed'
            self.submission_consumed = True
            self.non_get_requests += 1
            if is_get_submit:
                self._get_form_submissions += 1
            return True

    @staticmethod
    def _classify_autonomous_request(
        *,
        method: str,
        has_body: bool,
        is_main_doc: bool,
        is_initial_nav: bool,
        is_get_form: bool = False,
        is_late_fetch: bool = False,
    ) -> tuple[bool, bool]:
        """Round 11 (R9-F1, R9-F2a) + Round 16 (F1): single classifier for direct requests and
        redirect hops.

        Returns ``(possibly_submitting, is_get_nav_submit)``.
        * Any non-GET request or request with a body is possibly submitting.
        * Any GET-form submission is possibly submitting.
        * After the initial load, every main-frame document navigation (with or without a query
          string, including reloads, history navigations and redirect hops) is possibly submitting.
        * Round 16 (F1): after the initial-load exemption closed, every ``fetch``/``xhr`` request
          (``is_late_fetch``, see ``_is_late_fetch``) is possibly submitting, whatever its method
          and host. A GET one counts as a GET submission (``is_get_nav_submit``).
        """
        is_non_get = (method != 'GET') or has_body
        is_later_main_nav = (not is_non_get) and is_main_doc and not is_initial_nav
        is_get_fetch = (not is_non_get) and is_late_fetch
        possibly_submitting = is_non_get or is_get_form or is_later_main_nav or is_late_fetch
        is_get_nav_submit = is_get_form or is_later_main_nav or is_get_fetch
        return possibly_submitting, is_get_nav_submit

    def _is_late_fetch(self, resource_type: str) -> bool:
        """Round 16 (F1): ``True`` for a ``fetch``/``xhr`` request once the initial load closed."""
        return self._initial_load_closed and (resource_type or '').casefold() in {'fetch', 'xhr'}

    async def _gate_autonomous_possibly_submitting(
        self,
        route,
        *,
        url: str,
        is_get_nav_submit: bool,
        is_get_form: bool = False,
        is_get_fetch: bool = False,
        request=None,
    ) -> bool:
        """Round 11 (R9-F1, R9-F2a/b/c) + Round 16 (F1): unified dry-run and live gate for direct
        requests and hops. A GET ``fetch``/XHR after the initial load (``is_get_fetch``) ends a dry
        run like a GET navigation; in live it takes the same off-destination stop, eligibility
        hold and single submission allowance as any possible submission."""
        if self._is_terminal_or_closing():
            await route.abort('blockedbyclient')
            return False
        if not self._can_live_post():
            # Round 12 (F2b): the session is terminal before the first await on every stop path.
            if is_get_fetch:
                self._dry_run_get_form_blocked = True
                self._log_guard('dry_run_get_fetch_blocked', url)
                self._mark_dry_run_done('would submit (GET fetch/XHR)')
                await route.abort('blockedbyclient')
                await self._end_dry_run_get_form(reason='would submit (GET fetch/XHR)')
                return False
            if is_get_form:
                self._dry_run_get_form_blocked = True
                self._log_guard('dry_run_get_form_blocked', url)
                self._mark_dry_run_done('would submit (GET form)')
                await route.abort('blockedbyclient')
                await self._end_dry_run_get_form(reason='would submit (GET form)')
                return False
            if is_get_nav_submit:
                self._dry_run_get_form_blocked = True
                self._log_guard('dry_run_get_nav_blocked', url)
                self._mark_dry_run_done('would submit (GET navigation)')
                await route.abort('blockedbyclient')
                await self._end_dry_run_get_form(reason='would submit (GET navigation)')
                return False
            if request is None or self._is_attributable_dry_run_post(request):
                self._dry_run_step_blocked_post = True
                self._log_guard('dry_run_step_blocked_post', url)
            else:
                self._dry_run_blocked_other += 1
                self._log_guard('dry_run_blocked_other', url)
            await route.abort('blockedbyclient')
            return False
        if not post_destination_allowed(url, self.start_url):
            self._live_blocked_other += 1
            self._stop_session('off_destination_submit', url)
            await route.abort('blockedbyclient')
            return False
        if self.submission_consumed:
            self._stop_session('submission_already_consumed', url)
            await route.abort('blockedbyclient')
            return False
        if (request is not None and self._agent_active and request.is_navigation_request()
                and time.monotonic() > self._post_allowed_until):
            self._log_guard('scripted_submit_blocked', url)
            await route.abort('blockedbyclient')
            return False
        if not await self._acquire_live_submission_slot(url, is_get_submit=is_get_nav_submit):
            await route.abort('blockedbyclient')
            return False
        if self._is_terminal_or_closing():
            await route.abort('blockedbyclient')
            return False
        return True

    def _mark_dry_run_done(self, reason: str) -> bool:
        """Round 12 (F2b): make a dry run terminal synchronously. False if it already ended."""
        if self.autonomous_outcome is not None:
            return False
        self._finished = True
        self.autonomous_outcome = 'dry_run_done'
        self.autonomous_reason = reason
        self.summary = reason
        self.log('agent', f'Dry run: {reason}.')
        return True

    async def _end_dry_run_get_form(self, reason: str = 'would submit (GET form)') -> dict:
        self._mark_dry_run_done(reason)
        await self._capture_screenshot()
        self._agent_active = False
        return {'mode': 'dry_run', 'dry_run_done': True, 'reason': reason}

    def _is_main_frame_document_navigation(self, request) -> bool:
        """Round 9 (R8-5b): True when ``request`` is a main-frame document navigation."""
        if not request.is_navigation_request():
            return False
        rtype = (getattr(request, 'resource_type', None) or '').casefold()
        if rtype != 'document':
            return False
        try:
            frame = getattr(request, 'frame', None)
        except Exception:  # noqa: BLE001
            frame = None
        if frame is None:
            return True
        if getattr(frame, 'parent_frame', None) is not None:
            return False
        page = getattr(self, 'page', None)
        if page is not None:
            main = getattr(page, 'main_frame', None)
            if main is not None and getattr(frame, 'page', None) is page:
                return frame == main
        return True

    async def _on_get_form_submit(self, _source, token: str = '', action_url: str = '', full_url: str = '') -> bool:
        """Round 8 (5): bridge called by the autonomous init script when a GET form attempts to submit."""
        if not self.autonomous or not isinstance(token, str) or not secrets.compare_digest(token, self._bridge_token):
            return False
        dest = str(full_url or action_url or '')
        if not self._can_live_post():
            self._dry_run_get_form_blocked = True
            self._log_guard('dry_run_get_form_blocked', dest)
            await self._end_dry_run_get_form()
            return False
        if self._is_terminal_or_closing():
            return False
        now = time.monotonic()
        self._pending_get_form_urls = [entry for entry in self._pending_get_form_urls if entry[2] >= now]
        self._pending_get_form_urls.append((dest, self._url_origin_path(action_url or dest), now + 15.0))
        return True

    def _log_guard(self, reason: str, url_or_host: str = '') -> None:
        """C4: Guard/egress diagnostics store canonical hostname and fixed reason code only."""
        host = _diagnostic_host(url_or_host)
        text = f'{reason}: {host}' if host else reason
        self.log('guard', text)

    # --- public, thread-safe --------------------------------------------------------

    def log(self, kind: str, text: str):
        with self._lock:
            self._seq += 1
            self._log.append({'seq': self._seq, 'kind': kind, 'text': text[:600], 'at': time.time()})
            del self._log[:-MAX_LOG]

    def snapshot(self, after: int = 0) -> dict:
        with self._lock:
            entries = [entry for entry in self._log if entry['seq'] > after]
        return {'id': self.id, 'profile_id': self.profile_id, 'job_id': self.job_id, 'state': self.state,
                'message': self.message, 'summary': self.summary, 'needs_user': self.needs_user,
                'page_url': self.page_url, 'page_title': self.page_title, 'job_title': self.job_title,
                'agent_running': self._agent_active, 'documents': sorted(self.files),
                'viewport': {'width': self.frame_size[0], 'height': self.frame_size[1]}, 'log': entries}

    def start(self):
        self._thread.start()

    def close(self):
        if self._closing.is_set():
            return
        self._closing.set()
        self.stop_agent('Session closed.')
        self.state = 'closed'
        self.message = 'Session closed.'
        with _REGISTRY_LOCK:
            _SESSIONS.pop(self.id, None)

    def call(self, coroutine, timeout=30):
        if self.loop is None or self._closing.is_set():
            coroutine.close()
            raise SessionError(409, 'This apply session is not running.')
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def stop_agent(self, reason: str):
        process = self._agent_process
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, 9)
            except ProcessLookupError:
                pass
            self.log('system', reason)

    def take_over(self):
        if self._agent_active:
            self.stop_agent('You took over. Codex stopped.')
        self.state = 'user'
        self.message = 'You are in control. Review the form and submit it yourself.'

    def start_agent(self, instruction: str = ''):
        if self._agent_active:
            raise SessionError(409, 'Codex is already filling this form.')
        if self.state in {'starting', 'closed'}:
            raise SessionError(409, 'The browser is not ready yet.')
        self._agent_active = True
        self.state = 'filling'
        self.message = 'Codex is filling in the form.'
        self.needs_user, self.summary = [], ''
        self._finished = False
        self._agent_thread = threading.Thread(target=self._run_agent, args=(instruction,),
                                              name=f'apply-agent-{self.id[:6]}', daemon=True)
        self._agent_thread.start()

    # --- browser thread ---------------------------------------------------------------

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception as error:  # noqa: BLE001 - surface to the viewer, keep the API alive
            # Round 5 (2.8): autonomous sessions log the exception type only, never its text.
            LOG.warning('Apply session failed: %s', type(error).__name__, exc_info=not self.autonomous)
            self.state = 'failed'
            self._browser_error = type(error).__name__
            self.message = f'The browser stopped unexpectedly ({type(error).__name__}).'
        finally:
            self.loop.close()
            self.close()
            shutil.rmtree(self._folder, ignore_errors=True)

    async def _main(self):
        from playwright.async_api import async_playwright
        sandbox = os.environ.get('RADIUS_APPLY_CHROMIUM_SANDBOX', '1') != '0'
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True, chromium_sandbox=sandbox,
                args=['--disable-dev-shm-usage', '--no-first-run', '--disable-extensions'])
            self._browser_started = True
            try:
                context_kwargs = dict(
                    viewport=VIEWPORT,
                    locale=self.context.get('locale') or 'de-DE',
                    accept_downloads=False,
                )
                if self.autonomous:
                    context_kwargs['service_workers'] = 'block'
                self.browser_context = await browser.new_context(**context_kwargs)
                if self.autonomous:
                    await self.browser_context.expose_binding('__radiusGetFormSubmit', self._on_get_form_submit)
                    await self.browser_context.add_init_script(
                        f'({_AUTONOMOUS_INIT_SCRIPT})({json.dumps(self._bridge_token)})'
                    )
                    # B1: Register explicit WebSocket route before any page is created.
                    await self.browser_context.route_web_socket(re.compile(r'.*'), self._route_web_socket)
                await self.browser_context.route('**/*', self._route)
                self.browser_context.on('page', lambda page: asyncio.ensure_future(self._attach_safely(page)))
                server = await asyncio.start_unix_server(self._serve_tools, path=self.socket_path)
                os.chmod(self.socket_path, 0o600)
                async with server:
                    page = await self.browser_context.new_page()
                    await self._attach(page)
                    open_url = self.start_url
                    if self.autonomous:
                        initial_block = check_autonomous_egress_url(self.start_url)
                        if initial_block is not None:
                            self._trip_egress_block(initial_block, self.start_url)
                            await self._close_initial_load()
                            return
                        resolved_url = await self._resolve_start_url()
                        if resolved_url is None or self._is_terminal_or_closing():
                            await self._close_initial_load()
                            return
                        open_url = resolved_url
                    goto_error: Exception | None = None
                    try:
                        await page.goto(open_url, wait_until='domcontentloaded', timeout=45_000)
                    except Exception as error:  # noqa: BLE001
                        goto_error = error
                    # Round 12 (F3): the initial-load exemption ends here, for good.
                    await self._close_initial_load()
                    if goto_error is not None:
                        if self.autonomous:
                            self._log_guard('page_load_incomplete')
                        else:
                            self.log('system', f'The page loaded slowly or partially ({type(goto_error).__name__}).')
                    if self._egress_blocked or self._closing.is_set():
                        return
                    await self._settle()
                    if self._egress_blocked or self._closing.is_set() or getattr(self, '_finished', False):
                        return
                    self.log('system', 'Application page opened.')
                    self.state = 'ready'
                    self.message = 'Page ready.'
                    if self.autostart:
                        self.start_agent()
                    while not self._closing.is_set():
                        await asyncio.sleep(0.5 if self.autonomous else 1)
                        if self.autonomous and not self._agent_active:
                            await self._capture_screenshot()
                            break
                        if not self.autonomous and self.viewers == 0 and time.monotonic() - self.touched > IDLE_SECONDS:
                            self.log('system', 'Closed after inactivity.')
                            break
            finally:
                self.stop_agent('Session closed.')
                await browser.close()

    async def _resolve_start_url(self) -> str | None:
        """Round 12 (F3) + Round 13 (F3a-c) + Round 14 (F3b, F3c): follow the start URL's redirect
        chain before ``goto``.

        Playwright never routes the next hop of a redirect, so a redirect cannot be tied to the
        initial request by ``redirected_from``. Each hop is fetched here with ``max_redirects=0``
        (GET, no body, the browser context's cookie jar). ``goto`` then opens the final URL, so the
        page keeps its real URL and origin, and the recorded initial request is served the
        prefetched final response without a second fetch.

        * Before every GET, the first included, a URL with an ASCII control character stops the
          chain (Round 16, F2; ``redirect_chain_failed``); then ``_start_chain_hit`` runs the shared
          egress check (parsed lowercased scheme http/https, a hostname, and
          ``_check_autonomous_url``), and a URL with an ambiguous path, or a non-ASCII character or
          literal space in its path or query (``_start_chain_path_ambiguous``), stops the chain
          (``redirect_chain_failed``).
        * Each redirect target is checked in this order: an invalid or missing target
          (``_start_chain_redirect_target``) and then an ambiguous path end the chain
          (``redirect_chain_failed``); a target whose fragment-free canonical URL was already
          requested stops it without requesting it again (``redirect_loop``); a target past
          ``_MAX_START_URL_HOPS`` GETs ends it (``redirect_chain_failed``).
        * There is no fallback: any failure (no request client, a failed GET, too many hops, an
          oversized or unreadable final response) ends the session (``redirect_chain_failed``).
          A GET is never retried. Any exception once the first GET was attempted is the same
          terminal outcome, never a transient error; an exception before that propagates.

        Returns the URL to open, or ``None`` when the session stopped.
        """
        request_api = getattr(getattr(self, 'browser_context', None), 'request', None)
        if request_api is None:
            self._stop_start_chain('redirect_chain_failed', self.start_url)
            return None
        current_url = self.start_url
        requested: set[str] = set()
        get_attempted = False
        try:
            while True:
                if self._is_terminal_or_closing():
                    return None
                # Round 16 (F2): a URL with an ASCII control character is invalid (before any GET).
                if _has_control_char(current_url):
                    self._stop_start_chain('redirect_chain_failed', current_url, log_code='start_url_invalid')
                    return None
                hit = await self._start_chain_hit(current_url)
                if self._is_terminal_or_closing():
                    return None
                if hit is not None:
                    self._trip_egress_block(hit, current_url)
                    return None
                if _start_chain_path_ambiguous(current_url):
                    self._stop_start_chain('redirect_chain_failed', current_url, log_code='redirect_path_ambiguous')
                    return None
                key = _start_chain_key(current_url)
                if key is None:
                    self._stop_start_chain('redirect_chain_failed', current_url)
                    return None
                requested.add(key)
                get_attempted = True
                try:
                    resp = await request_api.get(
                        urldefrag(current_url).url,
                        max_redirects=0,
                        timeout=15_000,
                        headers={'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'},
                    )
                except Exception:  # noqa: BLE001 - never retried, never handed to the route handler
                    self._stop_start_chain('redirect_chain_failed', current_url)
                    return None
                keep = False
                try:
                    if self._is_terminal_or_closing():
                        return None
                    status = int(getattr(resp, 'status', 200))
                    headers = getattr(resp, 'headers', None) or {}
                    if 300 <= status < 400:
                        target = _start_chain_redirect_target(current_url, headers)
                        if target is None:
                            self._stop_start_chain(
                                'redirect_chain_failed', current_url, log_code='redirect_target_invalid',
                            )
                            return None
                        if _start_chain_path_ambiguous(target):
                            self._stop_start_chain('redirect_chain_failed', target, log_code='redirect_path_ambiguous')
                            return None
                        if _start_chain_key(target) in requested:
                            self._stop_start_chain('redirect_loop', target)
                            return None
                        if len(requested) >= _MAX_START_URL_HOPS:
                            self._stop_start_chain('redirect_chain_failed', target, log_code='too_many_redirects')
                            return None
                        current_url = target
                        continue
                    if self._response_too_large(headers):
                        self._stop_start_chain('redirect_chain_failed', current_url, log_code='response_too_large')
                        return None
                    try:
                        body = await resp.body()
                    except Exception:  # noqa: BLE001
                        self._stop_start_chain('redirect_chain_failed', current_url)
                        return None
                    if self._is_terminal_or_closing():
                        return None
                    if len(body or b'') > _MAX_AUTONOMOUS_RESPONSE_BYTES:
                        self._stop_start_chain('redirect_chain_failed', current_url, log_code='response_too_large')
                        return None
                    self._prefetched_initial_response = resp
                    keep = True
                    return current_url
                finally:
                    if not keep:
                        await _dispose_response(resp)
        except Exception:  # noqa: BLE001 - Round 14 (F3c): terminal once a GET was attempted
            if not get_attempted:
                raise
            self._prefetched_initial_response = None
            self._stop_start_chain('redirect_chain_failed', current_url, log_code='redirect_chain_error')
            return None

    async def _start_chain_hit(self, url: str) -> str | None:
        """Round 13 (F3a): the egress check before every start-chain GET, the first included.

        The parsed, lowercased scheme must be http or https and the URL needs a hostname (and no
        user info). Then the same LinkedIn and public-host check ``_route`` uses runs
        (``_check_autonomous_url``). Returns ``'linkedin'``, ``'private_host'`` or ``None``.
        """
        if is_linkedin_url(url):
            return 'linkedin'
        try:
            parts = urlsplit(str(url or ''))
            hostname = parts.hostname
            userinfo = parts.username is not None or parts.password is not None
        except ValueError:
            return 'private_host'
        if _url_scheme(url) not in _HTTP_SCHEMES or not hostname or userinfo:
            return 'private_host'
        return await self._check_autonomous_url(url)

    def _stop_start_chain(self, reason: str, detail: str = '', *, log_code: str | None = None) -> None:
        """Round 13 (F3c): end the session when the start URL's chain cannot be resolved.

        ``needs_manual`` with ``reason``; in a dry run, ``dry_run_done`` with the same reason.
        """
        self._stop_session(reason, detail, log_code=log_code, dry_run_outcome='dry_run_done')

    async def _capture_screenshot(self):
        page = getattr(self, 'page', None)
        if page is None or page.is_closed():
            return
        try:
            self.frame = await page.screenshot(type='jpeg', quality=72, timeout=5000)
            self.frame_seq += 1
        except Exception:  # noqa: BLE001 - best-effort screenshot
            pass

    def _trip_egress_block(self, reason: str, detail: str) -> None:
        """Close an autonomous session immediately on a LinkedIn or private-host hit (C4 host+reason only)."""
        self._stop_session(reason, detail, log_code=f'egress_{reason}')

    def _stop_session(
        self,
        reason: str,
        detail: str = '',
        *,
        log_code: str | None = None,
        dry_run_outcome: str | None = None,
    ) -> None:
        """End an autonomous session with a fixed reason code: ``needs_manual``, or ``uncertain`` when a
        non-GET request (or a WebSocket or consumed submission) already left the browser in a live session.
        ``dry_run_outcome`` replaces ``needs_manual`` in a dry run."""
        if not self._egress_blocked:
            self._egress_blocked = True
            left = self.non_get_requests > 0 or self.websockets_left > 0 or self.submission_consumed
            if self.autonomous_mode == 'live' and left:
                self.autonomous_outcome = 'uncertain'
            elif dry_run_outcome is not None and self.autonomous_mode != 'live':
                self.autonomous_outcome = dry_run_outcome
                self.summary = reason
            else:
                self.autonomous_outcome = 'needs_manual'
            self.autonomous_reason = reason
            self._finished = True
            self._agent_active = False
            self._log_guard(log_code or reason, detail)
        self.close()

    async def _check_autonomous_url(self, url: str) -> str | None:
        """Async LinkedIn + public-host check on a single URL with canonicalised hostname."""
        if not url:
            return None
        if is_linkedin_url(url):
            return 'linkedin'
        if _url_scheme(url) in _NETWORK_SCHEMES:
            try:
                host = canonicalize_host(urlsplit(url).hostname)
            except ValueError:
                return 'private_host'
            loop = asyncio.get_running_loop()
            allowed = bool(host) and await loop.run_in_executor(None, _public_host, host)
            if not allowed:
                return 'private_host'
        return None

    async def _check_autonomous_request_chain(self, request) -> tuple[str, str] | None:
        """Check ``request`` and every ``redirected_from`` hop for LinkedIn or private hosts."""
        seen: set[int] = set()
        current = request
        hops = 0
        while current is not None and id(current) not in seen and hops < 25:
            seen.add(id(current))
            hops += 1
            url = str(getattr(current, 'url', '') or '')
            hit = await self._check_autonomous_url(url)
            if hit is not None:
                return (hit, url)
            current = getattr(current, 'redirected_from', None)
        return None

    async def _route_web_socket(self, ws) -> None:
        """Round 5 (2.4): WebSockets are blocked in every autonomous session, live included.

        The socket is closed without ever connecting to the server. A portal that needs a WebSocket
        ends the session as ``needs_manual`` (``websocket_required``), or ``uncertain`` when a live
        non-GET request already left.
        """
        ws_url = str(getattr(ws, 'url', '') or '')
        # Round 12 (F2b): this path always ends the session, so it is terminal before any await;
        # the reason (LinkedIn/private host or websocket_required) is settled after the host check.
        self._stop_pending = True
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            hit = await self._check_autonomous_url(ws_url)
        except Exception:  # noqa: BLE001 - the session still ends below
            hit = None
        if hit is not None:
            self._trip_egress_block(hit, ws_url)
            return
        self.websocket_attempts += 1
        self._dry_run_blocked_other += 1
        self._log_guard('websocket_blocked', ws_url)
        self._stop_session('websocket_required', ws_url)

    def _effective_action_hosts(self, request) -> set[str]:
        hosts = set(self._last_action_hosts)
        if not hosts:
            try:
                frame = getattr(request, 'frame', None)
                frame_url = getattr(frame, 'url', '') if frame is not None else ''
            except Exception:  # noqa: BLE001
                frame_url = ''
            for candidate in (frame_url, self.page_url):
                h = _diagnostic_host(candidate)
                if h:
                    hosts.add(h)
        return hosts

    def _is_attributable_dry_run_post(self, request) -> bool:
        """B2: End dry run only for navigation POSTs or fetch/XHR to form/action host within 3s of click/key."""
        if request.is_navigation_request():
            return True
        rtype = (getattr(request, 'resource_type', None) or '').casefold()
        if rtype not in {'fetch', 'xhr'}:
            return False
        if self._last_action_at <= 0.0:
            return False
        if time.monotonic() - self._last_action_at > _DRY_RUN_ACTION_ATTRIBUTION_SECONDS:
            return False
        req_host = _diagnostic_host(getattr(request, 'url', ''))
        if not req_host:
            return False
        return req_host in self._effective_action_hosts(request)

    @staticmethod
    def _request_has_body(request) -> bool:
        try:
            body = getattr(request, 'post_data_buffer', None)
        except Exception:  # noqa: BLE001 - unreadable body: treat as present
            return True
        return bool(body)

    @staticmethod
    async def _request_has_credentials(request) -> bool:
        headers: dict = {}
        try:
            all_headers = getattr(request, 'all_headers', None)
            if callable(all_headers):
                headers = await all_headers() or {}
            else:
                headers = getattr(request, 'headers', None) or {}
        except Exception:  # noqa: BLE001
            headers = getattr(request, 'headers', None) or {}
        return any(str(key).casefold() in _CREDENTIAL_HEADERS for key in dict(headers))

    def _response_too_large(self, headers: dict) -> bool:
        raw = headers.get('content-length') or headers.get('Content-Length')
        try:
            return raw is not None and int(str(raw).strip()) > _MAX_AUTONOMOUS_RESPONSE_BYTES
        except ValueError:
            return False

    async def _fulfill_initial_request(self, route, request) -> None:
        """Round 13 (F3c): answer the initial load only from a successful start-chain prefetch.

        The recorded initial request is fulfilled with the prefetched final response. Anything
        else that counts as the initial load (no prefetch, or a request that merely chains to the
        initial one) is aborted and ends the session (``redirect_chain_failed``): the route handler
        never follows the initial load's redirects itself.
        """
        prefetched = None
        if request is self._initial_request:
            prefetched, self._prefetched_initial_response = self._prefetched_initial_response, None
        try:
            if prefetched is None:
                # Terminal state first, then abort.
                self._stop_start_chain('redirect_chain_failed', str(getattr(request, 'url', '') or ''))
                await route.abort('blockedbyclient')
                return
            if self._is_terminal_or_closing():
                await route.abort('blockedbyclient')
                return
            await route.fulfill(response=prefetched)
        finally:
            await _dispose_response(prefetched)

    async def _fetch_and_fulfill_autonomous(
        self,
        route,
        *,
        sensitive: bool = False,
        is_main_doc: bool = False,
    ) -> None:
        """C1 + round 5 (2.2/2.3) + round 7 (2) + round 11 (R9-F1/F2/F3): fetch with max_redirects=0,
        re-checking stop flags before every hop fetch and classifying every hop through the same
        ``_classify_autonomous_request`` / ``_gate_autonomous_possibly_submitting`` path as ``_route``.

        * Subresources (any non-document request) whose redirect hop changes origin are aborted so
          the resource does not load; same-origin hops are followed with the per-hop check.
        * Round 13 (F3c): the initial load never comes here; ``_fulfill_initial_request`` serves it
          only from the start-chain prefetch (there is no routed redirect fallback).
        * Plain GET document navigations (sub-frames) keep the synthetic HTML redirect so
          Chromium issues the next hop as a fresh navigation with its own cookies; cross-origin
          hops suppress ``Referer``.
        * ``sensitive`` requests (non-GET, a body, or credentials) are never rewritten into a
          synthetic redirect page: a same-origin 3xx is followed here with the hop check, a
          cross-origin 3xx is aborted and ends the session.
        * Never forward ``Referer``, ``Authorization`` or ``Cookie`` headers from the original
          request to a different origin. Responses over 10 MB are aborted.
        """
        request = route.request
        original_url = str(getattr(request, 'url', '') or '')
        current_url = original_url
        current_method = (getattr(request, 'method', None) or 'GET').upper()
        current_has_body = self._request_has_body(request)
        rtype = (getattr(request, 'resource_type', None) or '').casefold()
        is_nav = bool(request.is_navigation_request())
        is_document = is_nav and (not rtype or rtype == 'document')

        for hop in range(_MAX_AUTONOMOUS_REDIRECT_HOPS):
            # Round 11 (R9-F2b): re-check stop flags before each fetch / redirect-hop fetch.
            if self._is_terminal_or_closing():
                await route.abort('blockedbyclient')
                return
            try:
                if hop == 0:
                    resp = await route.fetch(max_redirects=0)
                else:
                    fetch_kwargs: dict[str, object] = {
                        'url': current_url,
                        'max_redirects': 0,
                        'method': current_method,
                    }
                    if current_method == 'GET' and not current_has_body:
                        fetch_kwargs['post_data'] = b''
                    if not same_origin(current_url, original_url):
                        # Round 7 (2): build cross-origin hop headers fresh — never forward
                        # Referer, Authorization, Proxy-Authorization or Cookie.
                        orig_headers = dict(getattr(request, 'headers', None) or {})
                        fetch_kwargs['headers'] = {
                            str(key).lower(): value
                            for key, value in orig_headers.items()
                            if str(key).casefold() in _SAFE_CROSS_ORIGIN_HOP_HEADERS
                        }
                    resp = await route.fetch(**fetch_kwargs)
            except Exception:  # noqa: BLE001
                try:
                    await route.abort('failed')
                except Exception:  # noqa: BLE001
                    pass
                return

            try:
                if self._is_terminal_or_closing():
                    await route.abort('blockedbyclient')
                    return
                status = int(getattr(resp, 'status', 200))
                headers = getattr(resp, 'headers', None) or {}
                if self._response_too_large(headers):
                    self._log_guard('response_too_large', current_url)
                    await route.abort('blockedbyclient')
                    return
                location = headers.get('location') or headers.get('Location')
                if 300 <= status < 400 and location:
                    next_url = urljoin(current_url, str(location).strip())
                    if not public_url(next_url):
                        reason = 'linkedin' if is_linkedin_url(next_url) else 'private_host'
                        self._trip_egress_block(reason, next_url)
                        await route.abort('blockedbyclient')
                        return
                    next_hit = await self._check_autonomous_url(next_url)
                    if self._is_terminal_or_closing():
                        await route.abort('blockedbyclient')
                        return
                    if next_hit is not None:
                        self._trip_egress_block(next_hit, next_url)
                        await route.abort('blockedbyclient')
                        return
                    cross_origin = not same_origin(next_url, current_url)
                    if sensitive and cross_origin:
                        # Round 5 (2.2): never carry a body or credentials across origins.
                        # Round 12 (F2b): terminal state first, then abort.
                        self._stop_session('cross_origin_redirect', next_url)
                        await route.abort('blockedbyclient')
                        return
                    if not is_document and cross_origin:
                        # Round 7 (2): abort any subresource redirect that changes origin.
                        self._log_guard('cross_origin_subresource_redirect', next_url)
                        await route.abort('blockedbyclient')
                        return
                    next_method = current_method if status in (307, 308) else 'GET'
                    next_has_body = current_has_body if status in (307, 308) else False
                    # Round 11 (R9-F1, R9-F2a): same classifier and gate as direct requests. Round 13
                    # (F3c): no hop here belongs to the initial load.
                    # Round 16 (F1): a fetch/XHR hop after the initial load is possibly submitting.
                    hop_late_fetch = self._is_late_fetch(rtype)
                    hop_submitting, hop_get_nav = self._classify_autonomous_request(
                        method=next_method,
                        has_body=next_has_body,
                        is_main_doc=is_main_doc,
                        is_initial_nav=False,
                        is_get_form=False,
                        is_late_fetch=hop_late_fetch,
                    )
                    if hop_submitting:
                        if not await self._gate_autonomous_possibly_submitting(
                            route,
                            url=next_url,
                            is_get_nav_submit=hop_get_nav,
                            is_get_fetch=hop_late_fetch and next_method == 'GET' and not next_has_body,
                        ):
                            return
                        sensitive = True
                    if is_document and next_method == 'GET' and not sensitive:
                        # Fulfill as an HTML redirect preserving Set-Cookie so Chromium issues
                        # the next hop as a fresh navigation that re-enters _route and updates page.url.
                        fwd_headers = _extract_set_cookie_headers(resp)
                        fwd_headers['content-type'] = 'text/html; charset=utf-8'
                        safe_js_url = json.dumps(next_url).replace('<', '\\u003c')
                        safe_meta_url = (
                            next_url.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
                        )
                        referrer_meta = '<meta name="referrer" content="no-referrer">' if cross_origin else ''
                        body = (
                            '<!doctype html><html><head>'
                            '<meta name="radius-redirect" content="1">'
                            f'{referrer_meta}'
                            f'<noscript><meta http-equiv="refresh" content="0;url={safe_meta_url}"></noscript>'
                            '</head><body>'
                            f'<script>window.location.replace({safe_js_url});</script>'
                            '</body></html>'
                        )
                        await route.fulfill(status=200, headers=fwd_headers, body=body)
                        return
                    current_url = next_url
                    current_method = next_method
                    current_has_body = next_has_body
                    continue

                try:
                    body = await resp.body()
                except Exception:  # noqa: BLE001
                    body = b''
                if self._is_terminal_or_closing():
                    await route.abort('blockedbyclient')
                    return
                if len(body or b'') > _MAX_AUTONOMOUS_RESPONSE_BYTES:
                    self._log_guard('response_too_large', current_url)
                    await route.abort('blockedbyclient')
                    return
                await route.fulfill(response=resp)
                return
            finally:
                dispose = getattr(resp, 'dispose', None)
                if callable(dispose):
                    try:
                        await dispose()
                    except Exception:  # noqa: BLE001
                        pass

        self._log_guard('too_many_redirects', current_url)
        await route.abort('blockedbyclient')

    async def _route(self, route):
        request = route.request
        if self.autonomous:
            # Round 12 (F3): the very first action, before any await: record the first main-frame
            # document request (the initial load) by identity.
            is_main_doc = self._is_main_frame_document_navigation(request)
            self._record_initial_request(request, is_main_doc)
            if self._is_terminal_or_closing():
                await route.abort('blockedbyclient')
                return
            url = str(getattr(request, 'url', '') or '')
            scheme = _url_scheme(url)
            if scheme in _LOCAL_SCHEMES:
                await route.continue_()
                return
            if scheme not in _NETWORK_SCHEMES:
                # Round 12 (F2b): terminal state first, then abort.
                self._trip_egress_block('private_host', url)
                await route.abort('blockedbyclient')
                return
            egress_hit = await self._check_autonomous_request_chain(request)
            if self._is_terminal_or_closing():
                await route.abort('blockedbyclient')
                return
            if egress_hit is not None:
                reason, blocked_url = egress_hit
                self._trip_egress_block(reason, blocked_url)
                await route.abort('blockedbyclient')
                return
            has_body = self._request_has_body(request)
            method = (getattr(request, 'method', None) or 'GET').upper()
            # Round 12 (F3): exempt only the recorded initial request (or a request whose
            # ``redirected_from`` chain reaches it) while the initial ``goto`` is still pending.
            is_initial_nav = (
                is_main_doc
                and method == 'GET'
                and not has_body
                and self._is_initial_load_request(request)
            )
            is_get_form = (
                method == 'GET'
                and not has_body
                and request.is_navigation_request()
                and self._consume_pending_get_form_url(url)
            )
            # Round 16 (F1): every fetch/XHR after the initial load is possibly submitting.
            is_late_fetch = self._is_late_fetch(getattr(request, 'resource_type', None) or '')
            possibly_submitting, is_get_nav_submit = self._classify_autonomous_request(
                method=method,
                has_body=has_body,
                is_main_doc=is_main_doc,
                is_initial_nav=is_initial_nav,
                is_get_form=is_get_form,
                is_late_fetch=is_late_fetch,
            )
            if possibly_submitting:
                if scheme not in _HTTP_SCHEMES and self._can_live_post():
                    await route.abort('blockedbyclient')
                    return
                if not await self._gate_autonomous_possibly_submitting(
                    route,
                    url=url,
                    is_get_nav_submit=is_get_nav_submit,
                    is_get_form=is_get_form,
                    is_get_fetch=is_late_fetch and method == 'GET' and not has_body,
                    request=request,
                ):
                    return
                if scheme not in _HTTP_SCHEMES:
                    await route.abort('blockedbyclient')
                    return
                await self._fetch_and_fulfill_autonomous(route, sensitive=True, is_main_doc=is_main_doc)
                return
            if not self._can_live_post() and _is_blocked_dry_run_request(request):
                self._dry_run_blocked_other += 1
                self._log_guard('dry_run_blocked_other', url)
                await route.abort('blockedbyclient')
                return
            if scheme not in _HTTP_SCHEMES:
                await route.abort('blockedbyclient')
                return
            if is_initial_nav:
                # Round 13 (F3c): served only from the start-chain prefetch, never fetched here.
                await self._fulfill_initial_request(route, request)
                return
            rtype = (getattr(request, 'resource_type', None) or '').casefold()
            if rtype in _ABORTED_AUTONOMOUS_RESOURCE_TYPES and not request.is_navigation_request():
                self._dry_run_blocked_other += 1
                await route.abort('blockedbyclient')
                return
            has_creds = await self._request_has_credentials(request)
            if self._is_terminal_or_closing():
                await route.abort('blockedbyclient')
                return
            # Round 6 (2): images, fonts, stylesheets and scripts too; each redirect hop is checked
            # before it connects (followed inside the handler, see _fetch_and_fulfill_autonomous).
            await self._fetch_and_fulfill_autonomous(route, sensitive=has_creds, is_main_doc=is_main_doc)
            return

        if _url_scheme(request.url) in _HTTP_SCHEMES:
            try:
                host = canonicalize_host(urlsplit(request.url).hostname)
            except ValueError:
                host = ''
            allowed =await asyncio.get_running_loop().run_in_executor(None, _public_host, host)
            if not allowed:
                if request.is_navigation_request():
                    self._log_guard('non_public_host', host)
                await route.abort('blockedbyclient')
                return
        if (self._agent_active and request.is_navigation_request() and request.method != 'GET'
                and time.monotonic() > self._post_allowed_until):
            self._log_guard('scripted_submit_blocked', request.url)
            await route.abort('blockedbyclient')
            return
        await route.continue_()

    async def _attach_safely(self, page):
        try:
            await self._attach(page)
        except Exception:  # noqa: BLE001 - the tab closed before it could be shown
            LOG.debug('Could not show a new tab', exc_info=True)

    async def _attach(self, page):
        """Show ``page`` in the live view (new tabs replace the current one)."""
        self.page = page
        if not self.autonomous:
            try:
                if getattr(self, '_cdp', None) is not None:
                    await self._cdp.send('Page.stopScreencast')
                    await self._cdp.detach()
            except Exception:  # noqa: BLE001 - the old page may be gone
                pass
            self._cdp = cdp = await page.context.new_cdp_session(page)

            def frame(event):
                self.frame = base64.b64decode(event['data'])
                meta = event.get('metadata') or {}
                if meta.get('deviceWidth'):
                    self.frame_size = (int(meta['deviceWidth']), int(meta['deviceHeight']))
                self.frame_seq += 1
                asyncio.ensure_future(cdp.send('Page.screencastFrameAck', {'sessionId': event['sessionId']}))

            cdp.on('Page.screencastFrame', frame)
            await cdp.send('Page.startScreencast', {'format': 'jpeg', 'quality': 72, 'everyNthFrame': 1,
                                                    'maxWidth': VIEWPORT['width'], 'maxHeight': VIEWPORT['height']})
        page.on('framenavigated', lambda f: self._navigated(page, f))
        page.on('close', lambda _: self._page_closed(page))
        if page is not self.browser_context.pages[0]:
            self.log('system', 'Switched to a new tab.')

    def _navigated(self, page, frame):
        if frame == page.main_frame and page is getattr(self, 'page', None):
            self.page_url = frame.url
        if self.autonomous:
            hit = check_autonomous_egress_url(getattr(frame, 'url', ''))
            if hit is not None:
                self._trip_egress_block(hit, getattr(frame, 'url', ''))

    def _page_closed(self, page):
        remaining = [p for p in self.browser_context.pages if p is not page and not p.is_closed()]
        if page is getattr(self, 'page', None) and remaining:
            asyncio.ensure_future(self._attach_safely(remaining[-1]))

    async def _settle(self, ms=6000):
        # If our synthetic redirect page is currently executing location.replace(), let it settle.
        if self.autonomous:
            deadline = time.monotonic() + min(ms / 1000.0, 5.0)
            while time.monotonic() < deadline:
                if self._egress_blocked or self._closing.is_set():
                    return
                try:
                    is_redir = await self.page.evaluate(
                        '() => !!document.querySelector(\'meta[name="radius-redirect"]\')'
                    )
                except Exception:  # noqa: BLE001 - navigation in progress
                    is_redir = True
                if not is_redir:
                    break
                await asyncio.sleep(0.05)
        try:
            await self.page.wait_for_load_state('networkidle', timeout=ms)
        except Exception:  # noqa: BLE001 - long-polling pages never go idle
            pass
        try:
            self.page_title = (await self.page.title())[:200]
            self.page_url = self.page.url
        except Exception:  # noqa: BLE001
            pass

    # --- user input (live view) -------------------------------------------------------

    async def user_input(self, event: dict):
        if self._agent_active:
            return
        page = self.page
        kind = event.get('type')
        x, y = float(event.get('x', 0)), float(event.get('y', 0))
        if kind == 'click':
            await page.mouse.click(x, y, click_count=2 if event.get('double') else 1)
        elif kind == 'wheel':
            await page.mouse.move(x, y)
            await page.mouse.wheel(float(event.get('dx', 0)), float(event.get('dy', 0)))
        elif kind == 'key' and isinstance(event.get('key'), str) and len(event['key']) <= 40:
            await page.keyboard.press(event['key'])
        elif kind == 'text' and isinstance(event.get('text'), str):
            await page.keyboard.insert_text(event['text'][:2000])
        elif kind == 'back':
            await page.go_back()

    # --- Codex tools --------------------------------------------------------------------

    async def _serve_tools(self, reader, writer):
        lock = getattr(self, '_tool_lock', None) or asyncio.Lock()
        self._tool_lock = lock
        try:
            while line := await reader.readline():
                try:
                    request = json.loads(line)
                    async with lock:
                        result = await asyncio.wait_for(
                            self._tool(str(request.get('tool')), request.get('args') or {}), 60)
                    response = {'ok': True, 'result': result}
                except ToolRefused as error:
                    response = {'ok': False, 'error': tool_refusal_message(error.code)}
                except Exception as error:  # noqa: BLE001 - report to the model, keep serving
                    # Round 6 (9): a fixed error code only, never the exception text (Playwright
                    # messages can quote page content, selectors and URLs).
                    response = {'ok': False, 'error': tool_error_code(error)}
                writer.write(json.dumps(response).encode() + b'\n')
                await writer.drain()
        finally:
            writer.close()

    def _locator(self, ref: str):
        frame = self._refs.get(ref)
        if frame is None or not re.fullmatch(r'f\d+e\d+', ref or ''):
            raise ToolRefused('unknown_ref')
        return frame.locator(f'[data-radius-ref="{ref}"]').first

    async def _verify_live_claim(self) -> None:
        """A4: Live autonomous sessions verify their claim token is still current before each tool call."""
        if not self.autonomous or self.autonomous_mode != 'live' or self._check_claim is None:
            return
        loop = asyncio.get_running_loop()
        valid = bool(await loop.run_in_executor(None, self._check_claim))
        if not valid:
            self._claim_lost = True
            self._finished = True
            self._agent_active = False
            self.autonomous_outcome = 'uncertain' if self.non_get_requests > 0 else 'stale_claim'
            self.autonomous_reason = 'Claim token is no longer current; session stopped.'
            self._log_guard('claim_token_lost')
            self.close()
            raise ToolRefused('claim_token_lost')

    async def _tool(self, name: str, args: dict):
        self.touched = time.monotonic()
        # A post is only allowed as the direct result of the previous approved click or key.
        self._post_allowed_until = 0.0
        if not self._agent_active:
            raise ToolRefused('applicant_takeover')
        await self._verify_live_claim()
        if name == 'observe':
            return await self._observe(int(args.get('text_offset') or 0))
        if name == 'submit_application':
            return await self._submit_application(args)
        if name == 'finish':
            self.summary = str(args.get('summary') or '')[:2000]
            self.needs_user = [str(item)[:1500] for item in (args.get('needs_user') or [])][:30]
            self._finished = True
            if self.autonomous and self.autonomous_outcome is None:
                self.autonomous_outcome = (
                    'uncertain'
                    if (self.autonomous_mode == 'live' and self.non_get_requests > 0)
                    else 'needs_manual'
                )
                self.autonomous_reason = '; '.join(self.needs_user) or self.summary or 'Blocked before submission.'
            self.log('agent', 'Finished: ' + self.summary)
            return 'Recorded. The applicant will review and submit.'
        if name == 'wait':
            await asyncio.sleep(min(max(float(args.get('seconds') or 1), 0.2), 8))
            await self._settle(3000)
            return 'ok'
        if name == 'press_key':
            key = str(args.get('key') or '')
            if not re.fullmatch(r'[A-Za-z0-9+]{1,30}', key):
                raise ToolRefused('invalid_key')
            if key == 'Enter' and await self._focused_is_final():
                raise ToolRefused('submit_enter_refused')
            if not self.autonomous or self._can_live_post():
                self._post_allowed_until = time.monotonic() + POST_AFTER_CLICK_SECONDS
            self._last_action_hosts = await self._focused_action_hosts()
            self._last_action_at = time.monotonic()
            self._dry_run_step_blocked_post = False
            await self.page.keyboard.press(key)
            await self._settle(2500)
            if self.autonomous and not self._can_live_post():
                if self._dry_run_get_form_blocked:
                    return {
                        'mode': 'dry_run',
                        'dry_run_done': True,
                        'reason': self.autonomous_reason or 'would submit (GET form)',
                    }
                if self._dry_run_step_blocked_post:
                    return await self._end_dry_run_at_post_step()
            return 'ok'
        if name == 'navigate':
            url = str(args.get('url') or '').strip()
            if not public_url(url):
                raise ToolRefused('disallowed_url')
            if self.autonomous:
                hit = check_autonomous_egress_url(url)
                if hit is not None:
                    self._trip_egress_block(hit, url)
                    raise ToolRefused('navigation_blocked')
            try:
                await self.page.goto(url, wait_until='domcontentloaded', timeout=30_000)
            except Exception as error:  # noqa: BLE001 - report, the page may still be usable
                self.log('system', f'The page loaded slowly or partially ({type(error).__name__}).')
            if self._egress_blocked:
                raise ToolRefused('navigation_blocked')
            await self._settle(4000)
            if self.autonomous:
                self.log('click', f'Opened {_diagnostic_host(url)}')
            else:
                self.log('click', f'Opened {_preview(url, 120)}')
            return {'url': self.page.url, 'title': self.page_title}
        if name == 'go_back':
            await self.page.go_back(wait_until='domcontentloaded', timeout=20_000)
            await self._settle(3000)
            self.log('click', 'Went back')
            return {'url': self.page.url, 'title': self.page_title}
        if name == 'switch_tab':
            pages = [p for p in self.browser_context.pages if not p.is_closed()]
            index = int(args.get('index') or 0)
            if not 0 <= index < len(pages):
                raise ToolRefused('invalid_tab')
            if pages[index] is not self.page:
                await pages[index].bring_to_front()
                await self._attach(pages[index])
            await self._settle(2000)
            return {'url': self.page.url, 'title': self.page_title}
        if name == 'scroll' and not args.get('ref'):
            direction = str(args.get('direction') or 'down')
            script = {'top': 'window.scrollTo(0, 0)', 'bottom': 'window.scrollTo(0, document.body.scrollHeight)',
                      'up': 'window.scrollBy(0, -window.innerHeight * 0.8)'}.get(
                          direction, 'window.scrollBy(0, window.innerHeight * 0.8)')
            await self.page.evaluate(script)
            await self._settle(1500)
            return 'ok'
        if name == 'click_text':
            text = ' '.join(str(args.get('text') or '').split())[:200]
            if not text:
                raise ToolRefused('missing_text')
            locator = await self._by_text(text, bool(args.get('exact')))
            await self._guarded_click(locator, text)
            return {'url': self.page.url, 'title': self.page_title}
        ref = str(args.get('ref') or '')
        locator = self._locator(ref)
        await locator.scroll_into_view_if_needed(timeout=4000)
        label = await self._label(locator)
        if name == 'scroll':
            return 'ok'
        if name == 'fill':
            value = str(args.get('value') if args.get('value') is not None else '')
            await locator.fill(value, timeout=6000)
            await locator.evaluate('el => { el.dataset.radiusTouched = "1"; el.blur(); }')
            self.log('fill', f'{label}: {_preview(value)}')
        elif name == 'type_text':
            value = str(args.get('value') or '')
            await locator.click(timeout=6000)
            await locator.press_sequentially(value, delay=40, timeout=20000)
            await asyncio.sleep(0.8)
            self.log('fill', f'{label}: {_preview(value)}')
        elif name == 'select_option':
            option = str(args.get('option') or '')
            try:
                await locator.select_option(label=option, timeout=4000)
            except Exception:  # noqa: BLE001 - fall back to the option value
                await locator.select_option(value=option, timeout=4000)
            self.log('fill', f'{label}: {option}')
        elif name == 'set_checked':
            checked = bool(args.get('checked', True))
            if await self._is_choice(locator):
                await self._guard_consent_choice(locator, checked=checked)
            try:
                await locator.set_checked(checked, timeout=4000)
            except Exception:  # noqa: BLE001 - styled controls hide the native input
                await locator.evaluate('(el, v) => { if (el.checked !== v) (el.labels?.[0] || el).click(); }', checked)
            self.log('fill', f'{label}: {"checked" if checked else "unchecked"}')
        elif name == 'click':
            await self._guarded_click(locator, label)
        elif name == 'upload_file':
            document = str(args.get('document') or '')
            if document not in self.files:
                raise ToolRefused('document_unavailable')
            filename, data = self.files[document]
            await locator.set_input_files({'name': filename, 'mimeType': 'application/pdf', 'buffer': data},
                                          timeout=8000)
            self.log('upload', f'{label}: {filename}')
            await self._settle(4000)
        else:
            raise ToolRefused('unknown_tool')
        return await self._field_state(locator)

    async def _guard_consent_choice(self, locator, *, checked: bool) -> None:
        full_label = await self._full_label(locator)
        if not self.autonomous:
            if is_consent(full_label):
                raise ToolRefused('consent_requires_applicant')
            return
        if _FORBIDDEN_AUTONOMOUS_CONSENT.search(' '.join(str(full_label or '').split())):
            raise ToolRefused('forbidden_consent')
        if is_consent(full_label):
            required = await self._is_required_choice(locator, full_label)
            if not autonomous_consent_allowed(full_label, required=required, checked=checked):
                raise ToolRefused('optional_consent')

    async def _is_required_choice(self, locator, full_label: str) -> bool:
        try:
            flagged = bool(await locator.evaluate(
                "el => !!(el.required || el.getAttribute('aria-required') === 'true' "
                "|| el.querySelector?.('input[required]') "
                "|| el.closest?.('[aria-required=true]') "
                "|| /\\*/.test(el.closest?.('label,div,li,p')?.textContent || ''))"
            ))
        except Exception:  # noqa: BLE001
            flagged = False
        return flagged or ('*' in (full_label or ''))

    async def _end_dry_run_at_post_step(self) -> dict:
        reason = f'stopped at step {self._step_number} (would need to post)'
        self._finished = True
        self.autonomous_outcome = 'dry_run_done'
        self.autonomous_reason = reason
        self.summary = reason
        self.log('agent', f'Dry run ended: {reason}')
        await self._capture_screenshot()
        self._agent_active = False
        return {'mode': 'dry_run', 'dry_run_done': True, 'reason': reason}

    async def _page_text(self) -> str:
        try:
            return str(await self.page.evaluate('() => document.body ? document.body.innerText : ""') or '')
        except Exception:  # noqa: BLE001
            return ''

    async def _frame_text(self, frame) -> str:
        if frame is None:
            return ''
        try:
            if getattr(frame, 'is_detached', lambda: False)():
                return ''
            return str(await frame.evaluate('() => document.body ? document.body.innerText : ""') or '')
        except Exception:  # noqa: BLE001
            return ''

    async def _mark_confirmation_region(self, frame, submit_ref: str) -> str:
        """Round 6 (8): tag the submit control's form container and its ancestors before the click.

        The form's parent gets depth 1, its parent depth 2, and so on up to (not including) the
        body. The attribute name carries a per-call random token. Returns the token ('' on error).
        """
        token = secrets.token_hex(6)
        try:
            await frame.evaluate(_MARK_CONFIRMATION_REGION_JS, {'ref': str(submit_ref), 'attr': f'data-radius-r{token}'})
        except Exception:  # noqa: BLE001 - no markers: the frame body is the region
            return ''
        return token

    async def _confirmation_region_text(self, frame, token: str) -> str:
        """Round 6 (8): text of the nearest surviving marked container in ``frame``, else its body."""
        if frame is None:
            return ''
        try:
            if getattr(frame, 'is_detached', lambda: False)():
                return ''
            return str(await frame.evaluate(
                _CONFIRMATION_REGION_TEXT_JS, {'attr': f'data-radius-r{token}' if token else ''},
            ) or '')
        except Exception:  # noqa: BLE001
            return ''

    async def _focused_action_hosts(self) -> set[str]:
        hosts: set[str] = set()
        try:
            info = await self.page.evaluate(
                '() => { const el = document.activeElement; const form = el && (el.form || el.closest("form")); '
                'const rawAction = form ? HTMLFormElement.prototype.getAttribute.call(form, "action") : null; '
                'let action = window.location.href; '
                'if (rawAction && rawAction.trim()) { try { action = new URL(rawAction.trim(), document.baseURI).href; } catch {} } '
                'return {frame_url: window.location.href, form_action: action}; }'
            )
            if isinstance(info, dict):
                for u in (info.get('frame_url'), info.get('form_action')):
                    h = _diagnostic_host(u)
                    if h:
                        hosts.add(h)
        except Exception:  # noqa: BLE001
            pass
        if not hosts:
            h = _diagnostic_host(getattr(getattr(self, 'page', None), 'url', '') or self.page_url)
            if h:
                hosts.add(h)
        return hosts

    async def _inspect_autonomous_submit_state(self) -> tuple[bool, list[dict], list[tuple[object, dict]]]:
        """Inspect all active frames for password inputs, checked consents, and submit candidates."""
        has_password = False
        checked_consents: list[dict] = []
        candidates: list[tuple[object, dict]] = []
        for index, frame in enumerate(self.page.frames):
            if frame.is_detached() or (index and _url_scheme(frame.url) not in _HTTP_SCHEMES):
                continue
            try:
                data = await frame.evaluate(_INSPECT_AUTONOMOUS_SUBMIT_JS, f'f{index}')
            except Exception:  # noqa: BLE001
                continue
            if data.get('has_password_input'):
                has_password = True
            checked_consents.extend(data.get('checked_consents') or [])
            for cand in data.get('candidates') or []:
                candidates.append((frame, cand))
        return has_password, checked_consents, candidates

    async def _submit_application(self, args: dict):
        if not self.autonomous:
            raise ToolRefused('submit_not_autonomous')
        if self._submit_called:
            raise ToolRefused('submit_already_called')
        summary = str(args.get('summary') or '')[:2000]

        current_url = self.page.url
        egress_hit = check_autonomous_egress_url(current_url)
        if egress_hit is not None:
            self._trip_egress_block(egress_hit, current_url)
            raise ToolRefused('submit_host_disallowed')

        pre_page_text = await self._page_text()
        has_password, checked_consents, frame_candidates = await self._inspect_autonomous_submit_state()
        if is_login_or_account_page(pre_page_text, has_password_input=has_password, url=current_url):
            raise ToolRefused('login_page')

        bad_consents = find_forbidden_checked_consents(checked_consents)
        if bad_consents:
            raise ToolRefused('forbidden_consent_checked')

        chosen_meta = pick_final_submit_candidate([cand for _frame, cand in frame_candidates])
        if chosen_meta is None:
            raise ToolRefused('submit_control_ambiguous')
        chosen_frame = next(frame for frame, cand in frame_candidates if cand['ref'] == chosen_meta['ref'])

        # C2: Check BOTH the frame holding the filled form AND the form's resolved action URL.
        frame_url = str(getattr(chosen_frame, 'url', '') or chosen_meta.get('frame_url') or current_url)
        form_action_url = str(chosen_meta.get('form_action') or frame_url)
        for dest_url in (frame_url, form_action_url):
            dest_egress = check_autonomous_egress_url(dest_url)
            if dest_egress is not None:
                self._trip_egress_block(dest_egress, dest_url)
                raise ToolRefused('submit_host_disallowed')
            if not host_allowed_for_submit(dest_url, self.start_url):
                self._log_guard('submit_host_mismatch', dest_url)
                raise ToolRefused('submit_host_mismatch')

        pre_frame_text = await self._frame_text(chosen_frame)
        if is_login_or_account_page(pre_frame_text, has_password_input=has_password, url=frame_url):
            raise ToolRefused('login_page')

        locator = chosen_frame.locator(f'[data-radius-submit-ref="{chosen_meta["ref"]}"]').first
        label = _preview(chosen_meta.get('text') or 'submit', 60)

        if not self._can_live_post():
            self._submit_called = True
            self._finished = True
            self.autonomous_outcome = 'dry_run_done'
            self.summary = summary or f'Dry run: would submit via "{label}".'
            self.autonomous_reason = self.summary
            self.log('agent', f'Dry run: would submit via "{label}".')
            await self._capture_screenshot()
            self._agent_active = False
            return {'mode': 'dry_run', 'would_submit': True, 'control': label}

        # Re-verify claim ownership right before clicking (A4).
        await self._verify_live_claim()
        # Round 5 (2.6) + Round 10 (R9-F4) + Round 11 (R9-F2c): re-check eligibility immediately
        # before the click as an extra early stop (leaving first_request_rejected=False). This NEVER
        # sets post_allowed or skips the route hold; the first possibly submitting request in _route
        # always runs the eligibility hold again.
        if self._on_before_submit is not None:
            still_eligible = await self._run_eligibility_recheck(timeout=self._first_post_check_timeout)
            if self._is_terminal_or_closing():
                self._submit_called = True
                self._agent_active = False
                return {'mode': 'live', 'submitted': False, 'confirmed': False, 'eligibility_changed': True}
            if not still_eligible:
                self._submit_called = True
                self._finished = True
                self.autonomous_outcome = 'needs_manual'
                self.autonomous_reason = 'eligibility_changed'
                self.summary = 'Eligibility changed before the submit click; nothing was submitted.'
                self._log_guard('eligibility_changed')
                await self._capture_screenshot()
                self._agent_active = False
                return {'mode': 'live', 'submitted': False, 'confirmed': False, 'eligibility_changed': True}

        self._submit_called = True
        self._submit_committed = True
        # Round 6 (8): mark the form's ancestors so the confirmation region can be found again.
        region_token = await self._mark_confirmation_region(chosen_frame, chosen_meta['ref'])
        self._post_allowed_until = time.monotonic() + 20.0
        pre_url = current_url
        pre_frame_url = frame_url

        # A5: Dispatch EXACTLY ONE click with NO retry fallback; on timeout/error evaluate outcome as in A3.
        # Round 5 (2.8): browser exceptions are logged as fixed reason codes only.
        try:
            await locator.click(timeout=6000)
        except Exception:  # noqa: BLE001
            self._finished = True
            if not (self._egress_blocked and self.autonomous_outcome is not None):
                if self.non_get_requests > 0:
                    self.autonomous_outcome = 'uncertain'
                    self.summary = summary or 'Submit click failed or timed out after a request left.'
                    self.autonomous_reason = 'submit_click_error_after_post'
                else:
                    self.autonomous_outcome = 'transient_error'
                    self.summary = summary or 'Submit click failed before any request left.'
                    self.autonomous_reason = 'submit_click_error'
                self._log_guard(self.autonomous_reason)
                await self._capture_screenshot()
            self._agent_active = False
            return {
                'mode': 'live',
                'submitted': self.non_get_requests > 0,
                'confirmed': False,
                'uncertain': self.autonomous_outcome == 'uncertain',
                'url': self.page_url,
            }

        self.log('click', f'Submitted via "{label}"')
        if self._egress_blocked and self.autonomous_outcome is not None:
            self._finished = True
            self._agent_active = False
            return {
                'mode': 'live',
                'submitted': self.non_get_requests > 0,
                'confirmed': False,
                'uncertain': self.autonomous_outcome == 'uncertain',
                'url': self.page_url,
            }
        try:
            await self._settle(8000)
            if self._egress_blocked and self.autonomous_outcome is not None:
                self._finished = True
                self._agent_active = False
                return {
                    'mode': 'live',
                    'submitted': self.non_get_requests > 0,
                    'confirmed': False,
                    'uncertain': self.autonomous_outcome == 'uncertain',
                    'url': self.page_url,
                }
            await asyncio.sleep(1.5)
            if self._egress_blocked and self.autonomous_outcome is not None:
                self._finished = True
                self._agent_active = False
                return {
                    'mode': 'live',
                    'submitted': self.non_get_requests > 0,
                    'confirmed': False,
                    'uncertain': self.autonomous_outcome == 'uncertain',
                    'url': self.page_url,
                }
            await self._capture_screenshot()
            post_url = self.page.url
            # Round 6 (8): the diff is computed only within the frame that held the form: the
            # form's container (the form and what sits next to it), or, when the form was
            # detached, its nearest surviving ancestor, or the frame body when none survives (the
            # frame navigated). Text from other frames is ignored; a detached frame has no region.
            region_post = await self._confirmation_region_text(chosen_frame, region_token)
            region_pre_url = pre_frame_url
            region_post_url = str(getattr(chosen_frame, 'url', '') or post_url)
            confirmed = detect_submission_confirmation(pre_frame_text, region_pre_url, region_post, region_post_url)
        except Exception:  # noqa: BLE001
            self._finished = True
            if not (self._egress_blocked and self.autonomous_outcome is not None):
                if self.non_get_requests > 0:
                    self.autonomous_outcome = 'uncertain'
                    self.summary = summary or 'Error while checking for a confirmation after submitting.'
                    self.autonomous_reason = 'post_submit_check_error'
                else:
                    self.autonomous_outcome = 'transient_error'
                    self.summary = summary or 'Error after the submit click with no outgoing request.'
                    self.autonomous_reason = 'post_submit_check_error_no_post'
                self._log_guard(self.autonomous_reason)
            self._agent_active = False
            return {
                'mode': 'live',
                'submitted': self.non_get_requests > 0,
                'confirmed': False,
                'uncertain': self.autonomous_outcome == 'uncertain',
                'url': self.page_url,
            }

        self._finished = True
        if self._egress_blocked and self.autonomous_outcome is not None:
            self._agent_active = False
            return {
                'mode': 'live',
                'submitted': self.non_get_requests > 0,
                'confirmed': False,
                'uncertain': self.autonomous_outcome == 'uncertain',
                'url': self.page_url,
            }
        if confirmed:
            self.autonomous_outcome = 'sent'
            self.summary = summary or 'Application submitted and confirmation page detected.'
            self.autonomous_reason = None
            self.log('system', 'Confirmation detected after submit.')
        elif self.non_get_requests > 0:
            self.autonomous_outcome = 'uncertain'
            self.summary = summary or 'Submit clicked, but no new confirmation text was detected.'
            self.autonomous_reason = 'Submitted form without a clear confirmation message; verify in employer portal.'
            self.log('system', 'No new confirmation message detected after submit; marked uncertain.')
        else:
            self.autonomous_outcome = 'needs_manual'
            self.summary = summary or 'Submit clicked, but no non-GET request left the browser.'
            self.autonomous_reason = 'No submission request left the browser after clicking submit.'
            self.log('system', 'No non-GET request left after submit click; marked needs_manual.')
        self._agent_active = False
        return {'mode': 'live', 'submitted': confirmed or self.non_get_requests > 0, 'confirmed': confirmed, 'url': self.page.url}

    async def _guarded_click(self, locator, label):
        info = await locator.evaluate(_CLICK_INFO_JS)
        if await self._is_choice(locator):
            await self._guard_consent_choice(locator, checked=True)
        if is_final_submit(info):
            if self.autonomous:
                self._log_guard('final_submit_click_refused')
            else:
                self.log('guard', f'Stopped before "{_preview(info.get("text") or "submit")}".')
            if self.autonomous:
                raise ToolRefused('submit_use_tool')
            raise ToolRefused('submit_refused')
        # Interactive and authorised live runs allow a brief post window for approved step clicks;
        # dry_run and pre-authorisation no_post NEVER allow non-GET requests.
        if not self.autonomous or self._can_live_post():
            self._post_allowed_until = time.monotonic() + POST_AFTER_CLICK_SECONDS
        action_hosts: set[str] = set()
        for candidate_url in (info.get('frame_url'), info.get('form_action'),
                              getattr(getattr(self, 'page', None), 'url', ''), self.page_url):
            h = _diagnostic_host(candidate_url)
            if h:
                action_hosts.add(h)
        self._last_action_hosts = action_hosts
        self._last_action_at = time.monotonic()
        self._dry_run_step_blocked_post = False
        try:
            await locator.click(timeout=6000)
        except Exception:  # noqa: BLE001 - overlays or zero-size wrappers; click via the DOM
            await locator.evaluate('el => el.click()')
        clicked_text = _preview(info.get('text') or label)
        self.log('click', clicked_text)
        await self._settle(4000)
        if self.autonomous and not self._can_live_post():
            if self._dry_run_get_form_blocked:
                return
            if self._dry_run_step_blocked_post:
                await self._end_dry_run_at_post_step()
                return
            if _STEP_WORDS.search(str(info.get('text') or label or '')):
                self._step_number += 1

    async def _by_text(self, text: str, exact: bool):
        """First visible element with ``text`` in any frame of the current page."""
        for frame in self.page.frames:
            if frame.is_detached():
                continue
            candidates = [frame.get_by_role('button', name=text, exact=exact),
                          frame.get_by_role('link', name=text, exact=exact),
                          frame.get_by_text(text, exact=exact)]
            for candidate in candidates:
                try:
                    count = min(await candidate.count(), 10)
                except Exception:  # noqa: BLE001 - frame navigated away
                    break
                for index in range(count):
                    element = candidate.nth(index)
                    if await element.is_visible():
                        return element
        raise ToolRefused('text_not_found')

    async def _focused_is_final(self):
        try:
            info = await self.page.evaluate(
                '() => { const el = document.activeElement; if (!el) return null; '
                'const s = el.form || document; return {text: el.innerText || el.value || "", '
                'type: (el.getAttribute("type") || "").toLowerCase(), filled: [...s.querySelectorAll('
                '"input,textarea,select")].filter(f => !/^(hidden|submit|button|search|checkbox|radio|file)$/i'
                '.test(f.type || "") && f.value && f.value.trim()).length, tag: el.tagName}; }')
        except Exception:  # noqa: BLE001
            return False
        if not info:
            return False
        if info.get('tag') == 'INPUT' and info.get('type') not in {'submit', 'button', 'image'}:
            # Enter in a text field submits the enclosing form.
            return info.get('filled', 0) >= 2
        return is_final_submit(info)

    async def _is_choice(self, locator):
        return await locator.evaluate(
            "el => /^(checkbox|radio)$/i.test(el.type || '') || /^(checkbox|switch|radio)$/.test(el.getAttribute('role') || '')"
            " || !!el.querySelector?.('input[type=checkbox]')")

    async def _full_label(self, locator):
        return await locator.evaluate(
            "el => [...(el.labels || [])].map(l => l.textContent).join(' ') + ' ' + (el.getAttribute('aria-label') || '')"
            " + ' ' + (el.closest('label')?.textContent || '') + ' ' + (el.innerText || '')")

    async def _label(self, locator):
        try:
            return _preview(await locator.evaluate(
                "el => (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute('aria-label')"
                " || el.placeholder || el.name || el.innerText || el.tagName"), 60)
        except Exception:  # noqa: BLE001
            return 'field'

    async def _field_state(self, locator):
        try:
            return await locator.evaluate(
                "el => ({value: el.type === 'password' ? '(set)' : (el.isContentEditable ? el.innerText : "
                "(el.tagName === 'SELECT' ? (el.selectedOptions[0]?.label || '') : el.value))?.slice(0, 300), "
                "checked: el.checked, error: el.validationMessage || ''})")
        except Exception:  # noqa: BLE001 - the element may be gone after navigation
            return {'note': 'The page changed. Call observe.'}

    async def _observe(self, text_offset: int):
        await self._settle(3000)
        page = self.page
        self._refs = {}
        frames = []
        for index, frame in enumerate(page.frames):
            if frame.is_detached() or (index and _url_scheme(frame.url) not in _HTTP_SCHEMES):
                continue
            try:
                data = await frame.evaluate(_OBSERVE_JS, [f'f{index}e', MAX_FIELDS])
            except Exception:  # noqa: BLE001 - cross-process frame not ready, etc.
                continue
            for group in ('fields', 'buttons', 'links'):
                for item in data[group]:
                    self._refs[item['ref']] = frame
            if index == 0 or data['fields'] or data['buttons']:
                frames.append({'frame': index, 'url': frame.url[:200], **data})
        try:
            text = await page.evaluate('() => document.body ? document.body.innerText : ""')
        except Exception:  # noqa: BLE001
            text = ''
        text = re.sub(r'\n\s*\n+', '\n', text)
        chunk = text[text_offset:text_offset + TEXT_CHUNK]
        tabs = []
        for index, other in enumerate(p for p in self.browser_context.pages if not p.is_closed()):
            tabs.append({'index': index, 'url': other.url[:200], 'current': other is page})
        return {'url': page.url, 'title': self.page_title, 'tabs': tabs,
                'text': chunk, 'text_offset': text_offset, 'text_total': len(text),
                'frames': frames}

    # --- Codex ----------------------------------------------------------------------------

    def _run_agent(self, instruction: str):
        from hiring_scraper.app import codex_runtime
        try:
            self.log('system', 'Codex started filling in the form.')
            mcp_command = [sys.executable, '-m', 'hiring_scraper.app.apply_mcp', self.socket_path]
            if self.autonomous:
                mcp_command.append('--autonomous')
            prompt = (build_autonomous_prompt(self.context, sorted(self.files), mode=self.autonomous_mode)
                      if self.autonomous
                      else build_prompt(self.context, sorted(self.files), instruction))
            codex_runtime.run_tool_agent(
                prompt,
                mcp_command=mcp_command,
                on_event=self._agent_event, timeout=AGENT_SECONDS, cancelled=self._closing.is_set,
                started=lambda process: setattr(self, '_agent_process', process),
                model=os.environ.get('RADIUS_APPLY_MODEL') or None)
            if self.state == 'filling' and not getattr(self, '_finished', False):
                # The turn ended without `finish` (e.g. the tools could not start). Never
                # present an unfinished run as ready for review.
                self.state = 'user'
                self.message = 'Codex stopped before finishing. Check the form, continue by hand or let Codex continue.'
                self.log('system', 'Codex ended without finishing the form.')
                if self.autonomous and self.autonomous_outcome is None:
                    if self.autonomous_mode == 'live':
                        self.autonomous_outcome = 'uncertain' if self.non_get_requests > 0 else 'transient_error'
                    else:
                        self.autonomous_outcome = 'needs_manual'
                    self.autonomous_reason = 'Codex ended without completing the application.'
            elif self.state == 'filling':
                self.state = 'review'
                self.message = ('Codex needs your help with a few fields.' if self.needs_user
                                else 'Filled. Review every field, then submit it yourself.')
        except Exception as error:  # noqa: BLE001 - leave the browser open for manual work
            detail = getattr(error, 'detail', None) or f'{type(error).__name__}'
            if self.state == 'filling':
                self.state = 'user'
                self.message = f'Codex stopped: {detail} You can continue by hand.'
            if self.autonomous and self.autonomous_outcome is None:
                if self.autonomous_mode == 'live':
                    self.autonomous_outcome = 'uncertain' if self.non_get_requests > 0 else 'transient_error'
                else:
                    self.autonomous_outcome = 'needs_manual'
                self.autonomous_reason = 'agent_stopped'
            if self.autonomous:
                self._log_guard('agent_stopped')
            else:
                self.log('system', f'Codex stopped: {detail}')
        finally:
            self._agent_active = False
            self._agent_process = None

    def _agent_event(self, event: dict):
        item = event.get('item') or {}
        if event.get('type') == 'item.completed' and item.get('type') == 'agent_message' and item.get('text'):
            self.log('agent', item['text'])
        elif event.get('type') == 'item.completed' and item.get('type') == 'mcp_tool_call' and item.get('error'):
            if self.autonomous:
                self._log_guard('tool_error')
            else:
                self.log('system', 'Tool error: ' + str(item['error'].get('message', ''))[:200])


class ToolRefused(Exception):
    """Round 7 (6): fixed-code refusal returned to the agent; never carries page-derived text."""

    def __init__(self, code: str = 'refused'):
        self.code = code if code in TOOL_REFUSAL_MESSAGES else 'refused'
        super().__init__(TOOL_REFUSAL_MESSAGES[self.code])


def _preview(value: str, limit: int = 90) -> str:
    value = ' '.join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + '…'


PROMPT = """You fill in a job application form for the applicant in a live browser, using only the `radius` tools.
The applicant watches the screen and will review and submit the application themselves.

How to work:
1. Call `observe` to see the page: its text, open tabs and every field/button/link with a `ref`.
2. Get to the real application form. On a posting or careers page, click the button or link that opens
   it (e.g. "Apply", "Jetzt bewerben", "Online bewerben"). If observe lists no ref for it, use
   `click_text` with its visible text, `scroll` to reveal it, or `navigate` to its href. Explore the
   site as needed: follow links to the careers page, the job's detail page or the employer's ATS
   (Personio, Workday, SuccessFactors, softgarden, …), switch tabs with `switch_tab`, and `go_back` from
   dead ends. Keep going until you reach the form; do not give up after the first attempt.
3. Fill every field you have facts for: `fill` for text, `select_option` for <select>, `set_checked`
   for checkboxes/radios, `type_text` for autocomplete/combobox inputs (then `observe` and click the
   matching suggestion), `upload_file` with document "cv" or "cover_letter" for file inputs.
4. For multi-step forms, fill the step completely, then click "Next"/"Weiter" and continue.
5. `observe` again after each step to verify values and fix validation errors.
6. When every step you can complete is done (or you are truly blocked), call `finish` exactly once.

Hard rules:
- NEVER submit the application. Do not click "Submit", "Send", "Absenden", "Bewerbung senden" or a final
  "Apply" on a filled form. Radius blocks these clicks; when you reach that point, call `finish`.
- Use only the facts below. Never invent dates, numbers, employers, degrees or answers. If a question has
  no supporting fact, leave it empty and add it to `needs_user`.
- Never change consent, privacy policy, terms, talent-pool or marketing checkboxes, in either direction
  (Radius refuses it). If one is unticked, list it in `needs_user`.
- Keep the applicant's own entries: never clear or overwrite a field that already has a value unless it
  shows a validation error or contradicts the facts. When resuming, only fill what is still empty or wrong.
- If the application form is already open (check `observe`), continue there instead of reopening it.
- If the employer only accepts email applications, say so in `needs_user` with the address and the
  documents the posting asks for.
- Do not create accounts, enter passwords or solve CAPTCHAs. If a login, registration, email code or
  CAPTCHA blocks you, call `finish` and explain it in `needs_user`.
- Cookie banners: choose the most privacy-preserving option ("only necessary"/"reject"), else accept.
- Write free-text answers in the form's language, short and grounded in the facts and the cover letter.
  For a cover-letter / motivation text field, paste the cover letter text.
- Dates: use the format the field shows or expects. Phone numbers: as given.

Job and applicant (JSON):
{context}

Documents you can upload: {documents}
{instruction}"""


AUTONOMOUS_PROMPT = """You fill in and submit a job application form autonomously on the applicant's behalf using only the `radius` tools.
Current mode: {mode}.

How to work:
1. Call `observe` to see the page: its text, open tabs and every field/button/link with a `ref`.
2. Reach the real application form (click "Apply"/"Jetzt bewerben", navigate to the ATS, follow multi-step pages).
3. Fill every required and relevant field using only the facts below: `fill`, `select_option`, `set_checked`, `type_text`, and `upload_file` with "cv" and "cover_letter".
4. `observe` after filling to confirm every required field has a value and there are no validation errors.
5. Once complete, call `submit_application` (no element ref — the session finds and validates the final submit control itself; in dry_run mode this records "would submit" without clicking).
6. If blocked by anything below, call `finish` with the reason in `needs_user` and do NOT call `submit_application`.

Hard rules:
- Use `submit_application` as the ONLY way to submit. Never use `click` on the final submit button.
- Use only the facts below. Never invent dates, numbers, employers, degrees or answers. If a required question has no supporting fact, stop and call `finish`.
- You may tick a consent checkbox ONLY when it is required to submit AND is the employer's data-processing / privacy consent. Talent-pool, newsletter, marketing and job-alert checkboxes MUST stay unticked.
- NEVER create accounts, enter passwords, or solve CAPTCHAs. If login, account creation, email verification code, CAPTCHA, or upload failure blocks you, call `finish` immediately with the explanation in `needs_user`.
- Cookie banners: choose "only necessary"/"reject", else accept.
- Write free-text answers in the form's language, short and grounded in the facts and the cover letter.

Job and applicant (JSON):
{context}

Documents you can upload: {documents}"""


def build_prompt(context: dict, documents: list[str], instruction: str = '') -> str:
    names = {'cv': '"cv" (tailored CV PDF)', 'cover_letter': '"cover_letter" (cover letter PDF)'}
    extra = f'\nThe applicant adds: {instruction.strip()[:1000]}' if instruction.strip() else ''
    return PROMPT.format(context=json.dumps(context, ensure_ascii=False, indent=1),
                         documents=', '.join(names[d] for d in documents if d in names) or 'none', instruction=extra)


def build_autonomous_prompt(context: dict, documents: list[str], *, mode: str = 'dry_run') -> str:
    names = {'cv': '"cv" (tailored CV PDF)', 'cover_letter': '"cover_letter" (cover letter PDF)'}
    return AUTONOMOUS_PROMPT.format(
        mode=mode,
        context=json.dumps(context, ensure_ascii=False, indent=1),
        documents=', '.join(names[d] for d in documents if d in names) or 'none',
    )


@dataclass
class AutonomousFormResult:
    outcome: str  # 'sent' | 'dry_run_done' | 'needs_manual' | 'uncertain' | 'transient_error' | 'stale_claim'
    reason: str | None
    summary: str
    log: list[dict]
    screenshot: bytes | None
    submit_committed: bool
    non_get_requests: int = 0
    websockets_left: int = 0
    first_request_rejected: bool = False


def run_autonomous(*, profile_id: int, job_id: int, url: str, title: str, context: dict,
                   files: dict[str, tuple[str, bytes]], mode: str = 'dry_run',
                   authorised: bool = False, check_claim=None, on_before_submit=None) -> AutonomousFormResult:
    """Run one headless autonomous apply session inside the worker process (no viewer, no WebSocket)."""
    session = ApplySession(
        profile_id=profile_id,
        job_id=job_id,
        url=url,
        title=title,
        context=context,
        files=files,
        autostart=True,
        autonomous=True,
        autonomous_mode=mode,
        authorised=authorised,
        check_claim=check_claim,
        on_before_submit=on_before_submit,
    )
    session.start()
    session._thread.join(timeout=AGENT_SECONDS + 90)
    if session._thread.is_alive():
        session.close()
        session._thread.join(timeout=15)
    with session._lock:
        entries = list(session._log[-80:])
    if not session._browser_started and session._browser_error:
        return AutonomousFormResult(
            outcome='transient_error',
            reason='browser_start_failed',
            summary='',
            log=entries,
            screenshot=session.frame,
            submit_committed=session._submit_committed,
            non_get_requests=session.non_get_requests,
            websockets_left=session.websockets_left,
            first_request_rejected=session.first_request_rejected,
        )
    if session.autonomous_outcome is not None:
        outcome = session.autonomous_outcome
    elif mode == 'live':
        outcome = 'uncertain' if session.non_get_requests > 0 else 'transient_error'
    else:
        outcome = 'needs_manual'
    reason = session.autonomous_reason or ('; '.join(session.needs_user) if session.needs_user else None)
    return AutonomousFormResult(
        outcome=outcome,
        reason=reason,
        summary=session.summary,
        log=entries,
        screenshot=session.frame,
        submit_committed=session._submit_committed,
        non_get_requests=session.non_get_requests,
        websockets_left=session.websockets_left,
        first_request_rejected=session.first_request_rejected,
    )


# --- Registry ---------------------------------------------------------------------------

def create(**kwargs) -> ApplySession:
    with _REGISTRY_LOCK:
        for session in list(_SESSIONS.values()):
            if (session.profile_id, session.job_id) == (kwargs['profile_id'], kwargs['job_id']):
                return session
        if len(_SESSIONS) >= MAX_SESSIONS:
            raise SessionError(429, 'Too many apply sessions are open. Close one first.')
        session = ApplySession(**kwargs)
        _SESSIONS[session.id] = session
    session.start()
    return session


def get(session_id: str) -> ApplySession:
    session = _SESSIONS.get(session_id)
    if session is None:
        raise SessionError(404, 'This apply session has ended.')
    session.touched = time.monotonic()
    return session


def find(profile_id: int, job_id: int) -> ApplySession | None:
    with _REGISTRY_LOCK:
        return next((s for s in _SESSIONS.values() if (s.profile_id, s.job_id) == (profile_id, job_id)), None)
