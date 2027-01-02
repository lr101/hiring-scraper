from __future__ import annotations

import hashlib
import logging
import json
import os
import random
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import threading
from threading import Lock
from urllib.parse import urlsplit

from sqlalchemy import and_, case, func, select, or_, update
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabasePoolTimeout
from sqlalchemy.orm import lazyload, selectinload, undefer

from hiring_scraper.app.enrichment import refresh_enrichment, preserve_verified_detail, enrich_sparse_feed
from hiring_scraper.app.database import (
    SessionLocal, is_transient_database_error, log_worker_failure, retry_transient,
)
from hiring_scraper.app.crawl_ranking import refresh_company_rank, next_company_due, next_productive_feed_due
from hiring_scraper.app.models import (Company, ConfiguredLocation, Job, JobApplication, JobFeed, JobFilter, JobLocation,
                                      ScanRun, UserProfile, reserve_job_source_rows, utcnow)
from hiring_scraper.app.applications import (
    close_job_applications, record_missing_scan, reopen_job_applications,
)
from hiring_scraper.app.board_scope import resolve_german_city_centroid
from hiring_scraper.app.job_search import (
    ProfileIndexChanged, job_search_signature, refresh_application_matches_for_jobs, replace_job_locations,
)
from hiring_scraper.app.feed_schedules import (
    is_synthetic_germany_scope, next_scope_due, scope_due_at,
)
from hiring_scraper.geography import haversine_m
from hiring_scraper.job_directions import direction_search_terms
from hiring_scraper.app.employers import EmployerUpsertDeferred, upsert_job_employer
from hiring_scraper.app.default_job_feeds import DEFAULT_FEED_PROVIDERS, ensure_default_job_feeds
from hiring_scraper.ats import (
    PAGINATED_HTML_PROVIDERS, expected_partial_feed, fetch_feed, html_listing_page_limit, lever_page_limit, onlyfy_page_limit,
    parse_feed, smartrecruiters_page_limit, workday_page_limit,
)
from hiring_scraper.app.html_feed_rules import feed_company_address, with_company_address
from hiring_scraper.arbeitnow import PAGE_LIMIT as ARBEITNOW_PAGE_LIMIT
from hiring_scraper import germantechjobs, onlyfy, workday
from hiring_scraper.browser import BROWSER_CLIENT_REQUEST_BUDGET
from hiring_scraper.feed_pages import (
    HTML_PAGE_PROVIDERS, HTML_PROVIDER_FAMILY, PAGINATED_KEY, canonical_page_url, page_keys, page_owns_job, stamp_source_page,
)
from hiring_scraper.http import Client, pacing_origin
from hiring_scraper.crawl_policy import ORIGIN_PACER
from hiring_scraper.app.worker_lifecycle import Backoff, LeaseHeartbeat, install_stop_handlers


LOG = logging.getLogger("hiring_scraper.worker")
POLL_SECONDS = max(3, int(os.getenv("SCAN_POLL_SECONDS", "3")))
IDLE_POLL_MAX_SECONDS = max(POLL_SECONDS, int(os.getenv("SCAN_IDLE_POLL_MAX_SECONDS", "30")))
NEW_HTML_FEED_PRIORITY_SECONDS = 300
DETAILS_PER_SCAN = 15
LOCATIONS_PER_SCAN = 100
NEW_BOARD_POSTINGS_PER_SCAN = 500
DETAIL_READERS = {"workday": workday, "onlyfy": onlyfy}
GONE_CHECKS_PER_SCAN = 10
OVERDUE_FEED_PRIORITY_SECONDS = 900
REQUEST_DELAY_SECONDS = max(1.0, float(os.getenv("CRAWL_DELAY_SECONDS", "1")))
LEASE_MINUTES = max(2, int(os.getenv("FEED_SCAN_LEASE_MINUTES", "5")))
CAPTURE_DIR = Path(os.getenv("SCAN_CAPTURE_DIR", "/tmp/hiring-scraper-feed-captures"))
USER_AGENT = os.getenv("HIRING_USER_AGENT", "HiringScraper/0.2 (public job-feed refresh)")
_ORIGIN_LOCK = Lock()
_LAST_ORIGIN_REQUEST: dict[str, float] = {}
PROFILE_INDEX_RETRIES = 3
GONE_FEED_CONSECUTIVE_SCANS = max(2, int(os.getenv("GONE_FEED_CONSECUTIVE_SCANS", "6")))
GONE_FEED_MIN_SPAN_HOURS = max(0.0, float(os.getenv("GONE_FEED_MIN_SPAN_HOURS", "72")))
GONE_HTTP_STATUSES = frozenset({404, 410})
LEASE_HEARTBEAT_SECONDS = max(10.0, LEASE_MINUTES * 60 / 3)
STOP = threading.Event()


def _renew_feed_lease(feed_id: int, run_id: int, source_revision: int) -> bool:
    now = utcnow()
    with SessionLocal.begin() as session:
        running = select(ScanRun.id).where(
            ScanRun.id == run_id, ScanRun.feed_id == feed_id, ScanRun.status == "running")
        result = session.execute(update(JobFeed).where(
            JobFeed.id == feed_id, JobFeed.source_revision == source_revision,
            JobFeed.lease_until.is_not(None), running.exists(),
        ).values(lease_until=now + timedelta(minutes=LEASE_MINUTES))
            .execution_options(synchronize_session=False))
        return bool(result.rowcount)


def _claim_due_feed() -> tuple[int, int, int, dict | None] | None:
    now = utcnow()
    recently_queued_html = and_(
        JobFeed.provider.in_({"html_jobs", "browser_html"}),
        JobFeed.last_checked_at.is_(None),
        JobFeed.next_scan_at >= now - timedelta(seconds=NEW_HTML_FEED_PRIORITY_SECONDS),
    )
    overdue_feed = JobFeed.next_scan_at <= now - timedelta(seconds=OVERDUE_FEED_PRIORITY_SECONDS)
    overdue_inventory = and_(overdue_feed, or_(
        JobFeed.provider == "arbeitsagentur",
        and_(Company.source == "default_job_feed", JobFeed.provider.in_(DEFAULT_FEED_PROVIDERS)),
    ))
    with SessionLocal.begin() as session:
        statement = (select(JobFeed).join(Company)
                     .where(Company.crawl_paused.is_(False), JobFeed.enabled.is_(True),
                            JobFeed.next_scan_at.is_not(None), JobFeed.next_scan_at <= now,
                            or_(JobFeed.lease_until.is_(None), JobFeed.lease_until < now))
                     .order_by(case((overdue_inventory, 0), (overdue_feed, 1), else_=2),
                               case((recently_queued_html, 0), else_=1),
                               JobFeed.next_scan_at,
                               case((Company.source == "default_job_feed", 0), else_=1),
                               Company.crawl_priority.desc(), JobFeed.id).limit(1))
        statement = statement.with_for_update(skip_locked=True, of=JobFeed)
        feed = session.scalars(statement).first()
        if feed is None:
            return None
        for expired in session.scalars(select(ScanRun).where(
                ScanRun.feed_id == feed.id, ScanRun.status == 'running')):
            _requeue_search_scope(feed, expired, now)
            expired.status = 'failed'
            expired.finished_at = now
            expired.error = 'Scan lease expired; a newer attempt owns this feed.'
        search_scope = None
        if feed.provider == "arbeitsagentur":
            pending = list(feed.pending_search_scopes) if isinstance(feed.pending_search_scopes, list) else []
            pending = [item for item in pending if isinstance(item, dict)]
            due_indexes = [index for index, item in enumerate(pending)
                           if scope_due_at(item, now) <= now]
            if due_indexes:
                selected_index = min(due_indexes, key=lambda index: scope_due_at(pending[index], now))
                search_scope = pending.pop(selected_index)
            else:
                feed.pending_search_scopes = pending
                feed.next_scan_at = next_scope_due(pending, now)
                return None
            feed.pending_search_scopes = pending
        feed.lease_until = now + timedelta(minutes=LEASE_MINUTES)
        feed.last_attempt_at = now
        feed.attempt_count += 1
        scan = ScanRun(feed_id=feed.id, started_at=now, status="running", search_scope=search_scope)
        session.add(scan)
        session.flush()
        return feed.id, scan.id, feed.source_revision, search_scope


