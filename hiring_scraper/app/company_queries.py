from sqlalchemy import and_, or_

from hiring_scraper.app.models import Job


def company_jobs_clause(company_ids: list[int], feed_ids, *, employer_only: bool = False):
    feed_jobs = Job.feed_id.in_(feed_ids)
    if employer_only:
        feed_jobs = and_(feed_jobs, Job.employer_company_id.is_(None))
    return or_(Job.employer_company_id.in_(company_ids), feed_jobs)
