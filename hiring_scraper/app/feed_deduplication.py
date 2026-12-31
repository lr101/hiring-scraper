from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import delete, event, inspect as sa_inspect, select, text
from sqlalchemy.orm import Session

from hiring_scraper.app.models import JobFeed, JobSearchResult, JobSearchSnapshot, JobSearchState

LOG = logging.getLogger(__name__)

MIGRATION_KEY = "0061_deduplicate_job_feeds"
RETIRED_FEED_STATUSES = frozenset({"source_replaced", "duplicate"})
HTML_PROVIDER_FAMILY = frozenset({"html_jobs", "browser_html", "external_html", "schema_org"})
_ATS_CASEFOLD_PATH_PROVIDERS = frozenset({
    "greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "personio",
})
_TRACKING_QUERY_PARAMS = frozenset({"gh_src", "gclid", "fbclid", "msclkid", "trk"})
_PERSONIO_HOST_RE = re.compile(r"^([\w-]+)\.jobs\.personio\.(?:de|com)$")
_PERSONIO_SCOPE_RE = re.compile(r"^/job/(\d+)/?$")
_PROVIDER_PREFERENCE = {
    "browser_html": 3,
    "external_html": 2,
    "html_jobs": 1,
    "schema_org": 0,
}
_HEALTHY_STATUSES = frozenset({
    "parsed", "windowed", "not_modified", "complete_empty", "windowed_empty",
})
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UNTOUCHED_AUTOMATIC_SQL = (
    "(ja.auto_created IS TRUE AND (ja.status = 'new' "
    "OR (ja.status = 'closed' AND ja.previous_status IS NOT DISTINCT FROM 'new')))"
)
_PROTECTED_JOBS_SQL = f"""
SELECT j.id FROM jobs j
WHERE j.id = ANY(:job_ids)
  AND (
    EXISTS (SELECT 1 FROM application_momentum_events ame WHERE ame.job_id = j.id)
    OR EXISTS (SELECT 1 FROM job_applications ja WHERE ja.job_id = j.id AND NOT {_UNTOUCHED_AUTOMATIC_SQL})
    OR EXISTS (SELECT 1 FROM job_application_deduplication_archive ja WHERE ja.job_id = j.id AND NOT {_UNTOUCHED_AUTOMATIC_SQL})
    OR EXISTS (SELECT 1 FROM application_documents ad WHERE ad.job_id = j.id)
    OR EXISTS (SELECT 1 FROM application_preparation_tasks legacy WHERE legacy.job_id = j.id)
    OR EXISTS (SELECT 1 FROM application_document_preparation_tasks t WHERE t.job_id = j.id)
    OR EXISTS (SELECT 1 FROM auto_applications aa WHERE aa.job_id = j.id)
    OR EXISTS (SELECT 1 FROM auto_apply_send_receipts r WHERE r.job_id = j.id)
    OR EXISTS (SELECT 1 FROM auto_apply_notified_jobs nj WHERE nj.job_id = j.id)
    OR EXISTS (SELECT 1 FROM external_applications ea WHERE ea.matched_job_id = j.id)
    OR EXISTS (SELECT 1 FROM application_emails ae WHERE ae.job_id = j.id)
  )
"""


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return _EPOCH_UTC
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _canonicalize_host(host: str) -> str:
    cleaned = host.strip().rstrip(".").casefold()
    if not cleaned:
        return ""
    try:
        return cleaned.encode("idna").decode("ascii")
    except UnicodeError:
        return cleaned


def canonical_feed_url(url: str | None, *, provider: str | None = None) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned
    scheme = parts.scheme.casefold()
    if scheme not in {"http", "https"} or not parts.hostname:
        return cleaned
    host = _canonicalize_host(parts.hostname)
    if not host:
        return cleaned
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parts.path.rstrip("/") or "/"
    if provider in _ATS_CASEFOLD_PATH_PROVIDERS:
        path = path.casefold()
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in _TRACKING_QUERY_PARAMS
    ]
    query_pairs.sort()
    return urlunsplit(("https", netloc, path, urlencode(query_pairs), ""))


