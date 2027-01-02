from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from hiring_scraper.app.company_identity import company_domain
from hiring_scraper.employer_hosts import is_shared_host
from hiring_scraper.osm_websites import FREE_EMAIL_DOMAINS
from hiring_scraper.website_discovery import domain_names_company, public_url

MAX_LEADS = 3
MAX_TEXT_CHARS = 40_000
_AT = re.compile(r'(?<=[\w.+-]) ?[\[({] ?(?:at|ät) ?[\])}] ?(?=\w)(?!www\.|https?:)', re.I)
_DOT = re.compile(r'(?<=\w) ?[\[({] ?(?:dot|punkt) ?[\])}] ?(?=\w)', re.I)
_LABEL = r'[^\W_](?:[\w-]{0,61}[^\W_])?'
_EMAIL = re.compile(rf'[\w.+-]{{1,64}}@(?:{_LABEL}\.){{1,4}}[a-z]{{2,24}}(?![^\W_])', re.I)
_LINK = re.compile(r'(?:https?://|\bwww\.)[^\s<>"\'()\[\]{}|~`„“”‚‘’«»‹›…–—]{3,300}', re.I)
_TOWN = re.compile(r'(?P<city>[^,;]{2,80}),\s*(?P<postcode>\d{5})')


@dataclass(frozen=True)
class EmployerLeads:
    urls: tuple[tuple[str, str], ...] = ()
    emails: tuple[str, ...] = ()
    city: str | None = None
    postcode: str | None = None


def is_agency_posting(posting: dict) -> bool:
    metadata = posting.get('raw_metadata')
    return isinstance(metadata, dict) and metadata.get('employer_type') == 'agency'


def _employer_host(url: str) -> str | None:
    safe = public_url(url)
    return None if not safe or is_shared_host(safe) else company_domain(safe) or None


def _workplace(postings: list[dict]) -> tuple[str | None, str | None]:
    towns: Counter[tuple[str, str]] = Counter()
    for posting in postings:
        for location in posting.get('locations') or ():
            label = location.get('label') if isinstance(location, dict) else location
            match = _TOWN.fullmatch(label.strip()) if isinstance(label, str) else None
            if match:
                towns[(match['city'].strip(), match['postcode'])] += 1
    return towns.most_common(1)[0][0] if towns else (None, None)


def _metadata_lead_sources(metadata: dict) -> tuple[list[str], list[str]]:
    links: list[str] = []
    emails: list[str] = []
    if not isinstance(metadata, dict):
        return links, emails
    for key in ('employer_website_url', 'apply_url', 'external_source_url'):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            links.append(value.strip())
    for key in ('application_email', 'contact_email'):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            emails.append(value.strip())
    record = metadata.get('source_record')
    if isinstance(record, dict):
        for key in ('arbeitgeberdarstellungUrl', 'externeURL', 'externeUrl', 'bewerbungsurl', 'bewerbungsUrl'):
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                links.append(value.strip())
        bewerbung = record.get('bewerbung')
        if isinstance(bewerbung, dict):
            for key in ('bewerbungsurl', 'bewerbungsUrl', 'onlineBewerbungUrl', 'url'):
                value = bewerbung.get(key)
                if isinstance(value, str) and value.strip():
                    links.append(value.strip())
            kontakt = bewerbung.get('kontakt') if isinstance(bewerbung.get('kontakt'), dict) else {}
            for candidate in (bewerbung.get('eMail'), bewerbung.get('email'), kontakt.get('eMail'), kontakt.get('email')):
                if isinstance(candidate, str) and candidate.strip():
                    emails.append(candidate.strip())
    return links, emails


def employer_leads(company_name: str, postings: list[dict]) -> EmployerLeads:
    """Unverified website evidence; every URL still has to pass ``website_discovery.verify_lead``."""
    direct = [posting for posting in postings if not is_agency_posting(posting)]
    mentions: Counter[str] = Counter()
    methods: dict[str, str] = {}
    emails: dict[str, str] = {}
    for posting in direct:
        found = set()
        meta_links, meta_emails = _metadata_lead_sources(posting.get('raw_metadata') or {})
        for address in meta_emails:
            for matched in _EMAIL.findall(address):
                domain = matched.rpartition('@')[2].casefold()
                employer = None if domain in FREE_EMAIL_DOMAINS else _employer_host(f'https://{domain}/')
                if employer:
                    found.add(employer)
                    methods[employer] = 'posting_email'
                    emails.setdefault(matched.casefold(), employer)
        for link in meta_links:
            link = link.rstrip('.,;:!?*_')
            employer = _employer_host(link if '://' in link else 'https://' + link)
            if employer:
                found.add(employer)
                methods.setdefault(employer, 'posting_link')
        text = posting.get('description')
        if isinstance(text, str):
            text = _DOT.sub('.', _AT.sub('@', ' '.join(text[:MAX_TEXT_CHARS].split())))
            for address in _EMAIL.findall(text):
                domain = address.rpartition('@')[2].casefold()
                employer = None if domain in FREE_EMAIL_DOMAINS else _employer_host(f'https://{domain}/')
                if employer:
                    found.add(employer)
                    methods[employer] = 'posting_email'
                    emails.setdefault(address.casefold(), employer)
            for link in _LINK.findall(text):
                link = link.rstrip('.,;:!?*_')
                employer = _employer_host(link if '://' in link else 'https://' + link)
                if employer:
                    found.add(employer)
                    methods.setdefault(employer, 'posting_link')
        mentions.update(found)
    ranked = sorted(mentions, key=lambda host: (
        not domain_names_company(company_name, host), methods[host] != 'posting_email', -mentions[host], host))
    hosts = ranked[:MAX_LEADS]
    city, postcode = _workplace(direct)
    return EmployerLeads(
        urls=tuple((methods[host], f'https://{host}/') for host in hosts),
        emails=tuple(address for address, host in emails.items() if host in hosts)[:5],
        city=city, postcode=postcode)


def has_website_lead(company_name: str, posting: dict) -> bool:
    return bool(employer_leads(company_name, [posting]).urls)

