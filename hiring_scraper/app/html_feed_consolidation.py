"""Retire HTML feeds that only repeat an enabled listing of the same company.

These are single postings, numbered result pages and filtered searches. Active jobs are
deleted only as proven, untouched twins of the listing's own rows; rows never move and
nothing crosses companies. See "HTML posting feeds" in docs/architecture.md.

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

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from hiring_scraper.app import source_changes
from hiring_scraper.app.database import SessionLocal, retry_transient
from hiring_scraper.app.feed_deduplication import (
    RETIRED_FEED_STATUSES, _delete_duplicate_jobs, _protected_job_ids,
)
from hiring_scraper.app.models import Company, Job, JobFeed, reserve_job_source_rows
from hiring_scraper.feed_pages import (
    HTML_PROVIDER_FAMILY, canonical_page_url, classify_feed_page, is_continuation, is_filtered_view,
    normalized_host,
)

DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 500
DEFAULT_MAX_FEEDS = 200
MAX_FEEDS_LIMIT = 1000
FEED_READ_CHUNK = 200
MAX_TWINS_PER_FEED = 500
MAX_TWINS_PER_TRANSACTION = 2000
USER_MANAGED_SOURCES = frozenset({"managed_feed", "default_job_feed"})
HEALTHY_LISTING_STATUSES = frozenset({"parsed", "windowed", "not_modified", "complete_empty", "windowed_empty"})
REPORT_FIELDS = (
    "companies_scanned", "html_feeds", "postings_self_reference", "postings_linked_from_other_feed",
    "result_pages", "filtered_searches", "feeds_to_retire", "duplicate_jobs_to_delete", "skipped_protected_jobs",
    "skipped_no_enabled_listing", "skipped_active_jobs", "skipped_missing_coverage",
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
    status: str | None = None
    job_urls: set[str] = field(default_factory=set)
    active_urls: Counter = field(default_factory=Counter)
    active_rows: list[tuple[int, str | None, str]] = field(default_factory=list)


@dataclass
class CompanyFacts:
    career_url: str | None
    managed: bool = False
    feeds: dict[int, FeedFacts] = field(default_factory=dict)
    url_feeds: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    url_titles: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))


@dataclass(frozen=True)
class Plan:
    feed_id: int
    listing_id: int
    twins: tuple[tuple[int, int], ...] = ()


def _title_key(value: str | None) -> str:
    return re.sub(r"\W+", " ", (value or "").casefold()).strip()


def _read_companies(session: Session, company_ids: Collection[int], shared_urls: dict[int, int] | None):
    """Read the HTML feeds and stored job URLs of a bounded set of companies."""
    companies = {company_id: CompanyFacts(career_url, source in USER_MANAGED_SOURCES)
                 for company_id, career_url, source in session.execute(
        select(Company.id, Company.career_url, Company.source).where(Company.id.in_(company_ids)))}
    owners: dict[int, tuple[int, str]] = {}
    for feed in session.execute(select(
            JobFeed.id, JobFeed.company_id, JobFeed.provider, JobFeed.status, JobFeed.feed_url,
            JobFeed.board_url, JobFeed.enabled, JobFeed.source_config).where(
            JobFeed.company_id.in_(company_ids)).order_by(JobFeed.id)):
        owners[feed.id] = feed.company_id, feed.provider
        if feed.provider in HTML_PROVIDER_FAMILY and feed.status not in RETIRED_FEED_STATUSES:
            scoped = isinstance((feed.source_config or {}).get("location_filter"), dict)
            companies[feed.company_id].feeds[feed.id] = FeedFacts(
                feed.id, feed.company_id, feed.feed_url, feed.board_url, feed.enabled, scoped,
                feed.status)
    feed_ids = sorted(owners)
    for start in range(0, len(feed_ids), FEED_READ_CHUNK):
        rows = session.execute(select(Job.id, Job.feed_id, Job.url, Job.title, Job.is_active).where(
            Job.feed_id.in_(feed_ids[start:start + FEED_READ_CHUNK]))).all()
        for row in rows:
            url = canonical_page_url(row.url)
            company_id, provider = owners[row.feed_id]
            company = companies[company_id]
            if row.is_active and row.feed_id in company.feeds:
                company.feeds[row.feed_id].active_rows.append((row.id, url, _title_key(row.title)))
            if url is None:
                continue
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


def _twins(feed: FeedFacts, listing: FeedFacts, company: CompanyFacts) -> tuple[tuple[int, int], ...] | None:
    """Pair every active job with the listing's row for the same vacancy, or return None.

    A vacancy is the same only if URL and title agree and no job of the company uses that
    URL under another title, as shared application forms do.
    """
    if len(feed.active_rows) > MAX_TWINS_PER_FEED:
        return None
    listed: dict[tuple[str | None, str], list[int]] = defaultdict(list)
    for job_id, url, title in listing.active_rows:
        listed[url, title].append(job_id)
    pairs = []
    for job_id, url, title in feed.active_rows:
        rows = listed.get((url, title), [])
        if url is None or not title or len(rows) != 1 or len(company.url_titles[url]) != 1:
            return None
        pairs.append((job_id, rows[0]))
    return tuple(pairs)


def _view_kind(feed: FeedFacts, listing: FeedFacts) -> str | None:
    if is_continuation(feed.url, listing.url) and not is_continuation(listing.url, feed.url):
        return "result_pages"
    return "filtered_searches" if is_filtered_view(feed.url, listing.url) else None


def _plan_company(company: CompanyFacts, report: Counter | None) -> list[Plan]:
    """Return the feeds to retire, each with its covering listing and duplicate job rows."""
    career = canonical_page_url(company.career_url)
    evidence = {feed_id: _posting_evidence(feed, company) for feed_id, feed in company.feeds.items()}
    listings = sorted(
        (feed for feed_id, feed in company.feeds.items()
         if evidence[feed_id] is None and feed.enabled and not feed.scoped
         and feed.status in HEALTHY_LISTING_STATUSES),
        key=lambda feed: (canonical_page_url(feed.url) != career, feed.id))
    views = {feed.id for feed in company.feeds.values() if evidence[feed.id] is None and any(
        _view_kind(feed, listing) for listing in listings if listing is not feed)}
    roots = [listing for listing in listings if listing.id not in views]

    def is_career(feed: FeedFacts) -> bool:
        return career is not None and career in {canonical_page_url(feed.url), canonical_page_url(feed.board_url)}

    plans = []
    for feed_id, feed in company.feeds.items():
        reason = evidence[feed_id]
        if reason is None:
            covering = [(kind, listing) for listing in roots if (kind := _view_kind(feed, listing))]
            if not covering or feed.scoped or company.managed or is_career(feed):
                continue
            if report is not None:
                report[covering[0][0]] += 1
            twins = next(((listing.id, pairs) for _, listing in covering
                          if (pairs := _twins(feed, listing, company)) is not None), None)
            if twins is not None:
                plans.append(Plan(feed_id, *twins))
            elif report is not None:
                report["skipped_active_jobs"] += 1
            continue
        if report is not None:
            report[f"postings_{reason}"] += 1
        if is_career(feed):
            continue
        host = normalized_host(feed.url)
        candidates = [listing for listing in listings if host and normalized_host(listing.url) == host]
        if not candidates:
            if report is not None:
                report["skipped_no_enabled_listing"] += 1
            continue
        key = canonical_page_url(feed.url)
        linking = [listing for listing in candidates if key in listing.active_urls]
        if feed.active_rows:
            twins = None if feed.scoped or company.managed else next(
                ((listing.id, pairs) for listing in linking if listing.id not in views
                 and (pairs := _twins(feed, listing, company)) is not None), None)
            if twins is not None:
                plans.append(Plan(feed_id, *twins))
            elif report is not None:
                report["skipped_active_jobs"] += 1
            continue
        if not linking:
            if report is not None:
                report["skipped_missing_coverage"] += 1
            continue
        plans.append(Plan(feed_id, linking[0].id))
    return plans


def _without_protected_jobs(session: Session, plans: list[Plan]) -> list[Plan]:
    """Drop plans that would delete a job the applicant or an application already refers to."""
    protected = _protected_job_ids(session, [job_id for plan in plans for job_id, _ in plan.twins])
    return [plan for plan in plans if not any(job_id in protected for job_id, _ in plan.twins)]


def _retire(session: Session, company_ids: list[int], limit: int) -> tuple[list[int], int | None, int]:
    """Lock the companies, re-plan from current rows and retire at most ``limit`` feeds.

    Returns the retired feed ids, the first company whose plan did not fit, if any, and the
    number of deleted duplicate jobs.
    """
    session.execute(select(Company.id).where(Company.id.in_(company_ids))
                    .order_by(Company.id).with_for_update())
    companies = _read_companies(session, company_ids, None)
    selected: list[Plan] = []
    unfinished = None
    twins = 0
    for company_id in sorted(company_ids):
        for plan in _without_protected_jobs(session, _plan_company(companies[company_id], None)):
            if len(selected) >= limit or selected and twins + len(plan.twins) > MAX_TWINS_PER_TRANSACTION:
                unfinished = company_id
                break
            selected.append(plan)
            twins += len(plan.twins)
        if unfinished is not None:
            break
    retired, deleted = _apply(session, selected)
    return retired, unfinished, deleted


def _still_twins(session: Session, plans: list[Plan]) -> list[Plan]:
    """Lock the duplicate rows and keep only plans that still hold for the locked state."""
    ids = {job_id for plan in plans for pair in plan.twins for job_id in pair}
    if not ids:
        return plans
    reserve_job_source_rows(session, ids)
    rows = {row.id: row for row in session.execute(
        select(Job.id, Job.feed_id, Job.url, Job.title, Job.is_active).where(Job.id.in_(sorted(ids))))}

    def holds(plan: Plan) -> bool:
        for job_id, survivor_id in plan.twins:
            job, survivor = rows.get(job_id), rows.get(survivor_id)
            if (job is None or survivor is None or not survivor.is_active
                    or (job.feed_id, survivor.feed_id) != (plan.feed_id, plan.listing_id)
                    or canonical_page_url(job.url) != canonical_page_url(survivor.url)
                    or _title_key(job.title) != _title_key(survivor.title)):
                return False
        return True

    active: dict[int, set[int]] = defaultdict(set)
    for job_id, feed_id in session.execute(select(Job.id, Job.feed_id).where(
            Job.feed_id.in_([plan.feed_id for plan in plans]), Job.is_active.is_(True))):
        active[feed_id].add(job_id)
    return _without_protected_jobs(session, [
        plan for plan in plans if holds(plan) and active[plan.feed_id] <= {job_id for job_id, _ in plan.twins}])


def _apply(session: Session, plans: list[Plan]) -> tuple[list[int], int]:
    if not plans:
        return [], 0
    feeds = {feed.id: feed for feed in session.scalars(select(JobFeed).where(
        JobFeed.id.in_([plan.feed_id for plan in plans])).order_by(JobFeed.id).with_for_update())}
    plans = _still_twins(session, plans)
    twins = [pair for plan in plans for pair in plan.twins]
    if twins:
        earliest: dict[int, list[int]] = defaultdict(list)
        for job_id, survivor_id in twins:
            earliest[survivor_id].append(job_id)
        for survivor_id, job_ids in sorted(earliest.items()):
            session.execute(update(Job).where(Job.id == survivor_id).values(first_seen_at=func.least(
                Job.first_seen_at, select(func.min(Job.first_seen_at)).where(
                    Job.id.in_(job_ids)).correlate(None).scalar_subquery(),
            )).execution_options(synchronize_session=False))
        _delete_duplicate_jobs(session, twins)
        source_changes.jobs_changed(session, {job_id for pair in twins for job_id in pair})
    for plan in plans:
        feed = feeds[plan.feed_id]
        feed.status = "source_replaced"
        feed.enabled = False
        feed.next_scan_at = None
        feed.last_error = f"Covered by HTML listing feed {plan.listing_id}; retired."
        feed.source_revision = (feed.source_revision or 1) + 1
        if plan.twins:
            feed.job_count = 0
    return [plan.feed_id for plan in plans], len(twins)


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
            plans_by_company = {company_id: _plan_company(
                companies[company_id], report if company_id > reported_through else None) for company_id in window}
            allowed = {plan.feed_id for plan in _without_protected_jobs(
                session, [plan for plans in plans_by_company.values() for plan in plans])}
        planned = []
        for company_id in window:
            company = companies[company_id]
            first_visit = company_id > reported_through
            if first_visit:
                report["companies_scanned"] += 1
                report["html_feeds"] += len(company.feeds)
            plans = [plan for plan in plans_by_company[company_id] if plan.feed_id in allowed]
            if first_visit:
                report["skipped_protected_jobs"] += len(plans_by_company[company_id]) - len(plans)
            if plans:
                planned.append(company_id)
                if dry_run:
                    report["feeds_to_retire"] += len(plans)
                    report["duplicate_jobs_to_delete"] += sum(len(plan.twins) for plan in plans)
        after = reported_through = window[-1]
        if dry_run:
            continue
        if not planned:
            continue

        def retire_window():
            with session.begin():
                retired, unfinished, deleted = _retire(session, planned, max_feeds_per_transaction)
                source_changes.feeds_changed(session, retired)
                return retired, unfinished, deleted

        retired, unfinished, deleted = retry_transient(retire_window, action="retiring HTML posting feeds")
        report["feeds_to_retire"] += len(retired)
        report["duplicate_jobs_to_delete"] += deleted
        if unfinished is not None:
            after = unfinished - 1 if retired else unfinished
    report["cross_company_shared_job_url_groups"] = sum(owner == -1 for owner in shared_urls.values())
    return {name: report[name] for name in REPORT_FIELDS}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Retire HTML feeds that repeat an enabled listing feed (dry run by default).")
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
