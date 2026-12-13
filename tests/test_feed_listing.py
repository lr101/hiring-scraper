import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy.orm import Session, sessionmaker

from hiring_scraper.app import worker
from hiring_scraper.app.api import list_feeds
from hiring_scraper.app.models import Company, JobFeed, utcnow
from tests import pg


class FeedSchedulingTests(unittest.TestCase):
    def test_overdue_national_and_default_feeds_precede_discovery_backlog(self):
        engine = pg.engine(self)
        factory = sessionmaker(engine)
        now = utcnow()
        with factory.begin() as session:
            for i, (source, provider, minutes) in enumerate([
                ('discovery', 'html_jobs', 360), ('managed_feed', 'arbeitsagentur', 180),
                ('default_job_feed', 'rss', 240), ('default_job_feed', 'rss', 2),
                ('default_job_feed', 'rss', -5),
            ], 1):
                session.execute(Company.__table__.insert().values(id=i, name=str(i), source=source, source_id=str(i)))
                due = now - timedelta(minutes=minutes)
                session.execute(JobFeed.__table__.insert().values(
                    id=i, company_id=i, provider=provider, status='pending',
                    feed_url=f'https://example.org/{i}', next_scan_at=due,
                    pending_search_scopes=[{'scheduled_for': due.isoformat()}]))
        with patch.object(worker, 'SessionLocal', factory):
            self.assertEqual([worker._claim_due_feed()[0] for _ in range(4)], [3, 2, 1, 4])
            self.assertIsNone(worker._claim_due_feed())


class FeedListingTests(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.session = self.enterContext(Session(engine))
        self.session.execute(Company.__table__.insert(), [
            dict(id=1, name='Auto', source='discovery', source_id='a'),
            dict(id=2, name='Managed', source='managed_feed', source_id='m'),
        ])
        self.session.execute(JobFeed.__table__.insert(), [
            dict(id=i, company_id=2 if i == 101 else 1, provider='manual_job' if i == 102 else 'rss',
                 feed_url=f'https://example.org/{i}', status='parsed') for i in range(1, 103)
        ])

    def test_bounded_pages_prioritize_configured_feeds_and_support_company_scope(self):
        first = list_feeds(session=self.session)
        self.assertEqual(first['total'], 101)
        self.assertEqual(len(first['items']), 100)
        self.assertEqual(first['items'][0]['id'], 101)
        page = list_feeds(session=self.session, offset=100)
        self.assertEqual([x['id'] for x in page['items']], [100])
        scoped = list_feeds(session=self.session, company_id=1, limit=1)
        self.assertEqual(scoped['total'], 100)
        self.assertEqual([x['id'] for x in scoped['items']], [1])

    def test_api_projects_current_default_terms_without_overwriting_custom_terms(self):
        from hiring_scraper.app.api import _feed_json
        from hiring_scraper.regional import DEFAULT_TERMS

        feed = JobFeed(provider='arbeitsagentur', source_config={'uses_default_terms': True, 'terms': ['Old']})
        self.assertEqual(_feed_json(feed)['source_config']['terms'], list(DEFAULT_TERMS))
        self.assertEqual(feed.source_config['terms'], ['Old'])
        feed.source_config = {'terms': ['Custom']}
        self.assertEqual(_feed_json(feed)['source_config']['terms'], ['Custom'])
