"""Retire HTML posting feeds whose jobs an enabled listing feed already covers.

Retire-only: it never touches job rows, never creates feeds and never crosses
companies. See "HTML posting feeds" in docs/architecture.md.

    python -m hiring_scraper.app.html_feed_consolidation [--apply] [--batch-size N]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from hiring_scraper.app import source_changes
from hiring_scraper.app.database import SessionLocal, retry_transient
from hiring_scraper.app.feed_deduplication import RETIRED_FEED_STATUSES
from hiring_scraper.app.models import Company, Job, JobFeed
from hiring_scraper.feed_pages import (
    HTML_PROVIDER_FAMILY, canonical_page_url, classify_feed_page, normalized_host,
)

DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 500
DEFAULT_MAX_FEEDS = 200
MAX_FEEDS_LIMIT = 1000
FEED_READ_CHUNK = 200
REPORT_FIELDS = (
    "companies_scanned", "html_feeds", "postings_self_reference", "postings_linked_from_other_feed",
    "feeds_to_retire", "skipped_no_enabled_listing", "skipped_missing_coverage",
    "cross_company_shared_job_url_groups",
)


@dataclass
class FeedFacts:
    id: int
    company_id: int
    url: str
    board_url: str | None
    enabled: bool
    scoped: bool
    job_urls: set[str] = field(default_factory=set)
    active_urls: Counter = field(default_factory=Counter)


@dataclass
class CompanyFacts:
    career_url: str | None
    feeds: dict[int, FeedFacts] = field(default_factory=dict)
    # Canonical job URL -> feeds storing a job with it, and the titles used with it.
    url_feeds: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    url_titles: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))


def _title_key(value: str | None) -> str:
    return re.sub(r"\W+", " ", (value or "").casefold()).strip()


def _read_companies(session: Session, company_ids: Collection[int], shared_urls: dict[int, int] | None):
    """Read the HTML feeds and stored job URLs of a bounded set of companies."""
    companies = {company_id: CompanyFacts(career_url) for company_id, career_url in session.execute(
        select(Company.id, Company.career_url).where(Company.id.in_(company_ids)))}
    owners: dict[int, tuple[int, str]] = {}
    for feed in session.execute(select(
            JobFeed.id, JobFeed.company_id, JobFeed.provider, JobFeed.status, JobFeed.feed_url,
            JobFeed.board_url, JobFeed.enabled, JobFeed.source_config).where(
            JobFeed.company_id.in_(company_ids)).order_by(JobFeed.id)):
        owners[feed.id] = feed.company_id, feed.provider
        if feed.provider in HTML_PROVIDER_FAMILY and feed.status not in RETIRED_FEED_STATUSES:
            scoped = isinstance((feed.source_config or {}).get("location_filter"), dict)
            companies[feed.company_id].feeds[feed.id] = FeedFacts(
                feed.id, feed.company_id, feed.feed_url, feed.board_url, feed.enabled, scoped)
    feed_ids = sorted(owners)
    for start in range(0, len(feed_ids), FEED_READ_CHUNK):
        rows = session.execute(select(Job.feed_id, Job.url, Job.title, Job.is_active).where(
            Job.feed_id.in_(feed_ids[start:start + FEED_READ_CHUNK]))).all()
        for row in rows:
            url = canonical_page_url(row.url)
            if url is None:
                continue
            company_id, provider = owners[row.feed_id]
            company = companies[company_id]
            company.url_feeds[url].add(row.feed_id)
            company.url_titles[url].add(_title_key(row.title))
            feed = company.feeds.get(row.feed_id)
            if feed is not None:
                feed.job_urls.add(url)
                if row.is_active:
                    feed.active_urls[url] += 1
            if shared_urls is not None and row.is_active and provider in HTML_PROVIDER_FAMILY:
                digest = int.from_bytes(hashlib.blake2b(url.encode(), digest_size=8).digest(), "big")
                owner = shared_urls.setdefault(digest, company_id)
                if owner not in (company_id, -1):
                    shared_urls[digest] = -1
    return companies


def _posting_evidence(feed: FeedFacts, company: CompanyFacts) -> str | None:
    """Return why stored jobs show the feed is one posting's page, or None."""
    key = canonical_page_url(feed.url)
    linked = bool(key and company.url_feeds.get(key, set()) - {feed.id})
    kind = classify_feed_page(feed.url, job_urls=feed.job_urls, job_count=len(feed.job_urls),
                              listed_job_urls={key} if linked else frozenset())
    if kind != "posting":
        return None
    return "self_reference" if key in feed.job_urls else "linked_from_other_feed"


def _covers(listing: FeedFacts, posting: FeedFacts, company: CompanyFacts) -> bool:
    for url in posting.active_urls:
        if (listing.active_urls.get(url) != 1 or urlsplit(url).path in {"", "/"}
                or len(company.url_titles.get(url, ())) != 1):
            return False
    return True


def _plan_company(company: CompanyFacts, report: Counter | None) -> list[tuple[int, int]]:
    """Return ``(posting feed id, covering listing feed id)`` pairs to retire."""
    career = canonical_page_url(company.career_url)
    evidence = {feed_id: _posting_evidence(feed, company) for feed_id, feed in company.feeds.items()}
    listings = sorted(
        (feed for feed_id, feed in company.feeds.items()
         if evidence[feed_id] is None and feed.enabled and not feed.scoped),
        key=lambda feed: (canonical_page_url(feed.url) != career, feed.id))
    plans = []
    for feed_id, feed in company.feeds.items():
        reason = evidence[feed_id]
        if reason is None:
            continue
        if report is not None:
            report[f"postings_{reason}"] += 1
        if career is not None and career in {canonical_page_url(feed.url), canonical_page_url(feed.board_url)}:
            continue
        host = normalized_host(feed.url)
        candidates = [listing for listing in listings if host and normalized_host(listing.url) == host]
        if not candidates:
            if report is not None:
                report["skipped_no_enabled_listing"] += 1
            continue
        if not feed.active_urls:
            # Nothing active to cover: only another feed linking to this page proves it.
            key = canonical_page_url(feed.url)
            if not company.url_feeds.get(key, set()) - {feed.id}:
                if report is not None:
                    report["skipped_missing_coverage"] += 1
                continue
            linking = [listing for listing in candidates if key in listing.job_urls]
            plans.append((feed_id, (linking or candidates)[0].id))
            continue
        target = next((listing for listing in candidates if _covers(listing, feed, company)), None)
        if target is None:
            if report is not None:
                report["skipped_missing_coverage"] += 1
            continue
        plans.append((feed_id, target.id))
    return plans


