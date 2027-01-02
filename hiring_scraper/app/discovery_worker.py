"""Scheduled, bounded discovery of employer career pages and public job feeds."""
from __future__ import annotations

import argparse
import itertools
import logging
import hashlib
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabasePoolTimeout
from sqlalchemy.orm import selectinload, undefer

from hiring_scraper.app.applications import (
    MISSING_COMPLETE_SCANS_TO_CLOSE, close_job_applications, reopen_job_applications,
)
from hiring_scraper.app.board_scope import resolve_german_city_centroid
from hiring_scraper.app import source_changes
from hiring_scraper.app.database import (
    SessionLocal, dialect_insert, is_transient_database_error, log_worker_failure, retry_transient,
)
from hiring_scraper.app.feed_deduplication import (
    RETIRED_FEED_STATUSES, canonical_feed_key, canonical_feed_key_for_feed,
    find_active_feed_by_canonical_key,
)
from hiring_scraper.app.crawl_ranking import refresh_company_rank, next_company_due, next_productive_feed_due
from hiring_scraper.app.national_discovery import advance_map_cursor
from hiring_scraper.app.discovery_jobs import (
    advance_location_schedule, canonical_company_ids, canonical_company_map,
    company_ids_for_search, create_discovery_job, german_company_filter,
)
from hiring_scraper.app.feed_schedules import queue_arbeitsagentur_scope
from hiring_scraper.app.models import (
    Company, ConfiguredLocation, DiscoveryJob, DiscoveryJobCompany, DiscoveryRun,
    Job, JobFeed, JobLocation, reserve_job_source_rows, utcnow,
)
from hiring_scraper.app.job_search import (
    ProfileIndexChanged, refresh_application_matches_for_jobs,
)
from hiring_scraper.app.employer_leads import employer_leads
from hiring_scraper.app.employers import EmployerUpsertDeferred
from hiring_scraper.discovery import discover, trusted_html_jobs, trusted_html_source
from hiring_scraper.feed_pages import HTML_PROVIDER_FAMILY, PAGINATED_KEY, page_keys, page_owns_job
from hiring_scraper.http import Client
from hiring_scraper.crawl_policy import HOMEPAGE_RESOLUTION_MAX_ATTEMPTS, ORIGIN_PACER
from hiring_scraper.app.worker_lifecycle import Backoff, LeaseHeartbeat, install_stop_handlers
from hiring_scraper.location_discovery import (
    LocationSearchCancelled,
    fetch_location_companies, is_retryable_overpass_error, resolve_missing_company_websites,
)
from hiring_scraper.website_discovery import configured_website_search


LOG = logging.getLogger("hiring_scraper.discovery_worker")
POLL_SECONDS = max(3, int(os.getenv("CAREER_DISCOVERY_POLL_SECONDS", "3")))
IDLE_POLL_MAX_SECONDS = max(POLL_SECONDS, int(os.getenv("CAREER_DISCOVERY_IDLE_POLL_MAX_SECONDS", "30")))
INTERVAL_DAYS = max(1, int(os.getenv("CAREER_DISCOVERY_INTERVAL_DAYS", "30")))
LEASE_MINUTES = max(5, int(os.getenv("CAREER_DISCOVERY_LEASE_MINUTES", "30")))
HOMEPAGE_RESOLUTION_LEASE_MINUTES = max(5, int(os.getenv("HOMEPAGE_RESOLUTION_LEASE_MINUTES", "15")))
LOCATION_SCAN_MAX_ATTEMPTS = 3
NATIONAL_MAP_INTERVAL_SECONDS = max(60, int(os.getenv('NATIONAL_MAP_INTERVAL_SECONDS','300')))
NATIONAL_FIRST_CRAWL_SPREAD_SECONDS = 300
CRAWL_BATCH_DELAY_SECONDS = max(1, float(os.getenv('CAREER_DISCOVERY_BATCH_DELAY_SECONDS','1')))
REQUEST_DELAY_SECONDS = max(1.0, float(os.getenv("CAREER_DISCOVERY_DELAY_SECONDS", "1")))
MAX_PAGES = min(24, max(1, int(os.getenv("CAREER_DISCOVERY_MAX_PAGES", "24"))))
MAX_DEPTH = min(6, max(1, int(os.getenv("CAREER_DISCOVERY_MAX_DEPTH", "5"))))
MAX_REQUESTS = min(64, max(1, int(os.getenv("CAREER_DISCOVERY_MAX_REQUESTS", "48"))))
MAX_CRAWL_WORKER_LIMIT = 32
MAX_CRAWL_WORKERS = min(MAX_CRAWL_WORKER_LIMIT,
                        max(1, int(os.getenv("CAREER_DISCOVERY_WORKERS", "8"))))
TIMEOUT_SECONDS = max(5, float(os.getenv("CAREER_DISCOVERY_TIMEOUT_SECONDS", "15")))
CAPTURE_DIR = Path(os.getenv("CAREER_DISCOVERY_CAPTURE_DIR", "/tmp/hiring-scraper-discovery-captures"))
USER_AGENT = os.getenv("HIRING_USER_AGENT", "HiringScraper/0.2 (public career discovery)")
FEED_INTERVAL_HOURS = max(1, int(os.getenv("FEED_SCAN_INTERVAL_HOURS", "6")))
HOMEPAGE_RESOLUTION_SLOTS = min(4, max(0, int(os.getenv("HOMEPAGE_RESOLUTION_SLOTS", "1"))))
_ORIGIN_PACER = ORIGIN_PACER
LEASE_HEARTBEAT_SECONDS = max(30.0, LEASE_MINUTES * 60 / 3)
STOP = threading.Event()

_CAREER_STATUS = {
    "career_content_found": "career_page_found",
    "jobs_feed_found": "jobs_feed_found",
    "jobs_extracted": "jobs_extracted",
    "ats_identified": "provider_detected",
    "unresolved": "unresolved",
}
_POSITIVE_CAREER_STATUSES = {"career_page_found", "jobs_feed_found", "jobs_extracted", "provider_detected"}


CLAIM_WINDOW = 500
_DUE_WINDOW_SQL = """
WITH due AS MATERIALIZED (
  (SELECT c.id FROM companies c
    WHERE c.website_url IS NOT NULL AND c.website_url <> '' AND c.crawl_paused IS false
      AND (c.category IS NULL OR c.category <> 'job_board_source')
      AND c.next_discovery_at IS NULL
      AND (c.discovery_lease_until IS NULL OR c.discovery_lease_until < :now)
    ORDER BY c.next_discovery_at ASC NULLS FIRST, c.crawl_priority DESC, c.id LIMIT :window)
  UNION ALL
  (SELECT c.id FROM companies c
    WHERE c.website_url IS NOT NULL AND c.website_url <> '' AND c.crawl_paused IS false
      AND (c.category IS NULL OR c.category <> 'job_board_source')
      AND c.next_discovery_at <= :now
      AND (c.discovery_lease_until IS NULL OR c.discovery_lease_until < :now)
    ORDER BY c.next_discovery_at ASC NULLS FIRST, c.crawl_priority DESC, c.id LIMIT :window))
"""
_DUE_COMPANY_SQL = _DUE_WINDOW_SQL + """
SELECT c.id FROM due JOIN companies c ON c.id = due.id
 WHERE c.crawl_paused IS false
   AND (c.next_discovery_at IS NULL OR c.next_discovery_at <= :now)
   AND (c.discovery_lease_until IS NULL OR c.discovery_lease_until < :now)
   AND NOT EXISTS (
   SELECT 1 FROM discovery_job_companies i JOIN discovery_jobs j ON j.id = i.discovery_job_id
    WHERE i.company_id = c.id AND i.status IN ('queued', 'running')
      AND j.status IN ('scheduled', 'queued', 'running'))
 ORDER BY c.next_discovery_at ASC NULLS FIRST, c.crawl_priority DESC, c.id
 LIMIT :limit
 FOR UPDATE OF c SKIP LOCKED
"""
_COUNTRY_CAMPAIGN_SQL = _DUE_WINDOW_SQL + """
SELECT i.id, c.id FROM due
  JOIN companies c ON c.id = due.id
  JOIN LATERAL (SELECT * FROM discovery_job_companies t
                 WHERE t.company_id = c.id AND t.status IN ('queued', 'running') OFFSET 0) i
    ON i.status = 'queued'
  JOIN discovery_jobs j ON j.id = i.discovery_job_id
 WHERE j.search_scope = 'country' AND j.kind <> 'recurring'
   AND j.status IN ('scheduled', 'queued', 'running')
   AND j.stage IN ('company_homepage_discovery', 'career_page_discovery')
   AND i.status = 'queued'
   AND c.crawl_paused IS false
   AND (c.next_discovery_at IS NULL OR c.next_discovery_at <= :now)
   AND (c.discovery_lease_until IS NULL OR c.discovery_lease_until < :now)
 ORDER BY c.crawl_priority DESC, c.next_discovery_at ASC NULLS FIRST, j.id, i.id
 LIMIT :limit
 FOR UPDATE OF i, c SKIP LOCKED
"""
_COUNTRY_QUEUE_WINDOW_SQL = """
SELECT t.id FROM discovery_job_companies t
 WHERE t.discovery_job_id = :job AND t.status = 'queued' AND t.id > :after
 ORDER BY t.id
 LIMIT :window
"""
_COUNTRY_QUEUE_CLAIM_SQL = """
SELECT i.id, c.id FROM discovery_job_companies i JOIN companies c ON c.id = i.company_id
 WHERE i.id = ANY(:ids) AND i.status = 'queued'
   AND c.website_url IS NOT NULL AND c.website_url <> '' AND c.crawl_paused IS false
   AND (c.category IS NULL OR c.category <> 'job_board_source')
   AND (c.next_discovery_at IS NULL OR c.next_discovery_at <= :now)
   AND (c.discovery_lease_until IS NULL OR c.discovery_lease_until < :now)
 ORDER BY c.crawl_priority DESC, c.next_discovery_at ASC NULLS FIRST, i.id
 LIMIT :limit
 FOR UPDATE OF i, c SKIP LOCKED
"""
_COUNTRY_QUEUE_CURSOR: dict[int, int] = {}
_COUNTRY_QUEUE_LOCK = threading.Lock()


def _claimable(company: Company | None, now: datetime) -> bool:
    if company is None or not company.website_url or company.crawl_paused:
        return False
    lease, due = company.discovery_lease_until, company.next_discovery_at
    if lease is not None and lease.tzinfo is None:
        lease = lease.replace(tzinfo=timezone.utc)
    if due is not None and due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return (lease is None or lease < now) and (due is None or due <= now)


def _alias_due_at(root: Company | None, now: datetime) -> datetime:
    due = root.next_discovery_at if root is not None else None
    if due is not None and due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return due if due is not None and due > now else now + timedelta(days=1)