def _is_managed_arbeitsagentur(
    *,
    feed_url: str | None,
    source_config: dict[str, Any] | None,
    status: str | None,
    company_source: str | None,
) -> bool:
    if status == "selected_search":
        return False
    config = source_config if isinstance(source_config, dict) else {}
    if config.get("managed_adapter") is True or bool(config.get("location_filter")):
        return True
    if company_source == "managed_feed":
        return True
    if isinstance(feed_url, str) and "adapter_query=" in feed_url:
        return True
    return False


def _personio_posting_scope(board_url: str | None) -> str | None:
    if not isinstance(board_url, str) or not board_url.strip():
        return None
    try:
        path = urlsplit(board_url.strip()).path
    except ValueError:
        return None
    match = _PERSONIO_SCOPE_RE.fullmatch(path)
    return match.group(1) if match else None


def canonical_feed_descriptor(
    *,
    provider: str | None,
    feed_url: str | None,
    board_url: str | None = None,
    source_config: dict[str, Any] | None = None,
    company_id: int | None = None,
    status: str | None = None,
    company_source: str | None = None,
) -> str | None:
    if not provider or provider == "manual_job":
        return None
    if status in RETIRED_FEED_STATUSES:
        return None
    if provider == "arbeitsagentur" and not _is_managed_arbeitsagentur(
        feed_url=feed_url,
        source_config=source_config,
        status=status,
        company_source=company_source,
    ):
        return None
    normalized_url = canonical_feed_url(feed_url, provider=provider)
    if not normalized_url:
        return None

    if provider in HTML_PROVIDER_FAMILY or provider == "softgarden":
        base = f"html|{normalized_url}"
    elif provider == "personio":
        parts = urlsplit(normalized_url)
        host_match = _PERSONIO_HOST_RE.fullmatch(parts.hostname or "")
        scope_id = _personio_posting_scope(board_url)
        if host_match and parts.path == "/xml":
            tenant = host_match.group(1)
            target = f"{tenant}?{parts.query}" if parts.query else tenant
        else:
            target = normalized_url
        if scope_id:
            if company_id is None:
                base = f"personio_scoped|{target}|{scope_id}"
            else:
                base = f"personio_scoped|{target}|company={int(company_id)}"
        else:
            base = f"personio|{target}"
    elif provider == "telekom":
        if company_id is None:
            return None
        base = f"telekom|{int(company_id)}|{normalized_url}"
    else:
        base = f"{provider}|{normalized_url}"

    if provider != "arbeitsagentur" and isinstance(source_config, dict):
        location_filter = source_config.get("location_filter")
        if isinstance(location_filter, dict) and location_filter:
            filter_json = json.dumps(
                location_filter, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            )
            base = f"{base}|location_filter={filter_json}"
    return base


def canonical_feed_key(
    *,
    provider: str | None,
    feed_url: str | None,
    board_url: str | None = None,
    source_config: dict[str, Any] | None = None,
    company_id: int | None = None,
    status: str | None = None,
    company_source: str | None = None,
) -> str | None:
    descriptor = canonical_feed_descriptor(
        provider=provider,
        feed_url=feed_url,
        board_url=board_url,
        source_config=source_config,
        company_id=company_id,
        status=status,
        company_source=company_source,
    )
    if descriptor is None:
        return None
    return hashlib.sha256(descriptor.encode("utf-8")).hexdigest()


def canonical_feed_key_for_feed(
    feed: JobFeed, *, company_source: str | None = None,
) -> str | None:
    if company_source is None:
        loaded_company = sa_inspect(feed).dict.get("company")
        if loaded_company is not None:
            company_source = getattr(loaded_company, "source", None)
    return canonical_feed_key(
        provider=feed.provider,
        feed_url=feed.feed_url,
        board_url=feed.board_url,
        source_config=feed.source_config if isinstance(feed.source_config, dict) else None,
        company_id=feed.company_id,
        status=feed.status,
        company_source=company_source,
    )


