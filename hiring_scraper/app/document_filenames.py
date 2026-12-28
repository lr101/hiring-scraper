"""Filenames for generated application PDFs, e.g. ``Anschreiben_<Company>_<FirstName>.pdf``."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from hiring_scraper.documents.editorial import LEGAL_SUFFIX

DOCUMENT_KEEP_VERSIONS_MAX = 20

_LABELS = {
    ('cv', 'de'): 'Lebenslauf',
    ('cv', 'en'): 'CV',
    ('letter', 'de'): 'Anschreiben',
    ('letter', 'en'): 'Cover_Letter',
}
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
_TRAILING_PARENTHESIS = re.compile(r'\s*\([^()]*\)\s*$')


def _filename_part(value: str | None, limit: int) -> str:
    text = _UNSAFE.sub(' ', str(value or ''))
    text = '_'.join(text.split())
    return re.sub(r'_+', '_', text).strip('._-')[:limit].rstrip('._-')


def company_filename_part(company: str | None) -> str:
    name = ' '.join(str(company or '').split())
    name = _TRAILING_PARENTHESIS.sub('', name).strip()
    stripped = LEGAL_SUFFIX.sub('', name).rstrip(' ,.-–—').strip()
    return _filename_part(stripped or name, 80)


def applicant_first_name(profile: Any) -> str:
    if profile is None:
        return ''
    details = (profile.preferences or {}).get('application_details') or {}
    first = details.get('first_name') if isinstance(details, dict) else None
    if isinstance(first, str) and first.strip():
        return ' '.join(first.split())
    parts = str(profile.name or '').split()
    return parts[0] if parts else ''


def document_filename(kind: str, language: str | None, first_name: str | None, company: str | None) -> str:
    label = _LABELS[('cv' if kind == 'cv' else 'letter', 'de' if language == 'de' else 'en')]
    parts = [label, company_filename_part(company), _filename_part(first_name, 60)]
    return '_'.join(part for part in parts if part) + '.pdf'


def content_disposition(filename: str, *, download: bool) -> str:
    disposition = 'attachment' if download else 'inline'
    clean = ' '.join((filename or 'document.pdf').replace('"', '').replace('\\', '').split())
    if not clean.lower().endswith('.pdf'):
        clean = f'{clean}.pdf'
    ascii_fallback = re.sub(r'[^A-Za-z0-9 ._()-]+', '_', clean).strip(' ._') or 'document.pdf'
    if not ascii_fallback.lower().endswith('.pdf'):
        ascii_fallback = f'{ascii_fallback}.pdf'
    if ascii_fallback == clean:
        return f'{disposition}; filename="{ascii_fallback}"'
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quote(clean, safe="")}'


def job_document_filename(kind: str, language: str | None, profile: Any, job: Any) -> str:
    from hiring_scraper.app.search_snapshots import job_employer_name

    company = job_employer_name(job) if job is not None else ''
    return document_filename(kind, language, applicant_first_name(profile), company)