def _pace_origin(url: str) -> None:
    origin = "://".join(pacing_origin(url))
    with _ORIGIN_LOCK:
        now = time.monotonic()
        slot = max(now, _LAST_ORIGIN_REQUEST.get(origin, float("-inf")) + REQUEST_DELAY_SECONDS)
        _LAST_ORIGIN_REQUEST[origin] = slot
    wait = slot - now
    if wait > 0:
        time.sleep(wait)


def _retry_after(value: str | None, now: datetime) -> datetime | None:
    if not value:
        return None
    try:
        delay_seconds = max(0, int(value.strip()))
        return now + timedelta(seconds=min(delay_seconds, 86_400))
    except ValueError:
        try:
            moment = parsedate_to_datetime(value)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return max(now, moment.astimezone(timezone.utc))
        except (TypeError, ValueError, OverflowError):
            return None


def _backoff(attempt: int, *, incomplete: bool = False) -> datetime:
    now = utcnow()
    if incomplete:
        return now + timedelta(hours=1, minutes=random.randint(0, 15))
    minutes = min(24 * 60, 5 * (2 ** min(max(attempt - 1, 0), 8)))
    return now + timedelta(minutes=minutes, seconds=random.randint(0, 59))


def _request(feed: JobFeed, search_scope: dict | None = None,
             *, run_id: int | None = None) -> tuple[dict, bytes]:
    if feed.provider == "arbeitsagentur":
        return _request_arbeitsagentur(feed, search_scope, run_id=run_id)
    paginated_html = feed.provider in PAGINATED_HTML_PROVIDERS
    max_requests = (BROWSER_CLIENT_REQUEST_BUDGET if feed.provider == "browser_html" else
                    max(10, lever_page_limit()) if feed.provider == "lever" else
                    max(8, smartrecruiters_page_limit()) if feed.provider == "smartrecruiters" else
                    workday_page_limit() + 1 + DETAILS_PER_SCAN + GONE_CHECKS_PER_SCAN
                    if feed.provider == "workday" else
                    2 * (onlyfy_page_limit() + DETAILS_PER_SCAN) if feed.provider == "onlyfy" else
                    2 + ARBEITNOW_PAGE_LIMIT if feed.provider == "arbeitnow" else
                    8 + 2 * LOCATIONS_PER_SCAN if feed.provider == "germantechjobs" else
                    8 + 2 * (html_listing_page_limit() + GONE_CHECKS_PER_SCAN) if paginated_html else 8)
    client = Client(CAPTURE_DIR, persist_captures=False, timeout=20, delay=REQUEST_DELAY_SECONDS, origin_pacer=ORIGIN_PACER,
                    max_requests=max_requests, user_agent=USER_AGENT)
    headers = {}
    conditional = (feed.provider not in {"lever", "smartrecruiters"}
                   and not (paginated_html and getattr(feed, "status", None) == "windowed")
                   and not ((feed.etag or feed.last_modified) and _has_unconfirmed_missing_jobs(feed.id)))
    if feed.etag and conditional:
        headers["If-None-Match"] = feed.etag
    if feed.last_modified and conditional:
        headers["If-Modified-Since"] = feed.last_modified
    metadata, body = fetch_feed(client, feed.provider, feed.feed_url, feed.board_url or feed.feed_url,
                                conditional_headers=headers, pace=_pace_origin)
    if feed.provider in DETAIL_READERS and metadata.get("parsed_feed"):
        _add_posting_details(client, feed, metadata["parsed_feed"])
    if feed.provider == "germantechjobs" and metadata.get("state") == "ok":
        try:
            parsed = parse_feed(feed.provider, body, feed.feed_url)
        except (ValueError, TypeError) as error:
            return {**metadata, "schema_error": str(error)}, body
        finished = _limit_new_postings(feed, parsed)
        finished = _add_posting_locations(client, feed, parsed["jobs"]) and finished
        metadata = {**metadata, "parsed_feed": parsed}
        if not finished:
            metadata.update(etag=None, last_modified=None)
    if feed.provider == "arbeitnow" and metadata.get("parsed_feed"):
        _limit_new_postings(feed, metadata["parsed_feed"])
    if paginated_html and (parsed := metadata.get("parsed_feed")) and (parsed["complete"] or parsed.get("windowed")):
        _find_gone_html_jobs(client, feed, parsed)
    if (feed.provider == "rss" and feed.company.source == "default_job_feed" and
            metadata.get("state") == "ok" and metadata.get("status") != 304):
        try:
            parsed = parse_feed("rss", body, metadata.get("final_url") or feed.feed_url)
        except (ValueError, TypeError):
            return metadata, body
        _enrich_default_rss_jobs(client, feed, parsed.get("jobs", []))
        metadata = {**metadata, "parsed_feed": parsed}
    return metadata, body


def _has_unconfirmed_missing_jobs(feed_id: int) -> bool:
    """A 304 reply cannot say whether the jobs another read missed are listed, so these feeds need a full read."""
    with SessionLocal() as session:
        return session.scalar(select(Job.id).where(
            Job.feed_id == feed_id, Job.is_active.is_(True), Job.missing_complete_scans > 0).limit(1)) is not None


def _confirmation_order(row, now: datetime) -> tuple:
    """Jobs already reported gone first, then an hourly rotation so live unlisted jobs cannot block the rest."""
    turn = f"{now:%Y-%m-%dT%H}:{row.external_id}"
    return -row.missing_complete_scans, hashlib.sha256(turn.encode()).digest()


def _source_refused(metadata: dict) -> bool:
    return (metadata.get("status") in {401, 403, 429, 503}
            or metadata.get("state") in {"bot_challenge", "origin_backoff", "request_budget_exhausted"})


def _find_gone_html_jobs(client: Client, feed: JobFeed, parsed: dict) -> None:
    """Ask the posting pages themselves about unlisted jobs of a paginated listing."""
    listed = {str(job["id"]) for job in parsed["jobs"]}
    with SessionLocal() as session:
        rows = session.execute(select(Job.external_id, Job.url, Job.missing_complete_scans).where(
            Job.feed_id == feed.id, Job.is_active.is_(True),
            Job.raw_metadata[PAGINATED_KEY].as_boolean().is_(True),
        )).all()
    own = page_keys(feed.feed_url, feed.board_url)
    now = utcnow()
    missing = sorted((row for row in rows
                      if row.external_id not in listed and canonical_page_url(row.url) not in own),
                     key=lambda row: _confirmation_order(row, now))
    gone = parsed["gone_ids"] = []
    for row in missing[:GONE_CHECKS_PER_SCAN]:
        _pace_origin(row.url)
        metadata, _ = client.get(row.url)
        if _source_refused(metadata):
            return
        if metadata.get("status") in GONE_HTTP_STATUSES:
            gone.append(row.external_id)


