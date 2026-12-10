"""Indexed sheet-to-job candidates, without loading inventory ORM objects.

Only job-local title and URL keys are materialized. Company names are read live,
so changing a company or feed cannot leave a stale denormalized company key.
"""
from __future__ import annotations

import hashlib

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from hiring_scraper.app.models import Company, Job, JobFeed, JobSheetMatchDirty, JobSheetMatchKey
from hiring_scraper.auto_apply_sheet import (
    SheetRow, company_keys, normalize_title, normalize_url, resolve_company_name,
)


def _key(kind: str, value: str) -> str:
    return hashlib.sha256(f'{kind}\0{value}'.encode()).hexdigest()


def refresh_keys(connection, rows) -> None:
    """Replace changed keys in the source transaction; rows contain no descriptions."""
    wanted = set()
    ids = []
    for row in rows:
        job_id = row['id']
        ids.append(job_id)
        if title := normalize_title(row['title']):
            wanted.add((_key('title', title), job_id))
        for raw in (row['url'], row['apply_url']):
            if url := normalize_url(raw):
                wanted.add((_key('url', url), job_id))
    if not ids:
        return
    stored = set(connection.execute(select(JobSheetMatchKey.key_hash, JobSheetMatchKey.job_id)
                                    .where(JobSheetMatchKey.job_id.in_(ids))))
    if stale := stored - wanted:
        connection.execute(delete(JobSheetMatchKey).where(
            tuple_(JobSheetMatchKey.key_hash, JobSheetMatchKey.job_id).in_(sorted(stale))))
    if missing := wanted - stored:
        connection.execute(insert(JobSheetMatchKey).on_conflict_do_nothing(),
                           [{'key_hash': key, 'job_id': job_id} for key, job_id in sorted(missing)])
    connection.execute(delete(JobSheetMatchDirty).where(JobSheetMatchDirty.job_id.in_(ids)))


def refresh_jobs(session, jobs) -> None:
    """Called by the existing source-change declaration while its jobs are reserved."""
    for start in range(0, len(jobs), 500):
        refresh_keys(session.connection(), [
            {'id': job.id, 'title': job.title, 'url': job.url,
             'apply_url': (job.raw_metadata or {}).get('apply_url')} for job in jobs[start:start + 500]])


def backfill_keys(connection, *, batch_size: int = 500) -> None:
    """One-time migration backfill, projecting only the three matching inputs."""
    last_id = 0
    while True:
        rows = connection.execute(select(
            Job.id, Job.title, Job.url, Job.raw_metadata['apply_url'].label('apply_url'),
        ).where(Job.id > last_id).order_by(Job.id).limit(batch_size)).mappings().all()
        if not rows:
            return
        refresh_keys(connection, rows)
        last_id = rows[-1]['id']


def refresh_pending(session_factory, batch_size: int) -> None:
    """Reconcile trigger-marked writes in short transactions before looking up keys.

    Reserve source rows in ID order, like ingestion. A concurrent writer either
    publishes its current keys before this read or leaves a durable mark behind.
    """
    last_id = 0
    while True:
        with session_factory.begin() as session:
            rows = session.execute(select(
                Job.id, Job.title, Job.url, Job.raw_metadata['apply_url'].label('apply_url'),
            ).join(JobSheetMatchDirty, JobSheetMatchDirty.job_id == Job.id).where(
                Job.id > last_id).order_by(Job.id).limit(batch_size).with_for_update(
                    of=Job, key_share=True)).mappings().all()
            if not rows:
                return
            refresh_keys(session.connection(), rows)
            last_id = rows[-1]['id']


def match_rows(session_factory, rows: list[SheetRow], batch_size: int) -> dict[str, int | None]:
    """URL first, then exact company/title candidates; active then oldest wins."""
    batch_size = max(1, int(batch_size))
    if not rows:
        return {}
    refresh_pending(session_factory, batch_size)
    by_url: dict[str, list[str]] = {}
    for row in rows:
        if row.url_key:
            by_url.setdefault(_key('url', row.url_key), []).append(row.row_key)
    found: dict[str, tuple[bool, int]] = {}
    # An old worker may commit another change after reconciliation. Its keys
    # are ineligible until repaired, rather than matching the previous URL/title.
    clean = ~select(1).where(JobSheetMatchDirty.job_id == Job.id).exists()

    def keep(row_key, job_id, active):
        rank = (bool(active), -job_id)
        if row_key not in found or rank > found[row_key]:
            found[row_key] = rank

    with session_factory() as session:
        url_keys = sorted(by_url)
        for start in range(0, len(url_keys), batch_size):
            ranked = select(
                JobSheetMatchKey.key_hash, Job.id, Job.is_active,
                func.row_number().over(partition_by=JobSheetMatchKey.key_hash,
                                       order_by=(Job.is_active.desc(), Job.id)).label('rank'),
            ).join(Job, Job.id == JobSheetMatchKey.job_id).where(
                clean, JobSheetMatchKey.key_hash.in_(url_keys[start:start + batch_size])).subquery()
            for key, job_id, active in session.execute(
                    select(ranked.c.key_hash, ranked.c.id, ranked.c.is_active).where(ranked.c.rank == 1)):
                for row_key in by_url[key]:
                    keep(row_key, job_id, active)

        by_pair: dict[tuple[str, str], list[str]] = {}
        for row in rows:
            if row.row_key in found:
                continue  # URL matches take precedence over even active company/title matches.
            if title := row.title_key or normalize_title(row.title):
                for company in row.company_keys:
                    by_pair.setdefault((_key('title', title), company), []).append(row.row_key)
        title_keys = sorted({key for key, _company in by_pair})
        employer = aliased(Company)
        feed_company = aliased(Company)
        for start in range(0, len(title_keys), batch_size):
            statement = select(
                JobSheetMatchKey.key_hash, Job.id, Job.is_active,
                employer.name, feed_company.name, feed_company.category,
                Job.raw_metadata['company_name'],
            ).join(Job, Job.id == JobSheetMatchKey.job_id).join(JobFeed, JobFeed.id == Job.feed_id).outerjoin(
                employer, employer.id == Job.employer_company_id).join(
                feed_company, feed_company.id == JobFeed.company_id).where(
                clean, JobSheetMatchKey.key_hash.in_(title_keys[start:start + batch_size]))
            for key, job_id, active, employer_name, feed_name, category, meta_name in session.execute(
                    statement.execution_options(yield_per=batch_size)):
                name = resolve_company_name(employer_name, feed_name, category, meta_name)
                for company in company_keys(name):
                    for row_key in by_pair.get((key, company), ()):
                        keep(row_key, job_id, active)
    return {row.row_key: -found[row.row_key][1] if row.row_key in found else None for row in rows}