def _claim_due_companies(limit: int, now=None) -> list[tuple[int, int]]:
    now = now or utcnow()
    claims: list[tuple[int, int]] = []
    if limit <= 0:
        return claims
    with SessionLocal.begin() as session:
        ids = list(session.scalars(text(_DUE_COMPANY_SQL), {
            "now": now, "window": CLAIM_WINDOW, "limit": max(limit * 4, 16)}))
        if not ids:
            return claims
        companies = {company.id: company for company in session.scalars(
            select(Company).where(Company.id.in_(ids)))}
        roots = canonical_company_map(session, ids)
        for company_id in ids:
            company = companies.get(company_id)
            if company is None:
                continue
            root_id = roots.get(company_id, company_id)
            if root_id != company_id:
                company.next_discovery_at = _alias_due_at(session.get(Company, root_id), now)
                continue
            if len(claims) >= limit or not _claimable(company, now):
                continue
            for stale_run in session.scalars(select(DiscoveryRun).where(
                    DiscoveryRun.company_id == company.id, DiscoveryRun.status == "running"
            ).with_for_update()).all():
                stale_run.status = "failed"
                stale_run.error = "Worker lease expired; discovery was requeued."
                stale_run.finished_at = now
            company.discovery_lease_until = now + timedelta(minutes=LEASE_MINUTES)
            company.discovery_attempt_count += 1
            run = DiscoveryRun(company_id=company.id, started_at=now, status="running")
            session.add(run)
            session.flush()
            claims.append((company.id, run.id))
    return claims


def _claim_due_company(now=None) -> tuple[int, int] | None:
    claims = _claim_due_companies(1, now=now)
    return claims[0] if claims else None


def _renew_discovery_lease(company_id: int, run_id: int) -> bool:
    now = utcnow()
    with SessionLocal.begin() as session:
        running = select(DiscoveryRun.id).where(
            DiscoveryRun.id == run_id, DiscoveryRun.company_id == company_id,
            DiscoveryRun.status == "running")
        result = session.execute(update(Company).where(
            Company.id == company_id, Company.discovery_lease_until.is_not(None), running.exists(),
        ).values(discovery_lease_until=now + timedelta(minutes=LEASE_MINUTES))
            .execution_options(synchronize_session=False))
        return bool(result.rowcount)


def _retry_time(attempt: int) -> datetime:
    minutes = min(7 * 24 * 60, 5 * 2 ** min(max(attempt - 1, 0), 10))
    return utcnow() + timedelta(minutes=minutes, seconds=random.randint(0, 59))


def _homepage_source_tags(tags: dict | None) -> dict:
    allowed = ("addr:city", "addr:street", "addr:postcode", "email", "contact:email",
               "phone", "contact:phone")
    return {key: value.strip()[:500] for key in allowed
            if isinstance((value := (tags or {}).get(key)), str) and value.strip()}


def _homepage_resolution_due(company: Company, candidate: dict, now: datetime) -> datetime | None:
    tags = _homepage_source_tags(candidate.get("tags"))
    has_email = bool(tags.get("email") or tags.get("contact:email"))
    if not has_email and not configured_website_search():
        return None
    days = 1 if (company.employee_count or 0) >= 250 else 3 if has_email else 7
    source_id = str(candidate.get("source_id") or company.source_id)
    offset = int.from_bytes(hashlib.sha256(f"homepage:{source_id}".encode()).digest()[:8], "big")
    return now + timedelta(seconds=offset % (days * 86400))


def _national_first_crawl_due(job_id: int, company_id: int, now: datetime) -> datetime:
    offset = int.from_bytes(
        hashlib.sha256(f"{job_id}:{company_id}".encode()).digest()[:4], "big"
    ) % NATIONAL_FIRST_CRAWL_SPREAD_SECONDS
    return now + timedelta(seconds=offset)


HOMEPAGE_CLAIM_WINDOW = 100
EMPLOYER_POSTINGS_READ = 20
_HOMEPAGE_RESOLUTION_SQL = """
WITH due AS MATERIALIZED (
  SELECT c.id FROM companies c
   WHERE c.website_url IS NULL AND c.{evidence} IS NOT NULL
     AND c.homepage_resolution_next_at <= :now
     AND c.homepage_resolution_attempts < :max_attempts
     AND (c.homepage_resolution_lease_until IS NULL OR c.homepage_resolution_lease_until < :now)
   ORDER BY c.homepage_resolution_next_at, c.id
   LIMIT :window)
SELECT c.id FROM due JOIN companies c ON c.id = due.id
 WHERE c.website_url IS NULL AND c.homepage_resolution_next_at <= :now
   AND c.homepage_resolution_attempts < :max_attempts
   AND (c.homepage_resolution_lease_until IS NULL OR c.homepage_resolution_lease_until < :now)
 ORDER BY c.crawl_priority DESC, c.employee_count DESC NULLS LAST, c.homepage_resolution_next_at, c.id
 LIMIT 1
 FOR UPDATE OF c SKIP LOCKED
"""
_HOMEPAGE_QUEUES = {
    "postings": _HOMEPAGE_RESOLUTION_SQL.format(evidence="posting_evidence_at"),
    "map": _HOMEPAGE_RESOLUTION_SQL.format(evidence="homepage_source_tags"),
}
_HOMEPAGE_TURNS = itertools.cycle(("postings", "map"))


def _claim_due_homepage_resolution(now=None) -> tuple[int, int, str] | None:
    now = now or utcnow()
    first = next(_HOMEPAGE_TURNS)
    with SessionLocal.begin() as session:
        parameters = {"now": now, "max_attempts": HOMEPAGE_RESOLUTION_MAX_ATTEMPTS, "window": HOMEPAGE_CLAIM_WINDOW}
        for queue in (first, "map" if first == "postings" else "postings"):
            company_id = session.scalar(text(_HOMEPAGE_QUEUES[queue]), parameters)
            if company_id is not None:
                break
        company = session.get(Company, company_id) if company_id is not None else None
        if company is None:
            return None
        company.homepage_resolution_attempts += 1
        company.homepage_resolution_token = uuid4().hex
        company.homepage_resolution_lease_until = now + timedelta(minutes=HOMEPAGE_RESOLUTION_LEASE_MINUTES)
        return company.id, company.homepage_resolution_attempts, company.homepage_resolution_token


def _employer_postings(session, company_id: int) -> list[dict]:
    jobs = session.scalars(select(Job).options(selectinload(Job.locations)).where(
        Job.employer_company_id == company_id, Job.is_active.is_(True),
    ).order_by(Job.id.desc()).limit(EMPLOYER_POSTINGS_READ)).all()
    return [{"description": job.description, "raw_metadata": job.raw_metadata,
             "locations": [location.label for location in job.locations]} for job in jobs]


def _homepage_candidate(company: Company, postings: list[dict]) -> dict:
    leads = employer_leads(company.name, postings)
    workplace = {"addr:city": leads.city, "addr:postcode": leads.postcode}
    tags = {key: value for key, value in workplace.items() if value}
    tags.update(company.homepage_source_tags or {})
    if leads.emails:
        tags["posting:email"] = ", ".join(leads.emails)
    return {
        "source_id": company.source_id, "name": company.name, "category": company.category,
        "latitude": company.latitude, "longitude": company.longitude,
        "tags": tags, "posting_leads": leads.urls,
        "known_from_postings": company.posting_evidence_at is not None,
    }


def _process_homepage_resolution(claim: tuple[int, int, str]) -> bool:
    company_id, attempt, token = claim
    with SessionLocal() as session:
        company = session.get(Company, company_id)
        if (company is None or company.website_url or
                not (company.homepage_source_tags or company.posting_evidence_at) or
                company.homepage_resolution_attempts != attempt or
                company.homepage_resolution_token != token):
            return True
        evidence_at = company.posting_evidence_at
        candidate = _homepage_candidate(
            company, _employer_postings(session, company_id) if evidence_at is not None else [])
        search_area_hint = company.state
    has_lead = bool(candidate["posting_leads"] or candidate["tags"].get("email") or
                    candidate["tags"].get("contact:email"))
    checkable = has_lead or configured_website_search() is not None
    error = None
    if checkable:
        try:
            resolve_missing_company_websites([candidate], search_area_hint=search_area_hint,
                                             max_companies=1, max_searches=3,
                                             max_requests=8 + 4 * len(candidate["posting_leads"]))
        except Exception as failure:
            error = failure
            LOG.warning("missing homepage resolution failed company_id=%s attempt=%s: %s",
                        company_id, attempt, failure)
    website = candidate.get("website_url") if error is None else None
    retry_transient(
        lambda: _publish_homepage_resolution(claim, candidate, website, evidence_at, checkable),
        action=f"saving homepage for company {company_id}")
    return True


def _publish_homepage_resolution(claim: tuple[int, int, str], candidate: dict, website: str | None,
                                 evidence_at: datetime | None, checkable: bool) -> None:
    company_id, attempt, token = claim
    now = utcnow()
    with SessionLocal.begin() as session:
        company = session.scalar(select(Company).where(Company.id == company_id).with_for_update())
        if company is None:
            return
        lease = company.homepage_resolution_lease_until
        if lease is not None and lease.tzinfo is None:
            lease = lease.replace(tzinfo=timezone.utc)
        if (company.homepage_resolution_attempts != attempt or
                company.homepage_resolution_token != token or lease is None or lease <= now):
            return
        company.homepage_resolution_lease_until = None
        company.homepage_resolution_token = None
        if company.website_url:
            company.homepage_resolution_next_at = None
        elif website:
            company.website_url = website
            if company.domain_match_method != "manual":
                company.domain = candidate.get("domain")
                company.domain_match_method = candidate.get("domain_match_method")
                company.domain_evidence_url = candidate.get("domain_evidence_url")
            company.homepage_source_tags = None
            company.posting_evidence_at = None
            company.homepage_resolution_next_at = None
            company.homepage_resolution_attempts = 0
            refresh_company_rank(session, company, now, fresh_employer_evidence=evidence_at is not None)
            company.next_discovery_at = now
            source_changes.companies_changed(session, [company.id])
        elif not checkable and evidence_at is not None:
            company.homepage_resolution_attempts = attempt - 1
            if company.posting_evidence_at == evidence_at:
                company.posting_evidence_at = None
                company.homepage_resolution_next_at = None
            else:
                company.homepage_resolution_next_at = now
        elif attempt < HOMEPAGE_RESOLUTION_MAX_ATTEMPTS:
            delay_days = 30 if (company.employee_count or 0) >= 250 else 90
            jitter = int.from_bytes(hashlib.sha256(
                f"homepage-retry:{company.source}:{company.source_id}:{attempt}".encode()).digest()[:4], "big") % 86400
            company.homepage_resolution_next_at = now + timedelta(days=delay_days, seconds=jitter)
        else:
            company.homepage_resolution_next_at = None


def _job_locations(job_data: dict, old_locations: list[JobLocation]) -> list[dict]:
    source_locations = job_data.get("locations")
    if not source_locations:
        label = (job_data.get("location") or "").strip()
        source_locations = [{"label": label}] if label else []
    old_by_label = {row.label.casefold(): row for row in old_locations}
    output = []
    for source in source_locations:
        source = {"label": source} if isinstance(source, str) else source
        if not isinstance(source, dict) or not source.get("label"):
            continue
        label = str(source["label"]).strip()
        old = old_by_label.get(label.casefold())
        latitude, longitude = source.get("latitude"), source.get("longitude")
        precision, country = source.get("precision"), source.get("country_code")
        if latitude is None and old:
            latitude, longitude = old.latitude, old.longitude
            precision, country = old.precision, old.country_code
        if latitude is None:
            centroid = resolve_german_city_centroid(label, country)
            if centroid is not None:
                latitude, longitude, precision, country = centroid[0], centroid[1], "city_centroid", country or "de"
        output.append({"label": label, "latitude": latitude, "longitude": longitude,
                       "precision": precision, "country_code": country})
    return output