def _add_posting_details(client: Client, feed: JobFeed, parsed: dict) -> None:
    """Read a few postings that lack a description and confirm a few missing ones with the board itself."""
    from hiring_scraper.app.job_ingestion import _normalized_fields
    from hiring_scraper.app.scrape_filter import drop_new_posting

    reader = DETAIL_READERS[feed.provider]
    board = reader.board_from_feed(feed.feed_url)
    if board is None:
        return
    with SessionLocal() as session:
        stored = {row.external_id: row for row in session.execute(select(
            Job.external_id, Job.title, Job.url, Job.is_active, Job.missing_complete_scans,
            func.length(func.coalesce(Job.description, "")).label("described"),
        ).where(Job.feed_id == feed.id))}

    def fetch(job_url: str):
        detail_url = board.detail_url(job_url)
        if detail_url is None:
            return None, {}, b""
        _pace_origin(detail_url)
        return detail_url, *reader.fetch_detail(client, detail_url)

    def needs_detail(job: dict) -> bool:
        old = stored.get(job["id"])
        if old is not None and old.described and old.title == job["title"] and old.url == job["url"]:
            return False
        return not drop_new_posting(_normalized_fields(job), _location_rows(job, []))

    now = utcnow()
    day = now.date().isoformat()
    sparse = sorted((job for job in parsed["jobs"] if needs_detail(job)),
                    key=lambda job: hashlib.sha256(f"{day}:{job['id']}".encode()).digest())
    for job in sparse[:DETAILS_PER_SCAN]:
        detail_url, metadata, body = fetch(job["url"])
        if _source_refused(metadata):
            return
        if metadata.get("state") == "ok" and (detail := reader.parse_detail(body)):
            reader.add_detail(job, detail, detail_url)

    if feed.provider != "workday" or parsed["complete"] or not parsed["windowed"]:
        return
    listed = {job["id"] for job in parsed["jobs"]}
    missing = sorted((row for row in stored.values() if row.is_active and row.external_id not in listed),
                     key=lambda row: _confirmation_order(row, now))
    gone = parsed["gone_ids"] = []
    for row in missing[:GONE_CHECKS_PER_SCAN]:
        _, metadata, body = fetch(row.url)
        if _source_refused(metadata):
            return
        if workday.is_posting_gone(metadata, body):
            gone.append(row.external_id)


def _limit_new_postings(feed: JobFeed, parsed: dict) -> bool:
    """Leave all but the newest unknown postings to later scans, and say whether none were left."""
    with SessionLocal() as session:
        known = set(session.scalars(select(Job.external_id).where(
            Job.feed_id == feed.id, Job.external_id.in_([job["id"] for job in parsed["jobs"]]))))
    new = [job["id"] for job in parsed["jobs"] if job["id"] not in known]
    later = set(new[NEW_BOARD_POSTINGS_PER_SCAN:])
    parsed["jobs"] = [job for job in parsed["jobs"] if job["id"] not in later]
    return not later


def _add_posting_locations(client: Client, feed: JobFeed, jobs: list[dict]) -> bool:
    """Keep what is known about unchanged postings, then read a few missing workplaces.

    Returns whether every workplace has been read, so the caller can ask for the same feed again.
    """
    with SessionLocal() as session:
        stored = {row.external_id: row for row in session.execute(select(
            Job.external_id, Job.title, Job.url, Job.date_posted, Job.location_text,
            Job.raw_metadata["location_source"].as_string().label("location_source"),
            JobFilter.job_id.is_not(None).label("filtered"),
        ).outerjoin(JobFilter, JobFilter.job_id == Job.id).where(
            Job.feed_id == feed.id, Job.external_id.in_([job["id"] for job in jobs])))}
    missing = []
    for job in jobs:
        old = stored.get(job["id"])
        if old is not None and (old.title, old.url) == (job["title"], job["url"]):
            if old.date_posted:
                job["date_posted"] = old.date_posted
            if old.location_source == germantechjobs.PAGE_LOCATION:
                germantechjobs.set_location(job, old.location_text, germantechjobs.PAGE_LOCATION)
        if "location_source" not in job["raw_metadata"]:
            missing.append(job)
    day = utcnow().date().isoformat()

    def read_order(job: dict) -> tuple:
        old = stored.get(job["id"])
        return (bool(old and old.filtered),
                hashlib.sha256(f"{day}:{job['id']}".encode()).digest())

    missing.sort(key=read_order)
    for job in missing[:LOCATIONS_PER_SCAN]:
        _pace_origin(job["url"])
        metadata, body = client.get(job["url"])
        if _source_refused(metadata):
            return False
        if metadata.get("state") == "ok" or metadata.get("status") in GONE_HTTP_STATUSES:
            germantechjobs.set_location(job, germantechjobs.parse_city(body), germantechjobs.PAGE_LOCATION)
    return all("location_source" in job["raw_metadata"] for job in missing)


def _heartbeat_adapter_feed(feed: JobFeed, run_id: int | None) -> None:
    now = utcnow()
    with SessionLocal.begin() as session:
        session.execute(update(JobFeed).where(JobFeed.id == feed.id).values(
            source_revision=JobFeed.source_revision).execution_options(synchronize_session=False))
        current = session.get(JobFeed, feed.id, populate_existing=True)
        if (current is None or not current.enabled or current.source_revision != feed.source_revision
                or run_id is None or _current_feed_run(session, feed.id, run_id) is None):
            raise RuntimeError("The job-feed scan lease was lost while the adapter was running.")
        current.lease_until = now + timedelta(minutes=LEASE_MINUTES)


def _regional_attempts(feed_id, refs):
    saved = {}
    raw = Job.raw_metadata
    try:
        with SessionLocal() as session:
            for start in range(0, len(refs), 400):
                rows = session.execute(select(
                    Job.external_id, raw['detail_attempt_at'].as_string(),
                    raw['detail_revision'].as_string(), raw['detail_state'].as_string(),
                ).where(Job.feed_id == feed_id, Job.external_id.in_(refs[start:start + 400])))
                for ref, checked, revision, state in rows:
                    saved[ref] = (checked, revision, state == 'ok' and revision is not None)
    except (DBAPIError, DatabasePoolTimeout) as error:
        log_worker_failure(LOG, "Could not read past BA detail attempts, using search order", error)
    return saved


def _find_gone_regional_jobs(feed: JobFeed, listed: list[str], out: Path, progress) -> list[str]:
    """Ask the source about tracked jobs its searches no longer return. A search alone never proves a job is gone."""
    from hiring_scraper.regional import gone_references

    if not listed:
        return []
    now = utcnow()
    try:
        with SessionLocal() as session:
            rows = session.execute(select(Job.external_id, Job.missing_complete_scans).where(
                Job.feed_id == feed.id, Job.is_active.is_(True),
                Job.id.in_(select(JobApplication.job_id).where(
                    JobApplication.status.not_in(("closed", "rejected", "not_interested")))),
            )).all()
    except (DBAPIError, DatabasePoolTimeout) as error:
        log_worker_failure(LOG, "Could not read tracked BA jobs, skipping the gone check", error)
        return []
    seen = set(listed)
    missing = sorted((row for row in rows if row.external_id not in seen),
                     key=lambda row: _confirmation_order(row, now))
    return gone_references([row.external_id for row in missing[:GONE_CHECKS_PER_SCAN]], control=listed[0],
                           out=out, delay=REQUEST_DELAY_SECONDS, progress=progress)