def _retire(session: Session, company_ids: list[int], limit: int) -> tuple[list[int], int | None]:
    """Lock the companies, re-plan from current rows and retire at most ``limit`` feeds.

    Returns the retired feed ids and the first company whose plan did not fit, if any.
    """
    session.execute(select(Company.id).where(Company.id.in_(company_ids))
                    .order_by(Company.id).with_for_update())
    companies = _read_companies(session, company_ids, None)
    retired: list[int] = []
    for company_id in sorted(company_ids):
        plans = _plan_company(companies[company_id], None)
        if len(retired) + len(plans) > limit:
            plans = plans[:limit - len(retired)]
            _apply(session, plans, retired)
            return retired, company_id
        _apply(session, plans, retired)
    return retired, None


def _apply(session: Session, plans: list[tuple[int, int]], retired: list[int]) -> None:
    if not plans:
        return
    feeds = {feed.id: feed for feed in session.scalars(select(JobFeed).where(
        JobFeed.id.in_([source for source, _ in plans])).order_by(JobFeed.id).with_for_update())}
    for source_id, target_id in plans:
        feed = feeds[source_id]
        feed.status = "source_replaced"
        feed.enabled = False
        feed.next_scan_at = None
        feed.last_error = f"Single posting page covered by HTML listing feed {target_id}; retired."
        # An in-flight scan of this feed is discarded as stale.
        feed.source_revision = (feed.source_revision or 1) + 1
        retired.append(source_id)


def consolidate_html_feeds(
    session: Session, *, dry_run: bool = True, batch_size: int = DEFAULT_BATCH_SIZE,
    max_feeds_per_transaction: int = DEFAULT_MAX_FEEDS, company_ids: Collection[int] | None = None,
) -> dict[str, int]:
    """Scan companies in id windows; with ``dry_run=False`` commit one window per transaction.

    Re-running is safe: retired feeds drop out of the scan, so an interrupted run resumes
    by starting again, and a finished run is a no-op.
    """
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")
    if not 1 <= max_feeds_per_transaction <= MAX_FEEDS_LIMIT:
        raise ValueError(f"max_feeds_per_transaction must be between 1 and {MAX_FEEDS_LIMIT}")
    report: Counter = Counter()
    shared_urls: dict[int, int] = {}
    selected = sorted(set(company_ids)) if company_ids is not None else None
    after = reported_through = 0
    while True:
        with session.begin():
            statement = select(Company.id).where(Company.id > after, Company.feeds.any(
                JobFeed.provider.in_(HTML_PROVIDER_FAMILY) & JobFeed.status.notin_(RETIRED_FEED_STATUSES),
            )).order_by(Company.id).limit(batch_size)
            if selected is not None:
                statement = statement.where(Company.id.in_(selected))
            window = list(session.scalars(statement))
            if not window:
                break
            companies = _read_companies(session, window, shared_urls)
        planned = []
        for company_id in window:
            company = companies[company_id]
            # A window resumed after a full transaction does not report a company twice.
            first_visit = company_id > reported_through
            if first_visit:
                report["companies_scanned"] += 1
                report["html_feeds"] += len(company.feeds)
            plans = _plan_company(company, report if first_visit else None)
            if plans:
                planned.append(company_id)
                if dry_run:
                    report["feeds_to_retire"] += len(plans)
        after = reported_through = window[-1]
        if dry_run:
            continue
        if not planned:
            continue

        def retire_window():
            with session.begin():
                retired, unfinished = _retire(session, planned, max_feeds_per_transaction)
                source_changes.feeds_changed(session, retired)
                return retired, unfinished

        retired, unfinished = retry_transient(retire_window, action="retiring HTML posting feeds")
        report["feeds_to_retire"] += len(retired)
        if unfinished is not None:
            # Resume at the company whose retirements did not fit this transaction.
            after = unfinished - 1
    report["cross_company_shared_job_url_groups"] = sum(owner == -1 for owner in shared_urls.values())
    return {name: report[name] for name in REPORT_FIELDS}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Retire HTML posting feeds covered by an enabled listing feed (dry run by default).")
    parser.add_argument("--apply", action="store_true", help="Commit retirements, one company window per transaction.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, choices=range(1, MAX_BATCH_SIZE + 1),
                        metavar=f"1..{MAX_BATCH_SIZE}", help="Companies per window.")
    parser.add_argument("--max-feeds-per-transaction", type=int, default=DEFAULT_MAX_FEEDS,
                        choices=range(1, MAX_FEEDS_LIMIT + 1), metavar=f"1..{MAX_FEEDS_LIMIT}")
    args = parser.parse_args(argv)
    with SessionLocal() as session:
        report = consolidate_html_feeds(session, dry_run=not args.apply, batch_size=args.batch_size,
                                        max_feeds_per_transaction=args.max_feeds_per_transaction)
    print(json.dumps({"mode": "apply" if args.apply else "dry_run", **report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