def _lock_current_discovery_run(session, company_id: int, run_id: int) -> DiscoveryRun | None:
    run = session.scalars(select(DiscoveryRun).where(
        DiscoveryRun.id == run_id, DiscoveryRun.company_id == company_id
    ).with_for_update()).first()
    if run is None or run.status != "running":
        return None
    latest_id = session.scalar(select(DiscoveryRun.id).where(
        DiscoveryRun.company_id == company_id
    ).order_by(DiscoveryRun.id.desc()).limit(1))
    return run if latest_id == run_id else None


NATIVE_ATS_PROVIDERS = frozenset({
    "ashby", "breezy", "greenhouse", "helix", "lever", "onlyfy", "personio", "recruitee",
    "smartrecruiters", "softgarden", "successfactors", "workable", "workday",
})
_HTML_FEED_PROVIDERS = frozenset({"html_jobs", "browser_html"})
_GENDER_MARKER = re.compile(r"\b(?:m|w|d|f|x|i|div|divers|mwd|mfd|wmd|all genders?|gn)\b")


def _alias_title(value) -> str:
    from hiring_scraper.app.board_scope import _vacancy_text
    return " ".join(_GENDER_MARKER.sub(" ", _vacancy_text(value)).split())


def native_jobs_cover_html(html_jobs: list[tuple[str, str]], native_jobs: list[dict]) -> bool:
    from hiring_scraper.app.board_scope import canonical_vacancy_url
    urls = {canonical_vacancy_url(value) for row in native_jobs
            for value in (row.get("url"), (row.get("raw_metadata") or {}).get("careers_url"))
            if isinstance(value, str) and value}
    urls.discard(None)
    titles = {title for row in native_jobs if (title := _alias_title(row.get("title")))}
    for title, url in html_jobs:
        if (isinstance(url, str) and canonical_vacancy_url(url) in urls) or _alias_title(title) in titles:
            continue
        return False
    return True


def _defer_native_feed(session, company_id: int, jobs: list[dict]) -> bool:
    html_jobs = session.execute(select(Job.title, Job.url).join(JobFeed).where(
        JobFeed.company_id == company_id, JobFeed.provider.in_(_HTML_FEED_PROVIDERS),
        Job.is_active.is_(True)).order_by(Job.id).limit(501)).all()
    if not html_jobs:
        return False
    return len(html_jobs) > 500 or not native_jobs_cover_html(
        [(row[0], row[1]) for row in html_jobs], jobs)


def _prepare_board_jobs(session, feed: JobFeed, rows: list[dict], complete: bool, now,
                        page_urls: tuple[str | None, ...] = ()):
    existing = {job.external_id: job for job in session.scalars(
        select(Job).where(Job.feed_id == feed.id).options(
            selectinload(Job.locations), undefer(Job.source_content_hash),
        )).all()}
    seen: set[str] = set()
    from hiring_scraper.postings import merge_duplicate_postings
    from hiring_scraper.app.html_feed_rules import feed_company_address
    from hiring_scraper.app.job_ingestion import prepare_feed_job
    from hiring_scraper.app import scrape_filter
    rows = merge_duplicate_postings(rows)
    scan_keys = page_keys(feed.feed_url, *page_urls)
    if feed.provider in HTML_PROVIDER_FAMILY:
        rows = [_with_feed_source(row, feed, scan_keys) for row in rows]
    from hiring_scraper.html_jobs import adopt_legacy_external_ids
    moved = adopt_legacy_external_ids(existing, rows, assign=False)
    adopted_ids = {new_id for _, new_id in moved}
    company_address = feed_company_address(session, feed, rows)
    plans = []
    for data in rows:
        external_id, title, url = data.get("id"), data.get("title"), data.get("url")
        if external_id in (None, "") or not title or not url:
            continue
        external_id = str(external_id)
        seen.add(external_id)
        plan = prepare_feed_job(
            feed,
            data,
            existing.get(external_id),
            company_address,
            _job_locations,
            now,
            adopted=external_id in adopted_ids,
        )
        if plan.action == 'create' and scrape_filter.drop_new_posting(plan.fields, plan.locations):
            continue
        plans.append(plan)

    omitted = [job for external_id, job in existing.items()
               if complete and external_id not in seen and job.is_active
               and (job.raw_metadata or {}).get(PAGINATED_KEY) is not True
               and (feed.provider not in HTML_PROVIDER_FAMILY or page_owns_job(job.raw_metadata, scan_keys))]
    return plans, omitted, company_address


def _with_feed_source(row, feed: JobFeed, scan_keys) -> dict:
    """Record jobs read from the board's page under the feed URL, so feed scans own them.

    The board URL can differ from a matched feed's URL (for example ``www.``); jobs read
    from a folded posting page keep that page as their source.
    """
    metadata = row.get("raw_metadata") if isinstance(row, dict) else None
    if not isinstance(metadata, dict) or not metadata.get("source_page_url"):
        return row
    if page_owns_job(metadata, page_keys(feed.feed_url)) or not page_owns_job(metadata, scan_keys):
        return row
    return {**row, "raw_metadata": {**metadata, "source_page_url": feed.feed_url}}


def _board_job_lock_ids(plans, omitted) -> set[int]:
    return {plan.existing_job.id for plan in plans
            if plan.existing_job is not None and plan.action != "skip"} | {job.id for job in omitted}


def _apply_board_jobs(session, feed: JobFeed, plans, omitted, company_address, complete: bool,
                      now, *, reopened_closed_at: dict[int, datetime | None] | None = None,
                      expected_partial: bool = False,
                      ) -> tuple[set[int], set[int], set[int]]:
    from hiring_scraper.app.job_ingestion import apply_feed_job

    seen_jobs: list[Job] = []
    touched_jobs: set[Job] = set()
    closed_jobs: set[Job] = set()
    reopened_by_job: dict[Job, datetime | None] = {}
    for plan in plans:
        if plan.action == "skip":
            assert plan.existing_job is not None
            seen_jobs.append(plan.existing_job)
            continue
        if plan.adopted:
            assert plan.existing_job is not None
            plan.existing_job.external_id = plan.external_id
        job, touched, was_closed, old_closed_at = apply_feed_job(
            session, feed, plan, company_address, _job_locations, now,
        )
        seen_jobs.append(job)
        if was_closed:
            reopened_by_job[job] = old_closed_at
        if touched:
            touched_jobs.add(job)

    for job in omitted:
        job.missing_complete_scans += 1
        if job.missing_complete_scans >= MISSING_COMPLETE_SCANS_TO_CLOSE:
            job.is_active = False
            job.closed_at = now
            closed_jobs.add(job)
            touched_jobs.add(job)

    feed.job_count = len(plans)
    feed.status = "parsed" if complete and plans else "complete_empty" if complete else "incomplete"
    feed.last_checked_at = now
    feed.last_error = (None if complete or expected_partial else
                       "Discovery returned a partial job list; no jobs were closed.")
    feed.next_scan_at = now + timedelta(hours=FEED_INTERVAL_HOURS)
    feed.attempt_count = 0
    session.flush()
    seen_job_ids = {job.id for job in seen_jobs if job.id is not None}
    touched_job_ids = {job.id for job in touched_jobs if job.id is not None}
    closed_job_ids = {job.id for job in closed_jobs if job.id is not None}
    if reopened_closed_at is not None:
        for job, old_closed_at in reopened_by_job.items():
            if job.id is not None:
                reopened_closed_at[job.id] = old_closed_at
    return seen_job_ids, touched_job_ids, closed_job_ids


def _reserve_existing(session, job_ids) -> set[int]:
    ids = sorted(set(job_ids))
    reserve_job_source_rows(session, ids)
    present = set(session.scalars(select(Job.id).where(Job.id.in_(ids))))
    gone = set(ids) - present
    if gone:
        for job in [obj for obj in list(session.identity_map.values())
                    if isinstance(obj, Job) and obj.id in gone]:
            session.expunge(job)
    return gone


def _upsert_jobs(session, feed: JobFeed, rows: list[dict], complete: bool,
                 now: datetime, *, reopened_closed_at: dict[int, datetime | None] | None = None,
                 ) -> tuple[set[int], set[int], set[int]]:
    plans, omitted, address = _prepare_board_jobs(session, feed, rows, complete, now)
    lock_ids = _board_job_lock_ids(plans, omitted)
    if lock_ids and _reserve_existing(session, lock_ids):
        plans, omitted, address = _prepare_board_jobs(session, feed, rows, complete, now)
    observed, touched, closed = _apply_board_jobs(
        session, feed, plans, omitted, address, complete, now, reopened_closed_at=reopened_closed_at,
    )
    source_changes.jobs_changed(session, touched)
    return observed, touched, closed


def _campaign_attempt(session, item_id: int, run_id: int, *, write: bool = False):
    item = session.get(DiscoveryJobCompany, item_id)
    if item is None:
        return None
    job = session.scalars(select(DiscoveryJob).where(
        DiscoveryJob.id == item.discovery_job_id).with_for_update(read=not write)).first()
    if (job is None or (job.stage != "career_page_discovery" and not (job.search_scope == "country" and job.stage == "company_homepage_discovery")) or
            job.status not in {"running", "scheduled", "queued"} or
            item.status != "running" or item.discovery_run_id != run_id):
        return (job, item) if job is not None and job.status == "cancelled" and \
            item.status == "running" and item.discovery_run_id == run_id else None
    return job, item


def _campaign_attempt_is_live(item_id: int, run_id: int) -> bool:
    with SessionLocal() as session:
        attempt = _campaign_attempt(session, item_id, run_id)
        return attempt is not None and attempt[0] is not None and attempt[0].status != "cancelled"


def _discard_cancelled_campaign_attempt(company: Company, run: DiscoveryRun,
                                        item: DiscoveryJobCompany, now) -> None:
    company.discovery_lease_until = None
    run.status = "cancelled"
    run.finished_at = now
    item.status = "cancelled"
    item.finished_at = now
    item.jobs_found = 0
    item.error = None


