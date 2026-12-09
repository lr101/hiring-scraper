"""Database-free read-only IMAP client, email parser, and DE/EN/ES rule-based classifier.

Security & read-only invariants:
- IMAP credentials come only from ``RADIUS_APPLY_IMAP_*`` environment variables
  (defaulting user/password to ``RADIUS_APPLY_SMTP_*``), never from the DB or UI,
  and are never logged or returned by the API.
- IMAP errors are stored, logged and returned only as closed categories (never raw
  exception text or server responses).
- Always uses TLS (IMAPS or STARTTLS).
- Strictly read-only: ``EXAMINE`` (``select(..., readonly=True)``) and
  ``BODY.PEEK[]`` / ``BODY.PEEK[HEADER.FIELDS ...]`` only. Never ``STORE``,
  ``EXPUNGE``, ``MOVE``, ``COPY``, ``APPEND``, or ``CLOSE``.
- Attachments, forwarded ``message/rfc822``/``message/global`` parts,
  ``text/rfc822-headers``, and non-first ``multipart/report`` parts are never read
  as body text or stored; snippet is built only from the top-level body's first
  text part (capped at 600 chars).
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email import errors as email_errors, policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
import hashlib
from html.parser import HTMLParser
import imaplib
import os
from pathlib import Path
import quopri
import re
import socket
import ssl
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from hiring_scraper.auto_apply_sheet import _ascii_fold, canonicalize_host, normalize_title, registrable_domain

_EXTRA_EMAIL_LEGAL_SUFFIXES = frozenset({
    'sl', 'sa', 'srl', 'slu', 'sarl', 'sas', 'bv', 'nv', 'oy', 'ab', 'aps', 'spa', 'corp',
})

SNIPPET_MAX_CHARS = 600
MATCH_BODY_MAX_CHARS = 2000
CLASSIFY_BODY_MAX_CHARS = 4000
IMAP_TIMEOUT_SECONDS = 30
IMAP_RESCAN_DAYS = 30
IMAP_DEFAULT_MAX_MESSAGES = 50
IMAP_CYCLE_BUDGET_SECONDS = 60.0
# Round 29 (item 2) + round 30 (item 1): each fetched message is handed to the caller, which stores
# and commits it, before the next body is fetched.
IMAP_PERSIST_CHUNK = 1
IMAP_MAX_MESSAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_MIME_PARTS = 200
MAX_MIME_DEPTH = 32
DSN_MAX_SCAN_BYTES = IMAP_MAX_MESSAGE_BYTES

IMAP_ERROR_CATEGORIES = frozenset({
    'connect_failed',
    'tls_failed',
    'auth_failed',
    'folder_missing',
    'protocol_error',
    'timeout',
    'parse_error',
    # Round 29 (item 3): a transient database error stopped ingestion; the message is retried.
    'db',
    'other',
})

EMAIL_KINDS = (
    'acknowledgement',
    'rejection',
    'interview',
    'offer',
    'request',
    'bounce',
    'delivery_delay',
    'unparseable',
    'too_large',
    'size_unknown',
    'other',
)

# Quarantined mails: stored with metadata only, never classified, always in review.
QUARANTINE_KINDS = ('unparseable', 'too_large', 'size_unknown')
# Kinds that are a decision about the application; rules "contradict" the model only with one of these.
DECISION_KINDS = frozenset({'rejection', 'interview', 'offer'})

USER_ASSIGNABLE_EMAIL_KINDS = (
    'acknowledgement',
    'rejection',
    'interview',
    'offer',
    'request',
    'bounce',
    'delivery_delay',
    'other',
)

_IMAP_MONTHS = (
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
)

KNOWN_ATS_DOMAINS = frozenset({
    'greenhouse.io',
    'greenhouse-mail.io',
    'lever.co',
    'personio.de',
    'personio.com',
    'myworkday.com',
    'myworkdayjobs.com',
    'workday.com',
    'smartrecruiters.com',
    'softgarden.de',
    'softgarden.io',
    'softgarden.com',
    'dvinci.de',
    'dvinci-hr.com',
    'd-vinci.de',
    'successfactors.com',
    'successfactors.eu',
    'recruitee.com',
    'recruitee.mail',
    'join.com',
    'workable.com',
    'workablemail.com',
    'ashbyhq.com',
})

_GENERIC_EMAIL_DOMAINS = frozenset({
    'gmail.com', 'googlemail.com',
    'outlook.com', 'outlook.de', 'hotmail.com', 'hotmail.de', 'live.com', 'live.de', 'msn.com',
    'yahoo.com', 'yahoo.de', 'yahoo.es', 'yahoo.co.uk', 'yahoo.fr',
    'gmx.de', 'gmx.net', 'gmx.at', 'gmx.ch', 'gmx.com',
    'web.de',
    't-online.de',
    'icloud.com', 'me.com', 'mac.com',
    'proton.me', 'proton.ch', 'protonmail.com', 'protonmail.ch',
    'aol.com', 'aol.de',
    'mail.com',
    'freenet.de', 'posteo.de', 'mailbox.org', 'fastmail.com', 'zoho.com',
})

_GENERIC_PROVIDER_SLDS = frozenset({
    'gmail', 'googlemail', 'outlook', 'hotmail', 'live', 'yahoo',
    'gmx', 't-online', 'icloud', 'proton', 'protonmail', 'aol',
})

_JOB_BOARD_DOMAINS = frozenset({
    'linkedin.com', 'xing.com', 'indeed.com', 'indeedemail.com', 'stepstone.de',
    'arbeitsagentur.de', 'monster.de', 'monster.com', 'glassdoor.com', 'glassdoor.de',
    'kununu.com', 'kimeta.de', 'jobware.de', 'heyjobs.co', 'adzuna.de', 'adzuna.com',
    'ziprecruiter.com', 'arbeitnow.com', 'honeypot.io', 'welcometothejungle.com',
})

_PUBLIC_OR_BOARD_DOMAINS = _GENERIC_EMAIL_DOMAINS | _JOB_BOARD_DOMAINS

_MSGID_TOKEN_RE = re.compile(r'<[^<>\s]+>')
# Round 19 (item 7): exact single Message-ID value (stripped of surrounding whitespace) for digest suppression.
_EXACT_MSGID_RE = re.compile(r'^<[^<>\s\x00-\x1f\x7f]+>$')
# Round 24 (item 4): an exact Message-ID may be as long as a header line (RFC 5322: 998 characters).
EXACT_MESSAGE_ID_MAX_CHARS = 998
_EMAIL_ADDR_RE = re.compile(r'[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}', re.I)
_DSN_STATUS_RE = re.compile(r'^([245])\.\d{1,3}\.\d{1,3}$')
# Round 5 (5.4): ``rfc822;`` plus exactly one addr-spec, angle brackets balanced if present.
_DSN_FINAL_RECIPIENT_RE = re.compile(
    r'^rfc822\s*;\s*(?:<([^\s<>;,"()]+@[^\s<>;,"()]+)>|([^\s<>;,"()]+@[^\s<>;,"()]+))$', re.I,
)
# Round 5 (5.4): an original Message-ID is exactly one ``<...>`` token.
_DSN_ORIGINAL_MSGID_RE = re.compile(r'^<[^<>\s]+>$')
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
_QUOTE_CHAR_MAP = str.maketrans({
    '\u2018': "'", '\u2019': "'", '\u201a': "'", '\u201b': "'", '\u2032': "'", '\u00b4': "'", '`': "'",
    '\u201c': '"', '\u201d': '"', '\u201e': '"', '\u201f': '"', '\u00ab': '"', '\u00bb': '"',
    '\u00a0': ' ', '\u2009': ' ', '\u202f': ' ',
})
_HR_MARKER = '\ue000hr\ue000'
_ICS_METHOD_RE = re.compile(r'(?im)^\s*METHOD\s*:\s*([A-Z0-9_-]+)\s*$')
_RFC822_SIZE_RE = re.compile(rb'RFC822\.SIZE\s+(\d+)', re.I)
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.I)

_BOOKING_LINK_RE = re.compile(
    r'https?://(?:[\w.-]*\.)?(?:'
    r'calendly\.com/\S+'
    r'|outlook\.office(?:365)?\.com/(?:owa/calendar|book)\S*'
    r'|bookings\.office\.com/\S*'
    r'|cal\.com/\S+'
    r'|youcanbook\.me\S*'
    r'|meetings\.hubspot\.com/\S+'
    r'|doodle\.com/\S+'
    r')',
    re.I,
)

# --- Out-of-office subject patterns (applied to ASCII-folded subject) -------------

_OOO_SUBJECT_RE = re.compile(
    r'\b(?:'
    r'abwesenheit\w*'
    r'|out\s+of\s+(?:the\s+)?office'
    r'|automatic\s+reply'
    r'|automatische\s+antwort'
    r'|auto[- ]?reply'
    r'|fuera\s+de\s+la\s+oficina'
    r'|respuesta\s+automatica'
    r')\b',
    re.I,
)

# --- Quote-stripping patterns -----------------------------------------------------

_QUOTE_DIVIDER_RE = re.compile(
    r'^\s*-{2,}\s*(?:'
    r'original\s+message'
    r'|ursprungliche\s+nachricht'
    r'|mensaje\s+original'
    r'|forwarded\s+message'
    r')\s*-{2,}\s*$',
    re.I,
)
_QUOTE_ATTRIBUTION_RE = re.compile(
    r'^\s*(?:'
    r'on\s+.{3,200}\bwrote\s*:\s*'
    r'|am\s+.{3,200}\bschrieb\b.{0,120}:\s*'
    r'|el\s+.{3,200}\bescribio\b.{0,120}:\s*'
    r')$',
    re.I,
)
_HEADER_BLOCK_FROM_RE = re.compile(r'^\s*(?:from|von|de)\s*:\s+\S', re.I)
_HEADER_BLOCK_SENT_RE = re.compile(r'^\s*(?:sent|gesendet|date|datum|enviado)\s*:\s+\S', re.I)

# --- Classification patterns (applied to ASCII-folded lowercase text) -------------

_ACK_PATTERNS = tuple(re.compile(p, re.I) for p in (
    # German
    r'\beingangsbestatigung\b',
    r'\bbewerbung(?:sunterlagen)?\s+(?:ist\s+|sind\s+)?(?:bei\s+uns\s+)?(?:erfolgreich\s+)?eingegangen\b',
    r'\bhaben\s+(?:ihre|deine)\s+bewerbung(?:sunterlagen)?\s+(?:dankend\s+)?erhalten\b',
    r'\b(?:vielen\s+)?dank\s+fur\s+(?:ihre|deine)\s+bewerbung\b',
    r'\bbestatigen\s+(?:wir\s+)?den\s+eingang\s+(?:ihrer|deiner)\s+bewerbung\b',
    r'\bwir\s+prufen\s+(?:ihre|deine)\s+(?:unterlagen|bewerbung)\b',
    # English
    r'\bthank(?:s|\s+you)\s+for\s+(?:applying|your\s+application|submitting\s+your\s+application)\b',
    r'\bwe\s+(?:have\s+)?received\s+your\s+application\b',
    r'\byour\s+application\s+(?:for\s+.{0,80}\s+)?has\s+been\s+(?:received|submitted)\b',
    r'\bapplication\s+received\b',
    r'\bconfirm(?:ing)?\s+receipt\s+of\s+your\s+application\b',
    r'\backnowledg(?:e|ement|ing)\s+(?:receipt\s+of\s+)?your\s+application\b',
    # Spanish
    r'\bhemos\s+recibido\s+(?:tu|su)\s+(?:candidatura|postulacion|solicitud|cv|curriculum)\b',
    r'\bgracias\s+por\s+(?:postular(?:te)?|aplicar|(?:tu|su)\s+(?:candidatura|postulacion|solicitud))\b',
    r'\bconfirmacion\s+de\s+(?:recepcion|candidatura|postulacion)\b',
    r'\bacuse\s+de\s+recibo\b',
    r'\b(?:tu|su)\s+(?:candidatura|postulacion|solicitud)\s+ha\s+sido\s+recibida\b',
))

_REJECTION_PATTERNS = tuple(re.compile(p, re.I) for p in (
    # German
    r'\babsage\b',
    r'\bleider\b.{0,140}\b(?:nicht\s+(?:weiter\s+|langer\s+|mehr\s+)?(?:berucksichtigen|berucksichtigt|weiterverfolgen|weiterfuhren|in\s+die\s+engere\s+(?:wahl|auswahl)|zusammenpassen|fur\s+(?:sie|dich)\s+entschieden)|absagen|keine\s+positive\s+ruckmeldung|anderweitig\s+besetzt|andere\w*\s+(?:kandidat|bewerber))\b',
    r'\b(?:mussen|konnen)\s+(?:wir\s+)?(?:ihnen|dir)\s+leider\s+(?:mitteilen|absagen)\b',
    r'\buns\s+fur\s+(?:andere|einen\s+anderen|eine\s+andere)\s+(?:kandidat|bewerber)',
    r'\b(?:stelle|position)\s+(?:ist\s+|wurde\s+)?(?:bereits\s+|anderweitig\s+)?besetzt\b',
    r'\bnicht\s+in\s+die\s+engere\s+(?:wahl|auswahl)\s+(?:nehmen|aufnehmen|gekommen)\b',
    r'\bkonnen\s+(?:wir\s+)?(?:ihre|deine)\s+bewerbung\s+leider\s+nicht\b',
    r'\b(?:ihre|deine)\s+bewerbung\s+(?:leider\s+)?nicht\s+(?:weiter\s+|langer\s+|mehr\s+)?(?:berucksichtigen|berucksichtigt|weiterverfolgen|weiter\s+verfolgen)\b',
    r'\bfur\s+(?:eine|einen)\s+andere\w*\s+(?:kandidat|bewerber)',
    r'\bkeine\s+berucksichtigung\s+finden\b',
    # English
    r'\bunfortunately\b.{0,140}\b(?:not\s+(?:moving|going|proceeding)\s+forward|will\s+not\s+be\s+(?:moving|proceeding)|unable\s+to\s+(?:move\s+forward|proceed|offer)|not\s+selected|cannot\s+offer|won\'?t\s+be\s+moving|regret\s+to\s+inform|other\s+candidates|filled|not\s+a\s+match)\b',
    r'\bdecided\s+(?:to\s+pursue|to\s+move\s+forward\s+with|to\s+proceed\s+with)\s+other\s+candidates\b',
    r'\bnot\s+(?:moving|going)\s+forward\s+with\s+your\s+(?:application|candidacy)\b',
    r'\bwill\s+not\s+be\s+(?:moving|proceeding)\s+forward\s+with\s+your\b',
    r'\bposition\s+has\s+(?:already\s+)?been\s+filled\b',
    r'\bregret\s+to\s+inform\s+you\s+that\b',
    r'\bdecided\s+not\s+to\s+(?:proceed|continue|advance)\s+with\s+your\b',
    r'\bapplication\s+(?:was\s+)?(?:not\s+successful|unsuccessful)\b',
    r'\bwe\s+are\s+unable\s+to\s+offer\s+you\s+(?:the\s+position|an\s+interview|this\s+role)\b',
    r'\b(?:decided|chosen|opted)\s+to\s+(?:move\s+forward|proceed|continue|go\s+ahead|pursue)\s+(?:with\s+)?(?:other|another|different)\s+(?:candidates?|applicants?|profiles?)\b',
    r'\bnot\s+(?:be\s+)?(?:progress(?:ing)?|taking)\s+your\s+application\s+(?:any\s+)?further\b',
    r'\b(?:will\s+not|won\'t|not)\s+be\s+progressing\s+(?:with\s+)?your\s+application\b',
    r'\bdecided\s+not\s+to\s+(?:progress|move\s+forward\s+with|take\s+forward)\s+your\b',
    r'\bnot\s+(?:been\s+)?(?:shortlisted|selected)\s+for\s+(?:this|the)\s+(?:role|position|vacancy)\b',
    # Spanish
    r'\blamentablemente\b.{0,140}\b(?:no\s+(?:continuaremos|seguiremos|avanzaremos|podemos\s+continuar|hemos\s+seleccionado|podremos\s+contar)|otros\s+candidatos|cubiert[oa]|descartad[oa])\b',
    r'\bsentimos\s+(?:comunicar(?:te|le)|informar(?:te|le))\s+que\b',
    r'\bno\s+(?:continuaremos|avanzaremos|seguiremos)\s+con\s+(?:tu|su)\s+(?:candidatura|postulacion|proceso)\b',
    r'\bhemos\s+decidido\s+(?:continuar|avanzar|seguir)\s+con\s+otros\s+candidatos\b',
    r'\b(?:el\s+puesto|la\s+vacante|la\s+posicion)\s+(?:ya\s+)?ha\s+sido\s+cubiert[oa]\b',
    r'\bno\s+(?:has|ha)\s+sido\s+seleccionad[oa]\b',
    r'\bdesestimad[oa]\s+(?:tu|su)\s+candidatura\b',
    r'\b(?:seguir|continuar|avanzar)\s+(?:adelante\s+)?con\s+otr[oa]s\s+(?:candidat|perfil|postulant)',
    r'\bhemos\s+optado\s+por\s+otr[oa]s?\s+(?:candidat|perfil|postulant)',
    r'\b(?:tu|su)\s+perfil\s+no\s+(?:se\s+ajusta|encaja|coincide)\b',
    r'\bno\s+(?:seguiremos|continuaremos|avanzaremos)\s+(?:adelante\s+)?con\s+(?:tu|su)\b',
    r'\ben\s+esta\s+ocasion\s+no\s+(?:podremos|vamos|seguiremos|continuaremos|avanzaremos)\b',
))

# Item 6: Affirmative interview invitations addressed to the applicant.
_INTERVIEW_PATTERNS = tuple(re.compile(p, re.I) for p in (
    # German
    r'\b(?:mochten|wurden)\s+(?:wir\s+)?(?:sie|dich)\b[^.!?\n]{0,90}\b(?:einladen|kennenlernen)\b',
    r'\bladen\s+(?:wir\s+)?(?:sie|dich)\b[^.!?\n]{0,90}\bein\b',
    r'\bfreuen\s+uns\b[^.!?\n]{0,50}\b(?:sie|dich)\b[^.!?\n]{0,70}\b(?:einzuladen|kennenzulernen)\b',
    r'\beinladung\s+(?:zum|zu\s+einem)\s+(?:personlichen\s+)?(?:vorstellungsgesprach|kennenlerngesprach|erstgesprach|bewerbungsgesprach|gesprach|interview|videointerview|telefoninterview|kennenlernen|videogesprach|telefonat)\b',
    r'\b(?:mochten|wurden)\s+(?:gerne\s+)?(?:mit\s+(?:ihnen|dir)\s+)?einen\s+termin\b[^.!?\n]{0,50}\b(?:vereinbaren|vorschlagen|buchen|abstimmen|finden)\b',
    # English
    r'\b(?:would\s+like|we\'?d\s+like|i\'?d\s+like|pleased|happy|delighted)\s+to\s+invite\s+you\b',
    r'\b(?:invite|inviting)\s+you\s+(?:to|for)\s+(?:an?\s+)?(?:interview|call|conversation|chat|screening|meeting|video\s+call|phone\s+screen)\b',
    r'\b(?:would\s+like|we\'?d\s+like|i\'?d\s+like|pleased|happy)\s+to\s+(?:interview\s+you|schedule\s+(?:an?\s+)?(?:interview|intro(?:ductory)?\s+call|screening\s+call|phone\s+screen|technical\s+interview|video\s+call|call|conversation|chat)|speak\s+with\s+you|talk\s+with\s+you|meet\s+with\s+you|set\s+up\s+(?:an?\s+)?(?:call|interview|chat|conversation))\b',
    r'\bschedule\s+(?:an?\s+)?(?:interview|intro(?:ductory)?\s+call|screening\s+call|phone\s+screen|technical\s+interview|video\s+call)\b',
    r'\bbook\s+a\s+(?:time|slot|call|meeting)\s+(?:for\s+an?\s+interview|with\s+(?:me|us|our\s+team))\b',
    r'\b(?:share|send|let\s+us\s+know|tell\s+us)\s+your\s+availability\s+for\s+(?:an?\s+)?(?:interview|call|video\s+call|teams\s+call|zoom\s+call|chat|conversation)\b',
    r'\b(?:ihre|deine)\s+verfugbarkeit\b[^.!?\n]{0,60}\b(?:gesprach|interview|telefonat|videocall|teams|zoom|kennenlernen)',
    # Spanish
    r'\bnos\s+gustaria\s+(?:invitar(?:te|le)|conocer(?:te|le)|agendar\s+(?:una\s+)?entrevista|programar\s+(?:una\s+)?entrevista|coordinar\s+(?:una\s+)?entrevista|mantener\s+una\s+entrevista|tener\s+una\s+(?:entrevista|llamada|charla))\b',
    r'\b(?:te|le)\s+invitamos\s+a\s+(?:una\s+)?(?:entrevista|llamada|reunion|videollamada|charla)\b',
    r'\b(?:queremos|deseamos)\s+(?:invitar(?:te|le)|agendar\s+(?:una\s+)?entrevista|concertar\s+(?:una\s+)?entrevista)\b',
    r'\binvitacion\s+a\s+(?:una\s+)?entrevista\b',
    r'\b(?:tendrias|tendria|tienes|tiene|tendrian)\s+disponibilidad\b[^.!?\n]{0,80}\b(?:llamada|videollamada|entrevista|reunion|charla|teams|zoom|meet)\b',
    r'\b(?:indica(?:nos|me)?|comparte(?:nos)?|envia(?:nos)?|dinos|confirma(?:nos)?|facilita(?:nos)?)\s+(?:tu|su)\s+disponibilidad\b[^.!?\n]{0,80}\b(?:llamada|videollamada|entrevista|reunion|charla|teams|zoom|meet)\b',
    r'\b(?:podrias|podria|podrian|puedes|puede|pueden)\s+(?:indicar|compartir|enviar|confirmar|facilitar|decir)(?:nos|me)?\s+(?:tu|su)\s+disponibilidad\b[^.!?\n]{0,80}\b(?:llamada|videollamada|entrevista|reunion|charla|teams|zoom|meet)\b',
    r'\bque\s+disponibilidad\s+(?:tienes|tiene|tendrias|tendria)\b[^.!?\n]{0,80}\b(?:llamada|videollamada|entrevista|reunion|charla|teams|zoom|meet)\b',
    r'\bnos\s+gustaria\s+(?:coordinar|agendar|organizar|programar)\s+(?:una\s+)?(?:llamada|videollamada|reunion|charla)\b',
))

# Conditional, hypothetical, generic or process-explaining wording is not a decision. These guard
# rejection, interview and offer matches in the same sentence (review round 4, A5).
_CONDITIONAL_GUARD_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r'\bselected\s+candidates?\b',
    r'\bshortlisted\s+candidates?\b',
    r'\bausgewahlte\w*\s+(?:kandidat|bewerber)\w*',
    r'\bcandidatos\s+seleccionados\b',
    r'\bif\s+(?:your|you\s+are|you\'re)\s+(?:profile|qualifications?|background|experience|application|selected|shortlisted)\b',
    r'\bif\s+(?:selected|shortlisted|successful)\b',
    r'\bshould\s+(?:your|you)\s+(?:profile|qualifications?|background|experience|application|be\s+selected|be\s+shortlisted)\b',
    r'\bhow\s+to\s+(?:schedule|book|arrange)\b',
    r'\bnext\s+steps?\s+(?:may|might|could|can|will|would)\s+include\b',
    r'\bmay\s+include\s+an?\s+(?:interview|call|conversation)\b',
    r'\bsollte(?:n)?\b[^.!?\n]{0,80}\bpassen\b',
    r'\bsollten\s+wir\b',
    r'\bfalls\b',
    r'\bim\s+falle?\b',
    r'\bwenn\s+(?:ihr|dein)\s+profil\b',
    r'\bin\s+the\s+event\b',
    r'\bin\s+case\b',
    r'\bsi\s+(?:tu|su)\s+perfil\b',
    r'\bsi\s+(?:resultas|resulta|eres|es)\s+seleccionad[oa]\b',
    r'\ben\s+caso\s+de\b',
))

# Negation guards interview and offer within the same clause (sentence part up to ; or a contrast word).
_NEGATION_SINGLE_WORDS = frozenset({
    'unable', 'not', 'cannot', "can't", "won't", "don't", "doesn't", "didn't", "wouldn't", 'never',
    'nicht', 'kein', 'keine', 'keinen', 'keinem', 'keiner', 'keines',
})
_NEGATION_PHRASE_RE = re.compile(
    r'\bno\s+(?:nos|te|le|les|podemos|podremos|es\s+posible|vamos|queremos|deseamos|seguiremos|continuaremos)\b',
    re.I,
)
_CLAUSE_SPLIT_RE = re.compile(
    r'[;:]|\b(?:but|however|although|aber|jedoch|allerdings|trotzdem|pero|sin\s+embargo|aunque)\b',
    re.I,
)

_OFFER_PATTERNS = tuple(re.compile(p, re.I) for p in (
    # German
    r'\bvertragsangebot\b',
    r'\bzusage\b',
    r'\barbeitsvertrag\b[^.!?\n]{0,70}\b(?:anbei|beigefugt|zusenden|unterzeichnen|unterschreiben|angebot|freuen)\b',
    r'\bfreuen\s+uns\s+(?:sehr,?\s+)?(?:ihnen|dir)\s+(?:die\s+stelle|ein\s+angebot|einen\s+arbeitsvertrag|ein\s+vertragsangebot)\s+anzubieten\b',
    r'\bmochten\s+(?:ihnen|dir)\s+(?:die\s+stelle|ein\s+(?:vertrags)?angebot)\s+(?:anbieten|unterbreiten)\b',
    # English
    r'\boffer\s+letter\b',
    r'\b(?:pleased|delighted|happy|thrilled|excited)\s+to\s+(?:extend|offer)\s+(?:you\s+)?(?:a\s+|an\s+|the\s+)?(?:job\s+|formal\s+|employment\s+)?(?:offer|position|role)\b',
    r'\bformal\s+(?:job\s+)?offer\b',
    r'\bextend\s+(?:you\s+)?(?:a\s+|an\s+)?(?:formal\s+)?offer\s+of\s+employment\b',
    r'\boffer\s+of\s+employment\b',
    r'\bemployment\s+contract\s+(?:attached|enclosed|for\s+your\s+signature)\b',
    # Spanish
    r'\bcarta\s+de\s+oferta\b',
    r'\boferta\s+(?:de\s+empleo|laboral|formal|de\s+trabajo|salarial)\b',
    r'\b(?:nos\s+complace|estamos\s+encantados\s+de)\s+(?:ofrecer(?:te|le)|extender(?:te|le))\s+(?:el\s+puesto|una\s+oferta|la\s+posicion)\b',
    r'\bcontrato\s+de\s+trabajo\s+(?:adjunto|para\s+firmar)\b',
))

_REQUEST_PATTERNS = tuple(re.compile(p, re.I) for p in (
    # Online assessment / test platforms (language-agnostic)
    r'\bhackerrank\b',
    r'\bcodility\b',
    r'\bcodesignal\b',
    r'\bcoderbyte\b',
    r'\btestgorilla\b',
    r'\baon\s+(?:assessment|test|online)\b',
    r'\bcut-e\b',
    r'\bshl\s+(?:test|assessment)\b',
    r'\bpymetrics\b',
    r'\bhirevue\b',
    # German
    r'\b(?:gehaltsvorstellung(?:en)?|gehaltswunsch|eintrittstermin|kundigungsfrist)\b[^.!?\n]{0,80}\b(?:mitteilen|angeben|nennen|senden|fehlen|benotigen|bitten|ruckmeldung)\b',
    r'\b(?:zeugnis(?:se)?|arbeitszeugnis(?:se)?|unterlagen|dokumente|lebenslauf|portfolio|arbeitsprobe|arbeitserlaubnis)\b[^.!?\n]{0,80}\b(?:nachreichen|zusenden|einreichen|hochladen|fehlen|benotigen|schicken)\b',
    r'\bbitten\s+(?:wir\s+)?(?:sie|dich)\s+(?:um|noch\s+um)\s+(?:folgende|weitere|zusatzliche|fehlende)\s+(?:unterlagen|angaben|informationen|dokumente)\b',
    r'\b(?:online[- ]?test|einstellungstest|coding[- ]?challenge|fallstudie|assessment[- ]?center|eignungstest)\b',
    # English
    r'\b(?:salary\s+expectation(?:s)?|expected\s+salary|compensation\s+expectation(?:s)?|notice\s+period|earliest\s+start\s+date)\b[^.!?\n]{0,80}\b(?:share|provide|confirm|let\s+us\s+know|send|missing|need)\b',
    r'\b(?:please\s+)?(?:send|provide|submit|upload|share)\s+(?:us\s+)?(?:your\s+)?(?:updated\s+|additional\s+|missing\s+)?(?:documents|certificates|transcripts|references|portfolio|work\s+permit|salary\s+expectations?)\b',
    r'\b(?:complete|take|finish)\s+(?:the\s+|our\s+|an?\s+)?(?:online\s+)?(?:assessment|coding\s+(?:test|challenge)|technical\s+(?:test|assessment)|take[- ]?home(?:\s+assignment)?|aptitude\s+test)\b',
    r'\badditional\s+(?:information|documents)\s+(?:needed|required)\b',
    # Spanish
    r'\b(?:expectativa(?:s)?\s+salarial(?:es)?|pretension(?:es)?\s+salarial(?:es)?|fecha\s+de\s+incorporacion|preaviso)\b[^.!?\n]{0,80}\b(?:indicar|compartir|confirmar|enviar|comentar|necesitamos)\b',
    r'\b(?:por\s+favor,?\s+)?(?:envia(?:nos)?|adjunta(?:nos)?|proporciona(?:nos)?|comparte(?:nos)?)\s+(?:tus?|sus?|los|las)?\s*(?:documentos|documentacion|certificados|referencias|portafolio|titulo|cv\s+actualizado|expectativas\s+salariales)\b',
    r'\b(?:completa(?:r)?|realiza(?:r)?)\s+(?:la\s+|una\s+|el\s+)?(?:prueba\s+(?:tecnica|online)|evaluacion\s+online|reto\s+tecnico|test\s+online)\b',
))

_SUBSTANTIVE_PRIORITY = ('offer', 'interview', 'rejection', 'request')


class ImapPollError(RuntimeError):
    """IMAP failure carrying ONLY a safe closed category (never server text or credentials)."""

    def __init__(self, category: str = 'other') -> None:
        safe = category if category in IMAP_ERROR_CATEGORIES else 'other'
        self.category = safe
        super().__init__(safe)


class ImapPollCancelled(Exception):
    """Round 27: raised by an ``on_generation`` callback to stop a poll before any message is fetched."""


@dataclass(frozen=True)
class ImapConfig:
    host: str
    port: int
    user: str
    password: str
    folder: str


@dataclass(frozen=True)
class FetchedRawEmail:
    uid: int
    raw_bytes: bytes | None
    size_bytes: int | None = None
    internal_date: datetime | None = None
    too_large: bool = False
    header_bytes: bytes | None = None
    # Why the body was not read: 'too_large', 'size_unknown' or 'truncated' (G2). None for a full body.
    quarantine: str | None = None


@dataclass(frozen=True)
class ImapPollBatch:
    folder: str
    uidvalidity: int | None
    last_uid: int
    messages: tuple[FetchedRawEmail, ...]
    rescanned: bool
    partial_error: str | None = None
    # Bodies re-read for mails whose model check is due again (A3); they never move the cursor.
    refetched: tuple[FetchedRawEmail, ...] = ()
    # Round 26 (items 1-4): the highest UID that existed when a mailbox generation change (a new
    # UIDVALIDITY or folder) was detected. UIDs at or below it are rescans of the new generation;
    # None when no rescan is pending. ``last_uid`` reaches it once the rescan has covered every UID.
    rescan_boundary_uid: int | None = None
    # Round 27 (item 3): the ``SEARCH SINCE`` date of a pending rescan or initial scan. It is stored
    # on the cursor and reused for every poll until the scan is done, never recomputed from now.
    rescan_since: date | None = None
    # Round 28 (item 2): the pending boundary belongs to the first scan of this account (first-poll
    # rules: rows below it never merge and are not review-only).
    initial_scan: bool = False
    # Round 29 (item 2): the ``on_messages`` callback asked the fetch loop to stop (it records why).
    stopped: bool = False


@dataclass(frozen=True)
class DsnRecipientStatus:
    final_recipient: str | None
    action: str
    status: str
    # D1: True only when Action is exactly 'failed', Status is exactly 5.x.x and Final-Recipient is
    # 'rfc822;' plus one address, each given once in this per-recipient block.
    permanent_failure: bool = False


@dataclass(frozen=True)
class ParsedEmail:
    uid: int | None
    message_id: str
    in_reply_to: str | None
    references: tuple[str, ...]
    from_address: str
    from_name: str
    from_domain: str
    subject: str
    received_at: datetime
    snippet: str
    match_body: str
    classify_body: str
    has_calendar_invite: bool
    is_dsn_report: bool
    links: tuple[str, ...]
    dsn_original_message_ids: tuple[str, ...]
    dsn_failed_recipients: tuple[str, ...]
    folder: str | None = None
    uidvalidity: int | None = None
    # Round 25 (item 3): SHA-256 of the complete raw message bytes as fetched; None for a truncated,
    # oversized or unread body (it never merges). Only used to merge across mailbox generations.
    raw_sha256: str | None = None
    auto_submitted: str = ''
    # Round 22 (items 3, 4): any ``Auto-Submitted`` occurrence other than ``no`` (the only rule a
    # DSN is exempt from); ``has_no_effect_header`` covers every other bulk/list/auto-reply header.
    auto_submitted_flag: bool = False
    has_no_effect_header: bool = False
    calendar_method: str | None = None
    dsn_recipients: tuple[DsnRecipientStatus, ...] = ()
    kind_override: str | None = None
    needs_review_reason: str | None = None
    calendar_attendees: tuple[str, ...] = ()
    calendar_summary: str = ''
    # SUMMARY plus DESCRIPTION, only kept in memory for the interview-evidence check (B4).
    calendar_text: str = ''
    # Round 5 (5.6): each VEVENT of the REQUEST calendar, judged on its own.
    calendar_events: tuple['CalendarEvent', ...] = ()
    # Round 5 (5.2): the topmost Authentication-Results header shows dmarc=pass for the From domain
    # (or an aligned dkim=pass). Required for a strong match by sender domain.
    sender_authenticated: bool = False
    # Round 8 (3): all parent Message-IDs parsed from every In-Reply-To header (not just the first).
    in_reply_to_ids: tuple[str, ...] = ()
    # Round 19 (item 7): exact single Message-ID header value (<id>), or None if missing/multiple/extra text.
    exact_message_id: str | None = None
    # Round 28 (item 4): ``imap_account_id`` of the mailbox the message was fetched from.
    account_id: str | None = None


# --- IMAP env configuration & error categories (never logged or returned) ---------

def _read_secret_env(direct_key: str, file_key: str) -> str | None:
    direct = os.environ.get(direct_key)
    if direct:
        return direct
    path_str = (os.environ.get(file_key) or '').strip()
    if not path_str:
        return None
    try:
        content = Path(path_str).read_text(encoding='utf-8').rstrip('\r\n')
    except OSError:
        return None
    return content or None


def imap_config() -> ImapConfig | None:
    """Return IMAP config from env vars (user/password default to SMTP), or None if unconfigured."""
    host = (os.environ.get('RADIUS_APPLY_IMAP_HOST') or '').strip()
    if not host:
        return None
    raw_port = (os.environ.get('RADIUS_APPLY_IMAP_PORT') or '993').strip()
    try:
        port = int(raw_port)
        if not 1 <= port <= 65535:
            port = 993
    except ValueError:
        port = 993
    user = (
        (os.environ.get('RADIUS_APPLY_IMAP_USER') or '').strip()
        or (os.environ.get('RADIUS_APPLY_SMTP_USER') or '').strip()
    )
    password = (
        _read_secret_env('RADIUS_APPLY_IMAP_PASSWORD', 'RADIUS_APPLY_IMAP_PASSWORD_FILE')
        or _read_secret_env('RADIUS_APPLY_SMTP_PASSWORD', 'RADIUS_APPLY_SMTP_PASSWORD_FILE')
    )
    if not user or not password:
        return None
    # Round 5 (5.7): the folder name goes through the same sanitiser as every stored string.
    folder = clean_persisted_text((os.environ.get('RADIUS_APPLY_IMAP_FOLDER') or 'INBOX').strip())[:255] or 'INBOX'
    return ImapConfig(host=host, port=port, user=user, password=password, folder=folder)


def imap_account_id(cfg: ImapConfig) -> str:
    """Round 28 (item 4): an opaque id of the IMAP account (host, port and username).

    ``sha256(lower(host) + ':' + port + ':' + lower(username))``, first 32 hex characters. The cursor
    and the delivery key are scoped to it; the username itself is never stored, logged or returned.
    """
    material = f'{cfg.host.lower()}:{int(cfg.port)}:{cfg.user.lower()}'
    return hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]


def own_application_addresses() -> frozenset[str]:
    """Return the applicant's own addresses (casefolded): sender, mailbox users and aliases.

    ``RADIUS_APPLY_ADDRESS_ALIASES`` (comma-separated, environment only) adds further addresses that
    deliver into the application mailbox. They count for own-From detection and calendar attendees.
    """
    addrs: set[str] = set()
    for key in ('RADIUS_APPLY_FROM', 'RADIUS_APPLY_IMAP_USER', 'RADIUS_APPLY_SMTP_USER'):
        val = (os.environ.get(key) or '').strip().casefold()
        if val and '@' in val:
            addrs.add(val)
    for alias in (os.environ.get('RADIUS_APPLY_ADDRESS_ALIASES') or '').split(','):
        val = alias.strip().casefold()
        if val and '@' in val:
            addrs.add(val)
    return frozenset(addrs)


def clean_persisted_text(value: str | None) -> str:
    """B5: Drop NUL and other control characters (keeping newline and tab) from a stored string."""
    if not value:
        return ''
    return _CONTROL_CHARS_RE.sub('', str(value).replace('\r\n', '\n').replace('\r', '\n'))


def scrub_imap_error(message: str, cfg: ImapConfig | None = None) -> str:
    """Second-layer literal scrubber so credentials never leak into stored ``last_error`` or logs."""
    cleaned = str(message or '')
    if cfg is not None:
        if cfg.password:
            cleaned = cleaned.replace(cfg.password, '***')
        if cfg.user:
            cleaned = cleaned.replace(cfg.user, '[redacted]')
    return cleaned[:400]


def classify_imap_error(error: BaseException, *, phase: str = 'other') -> str:
    """Map an IMAP exception to a closed category without EVER inspecting ``str(error)``."""
    if isinstance(error, ImapPollError):
        return error.category if error.category in IMAP_ERROR_CATEGORIES else 'other'
    if isinstance(error, (TimeoutError, socket.timeout)):
        return 'timeout'
    if isinstance(error, ssl.SSLError):
        return 'tls_failed'
    if phase == 'tls':
        return 'tls_failed'
    if phase == 'parse':
        return 'parse_error'
    if phase == 'auth' and isinstance(error, imaplib.IMAP4.error):
        return 'auth_failed'
    if phase == 'select' and isinstance(error, imaplib.IMAP4.error):
        return 'folder_missing'
    if phase == 'connect' and isinstance(error, (OSError, imaplib.IMAP4.error, imaplib.IMAP4.abort)):
        return 'connect_failed'
    if isinstance(error, (imaplib.IMAP4.abort, imaplib.IMAP4.error)):
        return 'protocol_error'
    if isinstance(error, OSError):
        return 'connect_failed'
    return 'other'


def safe_imap_error_category(category: str | None, cfg: ImapConfig | None = None) -> str:
    """Validate and scrub an IMAP error category (second layer)."""
    if not category:
        return 'other'
    scrubbed = scrub_imap_error(category, cfg)
    return scrubbed if scrubbed in IMAP_ERROR_CATEGORIES else 'other'


# --- Read-only IMAP polling -------------------------------------------------------

def _imap_since_date(dt: date) -> str:
    """Format an RFC 3501 IMAP SINCE date (ASCII English month, locale-independent)."""
    month = _IMAP_MONTHS[dt.month - 1]
    return f'{dt.day:02d}-{month}-{dt.year:04d}'


def _parse_uidvalidity(conn: Any, folder: str) -> int | None:
    try:
        _code, values = conn.response('UIDVALIDITY')
        if values:
            for item in values:
                if item is None:
                    continue
                text_val = item.decode('ascii', errors='ignore') if isinstance(item, bytes) else str(item)
                match = re.search(r'\d+', text_val)
                if match:
                    return int(match.group(0))
    except Exception:  # noqa: BLE001
        pass
    try:
        status, data = conn.status(folder, '(UIDVALIDITY)')
        if status == 'OK' and data:
            for item in data:
                text_val = item.decode('ascii', errors='ignore') if isinstance(item, bytes) else str(item)
                match = re.search(r'UIDVALIDITY\s+(\d+)', text_val, re.I)
                if match:
                    return int(match.group(1))
    except Exception:  # noqa: BLE001
        pass
    return None


def _parse_uidnext(conn: Any) -> int | None:
    """Round 26 (item 1): the ``UIDNEXT`` response code of the last ``EXAMINE``, or None."""
    try:
        _code, values = conn.response('UIDNEXT')
        for item in values or ():
            if item is None:
                continue
            text_val = item.decode('ascii', errors='ignore') if isinstance(item, bytes) else str(item)
            match = re.search(r'\d+', text_val)
            if match:
                return int(match.group(0))
    except Exception:  # noqa: BLE001
        pass
    return None


def _parse_uid_list(data: Any) -> list[int]:
    if not data:
        return []
    uids: list[int] = []
    for chunk in data:
        if not chunk:
            continue
        text_val = chunk.decode('ascii', errors='ignore') if isinstance(chunk, bytes) else str(chunk)
        for token in text_val.split():
            if token.isdigit():
                uids.append(int(token))
    return sorted(set(uids))


def _extract_fetch_payload(fetch_data: Any) -> bytes | None:
    if not fetch_data:
        return None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _parse_size_and_internaldate(fetch_data: Any) -> tuple[int | None, datetime | None]:
    if not fetch_data:
        return None, None
    raw_chunks: list[bytes] = []
    for item in fetch_data:
        if isinstance(item, (bytes, bytearray)):
            raw_chunks.append(bytes(item))
        elif isinstance(item, tuple):
            for elem in item:
                if isinstance(elem, (bytes, bytearray)):
                    raw_chunks.append(bytes(elem))
    joined = b' '.join(raw_chunks)

    size_bytes: int | None = None
    size_match = _RFC822_SIZE_RE.search(joined)
    if size_match:
        try:
            size_bytes = int(size_match.group(1))
        except ValueError:
            size_bytes = None

    internal_date: datetime | None = None
    date_match = _INTERNALDATE_RE.search(joined)
    if date_match:
        raw_date = date_match.group(1)
        try:
            tt = imaplib.Internaldate2tuple(b'INTERNALDATE "' + raw_date + b'"')
            if tt is not None:
                # Internaldate2tuple returns local time; parse timezone offset cleanly when present.
                dt = datetime.fromtimestamp(time.mktime(tt), tz=timezone.utc)
                if 1970 <= dt.year <= 2100:
                    internal_date = dt
        except (TypeError, ValueError, OverflowError, OSError):
            internal_date = None
        if internal_date is None:
            try:
                text_dt = raw_date.decode('ascii', errors='ignore').strip()
                dt = datetime.strptime(text_dt, '%d-%b-%Y %H:%M:%S %z').astimezone(timezone.utc)
                if 1970 <= dt.year <= 2100:
                    internal_date = dt
            except (TypeError, ValueError, OverflowError):
                internal_date = None

    return size_bytes, internal_date


def _default_imap_connect(cfg: ImapConfig, timeout: float = IMAP_TIMEOUT_SECONDS) -> imaplib.IMAP4:
    context = ssl.create_default_context()
    if cfg.port == 143:
        try:
            conn = imaplib.IMAP4(cfg.host, cfg.port, timeout=timeout)
        except Exception as error:
            raise ImapPollError(classify_imap_error(error, phase='connect')) from None
        try:
            conn.starttls(ssl_context=context)
        except Exception as error:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
            raise ImapPollError(classify_imap_error(error, phase='tls')) from None
        return conn
    try:
        return imaplib.IMAP4_SSL(cfg.host, cfg.port, ssl_context=context, timeout=timeout)
    except Exception as error:
        raise ImapPollError(classify_imap_error(error, phase='connect')) from None


IMAP_MIN_SOCKET_TIMEOUT_SECONDS = 5.0
IMAP_MAX_REFETCH = 5


def _set_socket_timeout(conn: Any, seconds: float) -> None:
    sock = getattr(conn, 'sock', None)
    if sock is None:
        return
    try:
        sock.settimeout(max(IMAP_MIN_SOCKET_TIMEOUT_SECONDS, seconds))
    except Exception:  # noqa: BLE001 - fakes and closed sockets
        pass


def _fetch_body_capped(
    conn: Any,
    uid: int,
    *,
    size_bytes: int | None,
    internal_date: datetime | None,
    max_message_bytes: int,
) -> tuple[FetchedRawEmail | None, str | None]:
    """Read one message read-only after its size is known; return ``(message, error_category)``.

    G2: Unknown or missing size quarantines as ``size_unknown`` and over 5 MB as ``too_large``
    (headers only, never the body). The body itself is a partial fetch capped at 5 MB; a literal
    that is cut off (cap reached or shorter than RFC822.SIZE) is quarantined as ``truncated``.
    """
    if size_bytes is None or size_bytes > max_message_bytes:
        try:
            h_status, h_data = conn.uid(
                'FETCH', str(uid), '(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])',
            )
        except Exception as error:
            return None, classify_imap_error(error, phase='protocol')
        if h_status != 'OK':
            return None, 'protocol_error'
        return FetchedRawEmail(
            uid=uid,
            raw_bytes=None,
            size_bytes=size_bytes,
            internal_date=internal_date,
            too_large=True,
            header_bytes=_extract_fetch_payload(h_data),
            quarantine='size_unknown' if size_bytes is None else 'too_large',
        ), None

    try:
        f_status, f_data = conn.uid('FETCH', str(uid), f'(BODY.PEEK[]<0.{int(max_message_bytes)}>)')
    except Exception as error:
        return None, classify_imap_error(error, phase='protocol')
    if f_status != 'OK':
        return None, 'protocol_error'
    payload = _extract_fetch_payload(f_data)
    if payload is None:
        # Transient or empty server response: stop without advancing past this UID.
        return None, 'protocol_error'
    # Round 5 (5.5): a complete literal of exactly the cap (5 MiB) is accepted; a literal shorter than
    # RFC822.SIZE, or one cut at the cap while the server reported less, is truncated.
    if (
        len(payload) > max_message_bytes
        or len(payload) < size_bytes
        or (len(payload) == max_message_bytes and size_bytes < max_message_bytes)
    ):
        return FetchedRawEmail(
            uid=uid,
            raw_bytes=None,
            size_bytes=size_bytes,
            internal_date=internal_date,
            too_large=True,
            header_bytes=payload[:16384],
            quarantine='truncated',
        ), None
    return FetchedRawEmail(
        uid=uid,
        raw_bytes=payload,
        size_bytes=len(payload),
        internal_date=internal_date,
        too_large=False,
        header_bytes=None,
    ), None


def fetch_new_emails(
    cfg: ImapConfig,
    *,
    saved_folder: str | None = None,
    saved_uidvalidity: int | None,
    saved_last_uid: int,
    now: datetime | None = None,
    max_messages: int = IMAP_DEFAULT_MAX_MESSAGES,
    budget_seconds: float = IMAP_CYCLE_BUDGET_SECONDS,
    max_message_bytes: int = IMAP_MAX_MESSAGE_BYTES,
    imap_factory=None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    deadline: float | None = None,
    refetch_uids: Iterable[int] = (),
    saved_rescan_boundary_uid: int | None = None,
    saved_rescan_since: date | None = None,
    saved_initial_scan: bool = False,
    on_generation: Callable[[str, int, int | None, date | None, bool], None] | None = None,
    on_messages: Callable[[tuple[FetchedRawEmail, ...], int], bool] | None = None,
    persist_chunk: int = IMAP_PERSIST_CHUNK,
) -> ImapPollBatch:
    """Poll the mailbox read-only using EXAMINE + RFC822.SIZE + BODY.PEEK[] only.

    - Resumes from ``saved_last_uid`` only when folder and UIDVALIDITY both match.
    - Round 26 + round 28 (item 2): when the generation is new (a first scan, or a new UIDVALIDITY or
      folder), records ``rescan_boundary_uid``: ``UIDNEXT - 1``, or the highest UID of
      ``UID SEARCH ALL`` when the server sends no ``UIDNEXT``. Otherwise the saved boundary is kept.
      ``initial_scan`` is True when there was no saved generation (first-poll rules, no merging).
    - Round 28 (item 2): while the cursor is below the boundary, UIDs up to it are searched with
      ``UID 1:<boundary> SINCE <rescan_since>``; UIDs above ``max(boundary, cursor)`` are searched with
      ``UID <n>:*`` and no date filter. The union is sorted by UID and paged. Once every rescan UID was
      read, ``last_uid`` covers the whole boundary.
    - Round 27: the ``SINCE`` date is fixed when the scan starts and reused by every retry. Before any
      ``SEARCH`` (so before any message is fetched) ``on_generation(folder, uidvalidity,
      rescan_boundary_uid, rescan_since, initial_scan)`` is called whenever the generation is new or the
      date was just computed, so the caller can store them with a resume UID of 0. If it fails, the
      poll fails (``other``) before any message is read; if it raises ``ImapPollCancelled``, that
      propagates unchanged and nothing is fetched.
    - Round 28 (item 1): every early exit of the fetch loop (deadline included) sets ``partial_error``.
    - Round 29 (item 2) + round 30 (item 1): inside the fetch loop, every ``persist_chunk`` (1) fetched
      messages, and the rest once the loop ends, are passed in UID order to
      ``on_messages(messages, uidvalidity)`` so the caller can store them and advance its cursor before
      the next body is fetched. The deadline is checked before every fetch; a body whose fetch
      completed is always handed over, even if the deadline passed during its fetch. When it returns
      False the loop stops, ``stopped`` is set, the boundary is not covered and no retry is re-read.
    - G1: A server that reports no UIDVALIDITY fails the poll (``protocol_error``).
    - G2: Checks ``RFC822.SIZE`` before the body; unknown size or > 5 MB is quarantined with
      headers only, and the body fetch is a partial fetch capped at 5 MB.
    - G3: ``deadline`` (monotonic) covers the whole poll: it is checked before every IMAP command
      and the socket timeout is set to the remaining budget (at least 5 s).
    - Stops at the first transient fetch failure without advancing the cursor past it.
    - At most ``max_messages`` (50) per cycle.
    - ``refetch_uids`` re-reads up to 5 already stored mails (same folder and UIDVALIDITY) whose model
      check is due again; they are returned in ``refetched`` and never move the cursor.
    - Never marks messages seen, never deletes, moves, copies, or appends.
    - Raises ``ImapPollError`` with ONLY a safe closed error category.
    """
    current_time = now or datetime.now(timezone.utc)
    end_at = deadline if deadline is not None else monotonic_fn() + max(0.0, float(budget_seconds))

    def remaining() -> float:
        return end_at - monotonic_fn()

    def before_command(conn: Any) -> None:
        left = remaining()
        if left <= 0:
            raise ImapPollError('timeout')
        _set_socket_timeout(conn, left)

    if remaining() <= 0:
        raise ImapPollError('timeout')
    try:
        if imap_factory is not None:
            conn = imap_factory(cfg)
        else:
            conn = _default_imap_connect(
                cfg, timeout=max(IMAP_MIN_SOCKET_TIMEOUT_SECONDS, min(IMAP_TIMEOUT_SECONDS, remaining())),
            )
    except Exception as error:
        raise ImapPollError(classify_imap_error(error, phase='connect')) from None

    try:
        before_command(conn)
        try:
            login_status, _login_data = conn.login(cfg.user, cfg.password)
        except Exception as error:
            raise ImapPollError(classify_imap_error(error, phase='auth')) from None
        if login_status != 'OK':
            raise ImapPollError('auth_failed')

        # select(..., readonly=True) issues IMAP EXAMINE (strictly read-only).
        before_command(conn)
        try:
            status, _sel_data = conn.select(cfg.folder, readonly=True)
        except Exception as error:
            raise ImapPollError(classify_imap_error(error, phase='select')) from None
        if status != 'OK':
            raise ImapPollError('folder_missing')

        before_command(conn)
        current_uidvalidity = _parse_uidvalidity(conn, cfg.folder)
        if current_uidvalidity is None:
            # G1: without UIDVALIDITY a UID cursor is meaningless; fail and keep the saved cursor.
            raise ImapPollError('protocol_error')
        same_folder = saved_folder is None or saved_folder == cfg.folder
        same_generation = (
            same_folder and saved_uidvalidity is not None and saved_uidvalidity == current_uidvalidity
        )
        cursor = max(0, int(saved_last_uid)) if same_generation else 0

        # Round 26 (item 1) + round 28 (item 2): a new generation, and the first scan ever (no saved
        # generation), records the highest UID that exists now; later deliveries get higher UIDs.
        rescan_boundary_uid = saved_rescan_boundary_uid if same_generation else None
        rescan_since = saved_rescan_since if same_generation else None
        initial_scan = bool(saved_initial_scan) if same_generation else saved_uidvalidity is None
        if not same_generation:
            uidnext = _parse_uidnext(conn)
            if uidnext is not None:
                rescan_boundary_uid = max(0, uidnext - 1)
            else:
                before_command(conn)
                try:
                    status, all_data = conn.uid('SEARCH', None, 'ALL')
                except Exception as error:
                    raise ImapPollError(classify_imap_error(error, phase='protocol')) from None
                if status != 'OK':
                    raise ImapPollError('protocol_error')
                rescan_boundary_uid = max(_parse_uid_list(all_data), default=0)
        rescan_pending = rescan_boundary_uid is not None and cursor < rescan_boundary_uid

        # Round 27 (items 1, 3): the SINCE date is fixed when a scan starts and reused by every retry
        # of it; a new generation and its boundary are stored before any message is read.
        since_is_new = False
        if rescan_pending and rescan_since is None:
            rescan_since = (current_time - timedelta(days=IMAP_RESCAN_DAYS)).date()
            since_is_new = True
        if on_generation is not None and (since_is_new or not same_generation):
            try:
                on_generation(cfg.folder, current_uidvalidity, rescan_boundary_uid, rescan_since, initial_scan)
            except ImapPollCancelled:
                raise
            except Exception:  # noqa: BLE001 - never fetch a message the cursor cannot account for
                raise ImapPollError('other') from None

        def search(*criteria: str) -> list[int]:
            before_command(conn)
            try:
                status, search_data = conn.uid('SEARCH', None, *criteria)
            except Exception as error:
                raise ImapPollError(classify_imap_error(error, phase='protocol')) from None
            if status != 'OK':
                raise ImapPollError('protocol_error')
            return _parse_uid_list(search_data)

        # Round 28 (item 2): the date filter applies only through the boundary. UIDs above it (and
        # above the cursor) are new deliveries and are always read, whatever their date.
        rescan_uids: list[int] = []
        if rescan_pending:
            rescan_uids = [
                u for u in search(f'UID 1:{rescan_boundary_uid}', 'SINCE', _imap_since_date(rescan_since))
                if cursor < u <= rescan_boundary_uid
            ]
        new_after = max(rescan_boundary_uid or 0, cursor)
        # RFC 3501: UID n:* always includes the highest UID even when < n.
        new_uids = [u for u in search(f'UID {new_after + 1}:*') if u > new_after]
        rescanned = rescan_pending

        uids = sorted(set(rescan_uids) | set(new_uids))
        if max_messages > 0 and len(uids) > max_messages:
            uids = uids[:max_messages]

        messages: list[FetchedRawEmail] = []
        highest_uid = cursor
        partial_error: str | None = None
        unpersisted: list[FetchedRawEmail] = []
        stopped = False
        chunk_size = max(1, int(persist_chunk))

        def hand_over() -> bool:
            # Round 29 (item 2): the caller persists this chunk before the next message is fetched.
            if on_messages is None or not unpersisted:
                return True
            chunk = tuple(unpersisted)
            unpersisted.clear()
            return on_messages(chunk, current_uidvalidity) is not False

        # Round 28 (item 1): every early exit is partial, so a pending scan keeps its SINCE date.
        for uid in uids:
            if remaining() <= 0:
                partial_error = 'timeout'
                break
            _set_socket_timeout(conn, remaining())

            # Step 1: Fetch RFC822.SIZE and INTERNALDATE first (Item 13).
            try:
                s_status, s_data = conn.uid('FETCH', str(uid), '(RFC822.SIZE INTERNALDATE)')
            except Exception as error:
                partial_error = classify_imap_error(error, phase='protocol')
                break
            if s_status != 'OK':
                partial_error = 'protocol_error'
                break
            size_bytes, internal_date = _parse_size_and_internaldate(s_data)

            if remaining() <= 0:
                partial_error = 'timeout'
                break
            _set_socket_timeout(conn, remaining())
            fetched, error_category = _fetch_body_capped(
                conn, uid, size_bytes=size_bytes, internal_date=internal_date,
                max_message_bytes=max_message_bytes,
            )
            if fetched is None:
                partial_error = error_category or 'protocol_error'
                break
            messages.append(fetched)
            if uid > highest_uid:
                highest_uid = uid
            unpersisted.append(fetched)
            if len(unpersisted) >= chunk_size and not hand_over():
                stopped = True
                break
        if not stopped and not hand_over():
            stopped = True

        # Round 26 (item 4): every rescan UID was read, so the rescan covered its whole boundary
        # (UIDs at or below it that the search did not return are skipped like any rescan).
        fetched_uids = {msg.uid for msg in messages}
        if rescan_pending and partial_error is None and not stopped and fetched_uids.issuperset(rescan_uids):
            highest_uid = max(highest_uid, rescan_boundary_uid)

        refetched: list[FetchedRawEmail] = []
        if (
            partial_error is None
            and not stopped
            and same_folder
            and saved_uidvalidity is not None
            and saved_uidvalidity == current_uidvalidity
        ):
            for uid in list(dict.fromkeys(int(u) for u in refetch_uids))[:IMAP_MAX_REFETCH]:
                if remaining() <= 0:
                    break
                _set_socket_timeout(conn, remaining())
                try:
                    s_status, s_data = conn.uid('FETCH', str(uid), '(RFC822.SIZE INTERNALDATE)')
                except Exception:  # noqa: BLE001 - a retry read never fails the poll
                    break
                if s_status != 'OK':
                    break
                size_bytes, internal_date = _parse_size_and_internaldate(s_data)
                if size_bytes is None or size_bytes > max_message_bytes:
                    continue
                if remaining() <= 0:
                    break
                _set_socket_timeout(conn, remaining())
                again, _err = _fetch_body_capped(
                    conn, uid, size_bytes=size_bytes, internal_date=internal_date,
                    max_message_bytes=max_message_bytes,
                )
                if again is not None and again.raw_bytes is not None:
                    refetched.append(again)

        return ImapPollBatch(
            folder=cfg.folder,
            uidvalidity=current_uidvalidity,
            last_uid=highest_uid,
            messages=tuple(messages),
            rescanned=rescanned,
            partial_error=partial_error,
            refetched=tuple(refetched),
            rescan_boundary_uid=rescan_boundary_uid,
            rescan_since=rescan_since,
            initial_scan=initial_scan,
            stopped=stopped,
        )
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


# --- Email parsing (stdlib email, HTML -> text, no attachments/forwards stored) ---

def _starts_header_block(lines: list[str], idx: int) -> bool:
    """True when ``lines[idx]`` is a ``From:``/``Von:``/``De:`` line followed within three non-empty lines by
    ``Sent:``/``Gesendet:``/``Date:``/``Datum:``/``Enviado:``."""
    if not _HEADER_BLOCK_FROM_RE.match(_ascii_fold(lines[idx].lstrip())):
        return False
    seen = 0
    for nxt in lines[idx + 1:]:
        folded = _ascii_fold(nxt.lstrip())
        if not folded.strip() or folded == _HR_MARKER:
            continue
        seen += 1
        if _HEADER_BLOCK_SENT_RE.match(folded):
            return True
        if seen >= 3:
            return False
    return False


class _HtmlToTextParser(HTMLParser):
    """HTML to line-preserving text that drops quoted history (B1).

    Removed: ``blockquote``, ``div.gmail_quote``, ``div[type=cite]``, ``div.OutlookMessageHeader``,
    ``#divRplyFwdMsg`` and everything after it, and an ``<hr>`` followed by a From/Von/De header block.
    """

    _SKIP_TAGS = frozenset({'script', 'style', 'head', 'noscript', 'title'})
    _BLOCK_TAGS = frozenset({
        'p', 'div', 'br', 'li', 'tr', 'td', 'th', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'blockquote', 'section', 'article', 'header', 'footer', 'table',
    })
    _QUOTE_CLASSES = ('gmail_quote', 'yahoo_quoted', 'moz-cite-prefix')
    # Round 5 (5.3): an Outlook reply boundary ends the authored text; it and every later node
    # (siblings included) are quoted history.
    _BOUNDARY_CLASSES = ('outlookmessageheader',)
    _BOUNDARY_IDS = ('divrplyfwdmsg',)

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._quote_tag: str | None = None
        self._quote_depth = 0
        self._stopped = False
        self._chunks: list[str] = []
        self.links: list[str] = []

    def _is_quote_container(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if tag == 'blockquote':
            return True
        values = {key.casefold(): (value or '') for key, value in attrs}
        if tag == 'div':
            classes = values.get('class', '').casefold().split()
            if any(name in classes for name in self._QUOTE_CLASSES):
                return True
            if values.get('type', '').strip().casefold() == 'cite':
                return True
        return False

    def _is_reply_boundary(self, attrs: list[tuple[str, str | None]]) -> bool:
        for key, value in attrs:
            name = key.casefold()
            if name == 'id' and (value or '').strip().casefold() in self._BOUNDARY_IDS:
                return True
            if name == 'class' and any(c in self._BOUNDARY_CLASSES for c in (value or '').casefold().split()):
                return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._stopped:
            return
        low = tag.casefold()
        if self._is_reply_boundary(attrs):
            # Outlook reply/forward header: it and everything after it is quoted history.
            self._stopped = True
            return
        if self._quote_tag is not None:
            if low == self._quote_tag:
                self._quote_depth += 1
            return
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if self._is_quote_container(low, attrs):
            self._quote_tag = low
            self._quote_depth = 1
            self._chunks.append('\n')
            return
        if low == 'hr':
            self._chunks.append(f'\n{_HR_MARKER}\n')
            return
        if low in self._BLOCK_TAGS:
            self._chunks.append('\n')
        if low == 'a':
            for key, value in attrs:
                if key.casefold() == 'href' and value and value.strip().startswith(('http://', 'https://')):
                    self.links.append(value.strip())

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <br/>, <hr/>: never open a quote container or skip region.
        if self._stopped or self._quote_tag is not None or self._skip_depth:
            return
        if self._is_reply_boundary(attrs):
            self._stopped = True
            return
        low = tag.casefold()
        if low == 'hr':
            self._chunks.append(f'\n{_HR_MARKER}\n')
        elif low in self._BLOCK_TAGS:
            self._chunks.append('\n')

    def handle_endtag(self, tag: str) -> None:
        if self._stopped:
            return
        low = tag.casefold()
        if self._quote_tag is not None:
            if low == self._quote_tag:
                self._quote_depth -= 1
                if self._quote_depth <= 0:
                    self._quote_tag = None
                    self._quote_depth = 0
            return
        if low in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if not self._skip_depth and low in self._BLOCK_TAGS:
            self._chunks.append('\n')

    def handle_data(self, data: str) -> None:
        if self._stopped or self._quote_tag is not None or self._skip_depth:
            return
        if data:
            self._chunks.append(data)

    def text_lines(self) -> str:
        raw = ''.join(self._chunks)
        lines = [' '.join(line.split()) for line in raw.splitlines()]
        lines = [line for line in lines if line]
        kept: list[str] = []
        for idx, line in enumerate(lines):
            if line == _HR_MARKER:
                following = [nxt for nxt in lines[idx + 1:idx + 4] if nxt != _HR_MARKER]
                if any(_HEADER_BLOCK_FROM_RE.match(_ascii_fold(nxt)) for nxt in following):
                    break
                continue
            if _starts_header_block(lines, idx):
                # Round 5 (5.3): a "From:/Von:" + "Sent:/Gesendet:" header block ends the authored text.
                break
            kept.append(line)
        return '\n'.join(kept)


def html_to_text(html: str) -> tuple[str, list[str]]:
    """Convert an HTML email body to line-preserving plain text and extracted http(s) links."""
    parser = _HtmlToTextParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001
        # Malformed HTML: keep only what was read before the error; never fall back to the raw
        # markup, which could still hold quoted history.
        return parser.text_lines(), parser.links
    return parser.text_lines(), parser.links


_HEADER_TERMINATOR_RE = re.compile(rb'\r?\n\r?\n')


def _has_complete_header_block(raw_bytes: bytes | None) -> bool:
    """Round 20 (item 10): True only when a blank-line separator ends the header block in ``raw_bytes``."""
    if not raw_bytes:
        return False
    return _HEADER_TERMINATOR_RE.search(raw_bytes) is not None


def _extract_exact_single_message_id(raw_hdr_msg: Message) -> str | None:
    """Round 19 (item 7): return ``<id>`` only if the message has exactly one ``Message-ID`` header
    whose whole undecoded value, stripped of surrounding whitespace, is exactly ``<id>``.

    Round 24 (item 4): a long ID is not discarded; any syntactically valid ID up to the header line
    limit (``EXACT_MESSAGE_ID_MAX_CHARS``) is returned complete, never truncated."""
    values = raw_hdr_msg.get_all('Message-ID')
    if values is None or len(values) != 1:
        return None
    raw_val = _raw_compat32_header_value(values[0])
    stripped = raw_val.strip(' \t\r\n')
    if not stripped or len(stripped) > EXACT_MESSAGE_ID_MAX_CHARS:
        return None
    if not _EXACT_MSGID_RE.fullmatch(stripped):
        return None
    return stripped


def normalize_message_id(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    match = _MSGID_TOKEN_RE.search(cleaned)
    if match:
        return match.group(0).strip()[:512]
    token = cleaned.split()[0].strip()
    return token[:512] if token else None


def _strip_rfc5322_comments_and_quotes(value: str) -> str:
    """Round 9 (R8-3): remove RFC 5322 comments (nested parens, quoted pairs) and quoted strings."""
    out: list[str] = []
    comment_depth = 0
    in_quote = False
    idx = 0
    n = len(value)
    while idx < n:
        ch = value[idx]
        if comment_depth > 0:
            if ch == '\\' and idx + 1 < n:
                idx += 2
                continue
            if ch == '(':
                comment_depth += 1
            elif ch == ')':
                comment_depth -= 1
                if comment_depth == 0:
                    out.append(' ')
            idx += 1
            continue
        if in_quote:
            if ch == '\\' and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_quote = False
                out.append(' ')
            idx += 1
            continue
        if ch == '(':
            comment_depth = 1
            out.append(' ')
            idx += 1
            continue
        if ch == '"':
            in_quote = True
            out.append(' ')
            idx += 1
            continue
        out.append(ch)
        idx += 1
    return ''.join(out)


# Round 11 (R9-I3): RFC 2047 encoded words are opaque in In-Reply-To / References.
# Replace every terminated encoded word (=?charset?enc?text?=) — and any unterminated
# encoded word (=?...) to the end of its line — with a space before comment stripping.
_RFC2047_ENCODED_WORD_RE = re.compile(
    r'=\?[^\s?\r\n]+\?[^\s?\r\n]+\?[^\s?\r\n]*\?='
    r'|=\?[^\r\n]*',
)


def _replace_rfc2047_encoded_words(value: str) -> str:
    """Round 11 (R9-I3): replace RFC 2047 encoded words (and unterminated ones to EOL) with space."""
    return _RFC2047_ENCODED_WORD_RE.sub(' ', value)


def parse_references(value: str | None) -> list[str]:
    """Message-ID tokens of an ``In-Reply-To``/``References`` value, in order, deduped exactly."""
    if not isinstance(value, str) or not value.strip():
        return []
    opaque = _replace_rfc2047_encoded_words(value)
    stripped = _strip_rfc5322_comments_and_quotes(opaque)
    tokens = _MSGID_TOKEN_RE.findall(stripped)
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in tokens:
        cleaned = tok.strip()[:512]
        # Round 5 (5.2): Message-IDs are case-sensitive; dedupe exactly.
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _parse_msgid_headers(values: Iterable[str]) -> list[str]:
    """Parse each header value independently so an unclosed comment/quote never eats the next header."""
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in values:
        for tok in parse_references(clean_persisted_text(raw)):
            if tok not in seen:
                seen.add(tok)
                ordered.append(tok)
    return ordered


def _safe_header_str(msg: Message, name: str) -> str:
    try:
        val = msg.get(name)
        return str(val) if val is not None else ''
    except Exception:  # noqa: BLE001
        return ''


def _safe_header_all(msg: Message, name: str) -> list[str]:
    try:
        vals = msg.get_all(name, [])
        return [str(v) for v in vals if v is not None]
    except Exception:  # noqa: BLE001
        return []


def _decode_part_text(part: Message) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
        if isinstance(content, bytes):
            charset = part.get_content_charset() or 'utf-8'
            try:
                return content.decode(charset, errors='replace')
            except LookupError:
                return content.decode('utf-8', errors='replace')
    except Exception:  # noqa: BLE001
        pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        charset = part.get_content_charset() or 'utf-8'
        try:
            return payload.decode(charset, errors='replace')
        except LookupError:
            return payload.decode('utf-8', errors='replace')
    return ''


def _parse_received_at(header_value: str | None, fallback: datetime) -> datetime:
    if not header_value:
        return fallback
    try:
        dt = parsedate_to_datetime(header_value)
    except (TypeError, ValueError, IndexError, OverflowError, KeyError):
        return fallback
    if dt is None:
        return fallback
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return fallback
    if not (1970 <= dt.year <= 2100):
        return fallback
    return dt


def _unfold_header_text(value: str) -> str:
    """Round 6 (6): RFC 5322 unfolding (a line break followed by whitespace is a continuation)."""
    return re.sub(r'\r?\n[ \t]+', ' ', str(value or ''))


def _dsn_original_message_id(value: str, orig_msgids: list[str], malformed: list[str] | None) -> None:
    """Round 5 (5.4): keep an original Message-ID only when it is exactly one ``<...>`` token.

    Round 6 (6): the value is unfolded first, so a folded second ID or trailing text makes it malformed.
    """
    cleaned = clean_persisted_text(' '.join(_unfold_header_text(value).split())).strip()
    if _DSN_ORIGINAL_MSGID_RE.fullmatch(cleaned):
        orig_msgids.append(cleaned[:512])
    elif cleaned and malformed is not None:
        malformed.append(f'original-message-id:{cleaned[:512]}')
    elif malformed is not None:
        malformed.append('original-message-id:')


def _parse_dsn_block_lines(
    raw_block: str,
    recipients: list[DsnRecipientStatus],
    malformed: list[str] | None = None,
) -> None:
    """Extract ONLY allowlisted per-recipient DSN fields from one block, each judged on its own (D1).

    Round 11 (R9-I1): delivery-status ``Original-Message-ID`` is never used; the Message-ID comes
    solely from the third part (returned original). A per-recipient block is a permanent failure
    only when it holds exactly one ``Action`` equal to ``failed``, exactly one ``Status`` of the
    form ``5.x.x`` and exactly one ``Final-Recipient`` of the form ``rfc822; <one address>``.
    """
    actions: list[str] = []
    statuses: list[str] = []
    finals: list[str] = []
    # Round 6 (6): unfold first so continuation lines remain part of their field.
    for line in _unfold_header_text(raw_block).splitlines():
        if ':' not in line or line[:1].isspace():
            continue
        key, val = line.split(':', 1)
        low = key.strip().casefold()
        cleaned = ' '.join(val.split())
        if low == 'action':
            actions.append(cleaned.casefold())
        elif low == 'status':
            statuses.append(cleaned)
        elif low == 'final-recipient':
            finals.append(cleaned)
    if not (actions or statuses or finals):
        return
    action = actions[0] if len(actions) == 1 else ''
    status_match = _DSN_STATUS_RE.match(statuses[0]) if len(statuses) == 1 else None
    status = statuses[0] if status_match else ''
    final_match = _DSN_FINAL_RECIPIENT_RE.fullmatch(finals[0]) if len(finals) == 1 else None
    final_recipient = (final_match.group(1) or final_match.group(2)).casefold() if final_match else None
    if malformed is not None:
        if finals and final_recipient is None:
            # Two fields, a second ``<...>``, extra tokens or trailing text: malformed (round 6, 6).
            malformed.extend(f'final-recipient:{clean_persisted_text(value)[:320]}' for value in finals)
    permanent = bool(
        action == 'failed'
        and status_match is not None and status_match.group(1) == '5'
        and final_recipient
        and _EMAIL_ADDR_RE.fullmatch(final_recipient)
    )
    recipients.append(DsnRecipientStatus(
        final_recipient=final_recipient,
        action=action,
        status=status,
        permanent_failure=permanent,
    ))


_INVALID_QP_RE = re.compile(rb'=(?![0-9A-Fa-f]{2}|[ \t]*\r?\n)')
# Round 14 (I2a): a soft break padded with spaces/tabs (``=`` + whitespace + CR/LF). RFC 2045
# decoders drop the padding and join the lines; ``quopri`` keeps them apart, so a header the
# sender folded into ``Subject`` could surface as its own line. Such a report is malformed.
_PADDED_QP_SOFT_BREAK_RE = re.compile(rb'=[ \t]+[\r\n]')
_KNOWN_DSN_CTES = frozenset({'7bit', '8bit', 'binary', 'base64', 'quoted-printable'})
_DSN_STATUS_PART_TYPES = frozenset({'message/delivery-status', 'message/global-delivery-status'})
_DSN_FULL_MESSAGE_RETURNED_TYPES = frozenset({'message/rfc822', 'message/global'})
_DSN_HEADERS_ONLY_RETURNED_TYPES = frozenset({'text/rfc822-headers', 'message/global-headers'})
_DSN_RETURNED_PART_TYPES = _DSN_FULL_MESSAGE_RETURNED_TYPES | _DSN_HEADERS_ONLY_RETURNED_TYPES
_BLANK_LINE_RE = re.compile(rb'\r?\n\r?\n')
_MULTIPART_DEFECTS = (
    email_errors.CloseBoundaryNotFoundDefect,
    email_errors.StartBoundaryNotFoundDefect,
    email_errors.NoBoundaryInMultipartDefect,
    email_errors.MultipartInvariantViolationDefect,
    email_errors.InvalidMultipartContentTransferEncodingDefect,
)


# Round 12 (I1): an RFC 2045 ``type/subtype`` token pair, nothing else before the parameters.
_MIME_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_CONTENT_TYPE_SHAPE_RE = re.compile(rf'{_MIME_TOKEN}/{_MIME_TOKEN}')
# Round 12 (I2a): structured headers checked on every node of the returned message.
_STRUCTURED_MIME_HEADERS = ('Content-Type', 'Content-Transfer-Encoding', 'Content-Disposition')


class _ScanBudget:
    """Round 12 (I2b): one budget per report for every unit the DSN scan examines.

    MIME nodes in each walk, raw top-level parts, raw delivery-status blocks and (round 13, I2b)
    the headers-only returned node all draw from the same budget. Round 13 (I2b): a report must
    stay strictly under the budget; reaching ``limit`` units makes it malformed.
    """

    def __init__(self, limit: int | None = None) -> None:
        self.limit = MAX_MIME_PARTS if limit is None else int(limit)
        self.used = 0

    def take(self) -> bool:
        """Count one unit. ``False`` once ``used`` reaches ``limit`` (the report is then malformed)."""
        self.used += 1
        return self.used < self.limit

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit


def _parse_structured_header(name: str, raw_value: Any):
    """Parse one raw header value with ``policy.default``; ``None`` when parsing itself fails."""
    text = _unfold_header_text(_raw_compat32_header_value(raw_value)).strip()
    try:
        return policy.default.header_factory(name.casefold(), text)
    except Exception:  # noqa: BLE001 - an unparseable header is a defect
        return None


def _strict_content_type(headers: Message) -> tuple[str | None, Any]:
    """Round 12 (I1): the media type of ``headers`` without any fallback.

    The raw ``Content-Type`` header must exist exactly once, start with a ``type/subtype`` token
    pair and parse under ``policy.default`` without any header defect. Returns
    ``(content_type, parsed_header)`` or ``(None, None)``; ``get_content_type()``'s default of
    ``text/plain`` is never used.
    """
    values = headers.get_all('Content-Type')
    if values is None or len(values) != 1:
        return None, None
    raw = _unfold_header_text(_raw_compat32_header_value(values[0])).strip()
    media = raw.split(';', 1)[0].strip()
    if not _CONTENT_TYPE_SHAPE_RE.fullmatch(media):
        return None, None
    parsed = _parse_structured_header('Content-Type', raw)
    if parsed is None or getattr(parsed, 'defects', None):
        return None, None
    content_type = str(getattr(parsed, 'content_type', '') or '').casefold()
    if content_type != media.casefold():
        return None, None
    return content_type, parsed


def _structured_header_defect(node: Message) -> str | None:
    """Round 12 (I2a): reject duplicate or defective ``Content-Type``, ``Content-Transfer-Encoding``
    and ``Content-Disposition`` headers on one MIME node (``policy.default`` parsing)."""
    for name in _STRUCTURED_MIME_HEADERS:
        values = node.get_all(name) or []
        if len(values) > 1:
            return f'dsn:duplicate-header:{name.casefold()}'
        for value in values:
            parsed = _parse_structured_header(name, value)
            if parsed is None or getattr(parsed, 'defects', None):
                return f'dsn:header-defect:{name.casefold()}'
    return None


_IDENTITY_CTES = frozenset({'7bit', '8bit', 'binary'})


def _parsed_cte(headers: Message) -> tuple[str | None, str | None]:
    """Round 13 (I2a): the transfer-encoding token from the structured ``policy.default`` parse.

    Returns ``(token, None)`` or ``(None, problem)``. The token is the parsed header's ``.cte``
    (lowercased, comments removed), never a raw string comparison. A missing header is ``7bit``;
    a duplicate or defective header, or any token outside ``_KNOWN_DSN_CTES``, is malformed.
    """
    values = headers.get_all('Content-Transfer-Encoding')
    if values is None:
        return '7bit', None
    if len(values) != 1:
        return None, 'duplicate-cte'
    parsed = _parse_structured_header('Content-Transfer-Encoding', values[0])
    if parsed is None or getattr(parsed, 'defects', None):
        return None, 'cte-defect'
    token = str(getattr(parsed, 'cte', '') or '').strip().lower()
    if token not in _KNOWN_DSN_CTES:
        return None, f'unsupported-cte:{clean_persisted_text(token)[:48]}'
    return token, None


def _decode_transfer_encoding(token: str, raw: bytes) -> bytes | None:
    """Round 13 (I2a): decode ``raw`` with the decoder the parsed CTE ``token`` selects.

    Strict base64 (``validate=True``), strict quoted-printable (no stray ``=`` and, round 14 (I2a),
    no padded soft break: the raw encoded bytes are scanned before decoding), or identity for
    ``7bit``/``8bit``/``binary``. Any other token, or any decode error, returns ``None``.
    """
    if token in _IDENTITY_CTES:
        return raw
    if token == 'base64':
        try:
            return base64.b64decode(re.sub(rb'[\r\n\t ]+', b'', raw), validate=True)
        except (binascii.Error, ValueError):
            return None
    if token == 'quoted-printable':
        if _PADDED_QP_SOFT_BREAK_RE.search(raw) or _INVALID_QP_RE.search(raw):
            return None
        try:
            return quopri.decodestring(raw)
        except Exception:  # noqa: BLE001
            return None
    return None


def _leaf_decode_defect(node: Message) -> str | None:
    """Round 12 (I2a) + Round 13 (I2a): decode one leaf payload with the decoder selected by the
    parsed ``Content-Transfer-Encoding`` token (see ``_parsed_cte``); fail on any problem."""
    token, problem = _parsed_cte(node)
    if token is None:
        return f'dsn:leaf-{problem}'
    raw_payload = node.get_payload(decode=False)
    if not isinstance(raw_payload, str):
        return 'dsn:leaf-decode-failed'
    try:
        raw_bytes = raw_payload.encode('utf-8', errors='surrogateescape')
    except UnicodeEncodeError:
        return 'dsn:leaf-decode-failed'
    if _decode_transfer_encoding(token, raw_bytes) is None:
        return 'dsn:leaf-decode-failed'
    return None


def _scan_mime_tree_defects(
    root: Message,
    *,
    all_defects: bool = False,
    strict_nodes: bool = False,
    budget: _ScanBudget | None = None,
    max_depth: int | None = None,
) -> list[str]:
    """Round 10 + Round 11 (R9-I2) + Round 12 (I2a, I2b): walk ``root`` with bounded depth,
    drawing every node from ``budget``, failing closed.

    Rejects on any defect (all parse defects when ``all_defects=True``, otherwise multipart
    defects), when ``max_depth`` is exceeded, or when the shared ``budget`` is spent. With
    ``strict_nodes=True`` every node's structured MIME headers must parse without defects and every
    leaf payload is decoded during the walk (see ``_leaf_decode_defect``).
    """
    scan_budget = budget if budget is not None else _ScanBudget()
    depth_limit = MAX_MIME_DEPTH if max_depth is None else max_depth
    found: list[str] = []
    stack: list[tuple[Message, int]] = [(root, 0)]
    while stack:
        part, depth = stack.pop()
        if depth > depth_limit:
            found.append('dsn:scan-limit-depth')
            return found
        if not scan_budget.take():
            found.append('dsn:scan-limit-parts')
            return found
        for defect in getattr(part, 'defects', ()) or ():
            if all_defects or isinstance(defect, _MULTIPART_DEFECTS):
                found.append(f'dsn:defect:{type(defect).__name__}')
        if strict_nodes:
            header_problem = _structured_header_defect(part)
            if header_problem is not None:
                found.append(header_problem)
                return found
        payload = part.get_payload()
        if isinstance(payload, list):
            for child in reversed(payload):
                if isinstance(child, Message):
                    stack.append((child, depth + 1))
        elif strict_nodes:
            leaf_problem = _leaf_decode_defect(part)
            if leaf_problem is not None:
                found.append(leaf_problem)
                return found
    return found


def _raw_compat32_header_value(value: Any) -> str:
    """Decode a raw ``policy.compat32`` header value without losing folded or trailing text."""
    if isinstance(value, str):
        return value.encode('utf-8', errors='surrogateescape').decode('utf-8', errors='replace')
    return str(value)


def _split_part_headers_and_body(raw: bytes) -> tuple[bytes, bytes | None]:
    """Split raw MIME bytes into ``(header_bytes, body_bytes)`` at the first blank line."""
    if raw.startswith(b'\r\n'):
        return b'', raw[2:]
    if raw.startswith(b'\n'):
        return b'', raw[1:]
    match = _BLANK_LINE_RE.search(raw)
    if match is None:
        return raw, None
    return raw[:match.start()], raw[match.end():]


def _split_raw_multipart_parts(
    raw_bytes: bytes,
    boundary: str,
    *,
    budget: _ScanBudget | None = None,
) -> list[bytes] | None:
    """Round 9 (R8-2a) + Round 10 + Round 11 (R9-I2) + Round 12 (I2b): slice raw MIME part bytes
    straight from ``raw_bytes`` without re-serialising, requiring the closing ``--boundary--``
    delimiter and failing closed once the shared scan ``budget`` is spent."""
    if not boundary:
        return None
    scan_budget = budget if budget is not None else _ScanBudget()
    _root_headers, root_body = _split_part_headers_and_body(raw_bytes)
    if root_body is None:
        return None
    try:
        boundary_bytes = boundary.encode('latin-1', errors='surrogateescape')
    except Exception:  # noqa: BLE001
        return None
    pattern = re.compile(
        rb'^--' + re.escape(boundary_bytes) + rb'(--)?[ \t]*(?:\r?\n|$)',
        re.MULTILINE,
    )
    parts: list[bytes] = []
    part_start: int | None = None
    closed = False
    for match in pattern.finditer(root_body):
        if part_start is not None:
            chunk = root_body[part_start:match.start()]
            # Per RFC 2046 section 5.1.1, the single line break before the boundary belongs to the delimiter.
            if chunk.endswith(b'\r\n'):
                chunk = chunk[:-2]
            elif chunk.endswith(b'\n'):
                chunk = chunk[:-1]
            parts.append(chunk)
            if not scan_budget.take():
                return None
        if match.group(1) == b'--':
            closed = True
            break
        part_start = match.end()
    if not closed:
        return None
    return parts


def _decode_dsn_returned_part(
    part_headers: Message,
    raw_body: bytes | None,
    *,
    part_ctype: str,
    budget: _ScanBudget | None = None,
) -> tuple[Message | None, str | None]:
    """Round 8 (2) + Round 9 (R8-2a/R8-2b) + Round 11 (R9-I2): decode raw MIME body bytes by CTE,
    then strictly validate.

    * For ``message/rfc822`` / ``message/global``, parses the decoded bytes as a full message
      (``headersonly=False``) and rejects on ANY parse defect in the entire nested tree (including
      a missing inner closing boundary) or if any scan limit (parts, depth, bytes) is exceeded.
      Round 12 (I2a): the same bounded walk rejects defective or duplicate ``Content-Type``,
      ``Content-Transfer-Encoding`` and ``Content-Disposition`` headers on every node and decodes
      every leaf payload (strict base64), failing on any decode defect.
    * For ``text/rfc822-headers`` / ``message/global-headers``, parses headers-only and rejects on
      any header defect or unexpected trailing body.
    """
    digest = hashlib.sha256(raw_body or b'').hexdigest()[:16]
    if getattr(part_headers, 'defects', None):
        return None, f'returned-part:part-header-defect:{digest}'

    # Round 13 (I2a): the decoder is selected by the parsed CTE token, as for every leaf.
    cte, cte_problem = _parsed_cte(part_headers)
    if cte is None:
        return None, f'returned-part:{cte_problem}:{digest}'

    if raw_body is None:
        return None, f'returned-part:unparseable:{digest}'
    if len(raw_body) > DSN_MAX_SCAN_BYTES:
        return None, f'returned-part:scan-limit-bytes:{digest}'
    if cte not in _IDENTITY_CTES and not raw_body.strip():
        return None, f'returned-part:decode-failed:{digest}'
    decoded = _decode_transfer_encoding(cte, raw_body)
    if decoded is None:
        return None, f'returned-part:decode-failed:{digest}'

    if len(decoded) > DSN_MAX_SCAN_BYTES:
        return None, f'returned-part:scan-limit-bytes:{digest}'
    if not decoded.strip():
        return None, f'returned-part:unparseable:{digest}'

    is_full_msg = part_ctype in _DSN_FULL_MESSAGE_RETURNED_TYPES
    try:
        sub_msg = BytesParser(policy=policy.compat32).parsebytes(decoded, headersonly=not is_full_msg)
    except Exception:  # noqa: BLE001
        return None, f'returned-part:unparseable:{digest}'
    if not sub_msg.items():
        return None, f'returned-part:unparseable:{digest}'
    if is_full_msg:
        tree_defects = _scan_mime_tree_defects(sub_msg, all_defects=True, strict_nodes=True, budget=budget)
        if tree_defects:
            return None, f'returned-part:{tree_defects[0]}:{digest}'
    else:
        # Round 13 (I2b): the headers-only returned node is charged to the same budget.
        scan_budget = budget if budget is not None else _ScanBudget()
        if not scan_budget.take():
            return None, f'returned-part:dsn:scan-limit-parts:{digest}'
        if getattr(sub_msg, 'defects', None):
            return None, f'returned-part:header-defect:{digest}'
        trailing = sub_msg.get_payload()
        if isinstance(trailing, str) and trailing.strip():
            return None, f'returned-part:unexpected-body:{digest}'
    return sub_msg, None


_DSN_BLOCK_SEPARATOR_RE = re.compile(r'\r?\n\r?\n+')


def _iter_dsn_blocks(text: str) -> Iterable[str]:
    """Yield the non-blank blocks of a raw delivery-status body lazily (blank-line separated)."""
    start = 0
    for match in _DSN_BLOCK_SEPARATOR_RE.finditer(text):
        block = text[start:match.start()]
        if block.strip():
            yield block
        start = match.end()
    tail = text[start:]
    if tail.strip():
        yield tail


def _extract_dsn_info(
    msg: Message,
    malformed: list[str] | None = None,
    *,
    raw_bytes: bytes | None = None,
) -> tuple[bool, tuple[str, ...], tuple[DsnRecipientStatus, ...]]:
    """Item 2 & Item 4 + Round 11 (R9-I1, R9-I2): strict RFC 3464 3-part DSN extraction.

    Accepts a DSN for automatic effects ONLY when all of these hold:
    - Top level is ``multipart/report`` with ``report-type=delivery-status`` (case-insensitive).
    - Exactly 3 top-level parts in order:
      1. ``text/*``
      2. ``message/delivery-status`` or ``message/global-delivery-status``
      3. returned original (``message/rfc822``, ``text/rfc822-headers``, ``message/global``,
         ``message/global-headers``)
    - Part 3 yields exactly one ``Message-ID`` (the sole ID used for matching; no fallback to
      delivery-status ``Original-Message-ID``).
    - No parse defect (including nested boundaries in full returned messages) and no scan limit
      (parts, depth, bytes) is reached.
    - Round 12 (I1): the root and each of the 3 parts carry exactly one raw ``Content-Type``
      header of ``type/subtype`` shape that parses under ``policy.default`` without defects
      (``get_content_type()``'s ``text/plain`` fallback is never used).
    - Round 12 (I2b): one ``_ScanBudget`` counts every MIME node of every walk, every raw
      top-level part and every raw delivery-status block (both status part types).

    Anything else is malformed and returns ``(True, (), ())`` (no automatic effect).
    """
    root_ctype = (msg.get_content_type() or '').casefold()
    report_type = str(msg.get_param('report-type') or '').strip().strip('"').casefold()
    if root_ctype != 'multipart/report' or report_type != 'delivery-status':
        return False, (), ()

    local_malformed = malformed if malformed is not None else []
    budget = _ScanBudget()
    if raw_bytes is None:
        local_malformed.append('dsn:missing-raw-source')
        return True, (), ()
    if len(raw_bytes) > DSN_MAX_SCAN_BYTES:
        local_malformed.append('dsn:scan-limit-bytes')
        return True, (), ()

    mp_defects = _scan_mime_tree_defects(msg, all_defects=False, budget=budget)
    if mp_defects:
        local_malformed.extend(mp_defects)
        return True, (), ()

    try:
        root_headers = BytesParser(policy=policy.compat32).parsebytes(raw_bytes, headersonly=True)
    except Exception:  # noqa: BLE001
        local_malformed.append('dsn:parse-failed')
        return True, (), ()
    if getattr(root_headers, 'defects', None):
        local_malformed.append('dsn:root-header-defect')
        return True, (), ()
    # Round 12 (I1): strict root Content-Type, no fallback, no header defects.
    strict_root_type, strict_root_header = _strict_content_type(root_headers)
    strict_report_type = ''
    if strict_root_header is not None:
        strict_report_type = str(dict(strict_root_header.params).get('report-type') or '').strip().casefold()
    if strict_root_type != 'multipart/report' or strict_report_type != 'delivery-status':
        local_malformed.append('dsn:root-invalid-content-type')
        return True, (), ()
    root_header_problem = _structured_header_defect(root_headers)
    if root_header_problem is not None:
        local_malformed.append(f'dsn:root-{root_header_problem.removeprefix("dsn:")}')
        return True, (), ()

    boundary = root_headers.get_boundary()
    raw_parts = _split_raw_multipart_parts(raw_bytes, boundary or '', budget=budget)
    if raw_parts is None:
        if budget.exhausted:
            local_malformed.append('dsn:scan-limit-parts')
        else:
            local_malformed.append('dsn:missing-close-boundary')
        return True, (), ()
    if len(raw_parts) != 3:
        local_malformed.append(f'dsn:invalid-part-count:{len(raw_parts)}')
        return True, (), ()

    parsed_parts: list[tuple[Message, bytes | None, str]] = []
    for idx, part_raw in enumerate(raw_parts, start=1):
        part_hdr_bytes, part_body_bytes = _split_part_headers_and_body(part_raw)
        try:
            part_headers = BytesParser(policy=policy.compat32).parsebytes(part_hdr_bytes, headersonly=True)
        except Exception:  # noqa: BLE001
            local_malformed.append(f'dsn:part{idx}-parse-failed')
            return True, (), ()
        if getattr(part_headers, 'defects', None):
            local_malformed.append(f'dsn:part{idx}-header-defect')
            return True, (), ()
        # Round 12 (I1): exactly one well-formed Content-Type; no default, no header defects.
        part_ctype, _parsed_ct = _strict_content_type(part_headers)
        if part_ctype is None:
            local_malformed.append(f'dsn:part{idx}-invalid-content-type')
            return True, (), ()
        part_header_problem = _structured_header_defect(part_headers)
        if part_header_problem is not None:
            local_malformed.append(f'dsn:part{idx}-{part_header_problem.removeprefix("dsn:")}')
            return True, (), ()
        parsed_parts.append((part_headers, part_body_bytes, part_ctype))

    _p1_headers, _p1_body, p1_ctype = parsed_parts[0]
    p2_headers, p2_body, p2_ctype = parsed_parts[1]
    p3_headers, p3_body, p3_ctype = parsed_parts[2]

    if not p1_ctype.startswith('text/'):
        local_malformed.append(f'dsn:invalid-part1-type:{clean_persisted_text(p1_ctype)[:48]}')
        return True, (), ()
    if p2_ctype not in _DSN_STATUS_PART_TYPES:
        local_malformed.append(f'dsn:invalid-part2-type:{clean_persisted_text(p2_ctype)[:48]}')
        return True, (), ()
    if p3_ctype not in _DSN_RETURNED_PART_TYPES:
        local_malformed.append(f'dsn:invalid-part3-type:{clean_persisted_text(p3_ctype)[:48]}')
        return True, (), ()
    if not p2_body or not p2_body.strip():
        local_malformed.append('dsn:empty-delivery-status')
        return True, (), ()

    recipients: list[DsnRecipientStatus] = []
    raw_status_text = p2_body.decode('utf-8', errors='replace')
    # Round 12 (I2b): every raw per-message / per-recipient block draws from the same budget, in
    # both message/delivery-status and message/global-delivery-status.
    for block in _iter_dsn_blocks(raw_status_text):
        if not budget.take():
            local_malformed.append('dsn:scan-limit-parts')
            return True, (), ()
        _parse_dsn_block_lines(block, recipients, local_malformed)

    returned_msgids: list[str] = []
    sub_msg, decode_err = _decode_dsn_returned_part(p3_headers, p3_body, part_ctype=p3_ctype, budget=budget)
    if decode_err is not None:
        local_malformed.append(decode_err)
    else:
        digest = hashlib.sha256(p3_body or b'').hexdigest()[:16]
        if sub_msg is None or not _header_present(sub_msg, 'Message-ID'):
            local_malformed.append(f'returned-part:missing-message-id:{digest}')
        else:
            ids = [_raw_compat32_header_value(v) for v in (sub_msg.get_all('Message-ID') or ())]
            if len(ids) != 1:
                local_malformed.append(
                    'original-message-id:'
                    + ' '.join(clean_persisted_text(_unfold_header_text(v))[:256] for v in ids)
                )
            else:
                _dsn_original_message_id(ids[0], returned_msgids, local_malformed)
        if len(returned_msgids) != 1:
            local_malformed.append('returned-part:invalid-message-id-count')

    if local_malformed:
        return True, (), ()
    return True, tuple(returned_msgids), tuple(recipients)


@dataclass(frozen=True)
class CalendarEvent:
    """One VEVENT: its ATTENDEE addresses, SUMMARY, and SUMMARY plus DESCRIPTION (memory only)."""
    attendees: tuple[str, ...]
    summary: str
    text: str


@dataclass(frozen=True)
class CalendarInfo:
    method: str | None
    attendees: tuple[str, ...]
    summary: str
    text: str
    events: tuple[CalendarEvent, ...] = ()


def _ics_unescape(value: str) -> str:
    return (value.replace('\\n', ' ').replace('\\N', ' ').replace('\\,', ',')
            .replace('\\;', ';').replace('\\\\', '\\'))


def _parse_calendar(part: Message) -> CalendarInfo:
    """Read METHOD, and per VEVENT the ATTENDEE addresses, SUMMARY and DESCRIPTION (B4, round 5 5.6).

    The body ``METHOD`` wins over the MIME ``method`` parameter when they disagree. Each VEVENT is kept
    on its own so that an attendee of one event never combines with the interview wording of another.
    """
    raw = _decode_part_text(part)[:65536] if part is not None else ''
    unfolded: list[str] = []
    for line in raw.splitlines():
        if line[:1] in (' ', '\t') and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    body_method: str | None = None
    param_method: str | None = None
    raw_param = part.get_param('method') if part is not None else None
    if isinstance(raw_param, str) and raw_param.strip():
        param_method = raw_param.strip().strip('"').upper()

    events: list[CalendarEvent] = []
    current: dict[str, Any] | None = None
    depth = 0

    def close_event(event: dict[str, Any]) -> None:
        summary = clean_persisted_text(' '.join(event['summary'].split())[:300])
        text_value = clean_persisted_text(f"{event['summary']}\n{event['description']}".strip())
        events.append(CalendarEvent(
            attendees=tuple(dict.fromkeys(event['attendees'])), summary=summary, text=text_value,
        ))

    for line in unfolded:
        if ':' not in line:
            continue
        name_part, value = line.split(':', 1)
        name = name_part.split(';', 1)[0].strip().upper()
        upper_value = value.strip().upper()
        if name == 'BEGIN':
            if upper_value == 'VEVENT' and current is None:
                current = {'attendees': [], 'summary': '', 'description': ''}
                depth = 0
            elif current is not None:
                depth += 1  # nested component such as VALARM
            continue
        if name == 'END':
            if current is not None and depth > 0:
                depth -= 1
            elif current is not None and upper_value == 'VEVENT':
                close_event(current)
                current = None
            continue
        if name == 'METHOD' and current is None and body_method is None:
            body_method = upper_value or None
            continue
        if current is None or depth > 0:
            continue
        if name == 'ATTENDEE':
            current['attendees'].extend(addr.casefold() for addr in _EMAIL_ADDR_RE.findall(value))
        elif name == 'SUMMARY' and not current['summary']:
            current['summary'] = ' '.join(_ics_unescape(value).split())[:300]
        elif name == 'DESCRIPTION' and not current['description']:
            current['description'] = ' '.join(_ics_unescape(value).split())[:2000]
    if current is not None:
        close_event(current)

    method = body_method or param_method
    first = events[0] if events else CalendarEvent((), '', '')
    return CalendarInfo(
        method=method,
        attendees=first.attendees,
        summary=first.summary,
        text=first.text,
        events=tuple(events),
    )


def authserv_id() -> str:
    """The receiving provider's authserv-id from ``RADIUS_APPLY_IMAP_AUTHSERV_ID`` ('' when unset)."""
    value = (os.environ.get('RADIUS_APPLY_IMAP_AUTHSERV_ID') or '').strip()
    if not value or any(ch.isspace() or ch in ';()' for ch in value):
        return ''
    return value.casefold()


def _authentication_results_pass(msg: Message, from_domain: str) -> bool:
    """Round 5 (5.2) / round 6 (5): sender authentication for strong domain matches.

    Without ``RADIUS_APPLY_IMAP_AUTHSERV_ID`` there is no trusted provenance, so this is always False
    (a domain-only match stays weak; reply-chain matches do not use this). With it, the topmost
    ``Authentication-Results`` header (added by the receiving provider; lower ones can be forged by the
    sender) must carry exactly that authserv-id and show ``dmarc=pass`` with ``header.from`` equal to
    the From domain, or else ``dkim=pass`` with ``header.d`` aligned to it (same registrable domain).
    ``header.i`` is never used.
    """
    pinned = authserv_id()
    if not pinned:
        return False
    from_dom = canonicalize_host(from_domain or '')
    if not from_dom:
        return False
    headers = _safe_header_all(msg, 'Authentication-Results')
    if not headers:
        return False
    top = re.sub(r'\([^()]*\)', ' ', ' '.join(str(headers[0]).split()))
    authserv, _sep, rest = top.partition(';')
    authserv_tokens = authserv.strip().split()
    if not authserv_tokens or authserv_tokens[0].casefold() != pinned:
        return False
    from_root = registrable_domain(from_dom)
    for clause in rest.split(';'):
        match = re.match(r'\s*(dmarc|dkim)\s*=\s*([a-z]+)\b(.*)$', clause, re.I | re.S)
        if not match or match.group(2).casefold() != 'pass':
            continue
        props = {
            key.casefold(): value.strip('"').strip()
            for key, value in re.findall(r'([a-z][a-z0-9.\-]*)\s*=\s*("[^"]*"|[^\s;]+)', match.group(3), re.I)
        }
        method = match.group(1).casefold()
        if method == 'dmarc':
            if canonicalize_host(props.get('header.from', '')) == from_dom:
                return True
        else:
            signer = canonicalize_host(props.get('header.d', ''))
            if signer and (signer == from_dom or (from_root and registrable_domain(signer) == from_root)):
                return True
    return False


def _header_present(msg: Message, name: str) -> bool:
    try:
        return msg.get_all(name) is not None
    except Exception:  # noqa: BLE001
        return False


def _has_list_header(msg: Message) -> bool:
    """Round 23 (item 4): True when ANY header name starts with ``List-`` (case-insensitive).

    Presence counts, even with an empty value. Unreadable header names count as list mail (fail closed).
    """
    try:
        names = msg.keys()
    except Exception:  # noqa: BLE001
        return True
    for name in names:
        try:
            if str(name).strip().casefold().startswith('list-'):
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


_AUTO_REPLY_FLAG_HEADERS = ('X-Autoreply', 'X-Autorespond')


def _header_values_all(msg: Message, name: str) -> list[str] | None:
    """Every occurrence of ``name`` as a string (``[]`` if absent), or ``None`` if unreadable.

    Round 22 (item 4): a no-effect header counts on ANY occurrence, never only the first.
    """
    try:
        values = msg.get_all(name)
    except Exception:  # noqa: BLE001
        return None
    if values is None:
        return []
    out: list[str] = []
    for value in values:
        try:
            out.append(str(value) if value is not None else '')
        except Exception:  # noqa: BLE001
            return None
    return out


def _auto_submitted_token(value: str) -> str:
    return value.strip().split(';', 1)[0].strip().casefold()


def _has_no_effect_headers(msg: Message) -> tuple[str, bool, bool]:
    """Return ``(auto_submitted_value, auto_submitted_flag, has_bulk_or_auto_reply_header)``.

    C2: headers count by presence. Round 22 (item 4): EVERY occurrence is checked (``get_all``);
    if any occurrence signals auto-reply, bulk or list mail, the mail has no automatic effect. An
    unreadable header counts as a signal (fail closed).
    Round 22 (item 3): ``Auto-Submitted`` is reported separately because it is the only rule a DSN
    is exempt from; every other signal below also applies to DSNs.

    - ``Auto-Submitted``: any occurrence other than ``no``.
    - Round 23 (item 4): any header whose name starts with ``List-`` (case-insensitive): present,
      even when empty.
    - ``X-Autoreply`` / ``X-Autorespond``: any occurrence other than exactly ``no`` or ``false``.
    - ``X-Auto-Response-Suppress``: any occurrence with a value other than empty or ``none``.
    - ``Precedence``: any occurrence of ``bulk``, ``list`` or ``junk``.
    """
    auto_submitted = ''
    auto_flag = False
    auto_values = _header_values_all(msg, 'Auto-Submitted')
    if auto_values is None:
        auto_flag = True
    else:
        for value in auto_values:
            token = _auto_submitted_token(value)
            if token != 'no':
                auto_flag = True
                if not auto_submitted:
                    auto_submitted = token

    no_effect = _has_list_header(msg)
    for header_name in _AUTO_REPLY_FLAG_HEADERS:
        values = _header_values_all(msg, header_name)
        if values is None or any(v.strip().casefold() not in ('no', 'false') for v in values):
            no_effect = True
    values = _header_values_all(msg, 'X-Auto-Response-Suppress')
    if values is None or any(v.strip().casefold() not in ('', 'none') for v in values):
        no_effect = True
    values = _header_values_all(msg, 'Precedence')
    if values is None or any(v.strip().casefold() in ('bulk', 'list', 'junk') for v in values):
        no_effect = True
    return auto_submitted, auto_flag, no_effect


_SKIPPED_SUBTREE_TYPES = frozenset({
    'message/rfc822',
    'message/global',
    'text/rfc822-headers',
    'message/global-headers',
    'message/delivery-status',
    'message/global-delivery-status',
})


def _is_attachment(part: Message) -> bool:
    try:
        return (part.get_content_disposition() or '').casefold() == 'attachment'
    except Exception:  # noqa: BLE001
        return True


def _select_body(part: Message, counter: list[int]) -> tuple[str, str] | None:
    """B2/B3: Pick the top-level body as ``('plain'|'html', text)``.

    The first body part is the body. Inside ``multipart/alternative`` a ``text/plain`` part at that
    level wins; HTML is used only when no plain part exists at the same level. Attachments (also a
    root attachment), embedded messages, header parts, calendars and the non-first parts of
    ``multipart/report`` never yield text. At most 200 MIME parts are examined.
    """
    if counter[0] >= MAX_MIME_PARTS:
        return None
    counter[0] += 1
    ctype = (part.get_content_type() or '').casefold()
    if _is_attachment(part) or ctype in _SKIPPED_SUBTREE_TYPES or ctype == 'text/calendar':
        return None
    if part.is_multipart():
        payload = part.get_payload()
        if not isinstance(payload, list):
            return None
        children = [child for child in payload if isinstance(child, Message)]
        if ctype == 'multipart/report':
            children = children[:1]
        if ctype == 'multipart/alternative':
            for child in children:
                if counter[0] >= MAX_MIME_PARTS:
                    return None
                if (child.get_content_type() or '').casefold() == 'text/plain' and not _is_attachment(child):
                    counter[0] += 1
                    text_val = _decode_part_text(child)
                    if text_val.strip():
                        return ('plain', text_val)
        for child in children:
            found = _select_body(child, counter)
            if found is not None:
                return found
        return None
    if ctype == 'text/plain':
        text_val = _decode_part_text(part)
        return ('plain', text_val) if text_val.strip() else None
    if ctype == 'text/html':
        html_val = _decode_part_text(part)
        return ('html', html_val) if html_val.strip() else None
    return None


def parse_email_bytes(
    raw_bytes: bytes,
    *,
    uid: int | None = None,
    uidvalidity: int | None = None,
    folder: str | None = None,
    fallback_received_at: datetime | None = None,
) -> ParsedEmail:
    """Parse raw RFC 5322 email bytes with stdlib email (policy=default).

    - Bounded to at most 200 MIME parts.
    - The snippet, match and classification text come only from the top-level body (B3); a root
      attachment has no text (B2); HTML quote containers are removed (B1).
    - Attachments, ``message/rfc822``, ``message/global``, ``text/rfc822-headers`` and non-first
      parts of ``multipart/report`` are never read as text.
    - Calendar parts contribute METHOD, attendees and SUMMARY/DESCRIPTION only (B4).
    - Every stored string is stripped of NUL and other control characters (B5).
    - Bad or overflowing Date headers fall back to ``fallback_received_at`` (INTERNALDATE or now).
    """
    now = fallback_received_at or datetime.now(timezone.utc)
    msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)

    raw_msgid = normalize_message_id(clean_persisted_text(_safe_header_str(msg, 'Message-ID')))
    if not raw_msgid:
        digest = hashlib.sha256(raw_bytes[:4096]).hexdigest()[:24]
        raw_msgid = f'<generated-{uidvalidity or 0}-{uid or 0}-{digest}@radius.invalid>'

    # Round 10 (R9-I3) + Round 19 (item 7) + Round 20 (item 10): read In-Reply-To, References,
    # and exact single Message-ID from raw undecoded compat32 headers (no RFC 2047 decoding).
    # Suppress a digest ONLY when a complete header block (blank-line separator) was fetched.
    exact_message_id: str | None = None
    try:
        raw_hdr_msg = BytesParser(policy=policy.compat32).parsebytes(raw_bytes, headersonly=True)
        raw_irt_values = [_raw_compat32_header_value(v) for v in (raw_hdr_msg.get_all('In-Reply-To') or ())]
        raw_ref_values = [_raw_compat32_header_value(v) for v in (raw_hdr_msg.get_all('References') or ())]
        if _has_complete_header_block(raw_bytes):
            exact_message_id = _extract_exact_single_message_id(raw_hdr_msg)
    except Exception:  # noqa: BLE001
        raw_irt_values = []
        raw_ref_values = []
        exact_message_id = None
    in_reply_to_ids = tuple(_parse_msgid_headers(raw_irt_values))
    in_reply_to = in_reply_to_ids[0] if in_reply_to_ids else None
    references = _parse_msgid_headers(raw_ref_values)

    from_pairs = getaddresses(_safe_header_all(msg, 'From'))
    from_name = ''
    from_address = ''
    if from_pairs:
        from_name = clean_persisted_text(' '.join((from_pairs[0][0] or '').split()))[:200]
        from_address = clean_persisted_text((from_pairs[0][1] or '').strip().casefold())[:320]
    from_domain = from_address.rsplit('@', 1)[-1].casefold()[:255] if '@' in from_address else ''

    subject = clean_persisted_text(' '.join(_safe_header_str(msg, 'Subject').split()))[:500]
    received_at = _parse_received_at(_safe_header_str(msg, 'Date'), now)
    auto_submitted, auto_submitted_flag, has_no_effect_header = _has_no_effect_headers(msg)

    dsn_malformed: list[str] = []
    is_dsn_report, dsn_original_message_ids, dsn_recipients = _extract_dsn_info(
        msg, dsn_malformed, raw_bytes=raw_bytes,
    )
    if dsn_malformed:
        # Round 5 (5.4) / round 6 (6): a malformed ``Original-Message-ID`` or ``Final-Recipient``
        # anywhere in the report means the report has no effect.
        dsn_original_message_ids = ()

    # Calendar parts and links (HTML anywhere in the body tree, never attachments).
    links: list[str] = []
    calendars: list[CalendarInfo] = []
    parts_seen = 0

    def _visit(part: Message, *, is_root: bool = False) -> None:
        nonlocal parts_seen
        if parts_seen >= MAX_MIME_PARTS:
            return
        parts_seen += 1
        ctype = (part.get_content_type() or '').casefold()
        filename = (part.get_filename() or '').casefold()
        if ctype == 'text/calendar' or (filename.endswith('.ics') and ctype == 'application/ics'):
            # Calendar invites may arrive as attachments: read only METHOD/attendees/summary.
            calendars.append(_parse_calendar(part))
            return
        if _is_attachment(part) or ctype in _SKIPPED_SUBTREE_TYPES:
            return
        if part.is_multipart():
            payload = part.get_payload()
            if not isinstance(payload, list):
                return
            children = [child for child in payload if isinstance(child, Message)]
            if ctype == 'multipart/report':
                children = children[:1]
            for child in children:
                if parts_seen >= MAX_MIME_PARTS:
                    break
                _visit(child)
            return
        if ctype == 'text/html':
            _converted, html_links = html_to_text(_decode_part_text(part))
            links.extend(html_links)

    _visit(msg, is_root=True)

    calendar = next((c for c in calendars if c.method == 'CANCEL'), None)
    if calendar is None:
        calendar = next((c for c in calendars if c.method == 'REQUEST'), None)
    if calendar is None and calendars:
        calendar = calendars[0]
    calendar_method = calendar.method if calendar is not None else None

    body = _select_body(msg, [0])
    if body is None:
        body_text = ''
    elif body[0] == 'html':
        body_text, _links = html_to_text(body[1])
    else:
        body_text = body[1]
    body_text = clean_persisted_text(body_text)

    collapsed_body = ' '.join(body_text.split())
    match_body = collapsed_body[:MATCH_BODY_MAX_CHARS]

    # Item 6: Strip quoted reply history BEFORE collapsing whitespace for classification.
    authored_text = strip_quoted_history(body_text)
    classify_body = authored_text[:CLASSIFY_BODY_MAX_CHARS]
    # Round 5 (5.3): the snippet comes only from the authored, quote-stripped text.
    snippet = ' '.join(authored_text.split())[:SNIPPET_MAX_CHARS]

    failed_rcpts = tuple(dict.fromkeys(
        r.final_recipient for r in dsn_recipients if r.permanent_failure and r.final_recipient
    ))
    dedup_links = tuple(dict.fromkeys(links))

    return ParsedEmail(
        uid=uid,
        folder=folder,
        uidvalidity=uidvalidity,
        raw_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        message_id=raw_msgid,
        in_reply_to=in_reply_to,
        in_reply_to_ids=in_reply_to_ids,
        references=tuple(references),
        from_address=from_address,
        from_name=from_name,
        from_domain=from_domain,
        subject=subject,
        received_at=received_at,
        snippet=snippet,
        match_body=match_body,
        classify_body=classify_body,
        has_calendar_invite=(calendar_method == 'REQUEST'),
        is_dsn_report=is_dsn_report,
        links=dedup_links,
        dsn_original_message_ids=dsn_original_message_ids,
        dsn_failed_recipients=failed_rcpts,
        auto_submitted=auto_submitted,
        auto_submitted_flag=auto_submitted_flag,
        has_no_effect_header=has_no_effect_header,
        calendar_method=calendar_method,
        dsn_recipients=dsn_recipients,
        calendar_attendees=calendar.attendees if calendar is not None else (),
        calendar_summary=calendar.summary if calendar is not None else '',
        calendar_text=calendar.text if calendar is not None else '',
        calendar_events=calendar.events if calendar is not None else (),
        sender_authenticated=_authentication_results_pass(msg, from_domain),
        exact_message_id=exact_message_id,
    )


def parse_too_large_email(
    fetched: FetchedRawEmail,
    *,
    folder: str,
    uidvalidity: int | None,
    fallback_received_at: datetime,
) -> ParsedEmail:
    """Build a metadata-only quarantine record for a body that was not read (Item 13, G2).

    The kind is ``size_unknown`` when the server reported no RFC822.SIZE, otherwise ``too_large``
    (over 5 MB, or a truncated literal; the review reason says which).
    """
    received_at = fetched.internal_date or fallback_received_at
    from_address = 'unknown@invalid'
    from_name = ''
    from_domain = ''
    subject = ''
    raw_msgid = None
    exact_message_id: str | None = None
    auto_submitted = ''
    auto_submitted_flag = False
    has_no_effect_header = False

    reason = fetched.quarantine or 'too_large'
    if fetched.header_bytes:
        # Round 20 (item 10): a truncated message is NEVER suppressed, and headers-only fetches
        # suppress a digest only when a blank-line separator confirms the complete header block.
        if reason != 'truncated' and _has_complete_header_block(fetched.header_bytes):
            try:
                raw_hdr_msg = BytesParser(policy=policy.compat32).parsebytes(fetched.header_bytes, headersonly=True)
                exact_message_id = _extract_exact_single_message_id(raw_hdr_msg)
            except Exception:  # noqa: BLE001
                exact_message_id = None
        try:
            hdr = BytesParser(policy=policy.default).parsebytes(fetched.header_bytes)
            raw_msgid = normalize_message_id(clean_persisted_text(_safe_header_str(hdr, 'Message-ID')))
            from_pairs = getaddresses(_safe_header_all(hdr, 'From'))
            if from_pairs:
                from_name = clean_persisted_text(' '.join((from_pairs[0][0] or '').split()))[:200]
                from_address = (
                    clean_persisted_text((from_pairs[0][1] or '').strip().casefold())[:320] or 'unknown@invalid'
                )
            from_domain = from_address.rsplit('@', 1)[-1].casefold()[:255] if '@' in from_address else ''
            subject = clean_persisted_text(' '.join(_safe_header_str(hdr, 'Subject').split()))[:500]
            received_at = _parse_received_at(_safe_header_str(hdr, 'Date'), received_at)
            # Round 22 (item 4): the same every-occurrence header rules on the headers-only path.
            auto_submitted, auto_submitted_flag, has_no_effect_header = _has_no_effect_headers(hdr)
        except Exception:  # noqa: BLE001
            pass

    if not raw_msgid:
        raw_msgid = f'<too-large-{uidvalidity or 0}-{fetched.uid}@radius.invalid>'

    kind = 'size_unknown' if reason == 'size_unknown' else 'too_large'
    return ParsedEmail(
        uid=fetched.uid,
        folder=folder,
        uidvalidity=uidvalidity,
        message_id=raw_msgid,
        in_reply_to=None,
        references=(),
        from_address=from_address,
        from_name=from_name,
        from_domain=from_domain,
        subject=subject,
        received_at=received_at,
        snippet='',
        match_body='',
        classify_body='',
        has_calendar_invite=False,
        is_dsn_report=False,
        links=(),
        dsn_original_message_ids=(),
        dsn_failed_recipients=(),
        kind_override=kind,
        needs_review_reason=reason,
        exact_message_id=exact_message_id,
        auto_submitted=auto_submitted,
        auto_submitted_flag=auto_submitted_flag,
        has_no_effect_header=has_no_effect_header,
    )


def make_unparseable_email(
    fetched: FetchedRawEmail,
    *,
    folder: str,
    uidvalidity: int | None,
    fallback_received_at: datetime,
) -> ParsedEmail:
    """Build a content-free quarantine record for a parse or persistence failure (Item 12, G4)."""
    return ParsedEmail(
        uid=fetched.uid,
        folder=folder,
        uidvalidity=uidvalidity,
        message_id=f'<unparseable-{uidvalidity or 0}-{fetched.uid}@radius.invalid>',
        in_reply_to=None,
        references=(),
        from_address='unparseable@invalid',
        from_name='',
        from_domain='',
        subject='',
        received_at=fetched.internal_date or fallback_received_at,
        snippet='',
        match_body='',
        classify_body='',
        has_calendar_invite=False,
        is_dsn_report=False,
        links=(),
        dsn_original_message_ids=(),
        dsn_failed_recipients=(),
        kind_override='unparseable',
        needs_review_reason='unparseable',
    )


# --- Quote stripping & classification guards (Item 6) -----------------------------

def strip_quoted_history(text: str) -> str:
    """Remove quoted reply history before classification (Item 6).

    Strips:
    - lines starting with ``>``;
    - everything after ``On … wrote:``, ``Am … schrieb …:``, ``El … escribió:``,
      ``-----Original Message-----``, ``----- Ursprüngliche Nachricht -----``,
      or a ``Von:``/``From:`` + ``Gesendet:``/``Sent:`` header block.
    """
    if not text:
        return ''
    lines = text.splitlines()
    kept: list[str] = []
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        stripped = line.lstrip()
        if stripped.startswith('>'):
            idx += 1
            continue
        folded_line = _ascii_fold(stripped)
        if _QUOTE_DIVIDER_RE.match(folded_line):
            break
        if _QUOTE_ATTRIBUTION_RE.match(folded_line):
            break
        # Handle attribution lines wrapped across two lines (e.g. "On Tue, ...\nAlice wrote:")
        if idx + 1 < n and re.match(r'^(?:on|am|el)\s+', folded_line, re.I):
            combined = f'{folded_line} {_ascii_fold(lines[idx + 1].lstrip())}'
            if _QUOTE_ATTRIBUTION_RE.match(combined):
                break
        if _HEADER_BLOCK_FROM_RE.match(folded_line):
            # Look ahead up to 3 non-empty lines for Sent:/Gesendet:/Date:/Datum:/Enviado:
            look_hits = 0
            found_sent = False
            for j in range(idx + 1, min(n, idx + 6)):
                nxt = _ascii_fold(lines[j].lstrip())
                if not nxt:
                    continue
                look_hits += 1
                if _HEADER_BLOCK_SENT_RE.match(nxt):
                    found_sent = True
                    break
                if look_hits >= 3:
                    break
            if found_sent:
                break
        kept.append(line)
        idx += 1
    return '\n'.join(kept).strip()


def normalize_prose(text: str) -> str:
    """A5: Join wrapped lines inside a paragraph and normalise apostrophes and quotes.

    A blank line ends a paragraph (kept as a line break, which is a sentence boundary). Line
    wrapping inside a paragraph is not, so "If your profile\nmatches, we would like to invite you"
    stays one sentence and its condition guards the invitation.
    """
    if not text:
        return ''
    normalized = text.translate(_QUOTE_CHAR_MAP)
    paragraphs = re.split(r'\n[ \t]*\n', normalized.replace('\r\n', '\n').replace('\r', '\n'))
    joined = [' '.join(line.strip() for line in para.splitlines() if line.strip()) for para in paragraphs]
    return '\n'.join(para for para in joined if para)


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    sent_start = 0
    for m in re.finditer(r'[.!?\n]+', text[:start]):
        sent_start = m.end()
    after = re.search(r'[.!?\n]+', text[end:])
    sent_end = end + after.start() if after else len(text)
    return sent_start, sent_end


def _clause_bounds(text: str, sent_start: int, sent_end: int, start: int, end: int) -> tuple[int, int]:
    """Narrow a sentence to the clause holding ``text[start:end]`` (split at ; : and contrast words)."""
    clause_start = sent_start
    for m in _CLAUSE_SPLIT_RE.finditer(text, sent_start, start):
        clause_start = m.end()
    after = _CLAUSE_SPLIT_RE.search(text, end, sent_end)
    clause_end = after.start() if after else sent_end
    return clause_start, clause_end


def _match_is_guarded(folded_text: str, match: re.Match[str], *, negation: bool = True) -> bool:
    """Return True if conditional wording in the sentence, or a negation in the clause, guards ``match``."""
    s_start, s_end = _sentence_bounds(folded_text, match.start(), match.end())
    sentence = folded_text[s_start:s_end]
    if any(p.search(sentence) for p in _CONDITIONAL_GUARD_PATTERNS):
        return True
    if not negation:
        return False
    c_start, c_end = _clause_bounds(folded_text, s_start, s_end, match.start(), match.end())
    clause = folded_text[c_start:c_end]
    words = re.findall(r"[a-z0-9']+", clause)
    if any(w in _NEGATION_SINGLE_WORDS for w in words):
        return True
    if _NEGATION_PHRASE_RE.search(clause):
        return True
    return False


def _evaluate_guarded_patterns(
    patterns: tuple[re.Pattern[str], ...],
    folded_text: str,
    *,
    negation: bool = True,
) -> tuple[bool, bool]:
    """Return ``(has_unguarded_match, has_guarded_match)`` across ``patterns``."""
    saw_guarded = False
    for pattern in patterns:
        for m in pattern.finditer(folded_text):
            if _match_is_guarded(folded_text, m, negation=negation):
                saw_guarded = True
            else:
                return True, saw_guarded
    return False, saw_guarded


# --- Domain, ATS, company-key & title matching helpers ----------------------------

def is_ats_domain(domain: str | None) -> bool:
    if not domain:
        return False
    low = domain.strip().casefold().rstrip('.')
    return any(low == ats or low.endswith('.' + ats) for ats in KNOWN_ATS_DOMAINS)


def is_job_board_domain(domain: str | None) -> bool:
    if not domain:
        return False
    low = domain.strip().casefold().rstrip('.')
    return any(low == jb or low.endswith('.' + jb) for jb in _JOB_BOARD_DOMAINS)


def is_public_or_board_domain(domain: str | None) -> bool:
    if not domain:
        return True
    low = domain.strip().casefold().rstrip('.')
    if any(low == pub or low.endswith('.' + pub) for pub in _PUBLIC_OR_BOARD_DOMAINS):
        return True
    # Also catch regional variants of generic providers (e.g. yahoo.fr, outlook.co.uk).
    parts = low.split('.')
    if len(parts) >= 2:
        sld = parts[-3] if (len(parts) >= 3 and parts[-2] in ('co', 'com', 'org', 'net') and len(parts[-1]) == 2) else parts[-2]
        if sld in _GENERIC_PROVIDER_SLDS:
            return True
    return False


def normalize_domain_root(domain: str | None) -> str | None:
    """Registrable domain (Public Suffix List, private suffixes included) of a non-generic, non-ATS domain.

    C1: ``acme.github.io`` and ``other.github.io`` are different senders; a bare public suffix is none.
    """
    if not domain:
        return None
    low = canonicalize_host(domain)
    if not low or '.' not in low:
        return None
    if is_public_or_board_domain(low) or is_ats_domain(low):
        return None
    root = registrable_domain(low)
    if not root:
        return None
    if is_public_or_board_domain(root) or is_ats_domain(root):
        return None
    return root


def host_from_url(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        host = (urlsplit(url.strip()).hostname or '').casefold().rstrip('.')
    except ValueError:
        return None
    return host or None


def normalize_match_text(text: str | None) -> str:
    """Fold text consistently with ``company_keys`` (accents removed, intra-token dots collapsed)."""
    if not text:
        return ''
    folded = _ascii_fold(text)
    folded = re.sub(r'(?<=[a-z0-9])\.(?=[a-z0-9])', '', folded)
    return ' '.join(re.findall(r'[a-z0-9]+', folded))


def company_key_in_text(key: str, normalized_haystack: str) -> bool:
    """Whole-token-sequence match for a company key inside normalized text."""
    if not key or not normalized_haystack:
        return False
    if re.search(rf'(?:^| ){re.escape(key)}(?: |$)', normalized_haystack) is not None:
        return True
    tokens = key.split()
    while len(tokens) > 1 and tokens[-1] in _EXTRA_EMAIL_LEGAL_SUFFIXES:
        tokens.pop()
    trimmed = ' '.join(tokens)
    if trimmed != key and len(trimmed) >= 2:
        return re.search(rf'(?:^| ){re.escape(trimmed)}(?: |$)', normalized_haystack) is not None
    return False


def title_tiebreak_score(normalized_title: str, subject: str, body: str) -> tuple[int, int, int]:
    """Return a comparable tie-break tuple ``(exact_hit, subject_hits, body_hits)``."""
    if not normalized_title:
        return (0, 0, 0)
    norm_subject = normalize_title(subject)
    norm_body = normalize_title(body)

    exact = 0
    if norm_subject and re.search(rf'(?:^| ){re.escape(normalized_title)}(?: |$)', norm_subject):
        exact = 2
    elif norm_body and re.search(rf'(?:^| ){re.escape(normalized_title)}(?: |$)', norm_body):
        exact = 1

    title_tokens = [tok for tok in normalized_title.split() if len(tok) >= 3]
    if not title_tokens:
        return (exact, 0, 0)
    subject_tokens = set(norm_subject.split())
    body_tokens = set(norm_body.split())
    subj_hits = sum(1 for tok in title_tokens if tok in subject_tokens)
    body_hits = sum(1 for tok in title_tokens if tok in body_tokens)

    min_needed = min(2, len(title_tokens))
    if exact == 0 and max(subj_hits, body_hits) < min_needed:
        return (0, 0, 0)
    if exact == 0 and max(subj_hits, body_hits) * 2 < len(title_tokens):
        return (0, 0, 0)
    return (exact, subj_hits, body_hits)


# --- Rule-based classification (de/en/es) ------------------------------------------
#
# Since review round 4 the rules are the cross-check and the review suggestion. An automatic stage
# change also needs the model (``hiring_scraper.app.auto_apply_inbox``).

_CALENDAR_INTERVIEW_RE = re.compile(
    r'\b(?:interview\w*|entrevista\w*|\w*gesprach\w*|kennenlern\w*|conversation|conversacion|chat|'
    r'screening|phone\s+screen|intro(?:ductory)?\s+call|llamada|videollamada|charla|telefonat|'
    r'video\s*call|videocall)\b',
    re.I,
)


def _any_match(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def _own_set(own_addresses: Iterable[str] | None) -> frozenset[str]:
    if own_addresses is None:
        return own_application_addresses()
    return frozenset(addr.strip().casefold() for addr in own_addresses if addr)


def no_effect_reason(parsed: ParsedEmail, *, own_addresses: Iterable[str] | None = None) -> str | None:
    """Why a mail can never have an automatic effect (own From, auto-reply, bulk, cancel, out-of-office)."""
    if parsed.kind_override in QUARANTINE_KINDS:
        return 'quarantined'
    own = _own_set(own_addresses)
    if parsed.from_address and parsed.from_address.casefold() in own:
        return 'own_from'
    # Round 22 (item 3): a DSN is exempt ONLY from the Auto-Submitted rule (DSNs are
    # ``Auto-Submitted: auto-replied`` by definition); every other rule still applies to it.
    if not parsed.is_dsn_report and (
        parsed.auto_submitted_flag or (parsed.auto_submitted and parsed.auto_submitted != 'no')
    ):
        return 'auto_submitted'
    if parsed.has_no_effect_header:
        return 'bulk_or_auto_reply'
    if parsed.calendar_method == 'CANCEL':
        return 'calendar_cancel'
    if _OOO_SUBJECT_RE.search(_ascii_fold(parsed.subject)):
        return 'out_of_office'
    return None


def calendar_is_interview_evidence(
    parsed: ParsedEmail,
    *,
    own_addresses: Iterable[str] | None = None,
    terms: Iterable[str] = (),
) -> bool:
    """B4: An .ics is interview evidence only if it is METHOD:REQUEST, one of the applicant's addresses
    is an ATTENDEE, and SUMMARY/DESCRIPTION mentions an interview or conversation word, or one of
    ``terms`` (the matched job title or company)."""
    if parsed.calendar_method != 'REQUEST':
        return False
    own = _own_set(own_addresses)
    if not own:
        return False
    events = parsed.calendar_events or (
        (CalendarEvent(parsed.calendar_attendees, parsed.calendar_summary, parsed.calendar_text),)
        if parsed.calendar_attendees or parsed.calendar_text else ()
    )
    norm_terms = [t for t in (normalize_match_text(term) for term in terms) if len(t) >= 3]
    # Round 5 (5.6): each VEVENT on its own: the applicant attends it AND its own text qualifies.
    for event in events:
        if not own.intersection(event.attendees):
            continue
        if _CALENDAR_INTERVIEW_RE.search(_ascii_fold(event.text or '')):
            return True
        norm_text = normalize_match_text(event.text or '')
        if any(re.search(rf'(?:^| ){re.escape(t)}(?: |$)', norm_text) for t in norm_terms):
            return True
    return False


def classification_text(parsed: ParsedEmail) -> str:
    """Folded subject plus the authored, quote-stripped body with wrapped prose joined (A5)."""
    return _ascii_fold(f'{normalize_prose(parsed.subject)}\n{normalize_prose(parsed.classify_body)}')


def guarded_decision_spans(parsed: ParsedEmail) -> tuple[str, list[tuple[int, int]]]:
    """Round 5 (5.1): the sentences where a rejection, interview or offer rule matched but a conditional,
    process or negation guard downgraded it to acknowledgement.

    Returns the folded classification text and the ``(start, end)`` sentence spans in it.
    """
    folded = classification_text(parsed)
    spans: list[tuple[int, int]] = []
    for patterns, negation in (
        (_REJECTION_PATTERNS, False),
        (_INTERVIEW_PATTERNS, True),
        (_OFFER_PATTERNS, True),
    ):
        for pattern in patterns:
            for match in pattern.finditer(folded):
                if _match_is_guarded(folded, match, negation=negation):
                    spans.append(_sentence_bounds(folded, match.start(), match.end()))
    return folded, spans


def quote_overlaps_guarded_span(parsed: ParsedEmail, quote: str) -> bool:
    """True when ``quote`` (folded, whitespace-collapsed) overlaps a guarded decision sentence."""
    folded, spans = guarded_decision_spans(parsed)
    needle = ' '.join(_ascii_fold(normalize_prose(quote or '')).split())
    if not spans or not needle:
        return False
    chars: list[str] = []
    index_map: list[int] = []
    for idx, ch in enumerate(folded):
        if ch.isspace():
            if not chars or chars[-1] == ' ':
                continue
            chars.append(' ')
        else:
            chars.append(ch)
        index_map.append(idx)
    collapsed = ''.join(chars)
    start = collapsed.find(needle)
    while start != -1:
        q_start = index_map[start]
        q_end = index_map[start + len(needle) - 1] + 1
        if any(q_start < s_end and s_start < q_end for s_start, s_end in spans):
            return True
        start = collapsed.find(needle, start + 1)
    return False


def rule_kinds(
    parsed: ParsedEmail,
    *,
    own_addresses: Iterable[str] | None = None,
    calendar_terms: Iterable[str] = (),
) -> set[str]:
    """All kinds the rules find in a mail's authored text (unguarded matches only)."""
    folded_text = classification_text(parsed)
    matched: set[str] = set()
    if _any_match(_ACK_PATTERNS, folded_text):
        matched.add('acknowledgement')

    # A5: Conditional/process wording guards rejections too ("Im Fall einer Absage ..."); negation does
    # not, because real rejections are negative ("nicht weiter berücksichtigen").
    rejection_ok, rejection_guarded = _evaluate_guarded_patterns(_REJECTION_PATTERNS, folded_text, negation=False)
    if rejection_ok:
        matched.add('rejection')
    elif rejection_guarded:
        matched.add('acknowledgement')

    # Booking links alone NEVER trigger interview without affirmative invitation wording.
    interview_ok, interview_guarded = _evaluate_guarded_patterns(_INTERVIEW_PATTERNS, folded_text)
    calendar_ok = calendar_is_interview_evidence(parsed, own_addresses=own_addresses, terms=calendar_terms)
    if calendar_ok or interview_ok:
        matched.add('interview')
    elif interview_guarded:
        matched.add('acknowledgement')

    offer_ok, offer_guarded = _evaluate_guarded_patterns(_OFFER_PATTERNS, folded_text)
    if offer_ok:
        matched.add('offer')
    elif offer_guarded:
        matched.add('acknowledgement')

    if _any_match(_REQUEST_PATTERNS, folded_text):
        matched.add('request')
    return matched


def classify_email(
    parsed: ParsedEmail,
    *,
    own_addresses: Iterable[str] | None = None,
    calendar_terms: Iterable[str] = (),
) -> tuple[str, float]:
    """Classify an email into ``(kind, confidence)`` using DE/EN/ES rules.

    - Quarantine kinds (``unparseable``, ``too_large``, ``size_unknown``) stay quarantined at 0.0.
    - Exact DSN reports (``multipart/report; report-type=delivery-status``):
      - a per-recipient block with exactly ``Action: failed``, ``Status: 5.x.x`` and one
        ``Final-Recipient: rfc822; addr`` -> ``('bounce', 0.9)`` (the DB layer also requires the
        exact original Message-ID and recipient to match one ledger row);
      - ``Action: delayed|relayed|delivered`` or ``4.x.x`` -> ``('delivery_delay', 0.9)`` (no effect);
      - other DSN reports -> ``('other', 0.3)``.
    - No-effect mails (own From, ``Auto-Submitted`` other than ``no``, ``X-Autoreply`` /
      ``X-Autorespond`` unless ``no``/``false``, ``List-Id`` / ``List-Unsubscribe`` present,
      ``Precedence: bulk|list|junk``, out-of-office subject, calendar ``METHOD:CANCEL``) ->
      ``('other', 0.3)``.
    - ``interview`` needs affirmative invitation wording or qualifying calendar evidence (B4).
    - Conditional/process wording in the sentence guards rejection, interview and offer; a negation in
      the same clause guards interview and offer. Guarded matches count as acknowledgement.
    - Rejection outranks acknowledgement; several substantive classes -> 0.6 (review).
    """
    if parsed.kind_override in QUARANTINE_KINDS:
        return (parsed.kind_override, 0.0)

    if parsed.is_dsn_report:
        if any(r.permanent_failure for r in parsed.dsn_recipients):
            return ('bounce', 0.9)
        has_delay_or_relay = any(
            r.action in ('delayed', 'relayed', 'delivered') or r.status.startswith('4.')
            for r in parsed.dsn_recipients
        )
        if has_delay_or_relay:
            return ('delivery_delay', 0.9)
        return ('other', 0.3)

    if no_effect_reason(parsed, own_addresses=own_addresses) is not None:
        return ('other', 0.3)

    matched = rule_kinds(parsed, own_addresses=own_addresses, calendar_terms=calendar_terms)
    if not matched:
        return ('other', 0.3)
    if len(matched) == 1:
        return (next(iter(matched)), 0.9)
    substantive = [cls for cls in _SUBSTANTIVE_PRIORITY if cls in matched]
    if len(substantive) == 1:
        return (substantive[0], 0.9)
    if not substantive:
        return ('acknowledgement', 0.9)
    return (substantive[0], 0.6)
