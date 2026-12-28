from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, replace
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
from urllib.parse import urlsplit

from hiring_scraper.app import agent_browser


class _PlaywrightUnavailableError(Exception):
    pass


PlaywrightError: type[Exception] = _PlaywrightUnavailableError


def _ensure_playwright_error() -> None:
    global PlaywrightError
    if PlaywrightError is _PlaywrightUnavailableError:
        pw_async = sys.modules.get('playwright.async_api')
        if pw_async is not None:
            PlaywrightError = pw_async.Error

LOG = logging.getLogger(__name__)

MAX_SESSIONS = 2
IDLE_SECONDS = 20 * 60
AGENT_SECONDS = 25 * 60
POST_AFTER_CLICK_SECONDS = 10
TEXT_CHUNK = 6000
VIEWPORT = {'width': 1280, 'height': 860}
MAX_LOG = 400
MAX_FIELDS = 220
MAX_FILLED_FIELDS = 100
MAX_FILLED_VALUE = 4000
MAX_FILLED_LABEL = 120

_PROFILE_HANDOFF_FIELDS = (
    ('first_name', 'First name'),
    ('last_name', 'Last name'),
    ('email', 'Email'),
    ('phone', 'Phone'),
    ('street', 'Street'),
    ('house_number', 'House number'),
    ('postal_code', 'Postal code'),
    ('city', 'City'),
    ('country', 'Country'),
    ('linkedin', 'LinkedIn'),
    ('github', 'GitHub'),
    ('portfolio', 'Portfolio'),
    ('website', 'Website'),
)


def profile_handoff_fields(context: dict | None) -> list[dict[str, str]]:
    if not isinstance(context, dict):
        return []
    applicant = context.get('applicant')
    contact = applicant.get('contact') if isinstance(applicant, dict) else None
    fields: list[dict[str, str]] = []
    if isinstance(contact, dict):
        for key, label in _PROFILE_HANDOFF_FIELDS:
            raw = contact.get(key)
            if raw is None:
                continue
            value = ' '.join(str(raw).split()).strip()[:MAX_FILLED_VALUE]
            if value:
                fields.append({'key': f'profile:{key}', 'label': label, 'value': value})
    letter = str(context.get('cover_letter_text') or '').strip()
    if letter:
        fields.append({'key': 'profile:cover_letter', 'label': 'Cover letter', 'value': letter[:MAX_FILLED_VALUE]})
    return fields

_SESSIONS: dict[str, 'ApplySession'] = {}
_REGISTRY_LOCK = threading.Lock()


class SessionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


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

_CAPTCHA_WORDS = re.compile(
    r'captcha|recaptcha|hcaptcha|turnstile|altcha|friendlycaptcha|frc-captcha|not\s+a\s+robot|kein\s+roboter|'
    r'anti.?roboter(?:-verifizierung)?|sicherheitspr(?:ü|ue)fung|sicherheitsabfrage|'
    r'verify\s+you\s+are\s+human|are\s+you\s+human|human\s+verification|'
    r'best(?:ä|ae)tigen\s+sie,\s+dass\s+sie\s+ein\s+mensch|mensch.*bestätig|bot\s+check|anti.?bot|security\s+challenge|datadome',
    re.I,
)
_CAPTCHA_HOSTS = re.compile(
    r'recaptcha|hcaptcha|challenges\.cloudflare\.com|turnstile|altcha|friendlycaptcha|arkoselabs|funcaptcha|geetest|datadome',
    re.I,
)


def is_consent(label: str) -> bool:
    return bool(_CONSENT_WORDS.search(' '.join(str(label or '').split())))


def is_captcha_text(text: str, *, frame_url: str = '') -> bool:
    if frame_url and _CAPTCHA_HOSTS.search(frame_url):
        return True
    return bool(_CAPTCHA_WORDS.search(' '.join(str(text or '').split())))


def is_final_submit(control: dict) -> bool:
    text = ' '.join(str(control.get('text') or '').split())[:200]
    if control.get('filled', 0) < 2:
        return False
    if _STEP_WORDS.search(text) and not re.search(r'\b(absenden|abschicken|submit|send application)\b', text, re.I):
        return False
    if _SUBMIT_WORDS.search(text):
        return True
    return control.get('type') == 'submit' and not text


def _page_key(url: str) -> str:
    page, _, fragment = str(url or '').partition('#')
    routed = f'#{fragment}' if fragment.startswith(('/', '!')) else ''
    return page.rstrip('/') + routed


@dataclass(frozen=True)
class SessionUpload:
    document: str
    name: str
    data: bytes

    @property
    def payload(self) -> dict:
        return {'name': self.name, 'mimeType': 'application/pdf', 'buffer': self.data}


_HOST_CACHE: dict[str, bool] = {}