def _persist_discovery(company_id: int, run_id: int, result: dict,
                       *, campaign_item_id: int | None = None) -> int | None:
    now = utcnow()
    with SessionLocal.begin() as session:
        company = session.scalars(select(Company).where(
            Company.id == company_id).with_for_update()).first()
        run = _lock_current_discovery_run(session, company_id, run_id)
        if company is None or run is None:
            return 0
        if campaign_item_id is not None:
            attempt = _campaign_attempt(session, campaign_item_id, run_id)
            if attempt is None:
                return None
            job, item = attempt
            if job.status == "cancelled":
                _discard_cancelled_campaign_attempt(company, run, item, now)
                return None
        company.discovery_lease_until = None
        company.discovery_error = None
        company.discovery_attempt_count = 0
        company.last_checked_at = now
        fresh_status = _CAREER_STATUS.get(result.get("status"), "unresolved")
        if fresh_status != "unresolved" or company.career_status not in _POSITIVE_CAREER_STATUSES:
            company.career_status = fresh_status

        seed = {"name": company.name, "website": company.website_url}
        page_by_url = {page.get("url"): page for page in result.get("pages", [])}
        career_pages = [page for page in result.get("pages", [])
                        if page.get("classification") in {"career_content", "jobposting"} and
                        page.get("html_extraction_trust") != "unverified_external_source"]
        career_url = next((page.get("url") for page in career_pages if page.get("url") and
                           (page.get("html_extraction_trust") in
                            {"first_party", "branded_external", "linked_external_verified"} or
                            trusted_html_source(seed, page, result.get("pages", [])))), None)
        parsed_boards = [board for board in result.get("boards", [])
                         if board.get("feed_state") == "parsed" and board.get("feed_url")]
        if career_url is None and parsed_boards:
            career_url = parsed_boards[0].get("board_url") or parsed_boards[0].get("feed_url")
        if career_url and not company.career_url_manual:
            company.career_url = career_url

        company_feeds = session.scalars(
            select(JobFeed).where(JobFeed.company_id == company_id).options(
                undefer(JobFeed.canonical_feed_key))).all()
        feed_by_key = {(feed.provider, feed.feed_url): feed for feed in company_feeds}
        feed_by_canonical: dict[str, JobFeed] = {}
        for existing_feed in company_feeds:
            if existing_feed.status in RETIRED_FEED_STATUSES:
                continue
            existing_canonical = (
                existing_feed.canonical_feed_key
                or canonical_feed_key_for_feed(existing_feed, company_source=company.source)
            )
            if existing_canonical:
                feed_by_canonical.setdefault(existing_canonical, existing_feed)
        new_feeds: list[JobFeed] = []
        if not parsed_boards:
            for page in career_pages:
                url = page.get("url")
                key = ("html_jobs", url)
                if (page.get("classification") != "career_content" or not url or key in feed_by_key or
                        not trusted_html_source(seed, page, result.get("pages", []))):
                    continue
                c_key = canonical_feed_key(
                    provider="html_jobs", feed_url=url, board_url=url,
                    company_id=company_id, company_source=company.source,
                )
                if c_key and c_key in feed_by_canonical:
                    continue
                if c_key:
                    other = find_active_feed_by_canonical_key(session, c_key)
                    if other is not None:
                        if other.company_id == company_id:
                            feed_by_canonical[c_key] = other
                        else:
                            LOG.info("Skipping duplicate html_jobs feed for company %s: already tracked by company %s (%s)",
                                     company_id, other.company_id, url)
                        continue
                inserted_id = session.scalar(
                    dialect_insert(session)(JobFeed).values(
                        company_id=company_id, provider="html_jobs", board_url=url,
                        feed_url=url, canonical_feed_key=c_key, status="pending",
                        job_count=0, next_scan_at=now,
                    ).on_conflict_do_nothing().returning(JobFeed.id)
                )
                if inserted_id is None:
                    continue
                feed = session.get(JobFeed, inserted_id)
                if feed is None:
                    continue
                feed_by_key[key] = feed
                if c_key:
                    feed_by_canonical[c_key] = feed
                new_feeds.append(feed)
        observed_job_ids: set[int] = set()
        touched_job_ids: set[int] = set()
        closed_job_ids: set[int] = set()
        reopened_closed_at: dict[int, datetime | None] = {}
        updated_feed_ids = set()
        changed_feeds: list[JobFeed] = []
        prepared_boards = []
        source_job_ids: set[int] = set()
        for board in parsed_boards:
            jobs = board.get("jobs", [])
            if board.get("provider") in {"html_jobs", "browser_html"}:
                source_page = page_by_url.get(board.get("discovered_on"), {})
                jobs, trust = trusted_html_jobs(seed, source_page, result.get("pages", []), jobs)
                source_page["html_extraction_trust"] = trust
                if not jobs:
                    continue
            key = (board["provider"], board["feed_url"])
            c_key = canonical_feed_key(
                provider=board["provider"], feed_url=board["feed_url"],
                board_url=board.get("board_url"), company_id=company_id,
                company_source=company.source,
            )
            feed = feed_by_key.get(key)
            if feed is None and c_key:
                feed = feed_by_canonical.get(c_key)
            if feed is None and board["provider"] in {"html_jobs", "browser_html"}:
                legacy_key = next((existing_key for existing_key in feed_by_key
                                   if existing_key[1] == board["feed_url"] and
                                   existing_key[0] in {"html_jobs", "browser_html"}), None)
                if legacy_key is not None:
                    feed = feed_by_key.pop(legacy_key)
                    feed_by_key[key] = feed
            if feed is None and c_key:
                other = find_active_feed_by_canonical_key(session, c_key)
                if other is not None:
                    if other.company_id == company_id:
                        feed = other
                        feed_by_canonical[c_key] = other
                    else:
                        LOG.info("Skipping duplicate %s feed for company %s: already tracked by company %s (%s)",
                                 board["provider"], company_id, other.company_id, board["feed_url"])
                        continue
            if (feed is not None and feed.status in RETIRED_FEED_STATUSES
                    and feed.provider in HTML_PROVIDER_FAMILY):
                active = find_active_feed_by_canonical_key(session, c_key) if c_key else None
                if board.get("html_page_kind") == "posting" or (
                        active is not None and active.company_id != company_id):
                    LOG.info("Skipping retired %s feed %s for company %s (%s)",
                             feed.provider, feed.id, company_id, board["feed_url"])
                    continue
                if active is not None:
                    feed = active
                    feed_by_canonical[c_key] = active
                else:
                    LOG.info("Re-enabling retired %s feed %s for company %s: the page is now a listing (%s)",
                             feed.provider, feed.id, company_id, board["feed_url"])
                    feed.enabled = True
                    feed.status = "pending"
                    feed.last_error = None
                    feed.source_revision = (feed.source_revision or 1) + 1
                    changed_feeds.append(feed)
            if feed is None:
                feed = JobFeed(
                    company_id=company_id, provider=board["provider"],
                    feed_url=board["feed_url"], board_url=board.get("board_url"),
                    canonical_feed_key=c_key,
                )
                feed_by_key[key] = feed
                if c_key:
                    feed_by_canonical[c_key] = feed
            complete = bool(board.get("complete"))
            prepared = None
            if feed.id is not None:
                plans, omitted, address = _prepare_board_jobs(
                    session, feed, jobs, complete, now, (board["feed_url"],))
                source_job_ids.update(_board_job_lock_ids(plans, omitted))
                prepared = plans, omitted, address
            prepared_boards.append((board, feed, jobs, complete, prepared))

        if source_job_ids:
            gone = _reserve_existing(session, source_job_ids)
            if gone:
                prepared_boards = [
                    (board, feed, jobs, complete,
                     None if prepared is not None and gone & _board_job_lock_ids(prepared[0], prepared[1])
                     else prepared)
                    for board, feed, jobs, complete, prepared in prepared_boards
                ]
        for board, feed, jobs, complete, prepared in prepared_boards:
            if feed.id is None:
                c_key = canonical_feed_key(
                    provider=board["provider"], feed_url=board["feed_url"],
                    board_url=board.get("board_url"), company_id=company_id,
                    company_source=company.source,
                )
                persisted = feed_by_key.get((board["provider"], board["feed_url"]))
                if (persisted is None or persisted.id is None) and c_key:
                    persisted = feed_by_canonical.get(c_key)
                if persisted is not None and persisted.id is not None:
                    feed = persisted
            if feed.id is None:
                if board["provider"] in NATIVE_ATS_PROVIDERS and _defer_native_feed(session, company_id, jobs):
                    LOG.info("Deferred new %s feed for company %s: active HTML jobs lack verified aliases (%s)",
                             board["provider"], company_id, board["feed_url"])
                    continue
                inserted_id = session.scalar(
                    dialect_insert(session)(JobFeed).values(
                        company_id=company_id,
                        provider=board["provider"],
                        tenant=board.get("tenant"),
                        board_url=board.get("board_url"),
                        feed_url=board["feed_url"],
                        canonical_feed_key=c_key,
                        status="parsed",
                        last_checked_at=now,
                        next_scan_at=now + timedelta(hours=FEED_INTERVAL_HOURS),
                    ).on_conflict_do_nothing().returning(JobFeed.id)
                )
                if inserted_id is None:
                    existing = find_active_feed_by_canonical_key(session, c_key) or session.scalar(
                        select(JobFeed).where(
                            JobFeed.company_id == company_id,
                            JobFeed.provider == board["provider"],
                            JobFeed.feed_url == board["feed_url"],
                        )
                    )
                    if existing is None or existing.company_id != company_id:
                        LOG.info("Skipping duplicate %s feed for company %s after concurrent insert (%s)",
                                 board["provider"], company_id, board["feed_url"])
                        continue
                    feed = existing
                else:
                    feed = session.get(JobFeed, inserted_id)
                    if feed is None:
                        continue
                    changed_feeds.append(feed)
                feed_by_key[(board["provider"], board["feed_url"])] = feed
                if c_key:
                    feed_by_canonical[c_key] = feed
            else:
                if feed.lease_until is None and feed.provider != board["provider"]:
                    feed.provider = board["provider"]
                    feed.source_revision = (feed.source_revision or 0) + 1
                    changed_feeds.append(feed)
                if feed.status == "gone" and not feed.enabled and jobs:
                    feed.enabled = True
                    feed.status = "parsed"
                    feed.last_error = None
                    feed.attempt_count = 0
                    feed.next_scan_at = now + timedelta(hours=FEED_INTERVAL_HOURS)
                if (board.get("tenant") or feed.tenant) != feed.tenant:
                    changed_feeds.append(feed)
                feed.tenant = board.get("tenant") or feed.tenant
                feed.board_url = board.get("board_url") or feed.board_url
            if prepared is None or feed.id in updated_feed_ids:
                prepared = _prepare_board_jobs(session, feed, jobs, complete, now, (board["feed_url"],))
            plans, omitted, address = prepared
            observed, touched, closed = _apply_board_jobs(
                session, feed, plans, omitted, address, complete, now,
                reopened_closed_at=reopened_closed_at,
                expected_partial=board.get("html_page_kind") == "posting",
            )
            observed_job_ids.update(observed)
            touched_job_ids.update(touched)
            closed_job_ids.update(closed)
            updated_feed_ids.add(feed.id)

        if updated_feed_ids:
            session.flush()
            for feed in session.scalars(select(JobFeed).where(
                    JobFeed.id.in_(updated_feed_ids))).all():
                feed.job_count = session.scalar(select(func.count(Job.id)).where(
                    Job.feed_id == feed.id, Job.is_active.is_(True)))

        session.flush()
        declared_feed_ids = [feed.id for feed in (*new_feeds, *changed_feeds)]
        if declared_feed_ids:
            source_changes.feeds_changed(session, declared_feed_ids)
        if touched_job_ids:
            def _sync_application_lifecycle(publish_session) -> None:
                if closed_job_ids:
                    close_job_applications(publish_session, closed_job_ids, now)
                if reopened_closed_at:
                    reopen_job_applications(publish_session, reopened_closed_at, now)

            refresh_application_matches_for_jobs(
                session, touched_job_ids, sources_reserved=True,
                before_publish=_sync_application_lifecycle if (closed_job_ids or reopened_closed_at) else None,
            )

        run.finished_at = now
        run.status = result.get("status", "unresolved")
        run.pages_checked = len(result.get("pages", []))
        total_jobs = len(observed_job_ids)
        run.jobs_found = total_jobs
        run.evidence = {
            "website_url": company.website_url,
            "seed_resolution": result.get("seed_resolution"),
            "career_pages": [{key: page.get(key) for key in
                               ("requested_url", "url", "parent", "method", "depth", "classification",
                                "html_extraction_trust", "fetch_state", "http_status", "redirect_chain",
                                "browser_render_state", "browser_render_error", "browser_requests",
                                "browser_rendered")}
                              for page in result.get("pages", [])
                              if page.get("classification") in {"career_content", "jobposting"} or
                              page.get("html_extraction_trust") == "unverified_external_source" or
                              page.get("html_extracted_job_count") or page.get("browser_render_state")],
            "boards": [{key: board.get(key) for key in
                        ("provider", "tenant", "board_url", "feed_url", "evidence_url", "evidence_kind",
                         "discovered_on", "feed_state", "feed_http_status", "job_count", "complete",
                         "personio_posting_scopes", "personio_full_board_authorized", "rendered")}
                       for board in result.get("boards", [])],
            "unverified_external_html_pages": result.get("unverified_external_html_pages", []),
            "unverified_external_ats": result.get("unverified_external_ats", []),
            "limits": result.get("limits", {}),
        }
        session.flush()
        refresh_company_rank(session, company, now, result)
        company.next_discovery_at = next_company_due(company, now)
        for feed in session.scalars(select(JobFeed).where(JobFeed.company_id == company.id)).all():
            if feed.attempt_count or feed.lease_until is not None:
                continue
            due = next_productive_feed_due(session, company, feed, now)
            old_due = feed.next_scan_at
            if old_due is not None and old_due.tzinfo is None:
                old_due = old_due.replace(tzinfo=timezone.utc)
            if due is None or old_due is None or due < old_due:
                feed.next_scan_at = due
        return total_jobs


