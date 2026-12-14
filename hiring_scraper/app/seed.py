"""Idempotently import the compact, dated Karlsruhe research snapshot."""
from __future__ import annotations

import argparse
import csv
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload, undefer

from hiring_scraper.app.enrichment import refresh_enrichment, preserve_verified_detail
from hiring_scraper.app import source_changes
from hiring_scraper.app.database import SessionLocal
from hiring_scraper.app.feed_deduplication import (
    RETIRED_FEED_STATUSES, canonical_feed_key, canonical_feed_key_for_feed,
)
from hiring_scraper.app.models import Company, Job, JobFeed, LocationCache, as_utc, reserve_job_source_rows
from hiring_scraper.app.job_search import (
    job_search_signature, refresh_application_matches_for_jobs, replace_job_locations,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "fixtures"
KARLSRUHE = {"label": "Karlsruhe, Baden-Württemberg, Deutschland", "city": "Karlsruhe",
             "state": "Baden-Württemberg", "latitude": 49.0068705, "longitude": 8.4034195,
             "precision": "city_centroid", "country_code": "de", "type": "city"}
DISCOVERY_INTERVAL_DAYS = max(1, int(os.getenv("CAREER_DISCOVERY_INTERVAL_DAYS", "30")))


def _host(url: str | None) -> str | None:
    if not url:
        return None
    host = (urlsplit(url).hostname or "").casefold().strip(".")
    return host.removeprefix("www.") or None


def _datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _job_locations(job: dict) -> list[dict]:
    locations = job.get("locations")
    if not locations:
        label = (job.get("location") or "").strip()
        locations = [{"label": label}] if label else []
    normalized = []
    for location in locations:
        if isinstance(location, str):
            location = {"label": location}
        if not isinstance(location, dict) or not location.get("label"):
            continue
        label = str(location["label"]).strip()
        lat, lon, precision, country = location.get("latitude"), location.get("longitude"), location.get("precision"), location.get("country_code")
        locality = label.casefold().strip()
        if lat is None:
            from hiring_scraper.app.board_scope import resolve_german_city_centroid
            centroid = resolve_german_city_centroid(label, country)
            if centroid is not None:
                lat, lon, precision, country = centroid[0], centroid[1], "city_centroid", country or "de"
        if locality == "remote":
            precision = "remote_scope_unspecified"
        normalized.append({"label": label, "latitude": lat, "longitude": lon,
                           "precision": precision, "country_code": country})
    return normalized


def import_fixture(company_path: Path, career_path: Path) -> dict[str, int]:
    with company_path.open(newline="", encoding="utf-8") as file:
        candidates = list(csv.DictReader(file))
    enrichment = json.loads(career_path.read_text(encoding="utf-8"))
    observed_at = _datetime(enrichment.get("observed_at")) or datetime(2026, 10, 5, tzinfo=timezone.utc)
    career_by_key = {item["source_id"]: item for item in enrichment.get("companies", [])}

    with SessionLocal.begin() as session:
        touched_job_ids: set[int] = set()
        companies = {(item.source, item.source_id): item for item in session.scalars(select(Company)).all()}
        by_source_id = {item.source_id: item for item in companies.values()}
        scheduled_now = datetime.now(timezone.utc)
        for candidate in candidates:
            source_id = f"{candidate['osm_type']}/{candidate['osm_id']}"
            company = companies.get(("openstreetmap", source_id))
            extra = career_by_key.get(source_id, {})
            resolution = extra.get("website_resolution") or {}
            osm_website = (candidate.get("website") or "").strip() or None
            curated_website = extra.get("website_url")
            osm_domain, curated_domain = _host(osm_website), _host(curated_website)
            same_domain_canonical = bool(osm_domain and curated_domain and osm_domain == curated_domain)
            website_url = curated_website if not osm_website or same_domain_canonical else osm_website
            evidence_urls = resolution.get("evidence_urls") or []
            domain_match_method = "osm_website_tag" if osm_website else resolution.get("method")
            domain_evidence_url = ((candidate.get("source_url") or None) if osm_website else
                                   evidence_urls[0] if evidence_urls else None)
            checked_at = _datetime(extra.get("last_checked_at"))
            if checked_at is None and extra and extra.get("career_status", "not_checked") != "not_checked":
                checked_at = observed_at
            fields = {
                "name": candidate["name"], "website_url": website_url,
                "domain": _host(website_url),
                "domain_match_method": domain_match_method,
                "domain_evidence_url": domain_evidence_url,
                "category": candidate.get("category") or None,
                "source_url": candidate.get("source_url") or None,
                "latitude": float(candidate["lat"]), "longitude": float(candidate["lon"]),
                "location_precision": "point" if candidate["osm_type"] == "node" else "feature_center",
                "location_label": candidate.get("category") or "Mapped establishment",
                "career_url": extra.get("career_url"), "career_status": extra.get("career_status", "not_checked"),
                "last_checked_at": checked_at,
            }
            if company is None:
                newly_discovered_website = bool(website_url and not osm_website)
                fields["next_discovery_at"] = (scheduled_now if newly_discovered_website else
                                                max(scheduled_now, observed_at + timedelta(days=DISCOVERY_INTERVAL_DAYS))
                                                if extra else scheduled_now)
                company = Company(source="openstreetmap", source_id=source_id, **fields)
                session.add(company)
                companies[("openstreetmap", source_id)] = company
            else:
                newly_discovered_website = not company.website_url and bool(website_url)
                if newly_discovered_website:
                    fields["next_discovery_at"] = scheduled_now
                elif company.next_discovery_at is None:
                    fields["next_discovery_at"] = (
                        max(scheduled_now, observed_at + timedelta(days=DISCOVERY_INTERVAL_DAYS))
                        if extra else scheduled_now)
                snapshot_is_newer = (checked_at is not None and
                                     (as_utc(company.last_checked_at) is None or
                                      as_utc(company.last_checked_at) <= checked_at))
                for key, value in fields.items():
                    if key in {"domain", "domain_match_method", "domain_evidence_url"} and company.domain_match_method == "manual":
                        continue
                    if key == "career_url" and company.career_url_manual:
                        continue
                    if key in {"career_url", "career_status", "last_checked_at"} and not snapshot_is_newer:
                        continue
                    setattr(company, key, value)
            by_source_id[source_id] = company
        session.flush()
        seeded_company_ids = [company.id for company in by_source_id.values()]
        reserve_job_source_rows(session, session.scalars(select(Job.id).join(JobFeed, Job.feed_id == JobFeed.id)
                                                         .where(JobFeed.company_id.in_(seeded_company_ids))).all())
        written_feed_ids: set[int] = set()

        existing_feeds = session.scalars(
            select(JobFeed).options(undefer(JobFeed.canonical_feed_key))).all()
        feeds = {(feed.company_id, feed.provider, feed.feed_url): feed for feed in existing_feeds}
        feeds_by_canonical = {}
        for existing_feed in existing_feeds:
            if existing_feed.status in RETIRED_FEED_STATUSES:
                continue
            existing_c_key = existing_feed.canonical_feed_key or canonical_feed_key_for_feed(existing_feed)
            if existing_c_key:
                feeds_by_canonical.setdefault(existing_c_key, existing_feed)
        for source_id, extra in career_by_key.items():
            company = by_source_id.get(source_id)
            if not company:
                continue
            for feed_data in extra.get("feeds", []):
                key = (company.id, feed_data["provider"], feed_data["feed_url"])
                c_key = canonical_feed_key(
                    provider=feed_data["provider"], feed_url=feed_data["feed_url"],
                    board_url=feed_data.get("board_url"), company_id=company.id,
                    status=feed_data.get("status"), company_source=company.source,
                )
                feed_observed_at = _datetime(feed_data.get("last_checked_at")) or observed_at
                feed = feeds.get(key)
                if feed is None and c_key:
                    other = feeds_by_canonical.get(c_key)
                    if other is not None:
                        if other.company_id != company.id:
                            continue
                        feed = other
                if feed is None:
                    feed = JobFeed(company_id=company.id, provider=feed_data["provider"],
                                   tenant=feed_data.get("tenant"), board_url=feed_data.get("board_url"),
                                   feed_url=feed_data["feed_url"], canonical_feed_key=c_key,
                                   status=feed_data["status"],
                                   job_count=feed_data.get("job_count"), last_checked_at=feed_observed_at,
                                   next_scan_at=datetime.now(timezone.utc))
                    session.add(feed)
                    feeds[key] = feed
                    if c_key:
                        feeds_by_canonical[c_key] = feed
                else:
                    if (as_utc(feed.last_checked_at) is not None and
                            as_utc(feed.last_checked_at) > feed_observed_at):
                        continue
                    feed.tenant = feed_data.get("tenant")
                    feed.board_url = feed_data.get("board_url")
                    feed.status = feed_data["status"]
                    feed.job_count = feed_data.get("job_count")
                    feed.last_checked_at = feed_observed_at
                    if feed.next_scan_at is None:
                        feed.next_scan_at = datetime.now(timezone.utc)
                session.flush()
                written_feed_ids.add(feed.id)
                jobs = {(job.feed_id, job.external_id): job for job in session.scalars(
                    select(Job).where(Job.feed_id == feed.id).options(selectinload(Job.locations))).all()}
                jobs_observed_at = feed_observed_at
                for job_data in feed_data.get("jobs", []):
                    external_id = str(job_data["id"])
                    job = jobs.get((feed.id, external_id))
                    if (job is not None and as_utc(job.last_seen_at) is not None and
                            as_utc(job.last_seen_at) > feed_observed_at):
                        continue
                    created = job is None
                    if created:
                        job = Job(feed_id=feed.id, external_id=external_id,
                                  title=job_data["title"], url=job_data["url"],
                                  first_seen_at=jobs_observed_at, last_seen_at=jobs_observed_at)
                        session.add(job)
                    before_signature = None if created else job_search_signature(job)
                    job_data = preserve_verified_detail(job, job_data)
                    job.title = job_data["title"]
                    job.url = job_data["url"]
                    job.description = job_data.get("description")
                    job.location_text = job_data.get("location") or None
                    job.is_remote = bool(job_data.get("is_remote")) or (job.location_text or "").casefold().strip() == "remote"
                    job.work_arrangement = job_data.get("work_arrangement") or ("remote" if job.is_remote else None)
                    job.employment_type = job_data.get("employment_type")
                    job.schedule = job_data.get("schedule")
                    job.department = job_data.get("department")
                    job.seniority = job_data.get("seniority")
                    job.date_posted = job_data.get("date_posted")
                    job.salary = job_data.get("salary")
                    job.raw_metadata = job_data.get("raw_metadata", {})
                    refresh_enrichment(job)
                    job.last_seen_at = jobs_observed_at
                    job.is_active = True
                    session.flush()
                    replace_job_locations(job, _job_locations(job_data))
                    if created or job_search_signature(job) != before_signature:
                        touched_job_ids.add(job.id)

        if session.scalar(select(LocationCache).where(LocationCache.query_key == "karlsruhe")) is None:
            session.add(LocationCache(query_key="karlsruhe", results=[KARLSRUHE], cached_at=observed_at))
        session.flush()
        source_changes.companies_changed(session, seeded_company_ids)
        source_changes.feeds_changed(session, written_feed_ids)
        if touched_job_ids:
            refresh_application_matches_for_jobs(session, touched_job_ids)
        company_count = session.scalar(select(func.count()).select_from(Company))
        feed_count = session.scalar(select(func.count()).select_from(JobFeed))
        job_count = session.scalar(select(func.count()).select_from(Job))
    return {"companies": company_count or 0, "feeds": feed_count or 0, "jobs": job_count or 0}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--companies", type=Path, default=FIXTURES / "karlsruhe-osm-candidates.csv")
    parser.add_argument("--careers", type=Path, default=FIXTURES / "karlsruhe-career-enrichment.json")
    parser.add_argument("--if-empty", action="store_true",
                        help="skip the import when the database already contains companies")
    args = parser.parse_args()
    if args.if_empty:
        with SessionLocal() as session:
            existing_companies = session.scalar(select(func.count()).select_from(Company)) or 0
        if existing_companies:
            print(json.dumps({"skipped": True, "reason": "database already contains companies"}))
            return
    print(json.dumps(import_fixture(args.companies, args.careers), ensure_ascii=False))


if __name__ == "__main__":
    main()
