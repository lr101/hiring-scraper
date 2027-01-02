from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from hiring_scraper.app.company_identity import company_domain, is_hosted_job_site
from hiring_scraper.ats import identify
from hiring_scraper.osm_websites import FREE_EMAIL_DOMAINS
from hiring_scraper.website_discovery import domain_names_company, public_url

_NOT_AN_EMPLOYER = frozenset({
    '11880.com', 'absolventa.de', 'apple.com', 'arbeitnow.com', 'arbeitsagentur.de', 'ausbildung.de', 'avature.net',
    'azubiyo.de', 'b-ite.de', 'bit.ly', 'bundesanzeiger.de', 'calendly.com', 'compleet.com', 'concludis.de',
    'coveto.de', 'dvinci-easy.com', 'dvinci-hr.com', 'dvinci.de', 'empfehlungsbund.de', 'finest-jobs.com',
    'forms.office.com', 'germantechjobs.de', 'get-in-engineering.de', 'get-in-it.de', 'glassdoor.com', 'glassdoor.de',
    'handelsregister.de', 'heyjobs.co', 'icims.com', 'interamt.de', 'jobexport.de', 'jobware.de', 'jobwoche.de',
    'kimeta.de', 'lnkd.in', 'mein-check-in.de', 'monster.de', 'onapply.de', 'persy.jobs', 'prescreen.io',
    'rexx-systems.com', 'stellenanzeigen.de', 't.co', 't1p.de', 'taleo.net', 'tiktok.com', 'tinyurl.com',
    'twitter.com', 'umantis.com', 'wa.me', 'whatsapp.com', 'wlw.de', 'workwise.io', 'x.com', 'yourfirm.de', 'youtu.be',
})
MAX_LEADS = 3
MAX_TEXT_CHARS = 40_000
_AT = re.compile(r'\s*[\[({]\s*(?:at|ät)\s*[\])}]\s*', re.I)
_DOT = re.compile(r'\s*[\[({]\s*(?:dot|punkt)\s*[\])}]\s*', re.I)
_EMAIL = re.compile(r'[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}')
_LINK = re.compile(r'(?:https?://|\bwww\.)[^\s<>"\'()\[\]]{3,300}', re.I)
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
    if not safe or is_hosted_job_site(safe) or identify(safe):
        return None
    domain = company_domain(safe)
    if any(domain == host or domain.endswith('.' + host) for host in _NOT_AN_EMPLOYER):
        return None
    return domain or None


def _workplace(postings: list[dict]) -> tuple[str | None, str | None]:
    towns: Counter[tuple[str, str]] = Counter()
    for posting in postings:
        for location in posting.get('locations') or ():
            label = location.get('label') if isinstance(location, dict) else location
            match = _TOWN.fullmatch(label.strip()) if isinstance(label, str) else None
            if match:
                towns[(match['city'].strip(), match['postcode'])] += 1
    return towns.most_common(1)[0][0] if towns else (None, None)


def employer_leads(company_name: str, postings: list[dict]) -> EmployerLeads:
    """Unverified website evidence; every URL still has to pass ``website_discovery.verify_lead``."""
    direct = [posting for posting in postings if not is_agency_posting(posting)]
    mentions: Counter[str] = Counter()
    methods: dict[str, str] = {}
    emails: dict[str, str] = {}
    for posting in direct:
        text = posting.get('description')
        if not isinstance(text, str):
            continue
        text = _DOT.sub('.', _AT.sub('@', text[:MAX_TEXT_CHARS]))
        found = set()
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