def _record_failure(company_id: int, run_id: int, error: Exception,
                    *, campaign_item_id: int | None = None) -> None:
    now = utcnow()
    with SessionLocal.begin() as session:
        company = session.scalars(select(Company).where(
            Company.id == company_id).with_for_update()).first()
        run = _lock_current_discovery_run(session, company_id, run_id)
        if company is None or run is None:
            return
        if campaign_item_id is not None:
            attempt = _campaign_attempt(session, campaign_item_id, run_id)
            if attempt is None:
                return
            job, item = attempt
            if job.status == "cancelled":
                _discard_cancelled_campaign_attempt(company, run, item, now)
                return
        detail = str(error)[:2000]
        company.discovery_lease_until = None
        company.discovery_error = detail
        company.next_discovery_at = _retry_time(company.discovery_attempt_count)
        run.finished_at = now
        run.status = "failed"
        run.error = detail


def _defer_employer_contention(company_id: int, run_id: int, error: Exception,
                               *, campaign_item_id: int | None = None) -> None:
    now = utcnow()
    retry_at = now + timedelta(seconds=random.randint(15, 45))
    detail = str(error)[:2000]
    with SessionLocal.begin() as session:
        company = session.scalars(select(Company).where(
            Company.id == company_id).with_for_update()).first()
        run = _lock_current_discovery_run(session, company_id, run_id)
        if company is None or run is None:
            return
        campaign_job = None
        campaign_item = None
        if campaign_item_id is not None:
            attempt = _campaign_attempt(session, campaign_item_id, run_id, write=True)
            if attempt is None:
                return
            campaign_job, campaign_item = attempt
            if campaign_job.status == "cancelled":
                _discard_cancelled_campaign_attempt(company, run, campaign_item, now)
                return
            if campaign_job.status not in {"scheduled", "queued", "running"}:
                return
            campaign_item.status = "queued"
            campaign_item.discovery_run_id = None
            campaign_item.started_at = None
            campaign_item.finished_at = None
            campaign_item.jobs_found = 0
            campaign_item.error = None
            campaign_job.progress_message = "Retrying company check"
            campaign_job.progress_updated_at = now

        company.discovery_lease_until = retry_at if campaign_item is not None else None
        company.discovery_error = detail
        company.discovery_attempt_count = max(0, company.discovery_attempt_count - 1)
        company.next_discovery_at = retry_at
        run.finished_at = now
        run.status = "failed"
        run.error = detail


def _claim_location_company_search(now=None) -> tuple[int, str] | None:
    now = now or utcnow()
    with SessionLocal.begin() as session:
        statement = (select(DiscoveryJob)
                     .where(DiscoveryJob.stage == "company_homepage_discovery",
                            DiscoveryJob.kind != "recurring",
                            or_(DiscoveryJob.status == "queued",
                                ((DiscoveryJob.status == "scheduled") &
                                 or_(DiscoveryJob.scheduled_for.is_(None),
                                     DiscoveryJob.scheduled_for <= now)),
                                ((DiscoveryJob.status == "running") &
                                 or_(DiscoveryJob.location_scan_lease_until.is_(None),
                                     DiscoveryJob.location_scan_lease_until <= now))))
                     .order_by(DiscoveryJob.created_at, DiscoveryJob.id).limit(1))
        statement = statement.with_for_update(skip_locked=True)
        job = session.scalars(statement).first()
        if job is None:
            return None
        job.status = "running"
        job.started_at = job.started_at or now
        job.location_scan_attempt_count += 1
        job.progress_message = "Searching nearby map listings"
        job.progress_updated_at = now
        job.location_scan_lease_until = now + timedelta(minutes=LEASE_MINUTES)
        job.location_scan_token = uuid4().hex
        return job.id, job.location_scan_token


def _lock_location_scan_attempt(session, job_id: int, attempt_token: str, now):
    statement = select(DiscoveryJob).where(DiscoveryJob.id == job_id)
    statement = statement.with_for_update()
    job = session.scalars(statement).first()
    if (job is None or job.stage != "company_homepage_discovery" or job.status != "running" or
            not attempt_token or job.location_scan_token != attempt_token):
        return None
    lease = job.location_scan_lease_until
    if lease is None:
        return None
    if lease.tzinfo is None:
        lease = lease.replace(tzinfo=timezone.utc)
    return job if lease > now else None


def _update_location_search_progress(job_id: int, attempt_token: str,
                                     message: str, *, companies_found: int | None = None,
                                     homepages_found: int | None = None) -> bool:
    now = utcnow()
    with SessionLocal.begin() as session:
        job = _lock_location_scan_attempt(session, job_id, attempt_token, now)
        if job is None:
            return False
        job.location_scan_lease_until = now + timedelta(minutes=LEASE_MINUTES)
        job.progress_message = message[:500]
        job.progress_updated_at = now
        if companies_found is not None:
            job.companies_found = max(0, int(companies_found))
        if homepages_found is not None:
            job.homepages_found = max(0, int(homepages_found))
        return True


def _persist_location_companies(job_id: int, attempt_token: str, candidates: list[dict], *,
                                map_cursor=None, country_state=None) -> None:
    now = utcnow()
    with SessionLocal.begin() as session:
        job = _lock_location_scan_attempt(session, job_id, attempt_token, now)
        if job is None:
            return

        imported = {}
        changed_companies: set[int] = set()
        for candidate in candidates:
            source_id = str(candidate.get("source_id") or "").strip()
            name = str(candidate.get("name") or "").strip()
            if not source_id or not name:
                continue
            company = session.scalar(select(Company).where(
                Company.source == "openstreetmap", Company.source_id == source_id))
            new_company = company is None
            before = None if new_company else source_changes.tracked_values(company)
            website_url = candidate.get("website_url")
            if company is None:
                company = Company(
                    source="openstreetmap", source_id=source_id, name=name,
                    website_url=website_url, domain=candidate.get("domain") if website_url else None,
                    domain_match_method=candidate.get("domain_match_method") if website_url else None,
                    domain_evidence_url=candidate.get("domain_evidence_url") if website_url else None,
                    category=candidate.get("category"), source_url=candidate.get("source_url"),
                    latitude=candidate.get("latitude"), longitude=candidate.get("longitude"),
                    location_precision=candidate.get("location_precision"),
                    location_label=candidate.get("location_label"), career_status="not_checked",
                    next_discovery_at=now + timedelta(days=INTERVAL_DAYS) if website_url else None,
                )
                session.add(company)
            else:
                company.name = name
                company.category = candidate.get("category") or company.category
                company.source_url = candidate.get("source_url") or company.source_url
                if candidate.get("latitude") is not None:
                    company.latitude = candidate["latitude"]
                if candidate.get("longitude") is not None:
                    company.longitude = candidate["longitude"]
                company.location_precision = candidate.get("location_precision") or company.location_precision
                company.location_label = candidate.get("location_label") or company.location_label
                if not company.website_url and website_url:
                    company.website_url = website_url
                    if company.domain_match_method != "manual":
                        company.domain = candidate.get("domain")
                        company.domain_match_method = candidate.get("domain_match_method")
                        company.domain_evidence_url = candidate.get("domain_evidence_url")
            if job.search_scope == "state":
                company.state = job.state
                company.country_code = 'DE'
            elif country_state:
                company.state = country_state
                company.country_code = 'DE'
            fresh_size_evidence = False
            if candidate.get('employee_count'):
                incoming_size = candidate.get('size_evidence', {})
                fresh_size_evidence = (company.employee_count != candidate['employee_count'] or
                                       any((company.size_evidence or {}).get(key) != value
                                           for key, value in incoming_size.items()))
                company.employee_count = candidate['employee_count']
                company.size_evidence = {**(company.size_evidence or {}), **incoming_size}
            session.flush()
            if new_company or source_changes.tracked_values(company) != before:
                changed_companies.add(company.id)
            refresh_company_rank(session, company, now,
                                 fresh_employer_evidence=fresh_size_evidence)
            crawl_company = company
            is_domain_alias = False
            if map_cursor is not None and company.domain and company.website_url:
                canonical_id = canonical_company_ids(session, [company.id])[0]
                if canonical_id != company.id:
                    crawl_company = session.get(Company, canonical_id)
                    is_domain_alias = crawl_company is not None
                    if crawl_company is not None:
                        root_before = source_changes.tracked_values(crawl_company)
                        crawl_company.country_code = 'DE'
                        root_fresh_size_evidence = False
                        if (company.employee_count or 0) > (crawl_company.employee_count or 0):
                            root_fresh_size_evidence = True
                            crawl_company.employee_count = company.employee_count
                            crawl_company.size_evidence = {**(crawl_company.size_evidence or {}),
                                                           **(company.size_evidence or {})}
                        elif company.employee_count and any(
                                (crawl_company.size_evidence or {}).get(key) != value
                                for key, value in (company.size_evidence or {}).items()):
                            root_fresh_size_evidence = True
                            crawl_company.size_evidence = {**(crawl_company.size_evidence or {}),
                                                           **(company.size_evidence or {})}
                        if not crawl_company.website_url:
                            crawl_company.website_url = company.website_url
                            if crawl_company.domain_match_method != "manual":
                                crawl_company.domain = company.domain
                                crawl_company.domain_match_method = company.domain_match_method
                                crawl_company.domain_evidence_url = company.domain_evidence_url
                        if source_changes.tracked_values(crawl_company) != root_before:
                            changed_companies.add(crawl_company.id)
                        refresh_company_rank(session, crawl_company, now,
                                             fresh_employer_evidence=root_fresh_size_evidence)
                        company.crawl_priority = crawl_company.crawl_priority
                        company.crawl_interval_days = crawl_company.crawl_interval_days
                        company.crawl_reason = crawl_company.crawl_reason
                        company.crawl_paused = crawl_company.crawl_paused
                        company.next_discovery_at = crawl_company.next_discovery_at
            if map_cursor is not None and not company.website_url:
                tags = _homepage_source_tags(candidate.get('tags'))
                company.homepage_source_tags = tags or None
                if (company.homepage_resolution_next_at is None and
                        company.homepage_resolution_attempts < HOMEPAGE_RESOLUTION_MAX_ATTEMPTS):
                    company.homepage_resolution_next_at = _homepage_resolution_due(company, candidate, now)
            elif company.website_url:
                company.homepage_source_tags = None
                company.homepage_resolution_next_at = None
                company.homepage_resolution_lease_until = None
            if map_cursor is not None:
                recorded_item = session.scalar(select(DiscoveryJobCompany).where(
                    DiscoveryJobCompany.discovery_job_id == job.id, DiscoveryJobCompany.company_id == company.id))
                if is_domain_alias:
                    if recorded_item is None:
                        job.companies_found += 1
                        session.add(DiscoveryJobCompany(discovery_job_id=job.id, company_id=company.id,
                                                        status='skipped'))
                existing_item = session.scalar(select(DiscoveryJobCompany).where(
                    DiscoveryJobCompany.discovery_job_id == job.id,
                    DiscoveryJobCompany.company_id == crawl_company.id))
                if existing_item is None:
                    if not is_domain_alias:
                        job.companies_found += 1
                    if crawl_company.website_url and not crawl_company.crawl_paused:
                        if new_company or crawl_company.next_discovery_at is None:
                            crawl_company.next_discovery_at = _national_first_crawl_due(
                                job.id, crawl_company.id, now)
                        status = 'queued'
                        job.candidate_total += 1
                        job.homepages_found += 1
                    else:
                        status = 'skipped'
                    session.add(DiscoveryJobCompany(discovery_job_id=job.id,
                                                    company_id=crawl_company.id, status=status))
                elif crawl_company.website_url and not crawl_company.crawl_paused and existing_item.status == 'skipped':
                    existing_item.status = 'queued'
                    existing_item.finished_at = None
                    job.candidate_total += 1
                    job.homepages_found += 1
                    if new_company or crawl_company.next_discovery_at is None:
                        crawl_company.next_discovery_at = _national_first_crawl_due(
                            job.id, crawl_company.id, now)
                session.flush()
            imported[source_id] = bool(website_url)

        session.flush()
        source_changes.companies_changed(session, changed_companies)
        if map_cursor is not None:
            job.map_cursor = map_cursor
            job.location_scan_lease_until = None
            job.location_scan_token = None
            job.location_scan_attempt_count = 0
            job.error = None
            job.progress_updated_at = now
            if map_cursor.get('done'):
                job.stage = 'career_page_discovery'
                job.status = 'queued'
                job.scheduled_for = None
                if job.processed_count >= job.candidate_total:
                    job.stage = 'complete'
                    job.status = 'partial' if job.failed_count else 'completed'
                    job.finished_at = now
                job.progress_message = 'Germany map inventory complete; ranked company checks continue'
            else:
                job.status = 'scheduled'
                job.scheduled_for = now + timedelta(seconds=NATIONAL_MAP_INTERVAL_SECONDS)
                job.progress_message = (f"Germany: {map_cursor.get('completed_sections',0)} map sections saved; "
                                        f"state {min(16,map_cursor.get('state_index',0)+1)} of 16; ranked checks continue")
            return
        company_ids = company_ids_for_search(session, job)
        job.candidate_total = len(company_ids)
        job.processed_count = 0
        job.succeeded_count = 0
        job.failed_count = 0
        job.jobs_found = 0
        job.companies_found = len(imported)
        job.homepages_found = sum(imported.values())
        job.location_scan_lease_until = None
        job.location_scan_token = None
        job.error = None
        job.stage = "career_page_discovery"
        job.progress_message = "Company search complete; checking company websites for jobs"
        job.progress_updated_at = now
        if company_ids:
            session.add_all(DiscoveryJobCompany(discovery_job_id=job.id, company_id=company_id,
                                                status="queued") for company_id in company_ids)
            job.status = "queued"
        else:
            job.status = "completed"
            job.stage = "complete"
            job.finished_at = now
            job.progress_message = "Search complete"