def _public_host(host: str) -> bool:
    if os.environ.get('RADIUS_APPLY_ALLOW_PRIVATE') == '1':
        return True
    if host in _HOST_CACHE:
        return _HOST_CACHE[host]
    try:
        try:
            addresses = [ipaddress.ip_address(host.strip('[]'))]
        except ValueError:
            addresses = [ipaddress.ip_address(info[4][0].split('%', 1)[0])
                         for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
        allowed = bool(addresses) and all(address.is_global for address in addresses)
    except (OSError, ValueError):
        allowed = False
    if len(_HOST_CACHE) > 2000:
        _HOST_CACHE.clear()
    _HOST_CACHE[host] = allowed
    return allowed


def public_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in {'http', 'https'} and bool(parts.hostname) and not parts.username and not parts.password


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
  const fileHostVisible = (el) => {
    for (let p = el.parentElement, i = 0; p && i < 3; p = p.parentElement, i++) {
      if (/^(form|main|body|html)$/i.test(p.tagName)) break;
      if (shown(p)) return true;
      const s = getComputedStyle(p);
      const hidden = p.matches('[hidden],[aria-hidden="true"]') || s.display === 'none' || s.visibility === 'hidden';
      if (hidden && p.querySelectorAll('input:not([type=hidden]),textarea,select,button').length > 1) return false;
    }
    return false;
  };
  const textOf = (id) => clean(document.getElementById(id)?.innerText || '');
  const labelFor = (el) => {
    const parts = [];
    const own = (node) => {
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
  const collectAll = (root) => {
    const out = [];
    const visit = (node) => {
      if (!node || !node.querySelectorAll) return;
      for (const el of node.querySelectorAll(sel)) out.push(el);
      for (const el of node.querySelectorAll('*')) {
        if (el.shadowRoot) visit(el.shadowRoot);
      }
    };
    visit(root);
    return out;
  };
  const fields = [], buttons = [], links = [];
  for (const el of collectAll(document)) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') continue;
    const choice = tag === 'input' && (type === 'checkbox' || type === 'radio');
    const file = tag === 'input' && type === 'file';
    if (!(shown(el) || (choice && (labelVisible(el) || shown(el.parentElement))) ||
          (file && (labelVisible(el) || fileHostVisible(el))))) continue;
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
      const btn = {ref, text: clean(el.innerText || el.value || el.getAttribute('aria-label') || el.title, 80),
                    type: tag === 'button' ? (type || (el.form ? 'submit' : 'button')) : type,
                    disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
                    filled: filledIn(scope)};
      const dataState = (el.getAttribute('data-state') || '').toLowerCase();
      if (el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-selected') === 'true'
          || ['on', 'checked', 'active', 'selected'].includes(dataState)) {
        btn.pressed = true;
      }
      buttons.push(btn);
      continue;
    }
    const item = {ref, kind: role || (tag === 'input' ? (type || 'text') : tag), label: labelFor(el)};
    const group = groupFor(el); if (group && group !== item.label) item.group = group;
    if (file || item.label.length < 3 || /^(datei|file|upload|hochladen|ausw|choose|browse|select)/i.test(item.label)) {
      for (let p = el.parentElement, i = 0; p && i < 4; p = p.parentElement, i++) {
        const t = clean(p.innerText, 160);
        if (t && t !== item.label) { item.context = t; break; }
      }
    }
    if (el.name) item.name = clean(el.name, 80);
    if (el.required || el.getAttribute('aria-required') === 'true') item.required = true;
    if (el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true') item.disabled = true;
    if (el.readOnly || el.getAttribute('aria-readonly') === 'true') item.readonly = true;
    if (el.dataset && el.dataset.radiusTouched === '1') item.touched = true;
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
      if (!item.value) {
        const container = el.closest('[class*="select"], .chosen-container, .select2-container, [role="combobox"]');
        const display = container && container.querySelector(
          '[class*="singleValue"], [class*="single-value"], .chosen-single span, .select2-selection__rendered'
        );
        if (display && shown(display)) {
          const rendered = clean(display.innerText || display.textContent, 120);
          if (rendered && !/^(?:please select|bitte wählen|bitte ausw|select\b|auswählen)/i.test(rendered)) {
            item.value = rendered;
          }
        }
      }
      if (el.maxLength > 0) item.max_length = el.maxLength;
      if (role === 'combobox' || el.getAttribute('aria-autocomplete') || el.getAttribute('list')) item.autocomplete = true;
    }
    const customMissing = !el.required && item.required &&
      (file ? !item.files.length : typeof item.checked === 'boolean' ? !item.checked : !item.value);
    const nativeMsg = clean(el.validationMessage || '', 120);
    if (nativeMsg && !item.disabled) item.native_error = nativeMsg;
    const message = nativeMsg || (el.getAttribute('aria-invalid') === 'true' ? 'Invalid value.' : '') ||
      (customMissing ? 'Required answer is missing.' : '');
    if (message && !item.disabled && !item.readonly) item.error = clean(message, 120);
    if (fields.length < maxFields) fields.push(item);
  }
  const key = /bewerb|apply|application|karriere|career|stelle|job|position|kontakt|contact|mailto:/i;
  const rank = (item) => key.test((item.text || '') + ' ' + (item.href || '')) ? 0 : 1;
  links.sort((a, b) => rank(a) - rank(b));
  buttons.sort((a, b) => rank(a) - rank(b));
  return {fields, buttons: buttons.slice(0, 150), links: links.slice(0, 150)};
}
"""

_VISIBLE_TEXT_JS = r"""
() => {
  if (!document.body) return '';
  const chunks = [];
  const skipTag = (tag) => /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|SVG|HEAD)$/.test(tag);
  const isVisibleEl = (el) => {
    if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) return false;
    if (el !== document.body && el.getClientRects().length === 0) return false;
    return true;
  };
  const walk = (node) => {
    if (!node) return;
    if (node.nodeType === Node.TEXT_NODE) {
      const value = (node.nodeValue || '').replace(/\s+/g, ' ').trim();
      if (value) chunks.push(value);
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE && node.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) return;
    if (node.nodeType === Node.ELEMENT_NODE) {
      if (skipTag(node.tagName) || !isVisibleEl(node)) return;
      if (node.shadowRoot) walk(node.shadowRoot);
    }
    for (const child of node.childNodes) walk(child);
  };
  walk(document.body);
  return chunks.join('\n');
}
"""

_CLICK_INFO_JS = r"""
(el) => {
  el = el.closest('button,a,summary,[role=button],[role=link],[role=menuitem],input,[onclick]') || el;
  const scope = el.form || el.closest('form') || document;
  const filled = [...scope.querySelectorAll('input,textarea,select')].filter((f) =>
    !/^(hidden|submit|button|search|checkbox|radio|file)$/i.test(f.type || '') && f.value && f.value.trim()).length;
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  return {text: (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').trim(),
          type: tag === 'button' ? (type || (el.form ? 'submit' : 'button')) : type, filled};
}
"""

_CAPTCHA_INFO_JS = r"""
el => ({
  frameUrl: location.href,
  label: [...(el.labels || [])].map(l => l.textContent).join(' '),
  aria: el.getAttribute('aria-label') || '',
  id: el.id || '',
  name: el.name || '',
  placeholder: el.placeholder || '',
  title: el.title || '',
  cls: typeof el.className === 'string' ? el.className : '',
  text: el.innerText || '',
  closest: el.closest(
    '[class*="captcha" i],[id*="captcha" i],[class*="turnstile" i],[id*="turnstile" i],' +
    '[class*="altcha" i],[id*="altcha" i],[class*="datadome" i],[id*="datadome" i]'
  ) ? 'captcha' : '',
})
"""

_PROBE_DOM_AT_POINT_JS = r"""
([x, y, hintId, hintName, hintRole, tagToken]) => {
  const deepElementsAt = (root, px, py) => {
    const seen = new Set();
    const out = [];
    const stack = (root.elementsFromPoint ? root.elementsFromPoint(px, py) : []) || [];
    for (const el of stack) {
      if (!seen.has(el)) { seen.add(el); out.push(el); }
      let cur = el;
      while (cur && cur.shadowRoot && cur.shadowRoot.elementsFromPoint) {
        const inner = cur.shadowRoot.elementsFromPoint(px, py) || [];
        let next = null;
        for (const sub of inner) {
          if (!seen.has(sub)) { seen.add(sub); out.push(sub); if (!next && sub !== cur) next = sub; }
        }
        if (!next) break;
        cur = next;
      }
    }
    return out;
  };
  const roleMatches = (el, role) => {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const r = (el.getAttribute('role') || '').toLowerCase();
    if (!role) return false;
    if (r === role) return true;
    if (role === 'button') return tag === 'button' || (tag === 'input' && /^(submit|button|reset|image)$/.test(type));
    if (role === 'link') return tag === 'a';
    if (role === 'checkbox') return tag === 'input' && type === 'checkbox';
    if (role === 'radio') return tag === 'input' && type === 'radio';
    if (role === 'combobox') return tag === 'select' || (tag === 'input' && (r === 'combobox' || el.hasAttribute('aria-autocomplete')));
    if (role === 'textbox') return tag === 'textarea' || (tag === 'input' && !/^(checkbox|radio|submit|button|file|hidden)$/.test(type)) || el.isContentEditable;
    if (role === 'spinbutton') return tag === 'input' && /^(date|number|time|datetime-local|month|week)$/.test(type);
    if (role === 'option') return tag === 'option' || r === 'option';
    return false;
  };
  let target = null;
  if (hintId) {
    target = document.getElementById(hintId);
  }
  if (!target && Number.isFinite(x) && Number.isFinite(y)) {
    const hits = deepElementsAt(document, x, y);
    if (hintName) target = hits.find(el => el.getAttribute('name') === hintName) || null;
    if (!target && hintRole) target = hits.find(el => roleMatches(el, hintRole)) || null;
    if (!target) target = hits.find(el => /^(input|select|textarea|button|a|label)$/i.test(el.tagName)) || hits[0] || null;
  }
  if (!target && hintName) {
    target = document.querySelector(`[name="${CSS.escape(hintName)}"]`);
  }
  if (!target) return null;
  if (tagToken) target.setAttribute('data-radius-ab-probe', tagToken);
  const ctrl = target.closest('button,a,summary,[role=button],[role=link],[role=menuitem],input,select,textarea,[onclick]') || target;
  const scope = ctrl.form || ctrl.closest('form') || document;
  const filled = [...scope.querySelectorAll('input,textarea,select')].filter((f) =>
    !/^(hidden|submit|button|search|checkbox|radio|file)$/i.test(f.type || '') && f.value && f.value.trim()).length;
  const tag = ctrl.tagName.toLowerCase();
  const type = (ctrl.getAttribute('type') || '').toLowerCase();
  const isChoice = /^(checkbox|radio)$/i.test(type) || /^(checkbox|switch|radio)$/.test(ctrl.getAttribute('role') || '')
    || !!ctrl.querySelector?.('input[type=checkbox]');
  const fullLabel = ([...(ctrl.labels || [])].map(l => l.textContent).join(' ') + ' ' +
    (ctrl.getAttribute('aria-label') || '') + ' ' +
    (ctrl.closest('label')?.textContent || '') + ' ' +
    (ctrl.innerText || '')).replace(/\s+/g, ' ').trim();
  const closestCaptcha = ctrl.closest(
    '[class*="captcha" i],[id*="captcha" i],[class*="turnstile" i],[id*="turnstile" i],' +
    '[class*="altcha" i],[id*="altcha" i],[class*="datadome" i],[id*="datadome" i]'
  ) ? 'captcha' : '';
  return {
    frameUrl: location.href,
    tag,
    type: tag === 'button' ? (type || (ctrl.form ? 'submit' : 'button')) : type,
    text: (ctrl.innerText || ctrl.value || ctrl.getAttribute('aria-label') || ctrl.title || '').trim(),
    hasForm: !!(ctrl.form || ctrl.closest('form')),
    hasPasswordInForm: !!(ctrl.form || ctrl.closest('form'))?.querySelector('input[type=password]'),
    filled,
    isChoice,
    isFileInput: tag === 'input' && type === 'file',
    isSelect: tag === 'select',
    autocomplete: ctrl.getAttribute('role') === 'combobox' || !!ctrl.getAttribute('aria-autocomplete') || !!ctrl.getAttribute('list'),
    fullLabel,
    id: ctrl.id || '',
    name: ctrl.name || '',
    cls: typeof ctrl.className === 'string' ? ctrl.className : '',
    closestCaptcha,
    validationMessage: (ctrl.validationMessage || '').slice(0, 120),
    value: type === 'password' ? (ctrl.value ? '(set)' : '') : (
      ctrl.isContentEditable ? ctrl.innerText : (tag === 'select' ? (ctrl.selectedOptions[0]?.label || '') : (ctrl.value || ''))
    ).slice(0, 300),
    checked: typeof ctrl.checked === 'boolean' ? ctrl.checked : (ctrl.getAttribute('aria-checked') === 'true' ? true : undefined),
    pressed: ctrl.getAttribute('aria-pressed') === 'true' || ctrl.getAttribute('aria-selected') === 'true'
      || ['on', 'checked', 'active', 'selected'].includes((ctrl.getAttribute('data-state') || '').toLowerCase()),
  };
}
"""

_SET_DATE_INPUT_JS = r"""
(el, isoDate) => {
  const input = (el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'date')
    ? el
    : (el.closest('label')?.querySelector('input[type="date"]')
       || el.parentElement?.querySelector('input[type="date"]'));
  if (!input) return null;
  const proto = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
  if (proto && proto.set) {
    proto.set.call(input, isoDate);
  } else {
    input.value = isoDate;
  }
  input.dataset.radiusTouched = '1';
  input.dispatchEvent(new Event('input', {bubbles: true}));
  input.dispatchEvent(new Event('change', {bubbles: true}));
  return input.value;
}
"""


class ApplySession:
    def __init__(self, *, profile_id: int, job_id: int, url: str, title: str, context: dict,
                 files: dict[str, tuple[str, bytes]], autostart: bool = True,
                 document_labels: dict[str, str] | None = None,
                 allow_email_send: bool = False, smtp_configured: bool = False,
                 email_defaults: dict[str, str] | None = None, email_sender=None,
                 own_emails: frozenset[str] = frozenset(),
                 backend: str | None = None):
        self.id = secrets.token_urlsafe(18)
        self.profile_id, self.job_id, self.start_url, self.job_title = profile_id, job_id, url, title
        self.context, self.files, self.autostart = context, files, autostart
        self.backend: str = (backend or '').strip().lower().replace('_', '-')
        self._ab: agent_browser.AgentBrowserClient | None = None
        self._ab_refs: dict[str, agent_browser.SnapshotRefInfo] = {}
        self._ab_overlay_open: bool = False
        self._ab_snapshot_gen: int = 0
        self._target_id: str | None = None
        self.document_labels: dict[str, str] = dict(document_labels or {})
        self._default_keys: list[str] | None = None
        self.smtp_configured = bool(smtp_configured)
        self.allow_email_send = bool(allow_email_send and self.smtp_configured)
        self.email_defaults: dict[str, str] = {
            'subject': str((email_defaults or {}).get('subject') or ''),
            'body': str((email_defaults or {}).get('body') or ''),
        }
        self.email_sender = email_sender
        self.own_emails: frozenset[str] = frozenset(addr.casefold() for addr in own_emails)
        self.email_draft: dict | None = None
        self.email_send: dict | None = None
        self._email_send_lock = threading.Lock()
        self._page_emails: list[str] = []
        self._filled_form_fields = 0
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
        self._filled_fields: list[dict[str, str]] = []
        self._profile_fields: list[dict[str, str]] = profile_handoff_fields(context)
        self.frame: bytes | None = None
        self.frame_seq = 0
        self.frame_size = (VIEWPORT['width'], VIEWPORT['height'])
        self.loop: asyncio.AbstractEventLoop | None = None
        self._closing = threading.Event()
        self._agent_process: subprocess.Popen | None = None
        self._agent_thread: threading.Thread | None = None
        self._chooser = None
        self._agent_active = False
        self._refs: dict[str, object] = {}
        self._post_allowed_until = 0.0
        self._target_http_status: int | None = None
        self._target_pages: set[str] = {_page_key(url)}
        self._uploads: dict[str, SessionUpload] = {}
        self._last_agent_message: str = ''
        self.stopped_without_finish: bool = False
        self._folder = Path(tempfile.mkdtemp(prefix='radius-apply-', dir='/tmp' if os.path.isdir('/tmp') else None))
        self._folder.chmod(0o700)
        self.socket_path = str(self._folder / 'tools.sock')
        self._thread = threading.Thread(target=self._run, name=f'apply-{self.id[:6]}', daemon=True)

    def log(self, kind: str, text: str):
        with self._lock:
            self._seq += 1
            self._log.append({'seq': self._seq, 'kind': kind, 'text': text[:600], 'at': time.time()})
            del self._log[:-MAX_LOG]

    def record_filled_field(self, key: str, label: str, value: str) -> None:
        clean_key = str(key or '').strip()[:80]
        if not clean_key:
            return
        clean_value = str(value or '').strip()[:MAX_FILLED_VALUE]
        clean_label = ' '.join(str(label or '').split()).strip()[:MAX_FILLED_LABEL] or 'Field'
        with self._lock:
            existing_index = next((idx for idx, item in enumerate(self._filled_fields) if item['key'] == clean_key), None)
            if not clean_value:
                if existing_index is not None:
                    self._filled_fields.pop(existing_index)
                return
            entry = {'key': clean_key, 'label': clean_label, 'value': clean_value}
            if existing_index is not None:
                self._filled_fields[existing_index] = entry
            else:
                self._filled_fields.append(entry)
                if len(self._filled_fields) > MAX_FILLED_FIELDS:
                    del self._filled_fields[:-MAX_FILLED_FIELDS]

    def get_document(self, document: str) -> tuple[str, bytes]:
        item = self.files.get(str(document or ''))
        if item is None:
            raise SessionError(404, 'Document unavailable.')
        return item

    def snapshot(self, after: int = 0) -> dict:
        pending = self._chooser
        with self._lock:
            entries = [entry for entry in self._log if entry['seq'] > after]
            filled_fields = [dict(item) for item in self._filled_fields]
        return {'id': self.id, 'profile_id': self.profile_id, 'job_id': self.job_id, 'state': self.state,
                'message': self.message, 'summary': self.summary, 'needs_user': self.needs_user,
                'page_url': self.page_url, 'page_title': self.page_title, 'job_title': self.job_title,
                'file_request': pending[0] if pending else None,
                'filenames': {key: value[0] for key, value in self.files.items()},
                'document_labels': dict(self.document_labels),
                'agent_running': self._agent_active, 'documents': self._default_attachment_keys(),
                'filled_fields': filled_fields,
                'profile_fields': [dict(item) for item in self._profile_fields],
                'smtp_configured': self.smtp_configured, 'allow_email_send': self.allow_email_send,
                'email_defaults': dict(self.email_defaults),
                'email_draft': dict(self.email_draft) if self.email_draft else None,
                'email_send': dict(self.email_send) if self.email_send else None,
                'backend': self.backend or None,
                'viewport': {'width': self.frame_size[0], 'height': self.frame_size[1]}, 'log': entries}

    def refresh_documents(self, files: dict[str, tuple[str, bytes]],
                          document_labels: dict[str, str] | None = None,
                          *, default_keys: list[str] | None = None) -> None:
        self.files = dict(files)
        if document_labels is not None:
            self.document_labels = dict(document_labels)
        self._default_keys = list(default_keys) if default_keys is not None else None

    def _default_attachment_keys(self) -> list[str]:
        if self._default_keys is not None:
            return [key for key in self._default_keys if key in self.files]
        return [key for key in ('cv', 'cover_letter') if key in self.files] + sorted(
            key for key in self.files if key not in ('cv', 'cover_letter')
        )

    def _normalize_email_args(self, args: dict, *, strict: bool,
                              from_agent: bool = False) -> tuple[str, str, str, list[str], str]:
        from hiring_scraper.app import auto_apply

        raw_to = str(args.get('to') or '').strip()
        clean_to = auto_apply._employer_address(raw_to) if strict else auto_apply.clean_address(raw_to)
        if not clean_to:
            raise ToolRefused(
                'This address cannot be used for automatic email sending; use prepare_email for applicant review instead.'
                if strict else 'Provide a valid employer email address.'
            )
        if clean_to.casefold() in self.own_emails:
            raise ToolRefused('Recipient address cannot be one of the applicant\'s own email addresses.')
        subject = ' '.join(str(args.get('subject') or '').split()).strip()[:200]
        if not subject:
            subject = (self.email_defaults.get('subject') or f'Application: {self.job_title}').strip()[:200]
        default_body = (self.email_defaults.get('body') or '').strip()
        body = str(args.get('body') or '').strip()
        if from_agent:
            posting = str((self.context.get('job') or {}).get('description') or '')
            body = default_body or auto_apply.drop_unrequested_terms(body, posting)
        if not body:
            body = default_body
        if not body:
            raise ToolRefused('Provide an email message body (or prepare a cover letter first).')
        if len(body) > 20_000:
            raise ToolRefused('Email body is too long (maximum 20,000 characters).')
        raw_attachments = args.get('attachments')
        default_keys = self._default_attachment_keys()
        if raw_attachments is None or (from_agent and raw_attachments == []):
            selected = list(default_keys)
        elif isinstance(raw_attachments, list):
            selected = []
            for item in raw_attachments:
                key = str(item or '').strip()
                if key not in self.files:
                    raise ToolRefused(f'Unknown attachment key {key!r}. Available: {default_keys or "none"}.')
                if key not in selected:
                    selected.append(key)
        else:
            raise ToolRefused('attachments must be a list of document keys.')
        if strict and 'cv' in self.files and 'cv' not in selected:
            raise ToolRefused('Include "cv" in attachments when sending an application email.')
        if strict and 'cover_letter' in self.files and 'cover_letter' not in selected:
            raise ToolRefused('Include "cover_letter" in attachments when sending an application email.')
        if from_agent:
            for key in default_keys:
                if key not in selected:
                    selected.append(key)
        reason = ' '.join(str(args.get('reason') or '').split()).strip()[:400]
        return clean_to, subject, body, selected, reason

    def send_prepared_email(self, *, to: str, subject: str, body: str,
                            attachments: list[str] | None = None,
                            sent_by: str = 'user', strict: bool = False) -> dict:
        from hiring_scraper.app import auto_apply

        if not self.smtp_configured or self.email_sender is None:
            raise SessionError(422, 'SMTP is not configured on the server. Configure RADIUS_APPLY_SMTP_* first.')
        try:
            clean_to, clean_subject, clean_body, selected, _ = self._normalize_email_args(
                {'to': to, 'subject': subject, 'body': body, 'attachments': attachments},
                strict=strict,
            )
        except ToolRefused as error:
            raise SessionError(422, str(error)) from None

        with self._email_send_lock:
            current = self.email_send
            if current is not None and current.get('status') in {'sending', 'sent', 'uncertain'}:
                if current['status'] == 'sent':
                    raise SessionError(409, f'Application email was already sent to {current.get("to")}.')
                if current['status'] == 'uncertain':
                    raise SessionError(409, 'Email delivery outcome is uncertain. Check your Sent mailbox before retrying.')
                raise SessionError(409, 'Application email is already being sent.')
            self.email_draft = {
                'to': clean_to,
                'subject': clean_subject,
                'body': clean_body,
                'attachments': selected,
                'reason': (self.email_draft or {}).get('reason') or '',
                'source': (self.email_draft or {}).get('source') or sent_by,
            }
            self.email_send = {
                'status': 'sending',
                'to': clean_to,
                'subject': clean_subject,
                'sent_at': None,
                'sent_by': sent_by,
                'attachments': selected,
                'message': f'Sending application email to {clean_to}…',
                'sent_copy_folder': None,
            }

        try:
            result = self.email_sender(clean_to, clean_subject, clean_body, selected, strict=strict)
        except auto_apply.InteractiveEmailError as error:
            with self._email_send_lock:
                self.email_send = {
                    'status': 'failed',
                    'to': clean_to,
                    'subject': clean_subject,
                    'sent_at': None,
                    'sent_by': sent_by,
                    'attachments': selected,
                    'message': error.message,
                    'sent_copy_folder': None,
                }
            self.log('guard', f'Email not sent ({error.message})')
            raise SessionError(error.status, error.message) from None
        except Exception as error:
            message = f'Could not send email ({type(error).__name__}).'
            with self._email_send_lock:
                self.email_send = {
                    'status': 'failed',
                    'to': clean_to,
                    'subject': clean_subject,
                    'sent_at': None,
                    'sent_by': sent_by,
                    'attachments': selected,
                    'message': message,
                    'sent_copy_folder': None,
                }
            self.log('guard', message)
            raise SessionError(502, message) from None

        status = str(result.get('status') or 'sent')
        outcome = {
            'status': status,
            'to': result.get('to') or clean_to,
            'subject': result.get('subject') or clean_subject,
            'sent_at': result.get('sent_at'),
            'sent_by': sent_by,
            'attachments': selected,
            'attachment_filenames': list(result.get('attachments') or [self.files[k][0] for k in selected if k in self.files]),
            'message': str(result.get('message') or f'Application email sent to {clean_to}.'),
            'sent_copy_folder': result.get('sent_copy_folder'),
        }
        with self._email_send_lock:
            self.email_send = outcome
        if status == 'sent':
            note = f'Sent application email to {outcome["to"]}'
            if outcome['sent_copy_folder']:
                note += f' (saved copy to {outcome["sent_copy_folder"]})'
            self.log('email', note)
        else:
            self.log('guard', outcome['message'])
        return outcome

    def _detect_fallback_email_draft(self, observed: dict) -> None:
        from hiring_scraper.app import auto_apply

        if self.email_draft is not None or self.email_send is not None:
            return
        texts: list[str] = list(self._page_emails)
        for frame in observed.get('frames') or ():
            for link in frame.get('links') or ():
                href = str(link.get('href') or '')
                if href.lower().startswith('mailto:'):
                    texts.append(href[7:].split('?', 1)[0].strip())
        texts.extend(self.needs_user)
        if self.summary:
            texts.append(self.summary)
        candidate = auto_apply.suggest_email_candidate(texts, self.own_emails)
        if candidate is None and self._filled_form_fields == 0:
            description = str((self.context.get('job') or {}).get('description') or '')
            if description and not auto_apply._EMAIL_FORBIDDEN_RE.search(description):
                candidate = auto_apply.suggest_email_candidate([description], self.own_emails)
        if candidate is None:
            return
        self.email_draft = {
            'to': candidate,
            'subject': (self.email_defaults.get('subject') or f'Application: {self.job_title}').strip()[:200],
            'body': (self.email_defaults.get('body') or '').strip(),
            'attachments': self._default_attachment_keys(),
            'reason': 'Detected employer email address on the posting.',
            'source': 'detected',
        }

    def start(self):
        self._thread.start()

    def close(self):
        if self._closing.is_set():
            return
        self._closing.set()
        self.stop_agent('Session closed.')
        if self.state != 'failed':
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

    def start_agent(self, instruction: str = '', *, allow_email_send: bool | None = None):
        if self._agent_active:
            raise SessionError(409, 'Codex is already filling this form.')
        if self.state in {'starting', 'closed'}:
            raise SessionError(409, 'The browser is not ready yet.')
        if allow_email_send is not None:
            if allow_email_send and not self.smtp_configured:
                raise SessionError(422, 'Configure SMTP in the server environment before allowing email sending.')
            self.allow_email_send = bool(allow_email_send)
        self._chooser = None
        self._agent_active = True
        self.state = 'filling'
        self.message = 'Codex is filling in the form.'
        self.needs_user, self.summary = [], ''
        self._finished = False
        self._last_agent_message = ''
        self.stopped_without_finish = False
        self._agent_thread = threading.Thread(target=self._run_agent, args=(instruction,),
                                              name=f'apply-agent-{self.id[:6]}', daemon=True)
        self._agent_thread.start()

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception as error:
            LOG.warning('Apply session failed: %s', type(error).__name__, exc_info=True)
            self.state = 'failed'
            self.message = f'The browser stopped unexpectedly ({type(error).__name__}).'
        finally:
            self.loop.close()
            self.close()
            if self._ab is not None:
                self._ab.force_cleanup_sync()
            shutil.rmtree(self._folder, ignore_errors=True)

    async def _main(self):
        global PlaywrightError
        from playwright.async_api import Error as _PlaywrightError, async_playwright
        PlaywrightError = _PlaywrightError
        sandbox = os.environ.get('RADIUS_APPLY_CHROMIUM_SANDBOX', '1') != '0'
        backend = self.backend or agent_browser.selected_backend()
        self.backend = backend
        async with async_playwright() as playwright:
            browser = None
            try:
                if backend == 'agent-browser':
                    self._ab = agent_browser.AgentBrowserClient(
                        session_folder=self._folder,
                        session_id=self.id,
                        locale=self.context.get('locale') or 'de-DE',
                        viewport=VIEWPORT,
                        sandbox=sandbox,
                    )
                    cdp_url = await self._ab.start()
                    browser = await playwright.chromium.connect_over_cdp(cdp_url)
                    self.browser_context = browser.contexts[0] if browser.contexts else await browser.new_context(
                        viewport=VIEWPORT, locale=self.context.get('locale') or 'de-DE', accept_downloads=False)
                else:
                    launch_kwargs: dict = {
                        'headless': True,
                        'chromium_sandbox': sandbox,
                        'args': ['--disable-dev-shm-usage', '--no-first-run', '--disable-extensions'],
                    }
                    if not Path(playwright.chromium.executable_path).is_file():
                        fallback_exe = agent_browser.resolve_chromium_executable()
                        if fallback_exe:
                            launch_kwargs['executable_path'] = fallback_exe
                    browser = await playwright.chromium.launch(**launch_kwargs)
                    self.browser_context = await browser.new_context(
                        viewport=VIEWPORT, locale=self.context.get('locale') or 'de-DE', accept_downloads=False)

                await self.browser_context.route('**/*', self._route)
                self.browser_context.on('page', lambda page: asyncio.ensure_future(self._attach_safely(page)))
                server = await asyncio.start_unix_server(self._serve_tools, path=self.socket_path)
                os.chmod(self.socket_path, 0o600)
                if backend == 'agent-browser' and self.browser_context.pages:
                    page = self.browser_context.pages[0]
                    try:
                        await page.set_viewport_size(VIEWPORT)
                    except PlaywrightError:
                        pass
                else:
                    page = await self.browser_context.new_page()
                await self._attach(page)
                response = None
                try:
                    response = await page.goto(self.start_url, wait_until='domcontentloaded', timeout=45_000)
                except PlaywrightError as error:
                    self.log('system', f'The page loaded slowly or partially ({type(error).__name__}).')
                await self._settle()
                self._record_page_status(self.start_url, response)
                self.log('system', 'Application page opened.')
                self.state = 'ready'
                self.message = 'Page ready.'
                if self.autostart:
                    self.start_agent()
                async with server:
                    while not self._closing.is_set():
                        await asyncio.sleep(1)
                        if self.viewers == 0 and time.monotonic() - self.touched > IDLE_SECONDS:
                            self.log('system', 'Closed after inactivity.')
                            break
            finally:
                self.stop_agent('Session closed.')
                try:
                    if getattr(self, '_cdp', None) is not None:
                        await self._cdp.send('Page.stopScreencast')
                        await self._cdp.detach()
                except Exception:
                    pass
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception:
                        pass
                if self._ab is not None:
                    await self._ab.close()

    async def _route(self, route):
        request = route.request
        host = urlsplit(request.url).hostname or ''
        if request.url.startswith(('http://', 'https://')):
            allowed = await asyncio.get_running_loop().run_in_executor(None, _public_host, host)
            if not allowed:
                if request.is_navigation_request():
                    self.log('guard', f'Blocked a non-public address: {host}')
                await route.abort('blockedbyclient')
                return
        if (self._agent_active and request.is_navigation_request() and request.method != 'GET'
                and time.monotonic() > self._post_allowed_until):
            self.log('guard', 'Blocked a form submission while Codex was in control.')
            await route.abort('blockedbyclient')
            return
        await route.continue_()

    async def _attach_safely(self, page):
        try:
            await self._attach(page)
        except PlaywrightError:
            LOG.debug('Could not show a new tab', exc_info=True)

    async def _attach(self, page):
        self._chooser = None
        self.page = page
        if not getattr(page, '_radius_uploads', False):
            page.on('filechooser', self._file_requested)
            page._radius_uploads = True
        try:
            if getattr(self, '_cdp', None) is not None:
                await self._cdp.send('Page.stopScreencast')
                await self._cdp.detach()
        except PlaywrightError:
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
        if self._ab is not None:
            try:
                target_info = await cdp.send('Target.getTargetInfo')
                self._target_id = (target_info.get('targetInfo') or {}).get('targetId')
                await self._ab.sync_tab(self._target_id)
            except Exception:
                LOG.debug('Could not sync agent-browser active tab', exc_info=True)
        page.on('framenavigated', lambda f: self._navigated(page, f))
        page.on('close', lambda _: self._page_closed(page))
        if page is not self.browser_context.pages[0]:
            self.log('system', 'Switched to a new tab.')

    def _navigated(self, page, frame):
        if frame == page.main_frame and page is getattr(self, 'page', None):
            self._chooser = None
            self.page_url = frame.url

    def _page_closed(self, page):
        remaining = [p for p in self.browser_context.pages if p is not page and not p.is_closed()]
        if page is getattr(self, 'page', None) and remaining:
            asyncio.ensure_future(self._attach_safely(remaining[-1]))

    async def _settle(self, ms=6000):
        try:
            await self.page.wait_for_load_state('networkidle', timeout=ms)
        except PlaywrightError:
            pass
        try:
            self.page_title = (await self.page.title())[:200]
            self.page_url = self.page.url
        except PlaywrightError:
            pass

    def _record_page_status(self, url: str, response) -> None:
        if _page_key(url) != _page_key(self.start_url) or response is None:
            return
        self._target_http_status = response.status
        self._target_pages.add(_page_key(self.page.url))

    def _file_requested(self, chooser):
        if chooser.page is self.page and not self._agent_active:
            self._chooser = (secrets.token_urlsafe(16), chooser)

    async def choose_file(self, token, document, data):
        pending = self._chooser
        if not pending or pending[0] != token or self._agent_active or pending[1].page is not self.page:
            raise SessionError(409, 'Click the upload button in the form again.')
        self._chooser = None
        if document == 'cancel':
            return
        if document == 'device':
            filename = 'document.pdf'
        elif document in self.files:
            filename, data = self.files[document]
        else:
            raise SessionError(422, 'Document unavailable.')
        try:
            await pending[1].set_files({'name': filename, 'mimeType': 'application/pdf', 'buffer': data},
                                       timeout=8000)
        except Exception as error:
            raise SessionError(409, 'Could not attach the PDF. Click the upload button again.') from error
        self._uploads[document] = SessionUpload(document, filename, data)
        self.log('upload' if document != 'device' else 'system', f'File selected: {filename}')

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
                    response = {'ok': False, 'error': str(error)}
                except Exception as error:
                    response = {'ok': False, 'error': f'{type(error).__name__}: {str(error)[:300]}'}
                writer.write(json.dumps(response).encode() + b'\n')
                await writer.drain()
        finally:
            writer.close()

    def _locator(self, ref: str):
        frame = self._refs.get(ref)
        if frame is None or not re.fullmatch(r'f\d+e\d+', ref or ''):
            raise ToolRefused(f'Unknown ref {ref!r}. Call observe again to get current refs.')
        return frame.locator(f'[data-radius-ref="{ref}"]').first

    def _is_ab_ref(self, ref: str) -> bool:
        return self._ab is not None and agent_browser.is_ab_ref(ref)

    def _ab_ref_info(self, ref: str) -> agent_browser.SnapshotRefInfo:
        bare = agent_browser.bare_ab_ref(ref)
        info = self._ab_refs.get(bare)
        if info is None:
            raise ToolRefused(
                f'Ref {ref!r} is no longer valid (a dropdown, modal, or page update changed the active refs). '
                'Call observe again to get current refs.'
            )
        return info

    def _write_upload_file(self, filename: str, data: bytes) -> Path:
        uploads_dir = self._folder / 'uploads'
        uploads_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        safe_name = re.sub(r'[\x00-\x1f\x7f/\\]+', '_', str(filename or 'document.pdf')).strip(' .') or 'document.pdf'
        if not safe_name.lower().endswith('.pdf'):
            safe_name += '.pdf'
        path = uploads_dir / safe_name
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    async def _held_uploads(self, element, document: str) -> list[SessionUpload]:
        others = [upload for upload in self._uploads.values() if upload.document != document]
        if not others:
            return []
        attached = await element.evaluate(
            'el => el.multiple ? [...(el.files || [])].map(f => [f.name, f.size]) : []'
        )
        return [upload for upload in others if [upload.name, len(upload.data)] in attached]

    async def _attach_upload(self, element, set_files, upload: SessionUpload) -> dict:
        held = await self._held_uploads(element, upload.document)
        await set_files([item.payload for item in (*held, upload)], timeout=8000)
        self._uploads[upload.document] = upload
        return {'files': [item.name for item in (*held, upload)]} if held else {}

    async def _ab_input_holds_uploads(self, meta: dict, document: str) -> bool:
        if not self._uploads.keys() - {document}:
            return False
        tag_token = f'ab-held-{secrets.token_hex(6)}'
        frame, _dom = await self._probe_ab_dom(meta['snap'], meta['ab'], tag_token=tag_token)
        if frame is None:
            raise ToolRefused('Could not read the files already attached here. Use the f0eN ref of this file input.')
        element = frame.locator(f'[data-radius-ab-probe="{tag_token}"]').first
        try:
            return bool(await self._held_uploads(element, document))
        finally:
            await element.evaluate('el => el.removeAttribute("data-radius-ab-probe")', timeout=2000)

    async def _page_form_stats(self) -> tuple[bool, int]:
        has_form = False
        max_filled = 0
        for frame in getattr(self, 'page', None).frames if getattr(self, 'page', None) else ():
            if frame.is_detached():
                continue
            try:
                stats = await frame.evaluate(
                    "() => ({hasForm: !!document.querySelector('form'), "
                    "filled: [...document.querySelectorAll('input,textarea,select')].filter(f => "
                    "!/^(hidden|submit|button|search|checkbox|radio|file)$/i.test(f.type || '') "
                    "&& f.value && f.value.trim()).length})"
                )
                if isinstance(stats, dict):
                    has_form = has_form or bool(stats.get('hasForm'))
                    max_filled = max(max_filled, int(stats.get('filled') or 0))
            except PlaywrightError:
                continue
        return has_form, max_filled

    async def _probe_ab_dom(self, snap: agent_browser.SnapshotRefInfo, ab_info: dict, *, tag_token: str = ''):
        page = getattr(self, 'page', None)
        if page is None:
            return None, None
        box = ab_info.get('box')
        cx = (box['x'] + box['width'] / 2.0) if box and box['width'] > 0 and box['height'] > 0 else float('nan')
        cy = (box['y'] + box['height'] / 2.0) if box and box['width'] > 0 and box['height'] > 0 else float('nan')
        hint_id = ab_info.get('id') or ''
        hint_name = ab_info.get('name') or ''
        hint_role = (snap.role or ab_info.get('role') or '').lower()

        candidate_frames = []
        if snap.iframe_ref:
            candidate_frames = [f for f in page.frames[1:] if not f.is_detached()]
            if not candidate_frames:
                candidate_frames = [f for f in page.frames if not f.is_detached()]
        else:
            candidate_frames = [page.main_frame] + [f for f in page.frames[1:] if not f.is_detached()]

        for frame in candidate_frames:
            if frame.is_detached():
                continue
            try:
                dom = await frame.evaluate(
                    _PROBE_DOM_AT_POINT_JS,
                    [cx, cy, hint_id, hint_name, hint_role, tag_token],
                )
            except PlaywrightError:
                continue
            if isinstance(dom, dict):
                return frame, dom
        return None, None

    async def _ab_element_metadata(self, ref: str, *, tag_token: str = '') -> dict:
        snap = self._ab_ref_info(ref)
        target = agent_browser.normalize_ab_ref(ref)
        try:
            ab_info = await self._ab.inspect_ref(target)
        except agent_browser.AgentBrowserError as error:
            if error.is_stale_ref:
                raise ToolRefused(
                    f'Ref {ref!r} is no longer valid (a dropdown, modal, or page update changed the active refs). '
                    'Call observe again to get current refs.'
                ) from None
            raise ToolRefused(f'Could not inspect {ref!r}: {error.message}') from None

        frame, dom = await self._probe_ab_dom(snap, ab_info, tag_token=tag_token)
        if dom is None:
            has_form, filled = await self._page_form_stats()
            frame_url = getattr(getattr(self, 'page', None), 'url', '') or ''
        else:
            has_form = bool(dom.get('hasForm'))
            filled = int(dom.get('filled') or 0)
            frame_url = str(dom.get('frameUrl') or '')

        role = (snap.role or ab_info.get('role') or '').lower()
        elem_type = (dom.get('type') if dom else '') or ab_info.get('type') or ''
        text = (dom.get('text') if dom else '') or ab_info.get('text') or snap.name or ''
        full_label = ' '.join(filter(None, (
            dom.get('fullLabel') if dom else '',
            ab_info.get('aria_label') or '',
            snap.name,
            snap.context,
            ab_info.get('text') or '',
        ))).strip()
        label = _preview(snap.name or (dom.get('fullLabel') if dom else '') or ab_info.get('aria_label') or ab_info.get('name') or text or role or 'field', 60)
        is_choice = bool(
            (dom.get('isChoice') if dom else False)
            or role in {'checkbox', 'radio', 'switch'}
            or elem_type in {'checkbox', 'radio'}
        )
        captcha_haystack = ' '.join(filter(None, (
            full_label,
            dom.get('id') if dom else '',
            dom.get('name') if dom else '',
            dom.get('cls') if dom else '',
            dom.get('closestCaptcha') if dom else '',
            ab_info.get('id') or '',
            ab_info.get('name') or '',
            ab_info.get('class') or '',
            ab_info.get('placeholder') or '',
            ab_info.get('title') or '',
        )))
        is_captcha = is_captcha_text(captcha_haystack, frame_url=frame_url)
        if not is_captcha and snap.iframe_ref and getattr(self, 'page', None) is not None:
            if frame is None and any(is_captcha_text('', frame_url=f.url) for f in self.page.frames[1:] if not f.is_detached()):
                is_captcha = True

        return {
            'ref': target,
            'bare_ref': snap.ref,
            'snap': snap,
            'ab': ab_info,
            'frame': frame,
            'dom': dom,
            'role': role,
            'type': elem_type,
            'text': text,
            'label': label,
            'full_label': full_label,
            'is_choice': is_choice,
            'has_form': has_form,
            'has_password_in_form': bool(dom.get('hasPasswordInForm')) if dom else False,
            'filled': filled,
            'is_captcha': is_captcha,
            'is_password': elem_type == 'password',
            'is_file_input': bool(dom.get('isFileInput')) if dom else elem_type == 'file',
            'is_select': bool(dom.get('isSelect')) if dom else False,
            'is_date_part': bool(snap.date_label) or elem_type == 'date',
            'autocomplete': bool(
                (dom.get('autocomplete') if dom else False)
                or ab_info.get('aria_autocomplete')
                or (role == 'combobox' and not (dom.get('isSelect') if dom else False))
            ),
        }

    async def _check_not_captcha_locator(self, locator) -> None:
        info = await locator.evaluate(_CAPTCHA_INFO_JS)
        if not isinstance(info, dict):
            return
        haystack = ' '.join(
            str(info.get(k) or '')
            for k in ('label', 'aria', 'id', 'name', 'placeholder', 'title', 'cls', 'text', 'closest')
        )
        if is_captcha_text(haystack, frame_url=str(info.get('frameUrl') or '')):
            raise ToolRefused(
                'CAPTCHA and anti-bot challenges require the applicant. Stop and call finish with this blocker.'
            )

    async def _check_not_captcha_ab(self, meta: dict) -> None:
        if meta.get('is_captcha'):
            raise ToolRefused(
                'CAPTCHA and anti-bot challenges require the applicant. Stop and call finish with this blocker.'
            )

    async def _ab_field_state(self, ref: str, *, is_password: bool = False, extra: dict | None = None) -> dict:
        target = agent_browser.normalize_ab_ref(ref)
        try:
            results = await self._ab.batch(
                [
                    ['get', 'value', target],
                    ['is', 'checked', target],
                    ['get', 'attr', target, 'aria-pressed'],
                    ['get', 'attr', target, 'aria-selected'],
                    ['get', 'attr', target, 'data-state'],
                ],
                omit_command=True,
                timeout=8.0,
            )
        except agent_browser.AgentBrowserError:
            return {'note': 'The page changed. Call observe.', **(extra or {})}
        if not results or all(not r.get('success') for r in results):
            return {'note': 'The page changed. Call observe.', **(extra or {})}

        def _val(idx: int, key: str = 'value'):
            if idx >= len(results) or not results[idx].get('success'):
                return None
            res = results[idx].get('result')
            return res.get(key) if isinstance(res, dict) else None

        raw_val = _val(0)
        state: dict = {
            'value': '(set)' if is_password else (str(raw_val or '')[:300]),
            'checked': _val(1, 'checked'),
            'error': '',
        }
        pressed = (
            str(_val(2) or '').lower() == 'true'
            or str(_val(3) or '').lower() == 'true'
            or str(_val(4) or '').lower() in {'on', 'checked', 'active', 'selected'}
        )
        if pressed:
            state['pressed'] = True
        if extra:
            state.update(extra)
        return state

    async def _set_date_in_frame(self, frame, locator, iso_date: str) -> str | None:
        try:
            return await locator.evaluate(_SET_DATE_INPUT_JS, iso_date)
        except PlaywrightError:
            return None

    async def _ab_fill_date(self, meta: dict, value: str) -> dict | None:
        iso_date = agent_browser.parse_iso_date(value)
        if not iso_date:
            return None
        tag_token = f'ab-date-{secrets.token_hex(6)}'
        frame, _dom = await self._probe_ab_dom(meta['snap'], meta['ab'], tag_token=tag_token)
        if frame is not None:
            loc = frame.locator(f'[data-radius-ab-probe="{tag_token}"]').first
            try:
                updated = await self._set_date_in_frame(frame, loc, iso_date)
            finally:
                try:
                    await loc.evaluate('el => el.removeAttribute("data-radius-ab-probe")')
                except PlaywrightError:
                    pass
            if updated:
                return {'value': updated, 'error': ''}

        date_label = (meta['snap'].date_label or '').strip().lower()
        frames = [f for f in self.page.frames if not f.is_detached()]
        for cand_frame in frames:
            try:
                updated = await cand_frame.evaluate(
                    """([targetLabel, isoDate]) => {
                      const inputs = [...document.querySelectorAll('input[type="date"]')];
                      if (!inputs.length) return null;
                      let chosen = inputs.length === 1 ? inputs[0] : null;
                      if (!chosen && targetLabel) {
                        chosen = inputs.find(el => {
                          const txt = ([...(el.labels || [])].map(l => l.textContent).join(' ') + ' ' +
                            (el.getAttribute('aria-label') || '') + ' ' + (el.name || '')).toLowerCase();
                          return txt.includes(targetLabel);
                        }) || null;
                      }
                      if (!chosen) return null;
                      const proto = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
                      if (proto && proto.set) proto.set.call(chosen, isoDate);
                      else chosen.value = isoDate;
                      chosen.dataset.radiusTouched = '1';
                      chosen.dispatchEvent(new Event('input', {bubbles: true}));
                      chosen.dispatchEvent(new Event('change', {bubbles: true}));
                      return chosen.value;
                    }""",
                    [date_label, iso_date],
                )
                if updated:
                    return {'value': updated, 'error': ''}
            except PlaywrightError:
                continue
        return None

    async def _ab_click_with_covered_fallback(self, meta: dict) -> None:
        target = meta['ref']
        try:
            await self._ab.run('click', target, timeout=10.0)
            return
        except agent_browser.AgentBrowserError as error:
            if error.is_stale_ref:
                raise ClickNotDelivered(
                    f'Ref {target!r} is no longer valid (a dropdown, modal, or page update changed the active refs). '
                    'Call observe again to get current refs.'
                ) from None
            if not error.is_covered:
                raise ToolRefused(f'Could not click {target!r}: {error.message}') from None

        # Covered control fallback (e.g. Softgarden styled wrapper div over select/control).
        tag_token = f'ab-cov-{secrets.token_hex(6)}'
        frame, _dom = await self._probe_ab_dom(meta['snap'], meta['ab'], tag_token=tag_token)
        if frame is not None:
            loc = frame.locator(f'[data-radius-ab-probe="{tag_token}"]').first
            try:
                await loc.evaluate('el => el.click()')
                return
            finally:
                try:
                    await loc.evaluate('el => el.removeAttribute("data-radius-ab-probe")')
                except PlaywrightError:
                    pass
        raise ClickNotDelivered(f'Control {target!r} is covered by another element. Dismiss any overlay or try select_option.')

    async def _ab_guarded_click(self, meta: dict) -> dict | None:
        await self._check_not_captcha_ab(meta)
        if meta['is_choice'] and is_consent(meta['full_label']):
            raise ToolRefused('This is a consent / talent-pool / marketing choice. Only the applicant decides it.')
        info = {'text': meta['text'], 'type': meta['type'], 'filled': meta['filled']}
        if is_final_submit(info):
            self.log('guard', f'Stopped before "{_preview(info.get("text") or "submit")}". You submit.')
            raise ToolRefused('This control would submit the application. Radius never submits. '
                              'Make sure everything is filled, then call finish.')
        self._post_allowed_until = time.monotonic() + POST_AFTER_CLICK_SECONDS
        await self._ab_click_with_covered_fallback(meta)
        self.log('click', _preview(meta['text'] or meta['label']))
        await self._settle(4000)
        if meta['snap'].in_overlay:
            return {'note': 'Dropdown/menu option selected; call observe to refresh page refs.'}
        return None

    async def _ab_upload_file(self, meta: dict, upload: SessionUpload) -> dict:
        await self._check_not_captcha_ab(meta)
        if meta['is_choice'] and is_consent(meta['full_label']):
            raise ToolRefused('This is a consent / talent-pool / marketing choice. Only the applicant decides it.')
        info = {'text': meta['text'], 'type': meta['type'], 'filled': meta['filled']}
        if is_final_submit(info) or re.search(
            r'\b(submit|send|absenden|abschicken|senden|einreichen|übermitteln)\b', info.get('text') or '', re.I
        ):
            self.log('guard', f'Stopped before "{_preview(info.get("text") or "submit")}". You submit.')
            raise ToolRefused('This control would submit the application. Radius never submits. '
                              'Make sure everything is filled, then call finish.')

        filename = upload.name
        if meta['is_file_input'] and not await self._ab_input_holds_uploads(meta, upload.document):
            file_path = self._write_upload_file(filename, upload.data)
            try:
                await self._ab.run('upload', meta['ref'], str(file_path), timeout=12.0)
                self._uploads[upload.document] = replace(upload, name=file_path.name)
                await self._settle(4000)
                state = await self._ab_field_state(meta['ref'])
                return {'uploaded': filename, **state}
            except agent_browser.AgentBrowserError as error:
                if not error.is_not_file_input:
                    raise ToolRefused(f'Could not upload file to {meta["ref"]!r}: {error.message}') from None

        tag_token = f'ab-up-{secrets.token_hex(6)}'
        frame, _dom = await self._probe_ab_dom(meta['snap'], meta['ab'], tag_token=tag_token)
        if frame is not None:
            loc = frame.locator(f'[data-radius-ab-probe="{tag_token}"]').first
            try:
                state = await self._upload_to_locator_state(frame, loc, upload)
                await self._settle(4000)
                return {'uploaded': filename, **state}
            finally:
                try:
                    await loc.evaluate('el => el.removeAttribute("data-radius-ab-probe")', timeout=2000)
                except PlaywrightError:
                    pass

        try:
            async with self.page.expect_file_chooser(timeout=5000) as fc_info:
                await self._ab_click_with_covered_fallback(meta)
            chooser = await fc_info.value
            attached = await self._attach_upload(chooser.element, chooser.set_files, upload)
            await self._settle(4000)
            return {'uploaded': filename, 'value': filename, 'error': '', **attached}
        except PlaywrightError as error:
            raise ToolRefused(
                'This control is not a file input and did not open a file chooser. '
                'Call observe to find the file input or upload option.'
            ) from error

    async def _ab_tool(self, name: str, args: dict):
        ref = str(args.get('ref') or '').strip()
        target = agent_browser.normalize_ab_ref(ref)
        if name == 'scroll':
            self._ab_ref_info(ref)
            try:
                await self._ab.run('scrollintoview', target, timeout=8.0)
            except agent_browser.AgentBrowserError as error:
                if error.is_stale_ref:
                    raise ToolRefused(f'Ref {ref!r} is no longer valid. Call observe again.') from None
                raise ToolRefused(f'Could not scroll to {ref!r}: {error.message}') from None
            return 'ok'

        meta = await self._ab_element_metadata(ref)
        await self._check_not_captcha_ab(meta)
        label = meta['label']

        if name == 'fill':
            value = str(args.get('value') if args.get('value') is not None else '')
            if meta['is_date_part']:
                date_res = await self._ab_fill_date(meta, value)
                if date_res is not None:
                    self._filled_form_fields += 1
                    self.record_filled_field(target, label, date_res['value'])
                    self.log('fill', f'{label}: {_preview(date_res["value"])}')
                    return date_res
            try:
                await self._ab.batch(
                    [['fill', target, value]],
                    omit_command=True,
                    bail=True,
                    timeout=12.0,
                )
            except agent_browser.AgentBrowserError as error:
                if error.is_stale_ref:
                    raise ToolRefused(f'Ref {ref!r} is no longer valid. Call observe again.') from None
                raise ToolRefused(f'Could not fill {ref!r}: {error.message}') from None

            state = await self._ab_field_state(target, is_password=meta['is_password'])
            # Autocomplete/combobox readback guard (e.g. Lever "Current location" clears on synthetic fill).
            if value.strip() and not meta['is_password'] and (meta['autocomplete'] or not (state.get('value') or '').strip()):
                typed_state = await self._ab_type_text(meta, value)
                self._filled_form_fields += 1
                self.record_filled_field(target, label, value)
                self.log('fill', f'{label}: {_preview(value)}')
                return {
                    **typed_state,
                    'autocomplete_typed': True,
                    'note': 'Typed key-by-key for autocomplete; call observe and click the matching suggestion if shown.',
                }

            self._filled_form_fields += 1
            if not meta['is_password']:
                self.record_filled_field(target, label, value)
                self.log('fill', f'{label}: {_preview(value)}')
            else:
                self.log('fill', f'{label}: (set)')
            return state

        if name == 'type_text':
            value = str(args.get('value') or '')
            state = await self._ab_type_text(meta, value)
            self._filled_form_fields += 1
            if not meta['is_password']:
                self.record_filled_field(target, label, value)
                self.log('fill', f'{label}: {_preview(value)}')
            else:
                self.log('fill', f'{label}: (set)')
            return state

        if name == 'select_option':
            option = str(args.get('option') or '')
            try:
                await self._ab.run('select', target, '--by', 'label', '--', option, timeout=10.0)
            except agent_browser.AgentBrowserError as first_error:
                if first_error.is_stale_ref:
                    raise ToolRefused(f'Ref {ref!r} is no longer valid. Call observe again.') from None
                try:
                    await self._ab.run('select', target, '--by', 'value', '--', option, timeout=10.0)
                except agent_browser.AgentBrowserError as second_error:
                    raise ToolRefused(
                        f'Could not select {option!r} on {ref!r} ({second_error.message}). '
                        'If this is a custom dropdown, click it, call observe, and click the option.'
                    ) from None
            self._filled_form_fields += 1
            self.record_filled_field(target, label, option)
            self.log('fill', f'{label}: {option}')
            return await self._ab_field_state(target)

        if name == 'set_checked':
            checked = bool(args.get('checked', True))
            if meta['is_choice'] and is_consent(meta['full_label']):
                raise ToolRefused('This is a consent / talent-pool / marketing choice. Only the applicant decides it; '
                                  'leave it as it is and list it in needs_user.')
            await self._ab_set_checked_raw(meta, checked)
            self.log('fill', f'{label}: {"checked" if checked else "unchecked"}')
            return await self._ab_field_state(target)

        if name == 'click':
            extra = await self._ab_guarded_click(meta)
            return await self._ab_field_state(target, extra=extra)

        if name == 'upload_file':
            document = str(args.get('document') or '')
            if document not in self.files:
                raise ToolRefused(f'No {document!r} PDF is available. Available: {sorted(self.files) or "none"}.')
            filename, data = self.files[document]
            result = await self._ab_upload_file(meta, SessionUpload(document, filename, data))
            self.log('upload', f'{label}: {filename}')
            return result

        raise ToolRefused(f'Unknown tool {name!r}.')

    async def _ab_type_text(self, meta: dict, value: str) -> dict:
        target = meta['ref']
        try:
            await self._ab.run('focus', target, timeout=8.0)
        except agent_browser.AgentBrowserError:
            await self._ab_click_with_covered_fallback(meta)
        try:
            # Real keyDown/keyUp CDP events (unlike insertText) trigger autocomplete widgets such as Lever.
            await self.page.keyboard.type(value, delay=40)
        except PlaywrightError:
            try:
                await self._ab.batch(
                    [['type', target, value]],
                    omit_command=True,
                    bail=True,
                    timeout=20.0,
                )
            except agent_browser.AgentBrowserError as error:
                raise ToolRefused(f'Could not type into {target!r}: {error.message}') from None
        await asyncio.sleep(0.8)
        return await self._ab_field_state(target, is_password=meta['is_password'])

    async def _ab_set_checked_raw(self, meta: dict, checked: bool) -> None:
        target = meta['ref']
        cmd = 'check' if checked else 'uncheck'
        try:
            await self._ab.run(cmd, target, timeout=8.0)
            return
        except agent_browser.AgentBrowserError as error:
            if error.is_stale_ref:
                raise ToolRefused(f'Ref {target!r} is no longer valid. Call observe again.') from None
            if not error.is_covered:
                pass
        tag_token = f'ab-chk-{secrets.token_hex(6)}'
        frame, _dom = await self._probe_ab_dom(meta['snap'], meta['ab'], tag_token=tag_token)
        if frame is not None:
            loc = frame.locator(f'[data-radius-ab-probe="{tag_token}"]').first
            try:
                await loc.evaluate('(el, v) => { if (el.checked !== v) (el.labels?.[0] || el).click(); }', checked)
                return
            finally:
                try:
                    await loc.evaluate('el => el.removeAttribute("data-radius-ab-probe")')
                except PlaywrightError:
                    pass
        raise ToolRefused(f'Could not update checkbox/radio {target!r}.')

    async def _tool(self, name: str, args: dict):
        self.touched = time.monotonic()
        self._post_allowed_until = 0.0
        if not self._agent_active:
            raise ToolRefused('The applicant has taken over. Stop and call finish.')
        if name == 'observe':
            observed = await self._observe(int(args.get('text_offset') or 0))
            for frame in observed.get('frames') or ():
                for link in frame.get('links') or ():
                    href = str(link.get('href') or '')
                    if href.lower().startswith('mailto:'):
                        addr = href[7:].split('?', 1)[0].strip()
                        if addr and addr not in self._page_emails and len(self._page_emails) < 20:
                            self._page_emails.append(addr)
            return observed
        if name == 'prepare_email':
            clean_to, subject, body, selected, reason = self._normalize_email_args(args, strict=False, from_agent=True)
            self.email_draft = {
                'to': clean_to,
                'subject': subject,
                'body': body,
                'attachments': selected,
                'reason': reason or 'Employer accepts applications by email.',
                'source': 'agent',
            }
            self.log('email', f'Prepared email draft to {clean_to} ({_preview(subject, 70)})')
            return 'Email draft prepared for the applicant to review and send in Radius. Call finish.'
        if name == 'send_email':
            if not self.allow_email_send:
                raise ToolRefused(
                    'Automatic email sending is not enabled for this session. '
                    'Call prepare_email instead so the applicant can review and send.'
                )
            if not self.smtp_configured or self.email_sender is None:
                raise ToolRefused('SMTP is not configured on the server. Call prepare_email instead.')
            if self.email_send is not None and self.email_send.get('status') in {'sending', 'sent', 'uncertain'}:
                raise ToolRefused('An application email was already attempted in this session. Never send twice.')
            clean_to, subject, body, selected, reason = self._normalize_email_args(args, strict=True, from_agent=True)
            self.email_draft = {
                'to': clean_to,
                'subject': subject,
                'body': body,
                'attachments': selected,
                'reason': reason or 'No web application form available; sent by email.',
                'source': 'agent',
            }
            try:
                outcome = await asyncio.to_thread(
                    self.send_prepared_email,
                    to=clean_to, subject=subject, body=body, attachments=selected,
                    sent_by='agent', strict=True,
                )
            except SessionError as error:
                raise ToolRefused(
                    f'Could not send email: {error.message} The email draft is saved for applicant review; call finish.'
                ) from None
            if outcome['status'] == 'sent':
                return f'Application email sent to {outcome["to"]} and Journey updated. Call finish.'
            return (
                'Email delivery outcome is uncertain. Do NOT send again; '
                'call finish and tell the applicant to check their Sent mailbox.'
            )
        if name == 'finish':
            self.summary = str(args.get('summary') or '')[:2000]
            observed = await self._observe(0)
            explicit_needs = [str(item).strip()[:1500] for item in (args.get('needs_user') or []) if str(item).strip()]
            touched_errors: list[str] = []
            untouched_missing: list[str] = []
            for frame in observed['frames']:
                for field in frame['fields']:
                    if not field.get('error'):
                        continue
                    label = str(field.get('group') or field.get('label') or field.get('name') or 'Field').strip()
                    if field.get('touched') or field.get('native_error'):
                        touched_errors.append(f'{label}: {field["error"]}')
                    else:
                        untouched_missing.append(label)
            notes = list(explicit_needs)
            notes.extend(touched_errors)
            if untouched_missing and not explicit_needs:
                unique_missing = list(dict.fromkeys(untouched_missing))
                preview = ', '.join(unique_missing[:4])
                suffix = '…' if len(unique_missing) > 4 else ''
                notes.append(f'{len(untouched_missing)} required field(s) not filled: {preview}{suffix}')
            self.needs_user = list(dict.fromkeys(notes))[:30]
            self._detect_fallback_email_draft(observed)
            self._finished = True
            self.log('agent', 'Finished: ' + self.summary)
            return 'Recorded. The applicant will review and submit.'
        if name == 'wait':
            await asyncio.sleep(min(max(float(args.get('seconds') or 1), 0.2), 8))
            await self._settle(3000)
            return 'ok'
        if name == 'press_key':
            key = str(args.get('key') or '')
            if not re.fullmatch(r'[A-Za-z0-9+]{1,30}', key):
                raise ToolRefused('Use a key name such as Enter, Tab, Escape, ArrowDown.')
            if key == 'Enter' and await self._focused_is_final():
                raise ToolRefused('Enter here could submit the application. Radius never submits; call finish.')
            self._post_allowed_until = time.monotonic() + POST_AFTER_CLICK_SECONDS
            await self.page.keyboard.press(key)
            await self._settle(2500)
            return 'ok'
        if name == 'navigate':
            url = str(args.get('url') or '').strip()
            if not public_url(url):
                raise ToolRefused('Only public http(s) URLs can be opened.')
            response = None
            try:
                response = await self.page.goto(url, wait_until='domcontentloaded', timeout=30_000)
            except PlaywrightError as error:
                self.log('system', f'The page loaded slowly or partially ({type(error).__name__}).')
            await self._settle(4000)
            self._record_page_status(url, response)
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
                raise ToolRefused(f'There are {len(pages)} tabs (index 0–{len(pages) - 1}).')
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
                raise ToolRefused('Give the visible text to click.')
            locator = await self._by_text(text, bool(args.get('exact')))
            await self._guarded_click(locator, text)
            return {'url': self.page.url, 'title': self.page_title}
        ref = str(args.get('ref') or '').strip()
        if self._is_ab_ref(ref):
            return await self._ab_tool(name, args)
        locator = self._locator(ref)
        if name in {'upload_file', 'set_checked'}:
            await self._scroll_control_into_view(locator)
        else:
            await locator.scroll_into_view_if_needed(timeout=4000)
        if name in {'fill', 'type_text', 'select_option', 'set_checked', 'click', 'upload_file'}:
            await self._check_not_captcha_locator(locator)
        label = await self._label(locator)
        if name == 'scroll':
            return 'ok'
        if name == 'fill':
            value = str(args.get('value') if args.get('value') is not None else '')
            field_type = (await locator.get_attribute('type') or '').casefold()
            if field_type == 'date':
                iso_date = agent_browser.parse_iso_date(value)
                if iso_date:
                    value = iso_date
            await locator.fill(value, timeout=6000)
            await locator.evaluate('el => { el.dataset.radiusTouched = "1"; el.blur(); }')
            is_auto = (await locator.evaluate(
                "el => el.getAttribute('role') === 'combobox' || !!el.getAttribute('aria-autocomplete') || !!el.getAttribute('list')"
            )) is True
            readback = await locator.evaluate("el => el.type === 'password' ? '(set)' : (el.isContentEditable ? el.innerText : (el.value || ''))")
            if value.strip() and field_type != 'password' and (is_auto or not str(readback or '').strip()):
                try:
                    await locator.click(timeout=4000)
                except PlaywrightError:
                    await locator.evaluate('el => el.focus()')
                await locator.press_sequentially(value, delay=40, timeout=20000)
                await locator.evaluate('el => { el.dataset.radiusTouched = "1"; }')
                await asyncio.sleep(0.8)
                self._filled_form_fields += 1
                self.record_filled_field(ref, label, value)
                self.log('fill', f'{label}: {_preview(value)}')
                state = await self._field_state(locator)
                return {
                    **state,
                    'autocomplete_typed': True,
                    'note': 'Typed key-by-key for autocomplete; call observe and click the matching suggestion if shown.',
                }
            self._filled_form_fields += 1
            if field_type != 'password':
                self.record_filled_field(ref, label, value)
                self.log('fill', f'{label}: {_preview(value)}')
            else:
                self.log('fill', f'{label}: (set)')
        elif name == 'type_text':
            value = str(args.get('value') or '')
            field_type = (await locator.get_attribute('type') or '').casefold()
            try:
                await locator.click(timeout=6000)
            except PlaywrightError:
                await locator.evaluate('el => el.focus()')
            await locator.press_sequentially(value, delay=40, timeout=20000)
            await locator.evaluate('el => { el.dataset.radiusTouched = "1"; }')
            await asyncio.sleep(0.8)
            self._filled_form_fields += 1
            if field_type != 'password':
                self.record_filled_field(ref, label, value)
                self.log('fill', f'{label}: {_preview(value)}')
            else:
                self.log('fill', f'{label}: (set)')
        elif name == 'select_option':
            option = str(args.get('option') or '')
            try:
                await locator.select_option(label=option, timeout=4000)
            except PlaywrightError:
                await locator.select_option(value=option, timeout=4000)
            await locator.evaluate('el => { el.dataset.radiusTouched = "1"; }')
            self._filled_form_fields += 1
            self.record_filled_field(ref, label, option)
            self.log('fill', f'{label}: {option}')
        elif name == 'set_checked':
            checked = bool(args.get('checked', True))
            if await self._is_choice(locator) and is_consent(await self._full_label(locator)):
                raise ToolRefused('This is a consent / talent-pool / marketing choice. Only the applicant decides it; '
                                  'leave it as it is and list it in needs_user.')
            try:
                await locator.set_checked(checked, timeout=4000)
            except PlaywrightError:
                await locator.evaluate('(el, v) => { if (el.checked !== v) (el.labels?.[0] || el).click(); }', checked)
            self.log('fill', f'{label}: {"checked" if checked else "unchecked"}')
        elif name == 'click':
            await self._guarded_click(locator, label)
        elif name == 'upload_file':
            document = str(args.get('document') or '')
            if document not in self.files:
                raise ToolRefused(f'No {document!r} PDF is available. Available: {sorted(self.files) or "none"}.')
            filename, data = self.files[document]
            state = await self._upload_to_locator_state(
                self._refs[ref], locator, SessionUpload(document, filename, data))
            self.log('upload', f'{label}: {filename}')
            await self._settle(4000)
            return {'uploaded': filename, **state}
        else:
            raise ToolRefused(f'Unknown tool {name!r}.')
        return await self._field_state(locator)

    async def _scroll_control_into_view(self, locator) -> None:
        try:
            await locator.scroll_into_view_if_needed(timeout=1500)
        except PlaywrightError:
            try:
                await locator.evaluate(
                    'el => (el.labels?.[0] || el.parentElement || el)'
                    '.scrollIntoView({block: "center", inline: "nearest"})'
                )
            except PlaywrightError:
                pass

    async def _upload_to_locator_state(self, frame, locator, upload: SessionUpload) -> dict:
        is_file_input = await locator.evaluate(
            'el => el.tagName === "INPUT" && (el.type || "").toLowerCase() === "file"'
        )
        if is_file_input:
            attached = await self._attach_upload(locator, locator.set_input_files, upload)
            return {**await self._field_state(locator), **attached}

        target_tag = f'radius-upload-{secrets.token_hex(6)}'
        resolved = await locator.evaluate(
            """(el, tag) => {
              let target = (el.tagName === 'LABEL' && el.control && el.control.tagName === 'INPUT'
                && (el.control.type || '').toLowerCase() === 'file') ? el.control : null;
              if (!target) {
                const inside = el.querySelectorAll('input[type="file"]');
                if (inside.length === 1) target = inside[0];
              }
              if (!target) {
                for (let p = el.parentElement, depth = 0; p && depth < 3; p = p.parentElement, depth++) {
                  if (/^(form|main|body|html)$/i.test(p.tagName)) break;
                  const found = p.querySelectorAll('input[type="file"]');
                  if (found.length === 1) { target = found[0]; break; }
                  if (found.length > 1) break;
                }
              }
              if (!target) return false;
              target.setAttribute('data-radius-upload-target', tag);
              return true;
            }""",
            target_tag,
        )
        if resolved:
            target = frame.locator(f'[data-radius-upload-target="{target_tag}"]').first
            try:
                attached = await self._attach_upload(target, target.set_input_files, upload)
                return {**await self._field_state(target), **attached}
            finally:
                try:
                    await target.evaluate('el => el.removeAttribute("data-radius-upload-target")', timeout=2000)
                except PlaywrightError:
                    pass

        info = await locator.evaluate(_CLICK_INFO_JS)
        if await self._is_choice(locator) and is_consent(await self._full_label(locator)):
            raise ToolRefused('This is a consent / talent-pool / marketing choice. Only the applicant decides it.')
        if is_final_submit(info) or re.search(
            r'\b(submit|send|absenden|abschicken|senden|einreichen|übermitteln)\b', info.get('text') or '', re.I
        ):
            self.log('guard', f'Stopped before "{_preview(info.get("text") or "submit")}". You submit.')
            raise ToolRefused('This control would submit the application. Radius never submits. '
                              'Make sure everything is filled, then call finish.')
        try:
            async with self.page.expect_file_chooser(timeout=5000) as fc_info:
                try:
                    await locator.click(timeout=4000)
                except PlaywrightError:
                    await locator.evaluate('el => el.click()')
            chooser = await fc_info.value
            attached = await self._attach_upload(chooser.element, chooser.set_files, upload)
            return {**await self._field_state(locator), **attached}
        except PlaywrightError as error:
            raise ToolRefused(
                'This control is not a file input and did not open a file chooser. '
                'Call observe to find the file input or upload option.'
            ) from error

    async def _guarded_click(self, locator, label):
        await self._check_not_captcha_locator(locator)
        info = await locator.evaluate(_CLICK_INFO_JS)
        if await self._is_choice(locator) and is_consent(await self._full_label(locator)):
            raise ToolRefused('This is a consent / talent-pool / marketing choice. Only the applicant decides it.')
        if is_final_submit(info):
            self.log('guard', f'Stopped before "{_preview(info.get("text") or "submit")}". You submit.')
            raise ToolRefused('This control would submit the application. Radius never submits. '
                              'Make sure everything is filled, then call finish.')
        self._post_allowed_until = time.monotonic() + POST_AFTER_CLICK_SECONDS
        try:
            await locator.click(timeout=6000)
        except PlaywrightError:
            await locator.evaluate('el => el.click()')
        self.log('click', _preview(info.get('text') or label))
        await self._settle(4000)

    async def _by_text(self, text: str, exact: bool):
        for frame in self.page.frames:
            if frame.is_detached():
                continue
            candidates = [frame.get_by_role('button', name=text, exact=exact),
                          frame.get_by_role('link', name=text, exact=exact),
                          frame.get_by_text(text, exact=exact)]
            for candidate in candidates:
                try:
                    count = min(await candidate.count(), 10)
                except PlaywrightError:
                    break
                for index in range(count):
                    element = candidate.nth(index)
                    if await element.is_visible():
                        return element
        raise ToolRefused(f'No visible element with text {text!r}. Scroll, observe or try a shorter text.')

    async def _focused_is_final(self):
        try:
            info = await self.page.evaluate(
                '() => { const el = document.activeElement; if (!el) return null; '
                'const s = el.form || document; return {text: el.innerText || el.value || "", '
                'type: (el.getAttribute("type") || "").toLowerCase(), filled: [...s.querySelectorAll('
                '"input,textarea,select")].filter(f => !/^(hidden|submit|button|search|checkbox|radio|file)$/i'
                '.test(f.type || "") && f.value && f.value.trim()).length, tag: el.tagName}; }')
        except PlaywrightError:
            return False
        if not info:
            return False
        if info.get('tag') == 'INPUT' and info.get('type') not in {'submit', 'button', 'image'}:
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
        except PlaywrightError:
            return 'field'

    async def _field_state(self, locator):
        try:
            return await locator.evaluate(
                "el => { const st = {value: el.type === 'password' ? '(set)' : (el.isContentEditable ? el.innerText : "
                "(el.tagName === 'SELECT' ? (el.selectedOptions[0]?.label || '') : el.value))?.slice(0, 300), "
                "checked: el.checked, error: el.validationMessage || ''}; "
                "const ds = (el.getAttribute('data-state') || '').toLowerCase(); "
                "if (el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-selected') === 'true' "
                "|| ['on', 'checked', 'active', 'selected'].includes(ds)) st.pressed = true; "
                "return st; }",
                timeout=3000,
            )
        except PlaywrightError:
            return {'note': 'The page changed. Call observe.'}

    async def _observe(self, text_offset: int):
        await self._settle(3000)
        page = self.page
        self._refs = {}
        frames = []
        text_parts: list[str] = []
        for index, frame in enumerate(page.frames):
            if frame.is_detached() or (index and not frame.url.startswith('http')):
                continue
            try:
                data = await frame.evaluate(_OBSERVE_JS, [f'f{index}e', MAX_FIELDS])
            except PlaywrightError:
                continue
            for group in ('fields', 'buttons', 'links'):
                for item in data[group]:
                    self._refs[item['ref']] = frame
            if index == 0 or data['fields'] or data['buttons']:
                frames.append({'frame': index, 'url': frame.url[:200], **data})
            try:
                ftext = await frame.evaluate(_VISIBLE_TEXT_JS)
                if ftext and ftext.strip():
                    text_parts.append(ftext)
            except PlaywrightError:
                pass
        text = '\n'.join(text_parts)
        text = re.sub(r'\n\s*\n+', '\n', text)
        chunk = text[text_offset:text_offset + TEXT_CHUNK]
        tabs = []
        for index, other in enumerate(p for p in self.browser_context.pages if not p.is_closed()):
            tabs.append({'index': index, 'url': other.url[:200], 'current': other is page})
        result: dict = {'url': page.url, 'title': self.page_title, 'tabs': tabs,
                        'text': chunk, 'text_offset': text_offset, 'text_total': len(text),
                        'frames': frames}
        if self._ab is not None:
            parsed = None
            for attempt in range(2):
                try:
                    await self._ab.sync_tab(self._target_id)
                    parsed = await self._ab.snapshot_compact()
                    break
                except agent_browser.AgentBrowserError:
                    if attempt == 0:
                        await asyncio.sleep(0.3)
                    else:
                        LOG.debug('agent-browser snapshot failed during observe', exc_info=True)
            if parsed is not None:
                self._ab_refs = parsed.refs
                self._ab_overlay_open = parsed.overlay_open
                self._ab_snapshot_gen += 1
                result['backend'] = 'agent-browser'
                result['snapshot'] = parsed.text
                result['snapshot_truncated'] = parsed.truncated
                result['overlay_open'] = parsed.overlay_open
                if parsed.overlay_open:
                    result['overlay_note'] = (
                        'A dropdown or modal overlay is open; background refs are hidden until it closes. '
                        'Select an option or press Escape, then call observe again.'
                    )
        return result

    def agent_prompt(self, instruction: str) -> str:
        return build_prompt(
            self.context, self._default_attachment_keys(), instruction,
            document_labels=self.document_labels,
            allow_email_send=self.allow_email_send and self.smtp_configured,
        )

    def agent_mcp_command(self) -> list[str]:
        cmd = [sys.executable, '-m', 'hiring_scraper.app.apply_mcp', self.socket_path]
        if self.allow_email_send and self.smtp_configured:
            cmd.append('--allow-email-send')
        return cmd

    def _run_agent(self, instruction: str):
        from hiring_scraper.app import codex_runtime
        provider = codex_runtime.selected_provider()
        agent_name = {'codex': 'Codex', 'claude': 'Claude', 'antigravity': 'Google Antigravity'}.get(provider, 'AI')
        try:
            self.log('system', f'{agent_name} started filling in the form.')
            codex_runtime.run_tool_agent(
                self.agent_prompt(instruction),
                mcp_command=self.agent_mcp_command(),
                on_event=self._agent_event, timeout=AGENT_SECONDS, cancelled=self._closing.is_set,
                started=lambda process: setattr(self, '_agent_process', process),
                model=os.environ.get('RADIUS_APPLY_MODEL') or codex_runtime.selected_model() or None)
            if self.state == 'filling' and not getattr(self, '_finished', False):
                self.stopped_without_finish = True
                self.state = 'user'
                self.message = f'{agent_name} stopped before finishing. Check the form, continue by hand or let {agent_name} continue.'
                self.log('system', f'{agent_name} ended without finishing the form.')
            elif self.state == 'filling':
                self.state = 'review'
                if self.email_send and self.email_send.get('status') == 'sent':
                    self.message = f'Application email sent to {self.email_send["to"]}.'
                elif self.email_send and self.email_send.get('status') == 'uncertain':
                    self.message = 'Email delivery outcome is uncertain. Check your Sent mailbox before retrying.'
                elif self.email_draft:
                    self.message = (
                        f'No usable web form found. Review the prepared email to {self.email_draft["to"]} below and send it.'
                    )
                else:
                    self.message = (f'{agent_name} needs your help with a few fields.' if self.needs_user
                                    else 'Filled. Review every field, then submit it yourself.')
        except Exception as error:
            detail = getattr(error, 'detail', None) or f'{type(error).__name__}'
            if self.state == 'filling':
                self.state = 'user'
                self.message = f'{agent_name} stopped: {detail} You can continue by hand.'
            self.log('system', f'{agent_name} stopped: {detail}')
        finally:
            self._agent_active = False
            self._agent_process = None

    def _agent_event(self, event: dict):
        item = event.get('item') or {}
        if event.get('type') == 'item.completed' and item.get('type') == 'agent_message' and item.get('text'):
            self._last_agent_message = str(item['text']).strip()
            self.log('agent', item['text'])
        elif event.get('type') == 'item.completed' and item.get('type') == 'mcp_tool_call' and item.get('error'):
            self.log('system', 'Tool error: ' + str(item['error'].get('message', ''))[:200])


class ToolRefused(Exception):
    pass


class ClickNotDelivered(ToolRefused):
    pass


def _preview(value: str, limit: int = 90) -> str:
    value = ' '.join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + '…'


PROMPT = """You fill in a job application form for the applicant in a live browser, using only the `radius` tools.
The applicant watches the screen and will review and submit the application themselves.

How to work:
1. Call `observe` to see the page: its text, open tabs, compact accessibility `snapshot` (`@eN` refs,
   including cross-origin iframes and Shadow DOM) and DOM `frames` (`f0eN` refs with validation errors
   and hidden file inputs). When `overlay_open` is true (e.g. a custom dropdown or modal), select an
   option or press Escape, then call `observe` again to refresh background refs.
   Before navigating further or filling fields, accept any visible website cookie banner using
   its "Accept" / "Accept all" / "Alle akzeptieren" control, then `observe` again. Repeat this
   check on a new employer or ATS page; if no banner is visible, continue with the application.
2. Get to the real application form. On a posting or careers page, click the button or link that opens
   it (e.g. "Apply", "Jetzt bewerben", "Online bewerben"). If observe lists no ref for it, use
   `click_text` with its visible text, `scroll` to reveal it, or `navigate` to its href. Explore the
   site as needed: follow links to the careers page, the job's detail page or the employer's ATS
   (Personio, Workday, SuccessFactors, softgarden, …), switch tabs with `switch_tab`, and `go_back` from
   dead ends. Keep going until you reach the form; do not give up after the first attempt.
3. Fill every field you have facts for: `fill` for text, `select_option` for <select>, `set_checked`
   for checkboxes/radios, `type_text` for autocomplete/combobox inputs (then `observe` and click the
   matching suggestion), `upload_file` (works on both hidden/visible file inputs and visible upload or
   dropzone buttons) with document "cv", "cover_letter", or any available
   additional document key (e.g. "attachment_<id>" for Arbeitszeugnisse, Zeugnisse, Zertifikate,
   portfolio or weitere Unterlagen) when the form provides upload slots for them.
   Inputs marked `readonly` are usually datepickers or custom dropdowns: click the field or its
   picker icon and choose from the widget rather than treating it as disabled.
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
  shows a validation error, contradicts the facts, or the applicant explicitly asks you to revise its wording.
  For wording revisions, preserve the facts and leave other existing entries alone. When resuming without
  such a request, only fill what is still empty or wrong.
- If the application form is already open (check `observe`), continue there instead of reopening it.
{email_rule}
- Do not create accounts, enter passwords or solve CAPTCHAs. If a login, registration, email code or
  CAPTCHA blocks you, call `finish` and explain it in `needs_user`.
- Accept website cookie banners at the start. This is separate from application consent: never
  tick privacy, terms, talent-pool or marketing choices in the application form.
- Mention salary expectations or a start date only in a form field that asks for them or when the
  posting asks for them. Never volunteer them in a motivation answer.
- Write free-text answers in the form's language as short, natural, complete sentences with proper
  punctuation, grounded in the facts and the cover letter. Do not use semicolons or concatenate
  labels and fragments. Use separate sentences for separate points; keep names, addresses, dates
  and other literal fields in their expected format.
- Answer the field's actual question. For "Why this company?" or career goals, write a focused
  answer in 2–3 sentences. Paste the letter body only when the field explicitly asks for a full
  cover letter; do not dump its address block, salutation or signature into a motivation answer.
- Dates: use the format the field shows or expects. Phone numbers: as given.

Job and applicant (JSON):
{context}

Documents you can upload: {documents}
{instruction}"""


_EMAIL_RULE_PREPARE = (
    '- If no working web application form is available (for example, the employer only accepts email '
    'applications or the form is broken/blocked) and an employer application email address is shown, '
    'call `prepare_email(to=..., subject=..., body=..., reason=...)` (leave `subject` and `body` empty '
    'to use Radius defaults unless the posting asks for a specific subject or reference number; Radius always '
    'sends its own email body), then '
    'call `finish` and note the email draft in `needs_user`. Do not use `prepare_email` when a usable '
    'web application form exists.'
)
_EMAIL_RULE_SEND = (
    '- If no working web application form is available (for example, the employer only accepts email '
    'applications or the form is broken/blocked before submission) and an employer application email '
    'address is shown, the applicant explicitly allowed sending by email for this session: call '
    '`send_email(to=..., subject=..., body=..., reason=...)` ONCE (leave `subject` and `body` empty '
    'to use Radius defaults unless the posting asks for a specific subject or reference number; Radius always '
    'sends its own email body), then '
    'call `finish`. Never call `send_email` when a usable web application form exists, and never send '
    'more than once. If sending is refused or fails, ensure the draft is prepared and explain why in '
    '`needs_user`.'
)


def build_prompt(context: dict, documents: list[str], instruction: str = '',
                 document_labels: dict[str, str] | None = None,
                 allow_email_send: bool = False) -> str:
    names = {'cv': '"cv" (tailored CV PDF)', 'cover_letter': '"cover_letter" (cover letter PDF)'}
    labels = document_labels or {}
    rendered = []
    for key in documents:
        if key in names:
            rendered.append(names[key])
        elif key in labels:
            rendered.append(f'"{key}" ({labels[key]})')
        else:
            rendered.append(f'"{key}"')
    extra = f'\nThe applicant adds: {instruction.strip()[:1000]}' if instruction.strip() else ''
    return PROMPT.format(
        context=json.dumps(context, ensure_ascii=False, indent=1),
        documents=', '.join(rendered) or 'none',
        instruction=extra,
        email_rule=_EMAIL_RULE_SEND if allow_email_send else _EMAIL_RULE_PREPARE,
    )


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