def _request_arbeitsagentur(feed: JobFeed, search_scope: dict | None = None,
                           *, run_id: int | None = None) -> tuple[dict, bytes]:
    from hiring_scraper.regional import acquire

    source_config = feed.source_config if isinstance(feed.source_config, dict) else {}
    scope = search_scope if isinstance(search_scope, dict) else {}
    scope_type = scope.get("search_scope")
    city = None
    radius_km = None
    if scope_type == "radius":
        city = str(scope.get("city") or scope.get("label") or "").strip() or None
        radius_km = float(scope.get("radius_km", 35)) if city else None
    elif scope_type == "state":
        city = str(scope.get("state") or scope.get("label") or "").strip() or None
    with tempfile.TemporaryDirectory(prefix="hiring-ba-feed-") as directory:
        capture_dir = Path(directory) / "capture"
        manifest = acquire(
            capture_dir,
            city=city,
            radius_km=radius_km,
            terms=_arbeitsagentur_terms(source_config),
            max_pages=2,
            page_size=100,
            max_details=50,
            load_attempts=lambda refs: _regional_attempts(feed.id, refs),
            max_requests=120,
            delay=REQUEST_DELAY_SECONDS,
            progress=lambda: _heartbeat_adapter_feed(feed, run_id),
        )
        snapshot_bytes = (capture_dir / "snapshot.json").read_bytes()
        snapshot = json.loads(snapshot_bytes)
        raw_jobs = snapshot.get("jobs", []) if isinstance(snapshot, dict) else []
        gone_ids = [] if manifest.get("stop_reason") or manifest.get("state") in {"throttled", "bot_challenge"} else (
            _find_gone_regional_jobs(
                feed, [str(row["external_id"]) for row in raw_jobs if isinstance(row, dict) and row.get("external_id")],
                Path(directory) / "gone", lambda: _heartbeat_adapter_feed(feed, run_id)))
    jobs = []
    for row in raw_jobs:
        if not isinstance(row, dict):
            continue
        raw = row.get("raw_metadata")
        raw = dict(raw) if isinstance(raw, dict) else {}
        raw.update({
            "country_code": "DE",
            "hiring_organization": {"name": row.get("company_name")},
            "adapter_scan": {
                "state": manifest.get("state"),
                "search_scope": scope_type or "country",
                "location": city,
                "radius_km": radius_km,
            },
        })
        jobs.append({
            "id": row.get("external_id"), "title": row.get("title"), "url": row.get("url"),
            "description": row.get("description"), "location": row.get("location_text"),
            "locations": row.get("locations", []), "is_remote": row.get("is_remote", False),
            "work_arrangement": row.get("work_arrangement"),
            "employment_type": row.get("employment_type"), "date_posted": row.get("date_posted"),
            "salary": row.get("salary"), "company_name": row.get("company_name"),
            "raw_metadata": raw,
        })
    if manifest.get("stop_reason") == "bot_challenge" or manifest.get("state") == "bot_challenge":
        return ({"state": "bot_challenge", "status": None,
                 "error": "The source returned a bot or CAPTCHA challenge."}, snapshot_bytes)
    capture_state = manifest.get("state")
    if capture_state == "throttled":
        if not jobs:
            retry_after = manifest.get("retry_after_seconds")
            return ({"state": "http_error", "status": 429,
                     "retry_after": str(int(max(1, float(retry_after)))) if retry_after is not None else None,
                     "error": "The source rate-limited this search."}, snapshot_bytes)
        capture_state = "partial"
    complete_capture = capture_state == "complete_selected_search"
    windowed_capture = complete_capture or (capture_state == "partial" and bool(jobs))
    return ({"state": "ok", "status": 200,
             "parsed_feed": {"jobs": jobs, "complete": False, "windowed": windowed_capture, "gone_ids": gone_ids},
             "pagination": {"complete": complete_capture, "state": capture_state,
                            "search_scope": scope_type or "country"}}, snapshot_bytes)


def _profile_role_lists() -> list:
    with SessionLocal() as session:
        preferences = session.scalars(select(UserProfile.preferences).order_by(UserProfile.id)).all()
    desired, secondary = [], []
    for item in preferences:
        if not isinstance(item, dict):
            continue
        desired.append(item.get("desired_roles"))
        secondary.append(item.get("secondary_roles"))
        localized = item.get("localized_content")
        for content in (localized.values() if isinstance(localized, dict) else ()):
            if isinstance(content, dict):
                desired.append(content.get("desired_roles"))
                secondary.append(content.get("secondary_roles"))
    return desired + secondary


def _profile_directions() -> list:
    with SessionLocal() as session:
        preferences = session.scalars(select(UserProfile.preferences).order_by(UserProfile.id)).all()
    return [row for item in preferences if isinstance(item, dict) for row in item.get("job_directions") or []]


def _arbeitsagentur_terms(source_config: dict) -> tuple[str, ...]:
    from hiring_scraper.regional import DEFAULT_TERMS, profile_search_terms

    if source_config.get("uses_default_terms") is True:
        return DEFAULT_TERMS
    configured = source_config.get("terms")
    if configured:
        return tuple(configured)
    try:
        role_lists = _profile_role_lists()
        directions = _profile_directions()
    except (DBAPIError, DatabasePoolTimeout):
        LOG.warning("Could not read profile roles for BA search terms; using defaults", exc_info=True)
        return DEFAULT_TERMS
    terms = profile_search_terms(role_lists, default=DEFAULT_TERMS)
    return (*terms, *direction_search_terms(directions, known=terms))


def _matches_location_filter(job_data: dict, location_filter: dict) -> bool:
    if not location_filter:
        return True
    raw = job_data.get("raw_metadata") if isinstance(job_data.get("raw_metadata"), dict) else {}
    if job_data.get("is_remote") or job_data.get("work_arrangement") == "remote":
        remote_codes = raw.get("remote_country_codes")
        return not isinstance(remote_codes, list) or not remote_codes or any(
            str(code).casefold() == "de" for code in remote_codes)
    center_lat = location_filter.get("latitude")
    center_lon = location_filter.get("longitude")
    try:
        center_lat, center_lon = float(center_lat), float(center_lon)
        radius_km = float(location_filter.get("radius_km", 35))
    except (TypeError, ValueError):
        return False
    city = str(location_filter.get("city") or location_filter.get("query") or "").strip().casefold()
    source_locations = job_data.get("locations")
    if not isinstance(source_locations, list) or not source_locations:
        label = job_data.get("location")
        source_locations = [{"label": label}] if isinstance(label, str) and label.strip() else []
    for location in source_locations:
        if isinstance(location, str):
            location = {"label": location}
        if not isinstance(location, dict):
            continue
        country = str(location.get("country_code") or "").casefold()
        if country and country not in {"de", "deu", "germany", "deutschland"}:
            continue
        latitude, longitude = location.get("latitude"), location.get("longitude")
        if latitude is not None and longitude is not None:
            try:
                if haversine_m(center_lat, center_lon, float(latitude), float(longitude)) <= radius_km * 1000:
                    return True
            except (TypeError, ValueError):
                continue
        elif city and str(location.get("label") or "").split(",", 1)[0].strip().casefold() == city:
            return True
    return False