def _fail_location_company_search(job_id: int, attempt_token: str,
                                  error: Exception) -> datetime | None:
    now = utcnow()
    with SessionLocal.begin() as session:
        job = _lock_location_scan_attempt(session, job_id, attempt_token, now)
        if job is None:
            return None
        detail = str(error)[:2000]
        if (is_retryable_overpass_error(error) and
                (job.search_scope == "country" or
                 job.location_scan_attempt_count < LOCATION_SCAN_MAX_ATTEMPTS)):
            retry_at = _retry_time(job.location_scan_attempt_count)
            job.status = "scheduled"
            job.scheduled_for = retry_at
            job.finished_at = None
            job.location_scan_lease_until = None
            job.location_scan_token = None
            job.error = detail
            job.progress_message = f"Temporary map service failure; retry scheduled for {retry_at.isoformat()}"
            job.progress_updated_at = now
            return retry_at
        job.status = "failed"
        job.finished_at = now
        job.location_scan_lease_until = None
        job.location_scan_token = None
        job.error = detail
        job.progress_message = "Company and website search could not be completed"
        job.progress_updated_at = now
        return None


def _register_known_career_pages(session, now, company_ids=None) -> None:
    statement = select(Company).where(
        Company.career_url.is_not(None), Company.career_url != "",
        Company.career_status.in_(_POSITIVE_CAREER_STATUSES), ~Company.feeds.any(),
    )
    if company_ids is not None:
        statement = statement.where(Company.id.in_(company_ids))
    companies = session.scalars(statement.with_for_update()).all()
    if not companies:
        return
    candidate_keys = {
        company.id: canonical_feed_key(
            provider="html_jobs", feed_url=company.career_url, board_url=company.career_url,
            company_id=company.id, company_source=company.source,
        )
        for company in companies
    }
    lookup_keys = sorted({key for key in candidate_keys.values() if key})
    existing_keys = set(session.scalars(
        select(JobFeed.canonical_feed_key).where(
            JobFeed.canonical_feed_key.in_(lookup_keys),
            JobFeed.status.notin_(tuple(RETIRED_FEED_STATUSES)),
        )
    ).all()) if lookup_keys else set()
    created_ids: list[int] = []
    for company in companies:
        c_key = candidate_keys[company.id]
        if c_key and c_key in existing_keys:
            continue
        inserted_id = session.scalar(
            dialect_insert(session)(JobFeed).values(
                company_id=company.id, provider="html_jobs",
                board_url=company.career_url, feed_url=company.career_url,
                canonical_feed_key=c_key, status="pending", job_count=0, next_scan_at=now,
            ).on_conflict_do_nothing().returning(JobFeed.id)
        )
        if inserted_id is not None:
            created_ids.append(int(inserted_id))
            if c_key:
                existing_keys.add(c_key)
    session.flush()
    if created_ids:
        source_changes.feeds_changed(session, created_ids)


KNOWN_CAREER_SLICE = 2000
KNOWN_CAREER_SWEEP_SECONDS = 60.0
_KNOWN_CAREER_CURSOR = {"id": 0, "next_at": 0.0}


def _register_known_career_pages_slice(session, now) -> None:
    if time.monotonic() < _KNOWN_CAREER_CURSOR["next_at"]:
        return
    _KNOWN_CAREER_CURSOR["next_at"] = time.monotonic() + KNOWN_CAREER_SWEEP_SECONDS
    start = _KNOWN_CAREER_CURSOR["id"]
    ids = list(session.scalars(select(Company.id).where(Company.id > start)
                               .order_by(Company.id).limit(KNOWN_CAREER_SLICE)))
    _KNOWN_CAREER_CURSOR["id"] = ids[-1] if len(ids) == KNOWN_CAREER_SLICE else 0
    if ids:
        _register_known_career_pages(session, now, ids)


def _enqueue_known_sources(session, job, now) -> None:
    company_ids = company_ids_for_search(session, job)
    _register_known_career_pages(session, now, company_ids)
    feeds = session.scalars(select(JobFeed).where(JobFeed.company_id.in_(company_ids))).all()
    scheduled = 0
    for feed in feeds:
        if feed.attempt_count or feed.lease_until is not None:
            continue
        due = feed.next_scan_at
        if due is not None and due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due is None or due > now:
            feed.next_scan_at = now
        scheduled += 1
    queue_arbeitsagentur_scope(session, job, job.scheduled_for or now)
    job.status = "completed"
    job.stage = "complete"
    job.started_at = job.started_at or now
    job.finished_at = now
    job.progress_message = f"Scheduled {scheduled} known feeds and career pages for refresh"
    job.progress_updated_at = now


def _refresh_queued_recurring_jobs(now=None) -> None:
    now = now or utcnow()
    with SessionLocal.begin() as session:
        jobs = session.scalars(select(DiscoveryJob).where(
            DiscoveryJob.kind == "recurring", DiscoveryJob.status.in_(("queued", "scheduled", "running")),
            or_(DiscoveryJob.scheduled_for.is_(None), DiscoveryJob.scheduled_for <= now),
        ).with_for_update()).all()
        for job in jobs:
            leases = [job.location_scan_lease_until]
            leases.extend(item.company.discovery_lease_until for item in job.companies
                          if item.status == "running")
            if job.status == "running" and any(
                    lease is not None and
                    (lease if lease.tzinfo else lease.replace(tzinfo=timezone.utc)) > now
                    for lease in leases):
                continue
            _enqueue_known_sources(session, job, now)
            job.location_scan_lease_until = None
            job.location_scan_token = None
            for item in job.companies:
                if item.status in {"queued", "running"}:
                    item.status = "cancelled"
                    item.finished_at = now
                    run = item.discovery_run
                    if run is not None and run.status == "running":
                        run.status = "cancelled"
                        run.finished_at = now
                        item.company.discovery_lease_until = None
        if jobs:
            _register_known_career_pages(session, now)
        else:
            _register_known_career_pages_slice(session, now)


def schedule_due_locations(now=None) -> int:
    now = now or utcnow()
    created = 0
    with SessionLocal.begin() as session:
        statement = (select(ConfiguredLocation)
                     .where(ConfiguredLocation.enabled.is_(True),
                            ConfiguredLocation.next_run_at.is_not(None),
                            ConfiguredLocation.next_run_at <= now)
                     .order_by(ConfiguredLocation.next_run_at, ConfiguredLocation.id)
                     .limit(25))
        statement = statement.with_for_update(skip_locked=True)
        statement = statement.where(ConfiguredLocation.search_scope != 'country')
        locations = session.scalars(statement).all()
        for location in locations:
            active = session.scalar(select(DiscoveryJob.id).where(
                DiscoveryJob.configured_location_id == location.id,
                DiscoveryJob.status.in_(("scheduled", "queued", "running")),
            ).limit(1))
            if active is None and location.search_scope != "country":
                job = create_discovery_job(
                    session, label=location.label, search_scope=location.search_scope, city=location.city, state=location.state,
                    postcode=location.postcode, latitude=location.latitude, longitude=location.longitude,
                    radius_km=location.radius_km, configured_location_id=location.id,
                    kind="recurring", scheduled_for=now, now=now, stage="feed_refresh",
                )
                _enqueue_known_sources(session, job, now)
                created += 1
            if location.search_scope != 'country':
                advance_location_schedule(location, now)
    return created


_ACTIVE_JOB_STATUSES = ("scheduled", "queued", "running")
_CAMPAIGN_STAGE = or_(DiscoveryJob.stage == "career_page_discovery",
                      (DiscoveryJob.search_scope == "country") &
                      (DiscoveryJob.stage == "company_homepage_discovery"))
PAUSED_SWEEP_BATCH = 500
PAUSED_SWEEP_SECONDS = 30.0
_PAUSED_SWEEP = {"cursor": 0, "next_at": 0.0}
_PAUSED_SWEEP_LOCK = threading.Lock()


def _campaign_item_finished(job: DiscoveryJob, now) -> None:
    job.processed_count += 1
    job.progress_updated_at = now
    if (job.processed_count >= job.candidate_total and
            not (job.search_scope == "country" and job.stage == "company_homepage_discovery")):
        job.finished_at = now
        if job.failed_count == job.candidate_total and job.candidate_total:
            job.status = "failed"
        elif job.failed_count:
            job.status = "partial"
        else:
            job.status = "completed"
        job.stage = "complete"
        job.progress_message = "Search complete" if not job.failed_count else "Search finished with some issues"


