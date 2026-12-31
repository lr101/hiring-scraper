from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select

from hiring_scraper.app.models import AutoApplySettings, Company, Job, JobFeed, ProfileJobMatch

GROWING_FEED_WINDOW = timedelta(days=7)
MATCHING_FEED_WINDOW = timedelta(days=14)
FIRST_IMPORT_SPAN = timedelta(days=1)
SCAN_BACKLOG_LIMIT = timedelta(hours=1)
DEFAULT_MATCHING_FEED_HOURS = 2
DEFAULT_GROWING_FEED_HOURS = 6


def parse_employee_count(value):
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    number = r'(?:[1-9]\d{0,2}(?:[., ]\d{3})+|[1-9]\d*)'
    match = re.fullmatch(r'(' + number + r')(?:\s*[-–]\s*(' + number + r'))?', text)
    if not match:
        return None
    count = int(re.sub(r'[., ]', '', match[1]))
    if match[2] and int(re.sub(r'[., ]', '', match[2])) < count:
        return None
    return count


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _date(value, *, end_of_day=False):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if end_of_day and len(value) == 10:
            parsed = datetime.combine(parsed.date(), time.max)
        return _aware(parsed)
    except ValueError:
        return None


def _successful_complete(result):
    if not result or result.get('error'):
        return False
    pages = result.get('pages') or []
    boards = result.get('boards') or []
    if any(page.get('fetch_state') != 'ok' for page in pages):
        return False
    if any(board.get('complete') is False or board.get('feed_state') in {'failed','incomplete','schema_error','blocked','throttled'} for board in boards):
        return False
    if result.get('complete') is not None:
        return result['complete'] is True
    limits = result.get('limits') or {}
    return bool(pages and not limits.get('page_budget_reached') and not limits.get('remaining_queue'))


def refresh_company_rank(session, company, now, discovery_result=None, *, fresh_employer_evidence=False):
    now = _aware(now)
    result = discovery_result or {}
    evidence = dict(company.size_evidence or {})
    size = result.get('company_size') or {}
    count = parse_employee_count(size.get('employee_count'))
    employee_count = company.employee_count
    if count and size.get('source') == 'employer_website' and size.get('source_url'):
        employee_count = count
        evidence.update(size)
    rows = session.execute(
        select(
            Job.date_posted,
            Job.first_seen_at,
            Job.raw_metadata['validThrough'].as_string(),
            Job.raw_metadata['valid_through'].as_string(),
        )
        .join(JobFeed, JobFeed.id == Job.feed_id)
        .where(JobFeed.company_id == company.id, Job.is_active.is_(True))
    ).all()
    has_active = False
    recent = False
    for date_posted, first_seen_at, valid_through_camel, valid_through_snake in rows:
        expiry = _date(valid_through_camel or valid_through_snake, end_of_day=True)
        if expiry and expiry < now:
            continue
        has_active = True
        posted = _date(date_posted) if date_posted else _aware(first_seen_at)
        if posted and now - timedelta(days=30) <= posted <= now:
            recent = True
            break
    positive = bool(has_active or count or fresh_employer_evidence or
                    result.get('status') in {'jobs_feed_found','jobs_extracted','career_content_found','ats_identified'})
    complete = _successful_complete(result)
    crawl_paused = bool(company.crawl_paused)
    irrelevant_checks = company.irrelevant_checks or 0
    if positive:
        crawl_paused = False
        irrelevant_checks = 0
        evidence['successful_empty_checks'] = 0
    elif complete:
        evidence['successful_empty_checks'] = int(evidence.get('successful_empty_checks', 0)) + 1
        if result.get('irrelevant') is True:
            irrelevant_checks += 1
            if irrelevant_checks >= 2:
                crawl_paused = True
        else:
            irrelevant_checks = 0
    if crawl_paused:
        priority, interval, reason = 0, None, 'Repeated successful checks proved this source is not an employer'
    elif (employee_count or 0) >= 250:
        priority, interval, reason = 100, 1, 'Large employer: at least 250 employees'
    elif recent:
        priority, interval, reason = 90, 1, 'Active vacancy posted or first discovered within 30 days'
    elif positive:
        priority, interval, reason = 60, 3, 'Employer or hiring evidence; no recent vacancy'
    elif int(evidence.get('successful_empty_checks', 0)) >= 2:
        priority, interval, reason = 10, 30, 'Repeated complete successful checks found no hiring evidence'
    else:
        priority, interval, reason = 30, 7, 'Employer relevance is still unknown'
    changed = (
        employee_count != company.employee_count
        or crawl_paused != bool(company.crawl_paused)
        or irrelevant_checks != (company.irrelevant_checks or 0)
        or evidence != (company.size_evidence or {})
        or priority != company.crawl_priority
        or interval != company.crawl_interval_days
        or reason != company.crawl_reason
        or company.ranking_updated_at is None
    )
    if not changed:
        return
    company.employee_count = employee_count
    company.crawl_paused = crawl_paused
    company.irrelevant_checks = irrelevant_checks
    company.size_evidence = evidence
    company.crawl_priority = priority
    company.crawl_interval_days = interval
    company.crawl_reason = reason
    company.ranking_updated_at = now


