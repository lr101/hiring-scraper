"""Indexed job filters shared by company cards, details and search."""
from sqlalchemy import and_, or_

from hiring_scraper.app.models import Job


def company_jobs_clause(company_ids: list[int], feed_ids, *, employer_only: bool = False):
    """Filter job columns after resolving the small set of company feeds.

    An OR across jobs and feeds makes even a small employer lookup scan jobs.
    Company cards count a board posting under its attributed employer only;
    board details and search still include everything from its own feeds.
    """
    feed_jobs = Job.feed_id.in_(feed_ids)
    if employer_only:
        feed_jobs = and_(feed_jobs, Job.employer_company_id.is_(None))
    return or_(Job.employer_company_id.in_(company_ids), feed_jobs)