def _recover_stale_campaign_items(session, now) -> None:
    stale_before = now - timedelta(minutes=LEASE_MINUTES)
    statement = (select(DiscoveryJobCompany)
                 .join(Company, Company.id == DiscoveryJobCompany.company_id)
                 .join(DiscoveryJob, DiscoveryJob.id == DiscoveryJobCompany.discovery_job_id)
                 .where(DiscoveryJobCompany.status == "running", _CAMPAIGN_STAGE,
                        DiscoveryJob.kind != "recurring",
                        DiscoveryJob.status.in_(_ACTIVE_JOB_STATUSES),
                        DiscoveryJobCompany.started_at < stale_before,
                        or_(Company.discovery_lease_until.is_(None),
                            Company.discovery_lease_until <= now))
                 .order_by(DiscoveryJobCompany.started_at, DiscoveryJobCompany.id)
                 .limit(100)
                 .with_for_update(skip_locked=True, of=(DiscoveryJobCompany, Company)))
    for item in session.scalars(statement).all():
        job = session.scalar(select(DiscoveryJob).where(
            DiscoveryJob.id == item.discovery_job_id).with_for_update()
            .execution_options(populate_existing=True))
        if job is None or job.status not in _ACTIVE_JOB_STATUSES:
            continue
        run = session.get(DiscoveryRun, item.discovery_run_id) if item.discovery_run_id else None
        if run is not None and run.status not in {"running", "cancelled"}:
            failed = run.status == "failed"
            item.status = "failed" if failed else "completed"
            item.finished_at = run.finished_at or now
            item.jobs_found = 0 if failed else max(0, int(run.jobs_found or 0))
            item.error = run.error if failed else None
            if failed:
                job.failed_count += 1
                job.error = run.error
            else:
                job.succeeded_count += 1
                job.jobs_found += item.jobs_found
            _campaign_item_finished(job, now)
            continue
        item.status = "queued"
        item.started_at = None
        if run is not None and run.status == "running":
            run.status = "failed"
            run.error = "Worker lease expired; campaign task was requeued."
            run.finished_at = now
        item.discovery_run_id = None
        company = session.get(Company, item.company_id)
        if company is not None and company.discovery_lease_until is not None:
            company.discovery_lease_until = None


def _skip_paused_country_items(session, now) -> None:
    with _PAUSED_SWEEP_LOCK:
        if time.monotonic() < _PAUSED_SWEEP["next_at"]:
            return
        _PAUSED_SWEEP["next_at"] = time.monotonic() + PAUSED_SWEEP_SECONDS
        cursor = _PAUSED_SWEEP["cursor"]
    window = (select(DiscoveryJobCompany.id)
              .join(DiscoveryJob, DiscoveryJob.id == DiscoveryJobCompany.discovery_job_id)
              .where(DiscoveryJobCompany.status == "queued", DiscoveryJobCompany.id > cursor,
                     DiscoveryJob.search_scope == "country",
                     DiscoveryJob.stage.in_(("company_homepage_discovery", "career_page_discovery")),
                     DiscoveryJob.status.in_(_ACTIVE_JOB_STATUSES))
              .order_by(DiscoveryJobCompany.id).limit(PAUSED_SWEEP_BATCH))
    window_ids = list(session.scalars(window))
    with _PAUSED_SWEEP_LOCK:
        _PAUSED_SWEEP["cursor"] = window_ids[-1] if len(window_ids) == PAUSED_SWEEP_BATCH else 0
    if not window_ids:
        return
    statement = (select(DiscoveryJobCompany)
                 .join(Company, Company.id == DiscoveryJobCompany.company_id)
                 .where(DiscoveryJobCompany.id.in_(window_ids),
                        DiscoveryJobCompany.status == "queued",
                        Company.crawl_paused.is_(True))
                 .order_by(DiscoveryJobCompany.id)
                 .with_for_update(skip_locked=True, of=(DiscoveryJobCompany, Company)))
    for item in session.scalars(statement).all():
        job = session.scalar(select(DiscoveryJob).where(
            DiscoveryJob.id == item.discovery_job_id).with_for_update())
        if job is None or job.status not in _ACTIVE_JOB_STATUSES:
            continue
        item.status = "skipped"
        item.finished_at = now
        job.progress_message = "Skipping companies parked by the relevance ranking"
        _campaign_item_finished(job, now)


def _canonicalize_country_item(session, item: DiscoveryJobCompany, root_id: int, now) -> None:
    job = session.scalar(select(DiscoveryJob).where(
        DiscoveryJob.id == item.discovery_job_id).with_for_update())
    duplicate = session.scalar(select(DiscoveryJobCompany).where(
        DiscoveryJobCompany.discovery_job_id == item.discovery_job_id,
        DiscoveryJobCompany.company_id == root_id))
    if duplicate is None:
        item.company_id = root_id
        session.flush()
        return
    item.status = "skipped"
    item.finished_at = now
    item.error = "A company with this website is already checked in this search."
    if job is not None:
        _campaign_item_finished(job, now)


def _start_campaign_attempt(session, item: DiscoveryJobCompany, company: Company,
                            now) -> tuple[int, int, int, int] | None:
    job = session.scalar(select(DiscoveryJob).where(
        DiscoveryJob.id == item.discovery_job_id).with_for_update())
    if job is None:
        item.status = "failed"
        item.error = "Discovery job company or company record was deleted."
        item.finished_at = now
        return None
    if ((job.stage != "career_page_discovery" and
         not (job.search_scope == "country" and job.stage == "company_homepage_discovery")) or
            job.status not in _ACTIVE_JOB_STATUSES):
        return None
    company.discovery_lease_until = now + timedelta(minutes=LEASE_MINUTES)
    company.discovery_attempt_count += 1
    run = DiscoveryRun(company_id=company.id, started_at=now, status="running")
    session.add(run)
    session.flush()
    item.status = "running"
    item.started_at = now
    item.discovery_run_id = run.id
    if job.search_scope != "country" or job.stage != "company_homepage_discovery":
        job.status = "running"
    job.started_at = job.started_at or now
    job.progress_message = f"Checking {company.name}'s website for jobs"[:500]
    job.progress_updated_at = now
    return company.id, run.id, item.id, job.id


def _claim_campaign_companies(limit: int, now=None) -> list[tuple[int, int, int, int]]:
    now = now or utcnow()
    claims: list[tuple[int, int, int, int]] = []
    if limit <= 0:
        return claims
    with SessionLocal.begin() as session:
        _recover_stale_campaign_items(session, now)
        _skip_paused_country_items(session, now)
        session.flush()
        claimed_companies: set[int] = set()

        local = (select(DiscoveryJobCompany, Company)
                 .join(DiscoveryJob, DiscoveryJob.id == DiscoveryJobCompany.discovery_job_id)
                 .join(Company, Company.id == DiscoveryJobCompany.company_id)
                 .where(DiscoveryJobCompany.status == "queued",
                        DiscoveryJob.search_scope != "country",
                        DiscoveryJob.stage == "career_page_discovery",
                        DiscoveryJob.kind != "recurring",
                        DiscoveryJob.status.in_(_ACTIVE_JOB_STATUSES),
                        or_(DiscoveryJob.scheduled_for.is_(None), DiscoveryJob.scheduled_for <= now),
                        or_(Company.discovery_lease_until.is_(None), Company.discovery_lease_until < now))
                 .order_by(DiscoveryJob.scheduled_for.asc().nullsfirst(),
                           Company.crawl_priority.desc(),
                           Company.next_discovery_at.asc().nullsfirst(), DiscoveryJob.id.asc(),
                           DiscoveryJobCompany.id.asc())
                 .limit(limit)
                 .with_for_update(skip_locked=True, of=(DiscoveryJobCompany, Company)))
        for item, company in session.execute(local).all():
            if len(claims) >= limit or company.id in claimed_companies:
                continue
            claim = _start_campaign_attempt(session, item, company, now)
            if claim is not None:
                claims.append(claim)
                claimed_companies.add(company.id)

        if len(claims) < limit:
            rows = session.execute(text(_COUNTRY_CAMPAIGN_SQL), {
                "now": now, "window": CLAIM_WINDOW, "limit": (limit - len(claims)) * 2}).all()
            _claim_country_rows(session, rows, limit, claims, claimed_companies, now)
        if len(claims) < limit:
            _claim_from_country_queue(session, limit, claims, claimed_companies, now)
    return claims


def _claim_country_rows(session, rows, limit: int, claims: list, claimed_companies: set[int], now) -> None:
    if not rows:
        return
    items = {item.id: item for item in session.scalars(select(DiscoveryJobCompany).where(
        DiscoveryJobCompany.id.in_([row[0] for row in rows])))}
    roots = canonical_company_map(session, [row[1] for row in rows])
    for item_id, company_id in rows:
        item = items.get(item_id)
        if item is None or item.status != "queued":
            continue
        root_id = roots.get(company_id, company_id)
        if root_id != company_id:
            _canonicalize_country_item(session, item, root_id, now)
            continue
        if len(claims) >= limit or company_id in claimed_companies:
            continue
        company = session.get(Company, company_id)
        if not _claimable(company, now):
            continue
        claim = _start_campaign_attempt(session, item, company, now)
        if claim is not None:
            claims.append(claim)
            claimed_companies.add(company_id)


def _claim_from_country_queue(session, limit: int, claims: list, claimed_companies: set[int], now) -> None:
    jobs = session.scalars(select(DiscoveryJob.id).where(
        DiscoveryJob.search_scope == "country", DiscoveryJob.kind != "recurring",
        DiscoveryJob.status.in_(_ACTIVE_JOB_STATUSES),
        DiscoveryJob.stage.in_(("company_homepage_discovery", "career_page_discovery")),
    ).order_by(DiscoveryJob.id)).all()
    for job_id in jobs:
        if len(claims) >= limit:
            return
        with _COUNTRY_QUEUE_LOCK:
            after = _COUNTRY_QUEUE_CURSOR.get(job_id, 0)
        window = list(session.scalars(text(_COUNTRY_QUEUE_WINDOW_SQL), {
            "job": job_id, "after": after, "window": CLAIM_WINDOW}))
        if not window and after:
            window = list(session.scalars(text(_COUNTRY_QUEUE_WINDOW_SQL), {
                "job": job_id, "after": 0, "window": CLAIM_WINDOW}))
        rows = session.execute(text(_COUNTRY_QUEUE_CLAIM_SQL), {
            "ids": window, "now": now, "limit": (limit - len(claims)) * 2}).all() if window else []
        _claim_country_rows(session, rows, limit, claims, claimed_companies, now)
        with _COUNTRY_QUEUE_LOCK:
            if len(window) < CLAIM_WINDOW:
                _COUNTRY_QUEUE_CURSOR[job_id] = 0
            elif len(claims) < limit:
                _COUNTRY_QUEUE_CURSOR[job_id] = window[-1]


def _claim_campaign_company(now=None) -> tuple[int, int, int, int] | None:
    claims = _claim_campaign_companies(1, now=now)
    return claims[0] if claims else None