def _title_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _previous_jobs(feed_id: int, external_ids: list[str]) -> dict[str, Job]:
    wanted = sorted({value for value in external_ids if value})
    if not wanted:
        return {}
    with SessionLocal() as session:
        rows = session.scalars(select(Job).options(selectinload(Job.locations)).where(
            Job.feed_id == feed_id, Job.external_id.in_(wanted))).all()
        return {job.external_id: job for job in rows}


def _enrich_default_rss_jobs(client: Client, feed: JobFeed, jobs: list[dict]) -> None:
    from hiring_scraper.app.employers import hiring_organization
    from hiring_scraper.app.board_scope import canonical_vacancy_url
    from hiring_scraper.html_jobs import extract_html_jobs

    previous = _previous_jobs(feed.id, [str(data.get("id") or "") for data in jobs])
    crawled = 0
    for data in jobs:
        raw = data.get("raw_metadata")
        raw = raw if isinstance(raw, dict) else {}
        if (feed.company.category != "job_board_source" and
                not hiring_organization(data).get("name")):
            raw["hiring_organization"] = {
                "name": feed.company.name,
                **({"url": feed.company.website_url} if feed.company.website_url else {}),
            }
            data["raw_metadata"] = raw
        old = previous.get(str(data.get("id") or ""))
        old_raw = old.raw_metadata if old and isinstance(old.raw_metadata, dict) else {}
        old_crawl = old_raw.get("employer_detail_crawl")
        if old and old.title == data.get("title") and old.url == data.get("url"):
            old_organization = old_raw.get("hiring_organization")
            new_organization = raw.get("hiring_organization")
            if isinstance(old_organization, dict):
                raw["hiring_organization"] = {
                    **old_organization,
                    **(new_organization if isinstance(new_organization, dict) else {}),
                }
            if isinstance(old_crawl, dict):
                raw["employer_detail_crawl"] = old_crawl
                for key, value in (("description", old.description), ("location", old.location_text),
                                   ("locations", [{"label": item.label, "latitude": item.latitude,
                                                   "longitude": item.longitude, "precision": item.precision,
                                                   "country_code": item.country_code}
                                                  for item in old.locations])):
                    if data.get(key) in (None, "", [], {}) and value not in (None, "", [], {}):
                        data[key] = value
                data["raw_metadata"] = raw
                continue
        if crawled >= 5 or (hiring_organization(data).get("name") and
                            hiring_organization(data).get("url")):
            continue
        job_url = data.get("url")
        if not isinstance(job_url, str):
            continue
        try:
            response, page_body = client.get(job_url)
        except (OSError, ValueError, TypeError):
            continue
        crawled += 1
        raw = data.setdefault("raw_metadata", {})
        if response.get("state") == "bot_challenge":
            raw["employer_detail_crawl"] = {
                "state": "bot_challenge", "reason": "bot_challenge",
            }
            continue
        if response.get("state") != "ok" or response.get("status") != 200:
            continue
        content_type = str(response.get("content_type") or "").casefold()
        if content_type and not any(kind in content_type for kind in ("html", "xhtml")):
            continue
        final_url = response.get("final_url") or job_url
        try:
            extracted = extract_html_jobs(page_body, final_url).get("jobs", [])
        except (ValueError, TypeError):
            continue
        requested_key = canonical_vacancy_url(final_url) or canonical_vacancy_url(job_url)
        matching = [row for row in extracted
                    if requested_key and
                    _title_key(str(row.get("title") or "")) == _title_key(str(data.get("title") or ""))
                    and canonical_vacancy_url(str(row.get("url") or "")) == requested_key]
        if len(matching) != 1:
            continue
        detail = matching[0]
        detail_raw = detail.get("raw_metadata")
        if isinstance(detail_raw, dict):
            raw.update({key: value for key, value in detail_raw.items()
                        if key not in {"source", "source_feed_url", "source_item_id"}})
        raw["employer_detail_crawl"] = {
            "state": "parsed", "url": final_url,
            **({"capture": response["capture"]} if response.get("capture") else {}),
        }
        for key in ("description", "location", "locations", "employment_type", "date_posted",
                    "work_arrangement", "is_remote", "salary"):
            if data.get(key) in (None, "", [], {}) and detail.get(key) not in (None, "", [], {}):
                data[key] = detail[key]


def _location_rows(job_data: dict, existing: list[JobLocation]) -> list[dict]:
    source_locations = job_data.get("locations")
    if not source_locations:
        label = (job_data.get("location") or "").strip()
        source_locations = [{"label": label}] if label else []
    old_by_label = {item.label.casefold(): item for item in existing}
    rows = []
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
        rows.append({"label": label, "latitude": latitude, "longitude": longitude,
                     "precision": precision, "country_code": country})
    return rows


def _recorded_posting_feed(feed: JobFeed) -> bool:
    """Whether the last read showed a single posting page (an expected partial read).

    A posting page's scan, like other expected partial reads, records ``incomplete``
    without an error, so an unchanged (304) reply keeps the normal cadence.
    """
    return (feed.provider in HTML_PAGE_PROVIDERS and feed.status == "incomplete"
            and feed.last_error is None)


def _set_failure(feed: JobFeed, run: ScanRun, status: str, metadata: dict, error: str) -> None:
    now = utcnow()
    feed.status = status if feed.enabled else "paused"
    feed.last_error = error[:2000]
    retry_at = _retry_after(metadata.get("retry_after"), now)
    if retry_at is None:
        retry_at = (now + timedelta(hours=24) if status in {"blocked", "bot_challenge"}
                    else _backoff(feed.attempt_count))
    feed.next_scan_at = retry_at if feed.enabled else None
    feed.lease_until = None
    run.finished_at = now
    run.status = status
    run.http_status = metadata.get("status")
    run.error = error[:2000]


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _feed_is_gone(session, feed: JobFeed, run: ScanRun, status: int | None, now: datetime) -> bool:
    if status not in GONE_HTTP_STATUSES:
        return False
    previous = session.execute(
        select(ScanRun.http_status, ScanRun.started_at)
        .where(ScanRun.feed_id == feed.id, ScanRun.id != run.id,
               ScanRun.status != "running", ScanRun.http_status.is_not(None))
        .order_by(ScanRun.id.desc())
        .limit(GONE_FEED_CONSECUTIVE_SCANS - 1)
    ).all()
    if len(previous) < GONE_FEED_CONSECUTIVE_SCANS - 1:
        return False
    if any(row.http_status not in GONE_HTTP_STATUSES for row in previous):
        return False
    starts = [_aware_utc(row.started_at) for row in previous if row.started_at is not None]
    if not starts:
        return GONE_FEED_MIN_SPAN_HOURS <= 0
    return now - min(starts) >= timedelta(hours=GONE_FEED_MIN_SPAN_HOURS)


def _pause_gone_feed(feed: JobFeed, run: ScanRun, status: int | None, now: datetime) -> None:
    detail = (f"Feed answered HTTP {status} on {GONE_FEED_CONSECUTIVE_SCANS} consecutive scans; "
              "paused as permanently gone. Rediscovery or a manual resume re-enables it.")
    feed.enabled = False
    feed.status = "gone"
    feed.last_error = detail
    feed.next_scan_at = None
    feed.lease_until = None
    feed.pending_search_scopes = []
    run.finished_at = now
    run.status = "gone"
    run.http_status = status
    run.error = detail
    LOG.warning("Paused gone feed id=%s url=%s after %s consecutive HTTP %s responses",
                feed.id, feed.feed_url, GONE_FEED_CONSECUTIVE_SCANS, status)


