from urllib.parse import urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from hiring_scraper.app.models import Company
from hiring_scraper.employer_hosts import APPLICATION_SYSTEM_HOSTS, JOB_BOARD_HOSTS, domain_on

_CAREER_SUBDOMAINS = {'careers', 'career', 'jobs', 'job', 'karriere', 'recruiting', 'recruitment'}


def website_domain(url: str) -> str:
    host = (urlsplit(url).hostname or '').rstrip('.').casefold()
    return host.encode('idna').decode('ascii').removeprefix('www.')


def company_domain(url: str) -> str:
    domain = website_domain(url)
    while domain.split('.')[0] in _CAREER_SUBDOMAINS and domain.count('.') >= 2:
        domain = domain.split('.', 1)[1]
    return domain


def _is_hosted_on(url: str, hosts: set[str]) -> bool:
    return domain_on(website_domain(url), hosts)


def is_hosted_job_site(url: str) -> bool:
    return _is_hosted_on(url, APPLICATION_SYSTEM_HOSTS | JOB_BOARD_HOSTS)


def is_application_system(url: str) -> bool:
    return _is_hosted_on(url, APPLICATION_SYSTEM_HOSTS)


def find_company_by_website(session: Session, url: str) -> Company | None:
    if is_hosted_job_site(url):
        return None
    domain = website_domain(url)
    domains = [domain]
    while domain.split('.')[0] in _CAREER_SUBDOMAINS and domain.count('.') >= 2:
        domain = domain.split('.', 1)[1]
        domains.append(domain)
    for domain in domains:
        variants = {domain, 'www.' + domain}
        roots = [f'{scheme}://{host}' for scheme in ('http', 'https') for host in variants]
        match = session.scalars(select(Company).where(or_(
            func.lower(Company.domain).in_(variants),
            func.lower(Company.website_url).in_(roots),
            *(func.lower(Company.website_url).startswith(root + '/', autoescape=True) for root in roots),
        )).order_by(Company.id)).first()
        if match is not None:
            return match
    return None