def find_active_feed_by_canonical_key(
    session: Session,
    key: str | None,
    *,
    exclude_feed_id: int | None = None,
) -> JobFeed | None:
    if not key:
        return None
    statement = select(JobFeed).where(
        JobFeed.canonical_feed_key == key,
        JobFeed.status.notin_(tuple(RETIRED_FEED_STATUSES)),
    )
    if exclude_feed_id is not None:
        statement = statement.where(JobFeed.id != exclude_feed_id)
    return session.scalar(statement.order_by(JobFeed.id).limit(1))


@dataclass(frozen=True)
class _FeedSnapshot:
    id: int
    company_id: int
    provider: str
    feed_url: str
    board_url: str | None
    source_config: dict[str, Any] | None
    status: str
    enabled: bool
    job_count: int | None
    last_checked_at: datetime | None
    existing_key: str | None
    company_source: str | None


@dataclass
class _JobRow:
    id: int
    external_id: str
    is_active: bool
    last_seen_at: datetime | None
    closed_at: datetime | None
    missing_complete_scans: int


def _feed_rank(feed: _FeedSnapshot, protected_job_count: int) -> tuple:
    return (
        1 if feed.company_source in ("default_job_feed", "managed_feed") else 0,
        1 if feed.enabled else 0,
        _PROVIDER_PREFERENCE.get(feed.provider, 0),
        1 if feed.feed_url.strip().lower().startswith("https://") else 0,
        1 if feed.status in _HEALTHY_STATUSES else 0,
        protected_job_count,
        _as_utc(feed.last_checked_at),
        feed.job_count or 0,
        -feed.id,
    )


def _protected_job_ids(session: Session, job_ids: list[int]) -> set[int]:
    if not job_ids:
        return set()
    protected: set[int] = set()
    for start in range(0, len(job_ids), 1000):
        batch = job_ids[start:start + 1000]
        rows = session.execute(text(_PROTECTED_JOBS_SQL), {"job_ids": batch}).scalars().all()
        protected.update(int(row) for row in rows)
    return protected


def _delete_duplicate_jobs(session: Session, delete_pairs: list[tuple[int, int]]) -> None:
    if not delete_pairs:
        return
    for deleted_id, surviving_id in delete_pairs:
        repointed_identities = session.execute(
            text(
                "UPDATE job_vacancy_identities SET vacancy_group_id = :surviving_id "
                "WHERE vacancy_group_id = :deleted_id"
            ),
            {"deleted_id": deleted_id, "surviving_id": surviving_id},
        ).rowcount
        repointed_groups = session.execute(
            text(
                "UPDATE job_vacancy_groups SET vacancy_group_id = :surviving_id "
                "WHERE vacancy_group_id = :deleted_id AND job_id <> :deleted_id"
            ),
            {"deleted_id": deleted_id, "surviving_id": surviving_id},
        ).rowcount
        if repointed_identities or repointed_groups:
            session.execute(
                text(
                    "INSERT INTO job_vacancy_groups (job_id, vacancy_group_id) "
                    "VALUES (:surviving_id, :surviving_id) "
                    "ON CONFLICT (job_id) DO NOTHING"
                ),
                {"surviving_id": surviving_id},
            )
    deleted_ids = [deleted_id for deleted_id, _ in delete_pairs]
    for start in range(0, len(deleted_ids), 500):
        batch = deleted_ids[start:start + 500]
        session.execute(
            text("DELETE FROM job_vacancy_groups WHERE job_id = ANY(:ids)"),
            {"ids": batch},
        )
        session.execute(
            text("DELETE FROM semantic_search_documents WHERE entity_type = 'job' AND entity_id = ANY(:ids)"),
            {"ids": batch},
        )
        session.execute(
            text("DELETE FROM job_location_scope_dirty WHERE job_id = ANY(:ids)"),
            {"ids": batch},
        )
        session.execute(
            text("DELETE FROM jobs WHERE id = ANY(:ids)"),
            {"ids": batch},
        )


