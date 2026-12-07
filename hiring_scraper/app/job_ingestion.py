"""Shared helpers to skip rewriting unchanged jobs across ingestion paths."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy.orm import Session

from hiring_scraper.app.employers import hiring_organization, upsert_job_employer
from hiring_scraper.app.enrichment import current_enrichment, preserve_verified_detail
from hiring_scraper.app.html_feed_rules import apply_company_address
from hiring_scraper.app.job_search import job_search_signature, replace_job_locations
from hiring_scraper.app.models import Job, JobFeed, JobLocation, as_utc
from hiring_scraper.matching import VERSION as MATCHING_VERSION

DEFAULT_LAST_SEEN_REFRESH_HOURS = 24.0

JOB_CONTENT_FIELDS = (
    "title",
    "url",
    "description",
    "location_text",
    "is_remote",
    "work_arrangement",
    "employment_type",
    "schedule",
    "department",
    "seniority",
    "date_posted",
    "salary",
    "raw_metadata",
)


def last_seen_refresh_hours() -> float:
    raw = os.getenv("JOB_LAST_SEEN_REFRESH_HOURS", str(DEFAULT_LAST_SEEN_REFRESH_HOURS)).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_LAST_SEEN_REFRESH_HOURS


def needs_last_seen_refresh(last_seen_at: datetime | None, now: datetime) -> bool:
    if last_seen_at is None:
        return True
    seen = as_utc(last_seen_at)
    current = as_utc(now)
    assert seen is not None and current is not None
    return current - seen >= timedelta(hours=last_seen_refresh_hours())


def _normalized_locations(locations: list[dict]) -> list[list[Any]]:
    rows = [
        [
            loc.get("label"),
            loc.get("latitude"),
            loc.get("longitude"),
            loc.get("precision"),
            loc.get("country_code"),
        ]
        for loc in locations
    ]
    return sorted(rows, key=lambda row: json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str))


def job_source_content_hash(
    fields: dict[str, Any],
    locations: list[dict],
    *,
    hiring_org: dict[str, str] | None = None,
) -> str:
    """Stable SHA-256 digest of all normalized source fields, locations, and enrichment version."""
    payload = {
        "enrichment_version": MATCHING_VERSION,
        "fields": {name: fields.get(name) for name in JOB_CONTENT_FIELDS},
        "locations": _normalized_locations(locations),
        "hiring_org": hiring_org or {},
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalized_fields(data: dict[str, Any]) -> dict[str, Any]:
    location_text = data.get("location") or None
    is_remote = bool(data.get("is_remote")) or (location_text or "").casefold().strip() == "remote"
    work_arrangement = data.get("work_arrangement") or ("remote" if is_remote else None)
    return {
        "title": data["title"],
        "url": data["url"],
        "description": data.get("description"),
        "location_text": location_text,
        "is_remote": is_remote,
        "work_arrangement": work_arrangement,
        "employment_type": data.get("employment_type"),
        "schedule": data.get("schedule"),
        "department": data.get("department"),
        "seniority": data.get("seniority"),
        "date_posted": data.get("date_posted"),
        "salary": data.get("salary"),
        "raw_metadata": dict(data.get("raw_metadata") or {}),
    }


@dataclass
class PreparedFeedJob:
    external_id: str
    data: dict[str, Any]
    existing_job: Job | None
    old_locations: list[JobLocation]
    fields: dict[str, Any]
    locations: list[dict]
    hiring_org: dict[str, str]
    needs_employer: bool
    content_hash: str
    adopted: bool
    action: str  # 'skip' | 'touch_last_seen' | 'reset_missing' | 'update' | 'create'


def prepare_feed_job(
    feed: JobFeed,
    data: dict[str, Any],
    existing_job: Job | None,
    company_address: dict[str, Any] | None,
    location_builder: Callable[[dict[str, Any], list[JobLocation]], list[dict]],
    now: datetime,
    *,
    adopted: bool = False,
) -> PreparedFeedJob:
    """Compute normalized incoming values and hash without mutating the ORM row."""
    external_id = str(data["id"])
    old_locations = list(existing_job.locations) if existing_job is not None else []
    prepared_data = preserve_verified_detail(existing_job, data) if existing_job is not None else data
    hiring_org = hiring_organization(prepared_data)
    needs_employer = len((hiring_org.get("name") or "").strip()) >= 2
    base_fields = _normalized_fields(prepared_data)
    employer_id = existing_job.employer_company_id if existing_job is not None else None
    placed_data = apply_company_address(
        prepared_data,
        is_remote=base_fields["is_remote"],
        employer_id=employer_id,
        feed_company_id=feed.company_id,
        address=company_address,
    )
    fields = _normalized_fields(placed_data)
    locations = location_builder(placed_data, old_locations)
    content_hash = job_source_content_hash(fields, locations, hiring_org=hiring_org)

    if existing_job is None:
        action = "create"
    elif (
        adopted
        or not existing_job.is_active
        or existing_job.source_content_hash != content_hash
        or (needs_employer and existing_job.employer_company_id is None)
    ):
        action = "update"
    elif existing_job.missing_complete_scans != 0:
        action = "reset_missing"
    elif needs_last_seen_refresh(existing_job.last_seen_at, now):
        action = "touch_last_seen"
    else:
        action = "skip"

    return PreparedFeedJob(
        external_id=external_id,
        data=prepared_data,
        existing_job=existing_job,
        old_locations=old_locations,
        fields=fields,
        locations=locations,
        hiring_org=hiring_org,
        needs_employer=needs_employer,
        content_hash=content_hash,
        adopted=adopted,
        action=action,
    )


def apply_feed_job(
    session: Session,
    feed: JobFeed,
    plan: PreparedFeedJob,
    company_address: dict[str, Any] | None,
    location_builder: Callable[[dict[str, Any], list[JobLocation]], list[dict]],
    now: datetime,
) -> tuple[Job, bool, bool, datetime | None]:
    """Apply a prepared job write. Returns ``(job, touched, was_closed, old_closed_at)``."""
    job = plan.existing_job
    if plan.action == "skip":
        assert job is not None
        return job, False, False, None
    if plan.action == "touch_last_seen":
        assert job is not None
        job.last_seen_at = now
        return job, False, False, None
    if plan.action == "reset_missing":
        assert job is not None
        job.missing_complete_scans = 0
        if needs_last_seen_refresh(job.last_seen_at, now):
            job.last_seen_at = now
        return job, False, False, None

    created = plan.action == "create"
    was_closed = False
    old_closed_at = None
    if created:
        job = Job(
            feed_id=feed.id,
            external_id=plan.external_id,
            title=plan.fields["title"],
            url=plan.fields["url"],
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(job)
        before_signature = None
    else:
        assert job is not None
        before_signature = job_search_signature(job)
        if not job.is_active:
            was_closed = True
            old_closed_at = job.closed_at
            job.first_seen_at = now

    old_employer_id = job.employer_company_id
    employer = upsert_job_employer(session, feed, plan.data, now) if plan.needs_employer else None
    employer_id = employer.id if employer is not None else old_employer_id
    if employer_id != old_employer_id:
        job.employer_company_id = employer_id
        base_is_remote = plan.fields["is_remote"]
        placed_data = apply_company_address(
            plan.data,
            is_remote=base_is_remote,
            employer_id=employer_id,
            feed_company_id=feed.company_id,
            address=company_address,
        )
        fields = _normalized_fields(placed_data)
        locations = location_builder(placed_data, plan.old_locations)
        content_hash = job_source_content_hash(fields, locations, hiring_org=plan.hiring_org)
    else:
        fields = plan.fields
        locations = plan.locations
        content_hash = plan.content_hash

    for name in JOB_CONTENT_FIELDS:
        new_value = fields[name]
        if getattr(job, name) != new_value:
            setattr(job, name, new_value)

    replace_job_locations(job, locations)
    signals = current_enrichment(job)
    if job.enrichment != signals:
        job.enrichment = signals
    if job.source_content_hash != content_hash:
        job.source_content_hash = content_hash
    if not job.is_active:
        job.is_active = True
    if job.missing_complete_scans != 0:
        job.missing_complete_scans = 0
    if job.closed_at is not None:
        job.closed_at = None

    touched = created or was_closed or plan.adopted or job_search_signature(job) != before_signature
    if created or was_closed or touched or needs_last_seen_refresh(job.last_seen_at, now):
        job.last_seen_at = now
    return job, touched, was_closed, old_closed_at
