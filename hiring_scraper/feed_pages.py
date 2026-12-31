"""Page identity and posting/listing evidence shared by HTML feed writers and cleanup.

These keys compare a page with the jobs read from it. They are deliberately separate
from ``app.feed_deduplication.canonical_feed_key`` so feed identity (and migration
0061) cannot drift when page evidence rules change.
"""

import re
from collections.abc import Iterable, Set
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HTML_PROVIDER_FAMILY = frozenset({"html_jobs", "browser_html", "external_html", "schema_org"})
HTML_PAGE_PROVIDERS = frozenset({"html_jobs", "browser_html", "external_html"})

PAGINATED_KEY = "paginated_listing"
_PAGE_PARAM = re.compile(r"(?:.*\[)?(?:(?:current|cur)?_?(?:page|seite)(?:_?(?:number|num|nr|no|index))?|paged?|pg|p|"
                         r"offset|start|from|skip)\]?", re.I)
_PAGE_PATH = re.compile(r"/(?:page|seite)[/-]?(\d{1,5})/?$", re.I)
_FILTER_PARAM = re.compile(
    r"(?:.*\[)?(?:category|kategorie|filter|bereich|q|query|search|suche|s|type|typ|location|standort|ort|city|"
    r"department|abteilung|sort|order|jobtype|jobprofile|profession)\]?(?:\[\d*\])?", re.I)
_TRACKING_QUERY_PARAMS = frozenset({"gh_src", "gclid", "fbclid", "msclkid", "trk"})


def canonical_page_url(url: str | None) -> str | None:
    """Return a comparison key for a page or job URL (scheme, host case, slash, tracking)."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.casefold() not in {"http", "https"} or not parts.hostname:
        return None
    host = parts.hostname.rstrip(".").casefold()
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    if port is not None and port not in {80, 443}:
        host = f"{host}:{port}"
    query = sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in _TRACKING_QUERY_PARAMS
    )
    key = urlunsplit(("https", host, parts.path.rstrip("/") or "/", urlencode(query), ""))
    if parts.fragment.startswith(("role-", "/", "!/")):
        key += "#" + parts.fragment
    return key


def split_page_number(url: str | None) -> tuple[str | None, int | None]:
    """Return a listing URL's key without its page number, and that number if it has one."""
    key = canonical_page_url(url)
    if key is None:
        return None, None
    parts = urlsplit(key)
    number, path = None, parts.path
    if match := _PAGE_PATH.search(path):
        number, path = int(match[1]), path[:match.start()] or "/"
    query = []
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if name.casefold() == "chash":
            continue
        if _PAGE_PARAM.fullmatch(name) and re.fullmatch(r"\d{1,6}", value):
            number = int(value)
        else:
            query.append((name, value))
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query), "")), number


def is_continuation(url: str | None, listing_url: str | None) -> bool:
    """Whether ``url`` is another numbered page of the listing at ``listing_url``."""
    base, number = split_page_number(url)
    listing_base, listing_number = split_page_number(listing_url)
    return base is not None and base == listing_base and number is not None and number != listing_number


def is_filtered_view(url: str | None, listing_url: str | None) -> bool:
    """Whether ``url`` is the listing at ``listing_url`` with only search filters added."""
    key, listing_key = canonical_page_url(url), canonical_page_url(listing_url)
    if key is None or listing_key is None:
        return False
    parts, listing = urlsplit(key), urlsplit(listing_key)
    if (parts.netloc, parts.path, parts.fragment) != (listing.netloc, listing.path, listing.fragment):
        return False
    query, listing_query = (set(parse_qsl(item.query, keep_blank_values=True)) for item in (parts, listing))
    return listing_query < query and all(_FILTER_PARAM.fullmatch(name) for name, _ in query - listing_query)


def page_keys(*urls: str | None) -> frozenset[str]:
    return frozenset(key for url in urls if (key := canonical_page_url(url)))


def job_url_keys(jobs: Iterable[dict]) -> frozenset[str]:
    return page_keys(*(job.get("url") for job in jobs if isinstance(job, dict)))


def classify_feed_page(
    url: str, *, job_urls: Set[str] = frozenset(), job_count: int = 0,
    classification: str | None = None, jobposting_count: int = 0,
    listed_job_urls: Set[str] = frozenset(),
) -> str:
    """Return ``"posting"`` or ``"listing"`` from the page's own content evidence.

    ``job_urls`` and ``listed_job_urls`` hold ``canonical_page_url`` keys. A page is a
    posting only when one of its jobs points at the page itself, it carries exactly one
    JSON-LD JobPosting and at most one extracted job, or a listing page in the same crawl
    links to it as a job. Two or more distinct job URLs always mean a listing. URL routes
    never decide on their own.
    """
    if len(job_urls) >= 2 or job_count >= 2:
        return "listing"
    key = canonical_page_url(url)
    if key is not None and (key in job_urls or key in listed_job_urls):
        return "posting"
    if classification == "jobposting" and jobposting_count == 1 and job_count <= 1:
        return "posting"
    return "listing"


def single_posting_page(page_url: str, extraction: dict) -> bool:
    """Whether an ``extract_html_jobs`` result shows ``page_url`` is one posting's page."""
    jobs = extraction.get("jobs") or []
    count = int(extraction.get("jobposting_count") or 0)
    return classify_feed_page(
        page_url, job_urls=job_url_keys(jobs), job_count=len(jobs),
        classification="jobposting" if count else None, jobposting_count=count,
    ) == "posting"


def normalized_host(url: str | None) -> str:
    try:
        host = urlsplit(url or "").hostname or ""
    except ValueError:
        return ""
    return host.casefold().removeprefix("www.").strip(".")


def same_site(url: str | None, other: str | None) -> bool:
    host, other_host = normalized_host(url), normalized_host(other)
    return bool(host and other_host and (
        host == other_host or host.endswith("." + other_host) or other_host.endswith("." + host)))


def page_owns_job(raw_metadata: dict | None, keys: Set[str]) -> bool:
    """Whether a complete read of a page in ``keys`` may count the job as missing.

    Jobs without a usable recorded source page predate page provenance and stay owned by
    their feed, so ordinary listing closure is unchanged.
    """
    source = raw_metadata.get("source_page_url") if isinstance(raw_metadata, dict) else None
    source_key = canonical_page_url(source)
    return source_key is None or source_key in keys


def stamp_source_page(data: dict, prior_metadata: dict | None, page_url: str | None,
                      keys: Set[str], *, existing: bool) -> None:
    """Record on ``data`` that a feed scan read the job from ``page_url``.

    An existing job without a recorded source, or with a source this scan already owns,
    keeps its stored value, so routine rescans do not rewrite unchanged jobs. A job read
    here that was recorded under another page (a folded posting) moves to this page and
    becomes closable by it.
    """
    prior = prior_metadata.get("source_page_url") if isinstance(prior_metadata, dict) else None
    prior_key = canonical_page_url(prior)
    if existing and prior_key is None:
        return
    source = prior if prior_key is not None and prior_key in keys else page_url
    if not source:
        return
    data["raw_metadata"] = {**(data.get("raw_metadata") or {}), "source_page_url": source}