def _fetch_feed_jobs(session: Session, feed_id: int) -> list[_JobRow]:
    rows = session.execute(
        text(
            "SELECT id, external_id, is_active, last_seen_at, closed_at, missing_complete_scans "
            "FROM jobs WHERE feed_id = :feed_id ORDER BY id"
        ),
        {"feed_id": feed_id},
    ).all()
    return [
        _JobRow(
            id=int(row[0]),
            external_id=str(row[1]),
            is_active=bool(row[2]),
            last_seen_at=row[3],
            closed_at=row[4],
            missing_complete_scans=int(row[5] or 0),
        )
        for row in rows
    ]


def _consolidate_group(
    session: Session,
    group: list[_FeedSnapshot],
    *,
    canonical_key: str,
    dry_run: bool,
) -> dict[str, int]:
    feed_ids = sorted(feed.id for feed in group)
    if not dry_run:
        locked_rows = session.execute(
            text(
                "SELECT id, status FROM job_feeds WHERE id = ANY(:ids) "
                "ORDER BY id FOR UPDATE"
            ),
            {"ids": feed_ids},
        ).all()
        active_ids = {int(row[0]) for row in locked_rows if row[1] not in RETIRED_FEED_STATUSES}
        group = [feed for feed in group if feed.id in active_ids]
        if len(group) <= 1:
            return {"feeds_deleted": 0, "feeds_retired": 0, "jobs_reparented": 0, "jobs_deleted": 0}

    jobs_by_feed: dict[int, list[_JobRow]] = {
        feed.id: _fetch_feed_jobs(session, feed.id) for feed in group
    }
    all_job_ids = [job.id for jobs in jobs_by_feed.values() for job in jobs]
    protected_ids = _protected_job_ids(session, all_job_ids)
    protected_counts = {
        feed.id: sum(1 for job in jobs_by_feed[feed.id] if job.id in protected_ids)
        for feed in group
    }

    ordered = sorted(
        group,
        key=lambda item: _feed_rank(item, protected_counts[item.id]),
        reverse=True,
    )
    winner = ordered[0]
    losers = ordered[1:]

    winner_by_ext: dict[str, _JobRow] = {
        job.external_id: job for job in jobs_by_feed[winner.id]
    }

    stats = {"feeds_deleted": 0, "feeds_retired": 0, "jobs_reparented": 0, "jobs_deleted": 0}
    winner_touched = False

    for loser in losers:
        reparent_ids: list[int] = []
        delete_pairs: list[tuple[int, int]] = []
        freshness_updates: list[dict[str, Any]] = []
        kept_on_loser = False

        for loser_job in jobs_by_feed[loser.id]:
            existing = winner_by_ext.get(loser_job.external_id)
            if existing is None:
                reparent_ids.append(loser_job.id)
                winner_by_ext[loser_job.external_id] = loser_job
                continue

            loser_protected = loser_job.id in protected_ids
            winner_protected = existing.id in protected_ids

            if not loser_protected:
                delete_pairs.append((loser_job.id, existing.id))
                if _as_utc(loser_job.last_seen_at) > _as_utc(existing.last_seen_at):
                    if loser_job.is_active and not existing.is_active:
                        existing.is_active = True
                        existing.closed_at = None
                        existing.missing_complete_scans = 0
                    existing.last_seen_at = loser_job.last_seen_at
                    freshness_updates.append({
                        "job_id": existing.id,
                        "is_active": existing.is_active,
                        "closed_at": existing.closed_at,
                        "missing_complete_scans": existing.missing_complete_scans,
                        "last_seen_at": existing.last_seen_at,
                    })
            elif not winner_protected:
                delete_pairs.append((existing.id, loser_job.id))
                if _as_utc(existing.last_seen_at) > _as_utc(loser_job.last_seen_at):
                    if existing.is_active and not loser_job.is_active:
                        loser_job.is_active = True
                        loser_job.closed_at = None
                        loser_job.missing_complete_scans = 0
                    loser_job.last_seen_at = existing.last_seen_at
                    freshness_updates.append({
                        "job_id": loser_job.id,
                        "is_active": loser_job.is_active,
                        "closed_at": loser_job.closed_at,
                        "missing_complete_scans": loser_job.missing_complete_scans,
                        "last_seen_at": loser_job.last_seen_at,
                    })
                reparent_ids.append(loser_job.id)
                winner_by_ext[loser_job.external_id] = loser_job
            else:
                kept_on_loser = True

        stats["jobs_reparented"] += len(reparent_ids)
        stats["jobs_deleted"] += len(delete_pairs)
        if kept_on_loser:
            stats["feeds_retired"] += 1
        else:
            stats["feeds_deleted"] += 1

        if dry_run:
            continue

        _delete_duplicate_jobs(session, delete_pairs)

        for start in range(0, len(reparent_ids), 500):
            batch = reparent_ids[start:start + 500]
            session.execute(
                text("UPDATE jobs SET feed_id = :winner_id WHERE id = ANY(:ids)"),
                {"winner_id": winner.id, "ids": batch},
            )
            winner_touched = True

        for payload in freshness_updates:
            session.execute(
                text(
                    "UPDATE jobs SET is_active = :is_active, closed_at = :closed_at, "
                    "missing_complete_scans = :missing_complete_scans, last_seen_at = :last_seen_at "
                    "WHERE id = :job_id"
                ),
                payload,
            )
            winner_touched = True

        if kept_on_loser:
            session.execute(
                text(
                    "UPDATE job_feeds SET enabled = FALSE, status = 'duplicate', "
                    "next_scan_at = NULL, lease_until = NULL, canonical_feed_key = NULL, "
                    "source_revision = COALESCE(source_revision, 1) + 1 "
                    "WHERE id = :loser_id"
                ),
                {"loser_id": loser.id},
            )
        else:
            remaining = session.execute(
                text("SELECT 1 FROM jobs WHERE feed_id = :loser_id LIMIT 1"),
                {"loser_id": loser.id},
            ).scalar()
            if remaining is None:
                session.execute(
                    text("DELETE FROM job_feeds WHERE id = :loser_id"),
                    {"loser_id": loser.id},
                )
            else:
                session.execute(
                    text(
                        "UPDATE job_feeds SET enabled = FALSE, status = 'duplicate', "
                        "next_scan_at = NULL, lease_until = NULL, canonical_feed_key = NULL, "
                        "source_revision = COALESCE(source_revision, 1) + 1 "
                        "WHERE id = :loser_id"
                    ),
                    {"loser_id": loser.id},
                )
                stats["feeds_deleted"] -= 1
                stats["feeds_retired"] += 1

    if not dry_run:
        if winner.existing_key != canonical_key:
            session.execute(
                text("UPDATE job_feeds SET canonical_feed_key = :key WHERE id = :winner_id"),
                {"key": canonical_key, "winner_id": winner.id},
            )
        if winner_touched:
            active_count = session.execute(
                text("SELECT COUNT(*) FROM jobs WHERE feed_id = :winner_id AND is_active IS TRUE"),
                {"winner_id": winner.id},
            ).scalar_one()
            session.execute(
                text("UPDATE job_feeds SET job_count = :job_count WHERE id = :winner_id"),
                {"job_count": int(active_count), "winner_id": winner.id},
            )

    return stats