def _close_jobs_on_gone_page(session, feed: JobFeed, now: datetime) -> None:
    """Close the vacancy whose own page is the gone feed. Jobs a gone listing linked to may still exist."""
    page = page_keys(feed.feed_url, feed.board_url)
    job_ids = [row.id for row in session.execute(select(Job.id, Job.url).where(
        Job.feed_id == feed.id, Job.is_active.is_(True)))
        if canonical_page_url(row.url) in page]
    if not job_ids:
        return
    reserve_job_source_rows(session, job_ids)
    for job in session.scalars(select(Job).where(Job.id.in_(job_ids), Job.is_active.is_(True))):
        job.is_active = False
        job.closed_at = now
    session.flush()
    refresh_application_matches_for_jobs(
        session, job_ids, before_publish=lambda publish: close_job_applications(publish, job_ids, now))


def _schedule_career_revisit(company: Company, now: datetime) -> None:
    due = next_company_due(company, now)
    previous = company.next_discovery_at
    if previous is not None and previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    if due is None or previous is None or due < previous:
        company.next_discovery_at = due


def _next_scan_after_success(session, feed: JobFeed, due: datetime, now: datetime,
                             completed_scope: dict | None = None) -> datetime | None:
    pending = list(feed.pending_search_scopes) if isinstance(feed.pending_search_scopes, list) else []
    if feed.provider == "arbeitsagentur":
        pending_country = any(isinstance(item, dict) and item.get("search_scope") == "country"
                              for item in pending)
        pending_regional = any(isinstance(item, dict) and item.get("search_scope") != "country"
                               for item in pending)
        has_regional_schedule = session.scalar(select(ConfiguredLocation.id).where(
            ConfiguredLocation.enabled.is_(True),
            ConfiguredLocation.search_scope != "country").limit(1)) is not None
        fallback_without_regional_schedule = (
            isinstance(completed_scope, dict) and is_synthetic_germany_scope(completed_scope) and
            not pending_regional and not has_regional_schedule)
        explicit_country_scope = (
            isinstance(completed_scope, dict) and completed_scope.get("search_scope") == "country" and
            not is_synthetic_germany_scope(completed_scope))
        if (feed.enabled and not pending_country and
                (explicit_country_scope or fallback_without_regional_schedule)):
            repeat_scope = {**completed_scope, "discovery_job_id": None,
                            "scheduled_for": due.isoformat()}
            pending.append(repeat_scope)
            feed.pending_search_scopes = pending
        return next_scope_due(pending, now) if feed.enabled else None
    if feed.enabled and any(isinstance(item, dict) for item in pending):
        return now
    return due if feed.enabled else None


def _requeue_search_scope(feed: JobFeed, run: ScanRun,
                          retry_at: datetime | None = None) -> None:
    if (feed.provider != "arbeitsagentur" or feed.status == "source_replaced" or
            not isinstance(run.search_scope, dict)):
        return
    pending = list(feed.pending_search_scopes) if isinstance(feed.pending_search_scopes, list) else []
    retry_scope = dict(run.search_scope)
    if retry_at is not None:
        retry_scope["scheduled_for"] = retry_at.isoformat()
    job_id = retry_scope.get("discovery_job_id")
    for index, item in enumerate(pending):
        same_scope = (isinstance(item, dict) and (
            item.get("discovery_job_id") == job_id if job_id is not None else item == run.search_scope
        ))
        if not same_scope:
            continue
        if retry_at is not None and scope_due_at(item, utcnow()) <= retry_at:
            pending[index] = {**item, "scheduled_for": retry_at.isoformat()}
            feed.pending_search_scopes = pending
        return
    feed.pending_search_scopes = [retry_scope, *pending]


def _lock_feed_result(session, feed_id: int) -> JobFeed | None:
    company_id = session.scalar(select(JobFeed.company_id).where(JobFeed.id == feed_id))
    if company_id is None:
        return None
    session.scalar(select(Company.id).where(Company.id == company_id).with_for_update())
    session.execute(update(JobFeed).where(JobFeed.id == feed_id).values(
        source_revision=JobFeed.source_revision).execution_options(synchronize_session=False))
    return session.get(JobFeed, feed_id, populate_existing=True)


def _current_feed_run(session, feed_id: int, run_id: int) -> ScanRun | None:
    run = session.scalar(select(ScanRun).where(
        ScanRun.id == run_id, ScanRun.feed_id == feed_id).with_for_update())
    if run is None or run.status != 'running':
        return None
    latest_id = session.scalar(select(ScanRun.id).where(
        ScanRun.feed_id == feed_id).order_by(ScanRun.id.desc()).limit(1))
    return run if latest_id == run_id else None


