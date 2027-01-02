"""Backfill job signals and optionally hydrate sparse postings from verified JSON-LD.

Runs in the server image: python -m hiring_scraper.app.enrichment [--fetch-details]
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from threading import Lock
import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import time

from sqlalchemy import func, or_, select

from hiring_scraper.app.database import SessionLocal, retry_transient
from hiring_scraper.app.models import Job, JobFeed, UserProfile, utcnow
from hiring_scraper.http import Client
from hiring_scraper.job_directions import direction_for_title
from hiring_scraper.crawl_policy import ORIGIN_PACER
from hiring_scraper.workday import DETAIL_METHOD as WORKDAY_DETAIL_METHOD
from hiring_scraper.matching import VERIFIED_DETAIL_METHODS, VERSION, detail_updates, enrich_job

SOURCE_FIELDS = ('title','url','description','raw_metadata','seniority','employment_type','schedule',
                 'work_arrangement','is_remote','salary','location_text')


def job_input(job: Job) -> dict:
    source = {field: getattr(job, field) for field in SOURCE_FIELDS}
    if source['is_remote'] is False and not source.get('work_arrangement'):
        source['is_remote'] = None
    source["locations"] = [{"label": row.label, "country_code": row.country_code}
                            for row in job.locations]
    return source


_ENRICHMENT_CACHE_SIZE = 4096
_ENRICHMENT_CACHE: OrderedDict[tuple[str, str], dict] = OrderedDict()
_ENRICHMENT_PENDING: dict[tuple[str, str], Future] = {}
_ENRICHMENT_CACHE_LOCK = Lock()


def _cached_enrichment(source: dict, digest: str) -> dict:
    key = (VERSION, digest)
    with _ENRICHMENT_CACHE_LOCK:
        cached = _ENRICHMENT_CACHE.get(key)
        if cached is not None:
            _ENRICHMENT_CACHE.move_to_end(key)
            return deepcopy(cached)
        pending = _ENRICHMENT_PENDING.get(key)
        owner = pending is None
        if owner:
            pending = Future()
            _ENRICHMENT_PENDING[key] = pending
    if not owner:
        return deepcopy(pending.result())
    try:
        result = enrich_job(source)
    except BaseException as error:
        with _ENRICHMENT_CACHE_LOCK:
            _ENRICHMENT_PENDING.pop(key, None)
        pending.set_exception(error)
        raise
    with _ENRICHMENT_CACHE_LOCK:
        _ENRICHMENT_CACHE[key] = result
        _ENRICHMENT_CACHE.move_to_end(key)
        while len(_ENRICHMENT_CACHE) > _ENRICHMENT_CACHE_SIZE:
            _ENRICHMENT_CACHE.popitem(last=False)
        _ENRICHMENT_PENDING.pop(key, None)
    pending.set_result(result)
    return deepcopy(result)


def current_enrichment(job: Job) -> dict:
    source = job_input(job)
    digest = hashlib.sha256(json.dumps(source, sort_keys=True, default=str).encode()).hexdigest()
    stored = job.enrichment or {}
    if stored.get('version') == VERSION and stored.get('source_hash') == digest:
        return stored
    cached = getattr(job, '_current_enrichment_cache', None)
    if cached and cached.get('version') == VERSION and cached.get('source_hash') == digest:
        return cached
    result = _cached_enrichment(source, digest)
    job._current_enrichment_cache = result
    return result


def refresh_enrichment(job: Job) -> None:
    job.enrichment = current_enrichment(job)


def preserve_verified_detail(job: Job, incoming: dict) -> dict:
    if job.title != incoming.get('title') or job.url != incoming.get('url'):
        return incoming
    old = job.raw_metadata or {}
    data = dict(incoming)
    metadata = dict(incoming.get('raw_metadata') or {})
    description = incoming.get('description')
    if old.get('source') == metadata.get('source') == 'arbeitsagentur':
        from hiring_scraper.regional import normalize_job

        prior = old.get('source_record') or {}
        current = metadata.get('source_record') or {}
        if (description or not isinstance(prior, dict) or not isinstance(current, dict)
                or not job.external_id or job.external_id != metadata.get('source_reference')
                or job.external_id != old.get('source_reference')):
            return incoming
        employer = prior.get('firma') or prior.get('arbeitgeber')
        if old.get('employer_hash') and metadata.get('employer_hash'):
            if old['employer_hash'] != metadata['employer_hash']:
                return incoming
        elif not employer or employer != (current.get('firma') or current.get('arbeitgeber')):
            return incoming
        if job.description:
            data['description'] = job.description
        if metadata.get('detail_state') == 'summary':
            revision = old.get('detail_revision')
            if revision and revision != current.get('aenderungsdatum'):
                return data
            if old.get('detail_attempt_at'):
                metadata['detail_attempt_at'] = old['detail_attempt_at']
            if revision and old.get('detail_state') == 'ok' and job.description:
                restored = normalize_job({**prior, **current, '_detail_state': 'ok',
                                          'stellenangebotsBeschreibung': job.description})
                for field in ('salary', 'employment_type', 'is_remote', 'work_arrangement', 'locations'):
                    data[field] = restored[field]
                data['location'] = restored['location_text']
                metadata.update(restored['raw_metadata'])
                metadata['source_observed_at'] = incoming['raw_metadata']['source_observed_at']
        data['raw_metadata'] = metadata
        return data
    same_summary = ('detail_listing_description' in old and description == old['detail_listing_description'])
    if old.get('detail_enrichment_attempt') and (same_summary or description == job.description):
        metadata['detail_enrichment_attempt'] = old['detail_enrichment_attempt']
    verified = old.get('description_method') in VERIFIED_DETAIL_METHODS
    if verified and (not description or same_summary):
        data['description'] = job.description
        for key in ('detail_requirements', 'detail_listing_description', 'description_method',
                    'description_evidence_url', 'detail_enrichment_attempt'):
            if key in old:
                metadata[key] = old[key]
        if old.get('description_method') == WORKDAY_DETAIL_METHOD:
            data.update({field: getattr(job, field) for field in (
                'date_posted', 'employment_type', 'work_arrangement', 'is_remote')})
            if 'requisition_id' in old:
                metadata['requisition_id'] = old['requisition_id']
            if job.locations:
                data['location'] = job.location_text
                data['locations'] = [{name: getattr(row, name) for name in (
                    'label', 'latitude', 'longitude', 'precision', 'country_code')} for row in job.locations]
    data['raw_metadata'] = metadata
    return data


def backfill(limit: int = 200, *, fetch_details: bool = False, client=None) -> dict:
    if not 1 <= limit <= 200:
        raise ValueError('limit must be between 1 and 200')
    counts = {'checked': 0, 'updated': 0, 'details_attempted': 0, 'descriptions_improved': 0}
    candidates = []
    changed_job_ids = set()
    with SessionLocal() as session:
        jobs = session.scalars(select(Job).where(Job.is_active.is_(True)).order_by(Job.id)).all()
        for job in jobs:
            signals = current_enrichment(job)
            if signals != job.enrichment:
                job.enrichment = signals
                counts['updated'] += 1
                changed_job_ids.add(job.id)
            counts['checked'] += 1
            detail_source = (job.raw_metadata or {}).get('description_method') in VERIFIED_DETAIL_METHODS
            if not fetch_details or len(candidates) >= limit or signals['quality'] != 'limited' and not detail_source:
                continue
            attempt = (job.raw_metadata or {}).get('detail_enrichment_attempt') or {}
            try:
                checked_at = datetime.fromisoformat(attempt['checked_at'])
                if checked_at > utcnow() - timedelta(days=7) and attempt.get('url') == job.url:
                    continue
            except (KeyError, ValueError, TypeError):
                pass
            candidates.append(job.id)
        if changed_job_ids:
            session.flush()
            from hiring_scraper.app.job_search import refresh_application_matches_for_jobs
            refresh_application_matches_for_jobs(session, changed_job_ids)
        session.commit()
    return _fetch_details(candidates, counts, client)


SPARSE_DETAIL_LIMIT = 3


def sparse_detail_ids(feed_id: int, source_revision: int) -> list[int]:
    from hiring_scraper.app.analysis_gate import MIN_DESCRIPTION_CHARS, title_role_fit, title_roles
    from hiring_scraper.app.scrape_filter import visible_clause

    checked = Job.raw_metadata['detail_enrichment_attempt']['checked_at'].as_string()
    cutoff = (utcnow() - timedelta(days=7)).isoformat()
    with SessionLocal() as session:
        candidates = session.execute(
            select(Job.id, Job.title).join(JobFeed, Job.feed_id == JobFeed.id).where(
                Job.feed_id == feed_id, JobFeed.source_revision == source_revision, JobFeed.enabled.is_(True),
                Job.is_active.is_(True), Job.missing_complete_scans == 0, visible_clause(Job.id),
                func.length(func.trim(func.coalesce(Job.description, ''))) < MIN_DESCRIPTION_CHARS,
                ~Job.url.contains('#'), or_(checked.is_(None), checked <= cutoff),
            ).order_by(checked.asc().nulls_first(), Job.id).limit(50)
        ).all()
        if not candidates:
            return []
        preferences = session.scalar(select(UserProfile.preferences).limit(1)) or {}
    roles, directions = title_roles(preferences), preferences.get('job_directions')
    candidates.sort(key=lambda row: -max(title_role_fit(row.title, roles),
                                         float(direction_for_title(row.title, directions) is not None)))
    return [row.id for row in candidates[:SPARSE_DETAIL_LIMIT]]


def enrich_sparse_feed(feed_id, source_revision, client=None):
    candidates = sparse_detail_ids(feed_id, source_revision)
    return _fetch_details(candidates, {'details_attempted': 0, 'descriptions_improved': 0}, client,
                          feed_version=(feed_id, source_revision))


def _fetch_details(candidates, counts, client, *, feed_version=None):
    if not candidates:
        return counts
    client = client or Client(Path('/tmp/hiring-scraper-enrichment'), persist_captures=False, timeout=12, delay=1,
                              max_requests=len(candidates)*8, origin_pacer=ORIGIN_PACER,
                              user_agent=os.getenv("HIRING_USER_AGENT", "HiringScraper/0.3 (public job-detail enrichment)"))
    for job_id in candidates:
        with SessionLocal() as session:
            statement = select(Job).where(Job.id == job_id, Job.is_active.is_(True))
            if feed_version:
                statement = statement.where(Job.feed_id == feed_version[0], Job.missing_complete_scans == 0,
                                            Job.feed.has(enabled=True, source_revision=feed_version[1]))
            job = session.scalar(statement)
            if job is None:
                continue
            source = job_input(job)
        try:
            metadata, body = client.get(source['url'])
            page_url = metadata.get('final_url') or metadata.get('url') or source['url']
            updates = detail_updates(source, body, page_url) if metadata.get('state') == 'ok' else {}
        except Exception as error:
            metadata, updates = {'state': 'detail_error', 'error_type': type(error).__name__}, {}
        counts['details_attempted'] += 1
        improved = retry_transient(
            lambda: _save_detail(statement, source, metadata, updates), action=f'saving detail for job {job_id}',
        )
        counts['descriptions_improved'] += int(improved)
        if metadata.get('status') in (401, 403, 429, 503) or metadata.get('state') in ('bot_challenge', 'throttled'):
            break
    return counts


def _save_detail(statement, source, metadata, updates):
    with SessionLocal.begin() as session:
        job = session.scalar(statement.with_for_update(key_share=True))
        if job is None or job_input(job) != source:
            return False
        raw = dict(job.raw_metadata or {})
        if updates:
            job.description = updates['description']
            raw.update(updates['raw_metadata'])
        raw['detail_enrichment_attempt'] = {'url': job.url, 'checked_at': utcnow().isoformat(),
            'status': 'improved' if updates else 'no_verified_description', 'http_state': metadata.get('state')}
        job.raw_metadata = raw
        refresh_enrichment(job)
        session.flush()
        from hiring_scraper.app.job_search import refresh_application_matches_for_jobs
        refresh_application_matches_for_jobs(session, [job.id])
    return bool(updates)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int, default=20, help='Maximum detail pages to try per pass (1–100)')
    parser.add_argument('--fetch-details', action='store_true')
    parser.add_argument('--watch', action='store_true', help='Repeat every hour; attempted URLs wait seven days')
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error('--limit must be between 1 and 100')
    while True:
        print(json.dumps(backfill(args.limit, fetch_details=args.fetch_details)), flush=True)
        if not args.watch:
            break
        time.sleep(3600)


if __name__ == '__main__':
    main()