def _complete_due_empty_jobs(now=None) -> int:
    now = now or utcnow()
    with SessionLocal.begin() as session:
        jobs = session.scalars(select(DiscoveryJob).where(
            DiscoveryJob.status == "scheduled", DiscoveryJob.candidate_total == 0,
            DiscoveryJob.stage == "career_page_discovery",
            DiscoveryJob.scheduled_for.is_not(None), DiscoveryJob.scheduled_for <= now,
        )).all()
        for job in jobs:
            job.status = "completed"
            job.started_at = job.started_at or now
            job.finished_at = now
            job.progress_message = "Search complete"
            job.progress_updated_at = now
        return len(jobs)


def _finish_campaign_company(item_id: int, run_id: int, jobs_found: int = 0,
                             error: Exception | None = None) -> None:
    now = utcnow()
    with SessionLocal.begin() as session:
        company_id = session.scalar(select(DiscoveryJobCompany.company_id).where(
            DiscoveryJobCompany.id == item_id))
        if company_id is None:
            return
        company = session.scalar(select(Company).where(
            Company.id == company_id).with_for_update())
        item = session.scalar(select(DiscoveryJobCompany).where(
            DiscoveryJobCompany.id == item_id).with_for_update())
        if item is None or item.status != "running" or item.discovery_run_id != run_id:
            return
        job = session.scalar(select(DiscoveryJob).where(
            DiscoveryJob.id == item.discovery_job_id).with_for_update())
        if job is not None and job.status == "cancelled":
            run = (_lock_current_discovery_run(session, company_id, run_id)
                   if company is not None else None)
            if company is not None and run is not None:
                _discard_cancelled_campaign_attempt(company, run, item, now)
            else:
                item.status = "cancelled"
                item.finished_at = now
            return
        if job is None or job.status not in {"scheduled", "queued", "running"}:
            return
        item.finished_at = now
        item.jobs_found = max(0, int(jobs_found))
        item.error = str(error)[:2000] if error else None
        item.status = "failed" if error else "completed"
        if error:
            job.failed_count += 1
            job.error = str(error)[:2000]
        else:
            job.succeeded_count += 1
            job.jobs_found += item.jobs_found
        _campaign_item_finished(job, now)
        if job.stage != "complete":
            job.progress_message = f"Checked {job.processed_count} of {job.candidate_total} company websites"


def _prepare_cycle() -> tuple[int, str] | None:
    try:
        schedule_due_locations()
        _refresh_queued_recurring_jobs()
        _complete_due_empty_jobs()
    except Exception:
        LOG.exception("could not materialize scheduled location discovery jobs")
    return _claim_location_company_search()


def _process_location_company_search(location_attempt: tuple[int, str]) -> None:
    location_job_id, attempt_token = location_attempt
    try:
        with SessionLocal() as session:
            job = session.get(DiscoveryJob, location_job_id)
            if job is None:
                return
            scope = (job.latitude, job.longitude, job.radius_km * 1000)
            state = job.state if job.search_scope == "state" else None
            country = job.search_scope == "country"
            cursor = job.map_cursor if country else None

        def report_progress(message: str, **counts) -> bool:
            return _update_location_search_progress(location_job_id, attempt_token, message, **counts)

        if country:
            report_progress(f"Germany: {cursor.get('completed_sections',0)} map sections saved; "
                            f"state {min(16,cursor.get('state_index',0)+1)} of 16; ranked checks continue")
            updated, candidates, country_state = advance_map_cursor(cursor, report_progress)
            _persist_location_companies(location_job_id, attempt_token, candidates,
                                        map_cursor=updated, country_state=country_state)
            return
        options = {"state": state} if state else {}
        candidates = fetch_location_companies(*scope, progress_callback=report_progress, **options)
        _persist_location_companies(location_job_id, attempt_token, candidates)
        LOG.info("location company search id=%s companies=%s homepages=%s",
                 location_job_id, len(candidates),
                 sum(bool(row.get("website_url")) for row in candidates))
    except LocationSearchCancelled:
        LOG.info('Stopped cancelled or superseded location search id=%s', location_job_id)
    except Exception as error:
        retry_at = _fail_location_company_search(location_job_id, attempt_token, error)
        if retry_at is not None:
            LOG.warning("location company and homepage search failed id=%s; retry scheduled at %s: %s",
                        location_job_id, retry_at.isoformat(), error)
        else:
            LOG.exception("location company and homepage search failed id=%s", location_job_id)


def _process_claimed_company(claim: tuple[int, int, int | None, int | None]) -> bool:
    company_id, run_id, item_id, _job_id = claim
    if item_id is not None and not _campaign_attempt_is_live(item_id, run_id):
        _finish_campaign_company(item_id, run_id)
        return True

    with SessionLocal() as session:
        company = session.get(Company, company_id)
        job = session.get(DiscoveryJob, _job_id) if _job_id is not None else None
        preferred_locations = ([value for value in (job.city, job.label) if value]
                               if job is not None else [])
        seed = ({"name": company.name, "website": company.website_url,
                 "category": company.category, "latitude": company.latitude,
                 "longitude": company.longitude, "source_id": company.source_id,
                 "preferred_locations": preferred_locations}
                if company is not None and company.website_url else None)
    if seed is None:
        error = ValueError("Company no longer has a website URL")

        def record_missing_website() -> None:
            _record_failure(company_id, run_id, error, campaign_item_id=item_id)
            if item_id is not None:
                _finish_campaign_company(item_id, run_id, error=error)

        record_missing_website()
        return True
    try:
        capture_dir = CAPTURE_DIR / f"company-{company_id}"
        client = Client(capture_dir, persist_captures=False, timeout=TIMEOUT_SECONDS, delay=REQUEST_DELAY_SECONDS,
                        max_requests=MAX_REQUESTS, user_agent=USER_AGENT, origin_pacer=_ORIGIN_PACER)
        with LeaseHeartbeat(lambda: _renew_discovery_lease(company_id, run_id),
                            LEASE_HEARTBEAT_SECONDS, name=f"discovery-{company_id}"):
            result = discover(seed, client, max_pages=MAX_PAGES, max_depth=MAX_DEPTH)

        saved: dict[str, int | None] = {}

        def persist_result() -> int | None:
            if "jobs" not in saved:
                saved["jobs"] = _persist_discovery(company_id, run_id, result, campaign_item_id=item_id)
            if item_id is not None:
                _finish_campaign_company(item_id, run_id, jobs_found=saved["jobs"] or 0)
            return saved["jobs"]

        jobs = retry_transient(persist_result, action=f"saving discovery for company {company_id}",
                               attempts=4, retry_on=(ProfileIndexChanged,))
        LOG.info("company discovery id=%s name=%r status=%s pages=%s jobs=%s",
                 company_id, seed["name"], result.get("status"), len(result.get("pages", [])), jobs)
    except Exception as error:
        if is_transient_database_error(error):
            raise
        if isinstance(error, (EmployerUpsertDeferred, ProfileIndexChanged)):
            def defer_retry() -> None:
                _defer_employer_contention(
                    company_id, run_id, error, campaign_item_id=item_id)

            defer_retry()
            LOG.warning("company discovery deferred id=%s name=%r: %s",
                        company_id, seed["name"], error)
        else:
            LOG.exception("company discovery failed id=%s name=%r", company_id, seed["name"])

            def record_failure() -> None:
                _record_failure(company_id, run_id, error, campaign_item_id=item_id)
                if item_id is not None:
                    _finish_campaign_company(item_id, run_id, error=error)

            record_failure()
    return True


def process_once(*, location_jobs_only: bool = False) -> bool:
    location_attempt = _prepare_cycle()
    if location_attempt is not None:
        _process_location_company_search(location_attempt)
        return True
    campaign = _claim_campaign_company()
    if campaign is not None:
        return _process_claimed_company(campaign)
    if location_jobs_only:
        homepage = _claim_due_homepage_resolution()
        return _process_homepage_resolution(homepage) if homepage is not None else False
    claimed = _claim_due_company()
    if claimed is not None:
        return _process_claimed_company((*claimed, None, None))
    homepage = _claim_due_homepage_resolution()
    return _process_homepage_resolution(homepage) if homepage is not None else False


def process_batch(*, location_jobs_only: bool = False,
                  max_workers: int = MAX_CRAWL_WORKERS) -> bool:
    location_attempt = _prepare_cycle()
    if location_attempt is not None:
        _process_location_company_search(location_attempt)
        return True

    worker_count = min(MAX_CRAWL_WORKER_LIMIT, max(1, int(max_workers)))
    reserved = min(HOMEPAGE_RESOLUTION_SLOTS, worker_count - 1)
    claims: list = []
    homepage_claims: list = []
    claim_error: BaseException | None = None

    def claim(operation, limit: int) -> list:
        nonlocal claim_error
        if limit <= 0 or claim_error is not None or STOP.is_set():
            return []
        try:
            return operation(limit)
        except (DBAPIError, DatabasePoolTimeout) as error:
            if not is_transient_database_error(error):
                raise
            LOG.warning('Discovery claim failed; finishing already claimed work', exc_info=True)
            claim_error = error
            return []

    def claim_career(limit: int) -> None:
        claims.extend(claim(_claim_campaign_companies, limit - len(claims)))
        if not location_jobs_only:
            claims.extend((*due, None, None) for due in claim(_claim_due_companies, limit - len(claims)))

    claim_career(worker_count - reserved)
    homepage_budget = reserved if reserved else (1 if len(claims) < worker_count else 0)
    for _ in range(homepage_budget):
        homepage_claim = claim(lambda _limit: [_claim_due_homepage_resolution()], 1)
        if not homepage_claim or homepage_claim[0] is None:
            break
        homepage_claims.append(homepage_claim[0])
    if len(claims) + len(homepage_claims) < worker_count:
        claim_career(worker_count - len(homepage_claims))

    tasks = ([(_process_claimed_company, item) for item in claims] +
             [(_process_homepage_resolution, item) for item in homepage_claims])
    if len(tasks) == 1:
        function, item = tasks[0]
        function(item)
    elif tasks:
        with ThreadPoolExecutor(max_workers=len(tasks), thread_name_prefix="career-discovery") as pool:
            futures = [pool.submit(function, item) for function, item in tasks]
            for future in futures:
                future.result()
    if claim_error is not None and not tasks:
        raise claim_error
    return bool(tasks)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one due company and exit")
    parser.add_argument("--location-jobs-only", action="store_true",
                        help="Skip the site-wide company rescan backlog")
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.once:
        process_once(location_jobs_only=args.location_jobs_only)
        return
    LOG.info("career discovery worker started; interval=%s days pages=%s depth=%s workers=%s location_jobs_only=%s",
             INTERVAL_DAYS, MAX_PAGES, MAX_DEPTH, MAX_CRAWL_WORKERS, args.location_jobs_only)
    install_stop_handlers(STOP, name="career discovery worker")
    run_forever(STOP, location_jobs_only=args.location_jobs_only)


def run_forever(stop: threading.Event | None = None, *, location_jobs_only: bool = False) -> None:
    stop = stop or STOP
    backoff = Backoff(POLL_SECONDS, idle_max=IDLE_POLL_MAX_SECONDS)
    while not stop.is_set():
        try:
            worked = process_batch(location_jobs_only=location_jobs_only)
        except (DBAPIError, DatabasePoolTimeout) as error:
            if not is_transient_database_error(error):
                raise
            delay = backoff.failure()
            log_worker_failure(LOG, f'Discovery database cycle failed; retrying in {delay:.0f}s', error)
            stop.wait(delay)
            continue
        if worked:
            backoff.reset()
            stop.wait(CRAWL_BATCH_DELAY_SECONDS)
        else:
            stop.wait(backoff.idle())
    LOG.info("career discovery worker stopped")


if __name__ == "__main__":
    main()