def _staggered(key, interval):
    fraction = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], 'big') / (2 ** 64 - 1)
    return interval * (0.8 + 0.2 * fraction)


def _next_due(company, key, now):
    if company.crawl_paused:
        return None
    return _aware(now) + _staggered(key, timedelta(days=max(1, company.crawl_interval_days or 7)))


def next_company_due(company, now):
    return _next_due(company, f'company:{company.id}:{company.source}:{company.source_id}', now)


def _feed_key(company, feed):
    return f'feed:{company.id}:{feed.id}:{feed.feed_url}'


def next_feed_due(company, feed, now):
    return _next_due(company, _feed_key(company, feed), now)


def _interval_hours(name, default):
    try:
        return max(1, int(os.getenv(name) or default))
    except ValueError:
        return default


def _scan_backlog(session, now):
    return session.scalar(select(JobFeed.id).join(Company).where(
        JobFeed.next_scan_at < now - SCAN_BACKLOG_LIMIT, JobFeed.enabled.is_(True),
        Company.crawl_paused.is_(False)).limit(1)) is not None


def _productive_interval(session, feed, now):
    first, latest = session.execute(select(func.min(Job.first_seen_at), func.max(Job.first_seen_at)).where(
        Job.feed_id == feed.id)).one()
    if latest is None:
        return None
    first, latest = _aware(first), _aware(latest)
    if latest - first < FIRST_IMPORT_SPAN or latest < now - MATCHING_FEED_WINDOW:
        return None
    min_score = session.scalar(select(AutoApplySettings.min_score).where(AutoApplySettings.id == 1))
    if min_score is None:
        min_score = AutoApplySettings.__table__.c.min_score.default.arg
    matched = session.scalar(select(ProfileJobMatch.job_id).join(Job, Job.id == ProfileJobMatch.job_id).where(
        Job.feed_id == feed.id, Job.first_seen_at >= now - MATCHING_FEED_WINDOW,
        ProfileJobMatch.match_score >= min_score,
        ProfileJobMatch.match_tier.notin_(('pending', 'unscorable', 'unlikely'))).limit(1))
    if matched is not None:
        return timedelta(hours=_interval_hours('MATCHING_FEED_SCAN_INTERVAL_HOURS', DEFAULT_MATCHING_FEED_HOURS))
    if latest >= now - GROWING_FEED_WINDOW and not _scan_backlog(session, now):
        return timedelta(hours=_interval_hours('FEED_SCAN_INTERVAL_HOURS', DEFAULT_GROWING_FEED_HOURS))
    return None


def next_productive_feed_due(session, company, feed, now):
    """Return the next scan time, sooner for feeds that keep adding jobs or recently added a match."""
    due = next_feed_due(company, feed, now)
    if due is None or feed.provider == 'arbeitsagentur':
        return due
    now = _aware(now)
    interval = _productive_interval(session, feed, now)
    return due if interval is None else min(due, now + _staggered(_feed_key(company, feed), interval))