def _persist_result(feed_id: int, run_id: int, metadata: dict, body: bytes,
                    source_revision: int | None = None) -> bool | None:
    now = utcnow()
    with SessionLocal.begin() as session:
        feed = _lock_feed_result(session, feed_id)
        run = _current_feed_run(session, feed_id, run_id)
        if feed is None or run is None:
            return
        if source_revision is not None and feed.source_revision != source_revision:
            newer_run = session.scalar(select(ScanRun.id).where(
                ScanRun.feed_id == feed.id, ScanRun.id != run.id,
                ScanRun.status == "running").limit(1))
            if newer_run is None:
                feed.lease_until = None
            run.finished_at = now
            run.status = "stale_source"
            run.http_status = metadata.get("status")
            run.error = "Feed source changed during this scan; the old response was discarded."
            return
        state = metadata.get("state")
        status = metadata.get("status")
        feed.lease_until = None
        if metadata.get("etag"):
            feed.etag = metadata["etag"]
        if metadata.get("last_modified"):
            feed.last_modified = metadata["last_modified"]

        if state == "not_modified" or status == 304:
            feed.last_checked_at = now
            feed.attempt_count = 0
            if feed.status != "incomplete":
                feed.last_error = None
            refresh_company_rank(session, feed.company, now,
                                 {'complete': True, 'status': 'complete_empty'}
                                 if feed.status == 'complete_empty' else None)
            expected_partial = (expected_partial_feed(feed.provider, feed.board_url or feed.feed_url)
                                or _recorded_posting_feed(feed))
            due = (_backoff(1, incomplete=True) if feed.status == "incomplete" and not expected_partial else
                   next_productive_feed_due(session, feed.company, feed, now))
            feed.next_scan_at = _next_scan_after_success(session, feed, due, now, run.search_scope)
            _schedule_career_revisit(feed.company, now)
            if not feed.enabled:
                feed.status = "paused"
            run.finished_at = now
            run.status = "not_modified"
            run.http_status = 304
            run.item_count = feed.job_count or 0
            return feed.enabled

        if state != "ok":
            if state == "bot_challenge":
                failure_status = "bot_challenge"
            elif status in {401, 403}:
                failure_status = "blocked"
            elif status == 429:
                failure_status = "throttled"
            elif state in {"unsupported_api", "browser_unavailable"}:
                failure_status = "unsupported"
            else:
                failure_status = "failed"
            detail = metadata.get("error") or state or f"HTTP {status}"
            if feed.provider != "arbeitsagentur" and _feed_is_gone(session, feed, run, status, now):
                _pause_gone_feed(feed, run, status, now)
                _close_jobs_on_gone_page(session, feed, now)
                return
            _requeue_search_scope(feed, run, _retry_after(metadata.get("retry_after"), now)
                                  or _backoff(1, incomplete=True))
            _set_failure(feed, run, failure_status, metadata, detail)
            return

        try:
            if metadata.get("schema_error"):
                raise ValueError(metadata["schema_error"])
            parsed = metadata.get("parsed_feed")
            if parsed is None:
                board_url = feed.board_url or feed.feed_url
                parts = urlsplit(board_url)
                scope = re.fullmatch(r'/job/(\d+)/?', parts.path) if feed.provider == 'personio' else None
                if scope:
                    authorized = {scope[1]}
                    for external_id, raw_metadata in session.execute(select(
                            Job.external_id, Job.raw_metadata).where(Job.feed_id == feed.id)).all():
                        marker = (raw_metadata or {}).get('personio_posting_scope')
                        if isinstance(marker, str) and marker == external_id and re.fullmatch(r'\d+', marker):
                            authorized.add(marker)
                    parsed = parse_feed('personio', body, f'{parts.scheme}://{parts.netloc}')
                    parsed = {'jobs':[job for job in parsed['jobs'] if job['id'] in authorized], 'complete':False,
                              'expected_partial': True}
                    for job in parsed['jobs']:
                        job.setdefault('raw_metadata', {})['personio_posting_scope'] = job['id']
                else:
                    parse_url = (metadata.get("final_url") or feed.feed_url
                                 if feed.provider == "rss" else board_url)
                    parsed = parse_feed(feed.provider, body, parse_url)
        except (ValueError, TypeError) as error:
            _set_failure(feed, run, "schema_error", metadata, str(error))
            return

        from hiring_scraper.postings import merge_duplicate_postings
        incoming = merge_duplicate_postings(parsed.get("jobs", []))
        if feed.provider == 'telekom':
            from hiring_scraper.discovery import _employer_matches
            seed = {'name':feed.company.name, 'website':feed.company.website_url}
            incoming = [data for data in incoming if _employer_matches(seed, data)]
        complete = bool(parsed.get("complete"))
        windowed = bool(parsed.get("windowed"))
        location_filter = (feed.source_config or {}).get("location_filter")
        if feed.provider != "arbeitsagentur" and isinstance(location_filter, dict):
            incoming = [data for data in incoming if _matches_location_filter(data, location_filter)]
            complete = False
            windowed = True
        successful = complete or windowed
        expected_partial = not successful and feed.provider != "arbeitsagentur" and bool(
            parsed.get("expected_partial") or
            expected_partial_feed(feed.provider, feed.board_url or feed.feed_url))
        if not successful and not expected_partial:
            _requeue_search_scope(feed, run, _backoff(1, incomplete=True))
        current = {job.external_id: job for job in session.scalars(
            select(Job).where(Job.feed_id == feed.id).options(
                selectinload(Job.locations), lazyload(Job.vacancy_group), undefer(Job.source_content_hash),
            )).all()}
        from hiring_scraper.html_jobs import adopt_legacy_external_ids
        moved = adopt_legacy_external_ids(current, incoming)
        adopted_ids = {new_id for _, new_id in moved}
        from hiring_scraper.app.job_ingestion import apply_feed_job, prepare_feed_job
        from hiring_scraper.app import scrape_filter

        seen = set()
        touched_jobs: set[Job] = set()
        closed_jobs: set[Job] = set()
        reopened_closed_at: dict[Job, datetime | None] = {}
        html_family = feed.provider in HTML_PROVIDER_FAMILY
        page_url = metadata.get("final_url") or feed.feed_url
        scan_keys = page_keys(feed.feed_url, page_url)

        gone_ids = frozenset(parsed.get("gone_ids") or ())

        def counts_missing(job: Job) -> bool:
            if not complete or (job.raw_metadata or {}).get(PAGINATED_KEY) is True:
                return job.external_id in gone_ids
            return not html_family or page_owns_job(job.raw_metadata, scan_keys)

        company_address = feed_company_address(session, feed, incoming)
        plans = []
        for data in incoming:
            if (feed.provider == "rss" and not data.get("locations")
                    and feed.company.location_label):
                source_location = {
                    "label": feed.company.location_label,
                    "latitude": feed.company.latitude,
                    "longitude": feed.company.longitude,
                    "precision": feed.company.location_precision,
                    "country_code": "DE",
                }
                data["location"] = feed.company.location_label
                data["locations"] = [source_location]
                data["raw_metadata"] = {
                    **(data.get("raw_metadata") or {}),
                    "location_source": "configured_feed_source",
                }
            external_id = str(data["id"])
            seen.add(external_id)
            existing_job = current.get(external_id)
            if html_family:
                stamp_source_page(data, existing_job.raw_metadata if existing_job else None,
                                  feed.feed_url, scan_keys, existing=existing_job is not None)
            plan = prepare_feed_job(
                feed,
                data,
                existing_job,
                company_address,
                _location_rows,
                now,
                adopted=external_id in adopted_ids,
            )
            if plan.action == 'create' and scrape_filter.drop_new_posting(plan.fields, plan.locations):
                continue
            plans.append(plan)

        lock_job_ids = {
            plan.existing_job.id
            for plan in plans
            if plan.existing_job is not None and plan.action != "skip"
        }
        if complete or gone_ids:
            lock_job_ids.update(
                job.id
                for external_id, job in current.items()
                if external_id not in seen and job.is_active and counts_missing(job)
            )
        if lock_job_ids:
            reserve_job_source_rows(session, lock_job_ids)
            present = set(session.scalars(select(Job.id).where(Job.id.in_(sorted(lock_job_ids)))))
            gone = {job_id for job_id in lock_job_ids if job_id not in present}
            if gone:
                replanned = []
                for plan in plans:
                    if plan.existing_job is not None and plan.existing_job.id in gone:
                        session.expunge(plan.existing_job)
                        plan = prepare_feed_job(feed, plan.data, None, company_address, _location_rows, now)
                        if scrape_filter.drop_new_posting(plan.fields, plan.locations):
                            continue
                    replanned.append(plan)
                plans = replanned
                for external_id, job in list(current.items()):
                    if job.id in gone:
                        if job in session:
                            session.expunge(job)
                        del current[external_id]

        for plan in plans:
            if plan.action == "skip":
                continue
            job, touched, was_closed, old_closed_at = apply_feed_job(
                session, feed, plan, company_address, _location_rows, now,
            )
            current[plan.external_id] = job
            if was_closed:
                reopened_closed_at[job] = old_closed_at
            if touched:
                touched_jobs.add(job)

        if complete or gone_ids:
            for external_id, job in current.items():
                if external_id in seen or not job.is_active or not counts_missing(job):
                    continue
                if record_missing_scan(job, now):
                    closed_jobs.add(job)
                    touched_jobs.add(job)

        feed.job_count = len(incoming)
        feed.status = (("parsed" if incoming else "complete_empty") if complete else
                       ("windowed" if incoming else "windowed_empty") if windowed else "incomplete") if feed.enabled else "paused"
        feed.last_checked_at = now
        feed.last_error = None if successful or expected_partial else (
            (metadata.get("pagination") or {}).get("error") or
            "Feed returned a partial page. No jobs were closed.")
        feed.attempt_count = 0
        session.flush()
        touched_job_ids = {job.id for job in touched_jobs if job.id is not None}
        closed_job_ids = {job.id for job in closed_jobs if job.id is not None}
        reopened_by_id = {
            job.id: old_closed_at
            for job, old_closed_at in reopened_closed_at.items()
            if job.id is not None
        }
        refresh_company_rank(session, feed.company, now,
                             {'complete': True, 'status': 'complete_empty'} if complete and not incoming else None)
        due = (next_productive_feed_due(session, feed.company, feed, now) if successful or expected_partial else
               _backoff(1, incomplete=True))
        if successful or expected_partial:
            feed.next_scan_at = _next_scan_after_success(session, feed, due, now, run.search_scope)
        elif feed.provider == "arbeitsagentur":
            feed.next_scan_at = next_scope_due(feed.pending_search_scopes, now) if feed.enabled else None
        else:
            feed.next_scan_at = due if feed.enabled else None
        if successful or expected_partial:
            _schedule_career_revisit(feed.company, now)
        run.finished_at = now
        run.status = feed.status
        run.http_status = status
        run.item_count = len(incoming)
        run.error = feed.last_error
        session.flush()
        if touched_job_ids:
            session.flush()
            def _sync_application_lifecycle(publish_session) -> None:
                if closed_job_ids:
                    close_job_applications(publish_session, closed_job_ids, now)
                if reopened_by_id:
                    reopen_job_applications(publish_session, reopened_by_id, now)

            refresh_application_matches_for_jobs(
                session, touched_job_ids,
                before_publish=_sync_application_lifecycle if (closed_job_ids or reopened_by_id) else None,
            )
        return feed.enabled and (successful or expected_partial)


