"""Hosts that many employers share, so they never identify one employer's own website."""
from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from hiring_scraper.ats import identify

APPLICATION_SYSTEM_HOSTS = {
    'greenhouse.io', 'lever.co', 'personio.de', 'personio.com', 'ashbyhq.com',
    'recruitee.com', 'smartrecruiters.com', 'myworkdayjobs.com', 'softgarden.io',
    'softgarden.de', 'onlyfy.jobs', 'successfactors.eu', 'successfactors.com',
    'workable.com', 'teamtailor.com', 'breezy.hr', 'join.com',
}
JOB_BOARD_HOSTS = {
    'helixjobs.com', 'linkedin.com', 'indeed.com', 'stepstone.de', 'xing.com', 'arbeitsagentur.de',
}
OTHER_SHARED_HOSTS = frozenset({
    '11880.com', 'absolventa.de', 'apple.com', 'arbeitnow.com', 'arbeitsagentur.de', 'ausbildung.de', 'avature.net',
    'azubiyo.de', 'b-ite.de', 'bit.ly', 'bundesanzeiger.de', 'calendly.com', 'compleet.com', 'concludis.de',
    'coveto.de', 'dvinci-easy.com', 'dvinci-hr.com', 'dvinci.de', 'empfehlungsbund.de', 'finest-jobs.com',
    'forms.office.com', 'germantechjobs.de', 'get-in-engineering.de', 'get-in-it.de', 'glassdoor.com', 'glassdoor.de',
    'handelsregister.de', 'heyjobs.co', 'icims.com', 'interamt.de', 'jobexport.de', 'jobware.de', 'jobwoche.de',
    'kimeta.de', 'lnkd.in', 'mein-check-in.de', 'monster.de', 'onapply.de', 'persy.jobs', 'prescreen.io',
    'rexx-systems.com', 'stellenanzeigen.de', 't.co', 't1p.de', 'taleo.net', 'tiktok.com', 'tinyurl.com',
    'twitter.com', 'umantis.com', 'wa.me', 'whatsapp.com', 'wlw.de', 'workwise.io', 'x.com', 'yourfirm.de', 'youtu.be',
})


def domain_on(domain: str, hosts: Iterable[str]) -> bool:
    return any(domain == host or domain.endswith('.' + host) for host in hosts)


def is_shared_host(url: str) -> bool:
    domain = (urlsplit(url).hostname or '').casefold().rstrip('.')
    return (domain_on(domain, APPLICATION_SYSTEM_HOSTS) or domain_on(domain, JOB_BOARD_HOSTS) or
            domain_on(domain, OTHER_SHARED_HOSTS) or identify(url) is not None)