def deduplicate_job_feeds(session: Session, *, dry_run: bool = False) -> dict[str, int]:
    rows = session.execute(
        text(
            "SELECT jf.id, jf.company_id, jf.provider, jf.feed_url, jf.board_url, "
            "jf.source_config, jf.status, jf.enabled, jf.job_count, jf.last_checked_at, "
            "jf.canonical_feed_key, c.source "
            "FROM job_feeds jf "
            "JOIN companies c ON c.id = jf.company_id "
            "ORDER BY jf.id"
        )
    ).all()

    groups: dict[str, list[_FeedSnapshot]] = {}
    key_updates: list[tuple[int, str | None]] = []

    stale_key_ids: list[int] = []
    for row in rows:
        snapshot = _FeedSnapshot(
            id=int(row[0]),
            company_id=int(row[1]),
            provider=str(row[2]),
            feed_url=str(row[3]),
            board_url=row[4],
            source_config=row[5] if isinstance(row[5], dict) else None,
            status=str(row[6]),
            enabled=bool(row[7]),
            job_count=int(row[8]) if row[8] is not None else None,
            last_checked_at=row[9],
            existing_key=row[10],
            company_source=row[11],
        )
        key = canonical_feed_key(
            provider=snapshot.provider,
            feed_url=snapshot.feed_url,
            board_url=snapshot.board_url,
            source_config=snapshot.source_config,
            company_id=snapshot.company_id,
            status=snapshot.status,
            company_source=snapshot.company_source,
        )
        if snapshot.existing_key is not None and snapshot.existing_key != key:
            stale_key_ids.append(snapshot.id)
        if key is None:
            if snapshot.existing_key is not None:
                key_updates.append((snapshot.id, None))
            continue
        groups.setdefault(key, []).append(snapshot)

    if not dry_run and stale_key_ids:
        for start in range(0, len(stale_key_ids), 1000):
            session.execute(
                text("UPDATE job_feeds SET canonical_feed_key = NULL WHERE id = ANY(:ids)"),
                {"ids": stale_key_ids[start:start + 1000]},
            )

    summary = {
        "feeds_scanned": len(rows),
        "duplicate_groups": 0,
        "feeds_deleted": 0,
        "feeds_retired": 0,
        "jobs_reparented": 0,
        "jobs_deleted": 0,
        "keys_updated": 0,
    }

    for key, group in groups.items():
        if len(group) == 1:
            feed = group[0]
            if feed.existing_key != key:
                key_updates.append((feed.id, key))
            continue
        summary["duplicate_groups"] += 1
        group_stats = _consolidate_group(session, group, canonical_key=key, dry_run=dry_run)
        summary["feeds_deleted"] += group_stats["feeds_deleted"]
        summary["feeds_retired"] += group_stats["feeds_retired"]
        summary["jobs_reparented"] += group_stats["jobs_reparented"]
        summary["jobs_deleted"] += group_stats["jobs_deleted"]

    summary["keys_updated"] = len(key_updates)
    if not dry_run and key_updates:
        for start in range(0, len(key_updates), 1000):
            batch = key_updates[start:start + 1000]
            session.execute(
                text(
                    "UPDATE job_feeds AS jf SET canonical_feed_key = v.key "
                    "FROM (SELECT unnest(CAST(:ids AS integer[])) AS id, "
                    "unnest(CAST(:keys AS text[])) AS key) AS v "
                    "WHERE jf.id = v.id"
                ),
                {
                    "ids": [item[0] for item in batch],
                    "keys": [item[1] for item in batch],
                },
            )

    if not dry_run and (summary["feeds_deleted"] or summary["feeds_retired"] or summary["jobs_deleted"]):
        session.execute(delete(JobSearchResult))
        session.execute(delete(JobSearchSnapshot))
        session.add(JobSearchState())
        session.flush()

    return summary


def _sync_feed_canonical_key(_mapper, _connection, target: JobFeed) -> None:
    target.canonical_feed_key = canonical_feed_key_for_feed(target)


event.listen(JobFeed, "before_insert", _sync_feed_canonical_key)
event.listen(JobFeed, "before_update", _sync_feed_canonical_key)


def main(argv: list[str] | None = None) -> int:
    from hiring_scraper.app.database import SessionLocal

    parser = argparse.ArgumentParser(
        description="Deduplicate job feeds that fetch the same page or ATS feed.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report duplicate feeds without modifying the database.",
    )
    args = parser.parse_args(argv)
    if args.dry_run:
        with SessionLocal() as session:
            summary = deduplicate_job_feeds(session, dry_run=True)
    else:
        with SessionLocal.begin() as session:
            summary = deduplicate_job_feeds(session, dry_run=False)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