def _record_scan_failure(feed_id: int, run_id: int, source_revision: int,
                         error: Exception) -> None:
    with SessionLocal.begin() as failed_session:
        failed_feed = _lock_feed_result(failed_session, feed_id)
        failed_run = _current_feed_run(failed_session, feed_id, run_id)
        if failed_feed and failed_run:
            if failed_feed.source_revision != source_revision:
                newer_run = failed_session.scalar(select(ScanRun.id).where(
                    ScanRun.feed_id == failed_feed.id, ScanRun.id != failed_run.id,
                    ScanRun.status == "running").limit(1))
                if newer_run is None:
                    failed_feed.lease_until = None
                failed_run.finished_at = utcnow()
                failed_run.status = "stale_source"
                failed_run.error = "Feed source changed during this scan; the old response was discarded."
            else:
                retry_at = None
                if isinstance(error, EmployerUpsertDeferred):
                    retry_at = utcnow() + timedelta(seconds=random.randint(15, 45))
                    failed_feed.attempt_count = max(0, failed_feed.attempt_count - 1)
                _requeue_search_scope(
                    failed_feed, failed_run,
                    retry_at if retry_at is not None else _backoff(1, incomplete=True),
                )
                _set_failure(failed_feed, failed_run, "failed", {}, str(error))
                if retry_at is not None:
                    failed_feed.next_scan_at = retry_at if failed_feed.enabled else None


def _defer_match_index_scan(feed_id: int, run_id: int, source_revision: int,
                            metadata: dict) -> None:
    now = utcnow()
    retry_at = now + timedelta(seconds=random.randint(15, 45))
    with SessionLocal.begin() as session:
        feed = _lock_feed_result(session, feed_id)
        run = _current_feed_run(session, feed_id, run_id)
        if feed is None or run is None:
            return
        if feed.source_revision != source_revision:
            newer_run = session.scalar(select(ScanRun.id).where(
                ScanRun.feed_id == feed.id, ScanRun.id != run.id,
                ScanRun.status == "running").limit(1))
            if newer_run is None:
                feed.lease_until = None
            run.finished_at = now
            run.status = "stale_source"
            run.http_status = metadata.get("status")
            run.error = "Feed source changed during this scan; the old response was discarded."
            return
        _requeue_search_scope(feed, run, retry_at)
        feed.lease_until = None
        feed.next_scan_at = (next_scope_due(feed.pending_search_scopes, now)
                             if feed.provider == "arbeitsagentur" and feed.enabled else
                             retry_at if feed.enabled else None)
        feed.attempt_count = max(0, feed.attempt_count - 1)
        run.finished_at = now
        run.status = "retry_pending"
        run.http_status = metadata.get("status")
        run.error = "Match indexing changed repeatedly; this healthy feed will be fetched again."


def scan_once() -> bool:
    claimed = retry_transient(_claim_due_feed, action="claiming a due feed")
    if claimed is None:
        return False
    feed_id, run_id, source_revision, search_scope = claimed
    with SessionLocal() as session:
        feed = session.scalars(select(JobFeed).options(
            selectinload(JobFeed.company),
        ).where(JobFeed.id == feed_id)).first()
    if feed is None:
        return True
    if feed.source_revision != source_revision:
        retry_transient(
            lambda: _persist_result(feed_id, run_id, {"state": "stale_source"}, b"", source_revision),
            action=f"discarding stale scan result for feed {feed_id}",
        )
        return True
    try:
        with LeaseHeartbeat(lambda: _renew_feed_lease(feed_id, run_id, source_revision),
                            LEASE_HEARTBEAT_SECONDS, name=f"feed-{feed_id}"):
            metadata, body = _request(feed, search_scope, run_id=run_id)
        saved = retry_transient(
            lambda: _persist_result(feed_id, run_id, metadata, body, source_revision),
            action=f"saving scan result for feed {feed_id}",
            attempts=PROFILE_INDEX_RETRIES, retry_on=(ProfileIndexChanged,),
        )
        LOG.info("feed scan id=%s provider=%s state=%s jobs=%s", feed_id, feed.provider,
                 metadata.get("state"), metadata.get("status"))
    except Exception as error:
        if is_transient_database_error(error):
            raise
        if isinstance(error, ProfileIndexChanged):
            LOG.warning("Feed %s response remained blocked by matching contention after %s attempts",
                        feed_id, PROFILE_INDEX_RETRIES)
            retry_transient(
                lambda: _defer_match_index_scan(feed_id, run_id, source_revision, metadata),
                action=f"deferring match-contended feed {feed_id}",
            )
            return True
        LOG.exception("feed scan failed id=%s", feed_id)
        try:
            retry_transient(
                lambda failure=error: _record_scan_failure(feed_id, run_id, source_revision, failure),
                action=f"recording scan failure for feed {feed_id}",
            )
        except Exception:
            LOG.exception("Could not record scan failure for feed %s; its lease will expire", feed_id)
    else:
        if saved and feed.provider in {'html_jobs', 'external_html', 'browser_html', 'schema_org', 'rss'}:
            try:
                enrich_sparse_feed(feed_id, source_revision)
            except Exception as error:
                log_worker_failure(LOG, f"Detail enrichment deferred for feed {feed_id}", error)
    return True


def run_forever(stop: threading.Event | None = None) -> None:
    stop = stop or STOP
    initialized = False
    backoff = Backoff(POLL_SECONDS, idle_max=IDLE_POLL_MAX_SECONDS)
    while not stop.is_set():
        try:
            if not initialized:
                added_defaults = ensure_default_job_feeds()
                LOG.info("loaded default public job feeds added=%s", added_defaults)
                LOG.info("feed worker started poll_seconds=%s", POLL_SECONDS)
                initialized = True
            worked = scan_once()
        except (DBAPIError, DatabasePoolTimeout) as error:
            if not is_transient_database_error(error):
                raise
            delay = backoff.failure()
            log_worker_failure(LOG, f'Feed database cycle failed; retrying in {delay:.0f}s', error)
            stop.wait(delay)
            continue
        if worked:
            backoff.reset()
        else:
            stop.wait(backoff.idle())
    LOG.info("feed worker stopped")


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    install_stop_handlers(STOP, name="feed worker")
    run_forever(STOP)


if __name__ == "__main__":
    main()
