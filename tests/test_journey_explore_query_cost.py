"""Regression and query-cost tests for Journey, Explore, and Job detail database operations."""
from __future__ import annotations

import json
import unittest
from datetime import timedelta

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from hiring_scraper.app import api, applications, journey, models, search_snapshots
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationEmail,
    ApplicationMomentumEvent,
    AutoApplication,
    JobApplication,
    JobVacancyGroup,
    utcnow,
)
from tests import pg


def _plan_nodes(node):
    yield node
    for child in node.get('Plans', ()):
        yield from _plan_nodes(child)


class JourneyExploreQueryCostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg.reset()
        cls.engine = create_engine(pg.url(), connect_args={
            'options': '-c statement_timeout=30000 -c max_parallel_workers_per_gather=0 -c jit=off',
        })
        now = utcnow()
        with Session(cls.engine) as session:
            profile = models.UserProfile(
                name='Engineer',
                preferences={
                    'desired_roles': ['Software Engineer'],
                    'skills': ['Python', 'PostgreSQL'],
                    'search_area': {
                        'city': 'Berlin',
                        'latitude': 52.52,
                        'longitude': 13.405,
                        'radius_km': 50,
                        'country_code': 'DE',
                    },
                },
            )
            session.add(profile)
            session.commit()
            cls.profile_id = profile.id

        with cls.engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO companies(source, source_id, name, domain, website_url, country_code, state,
                                      latitude, longitude, career_status, crawl_priority, crawl_paused,
                                      irrelevant_checks, discovery_attempt_count, homepage_resolution_attempts,
                                      career_url_manual, size_evidence)
                SELECT 'qcost', 'c-' || g, 'CostCo ' || g || ' GmbH', 'costco' || g || '.de',
                       'https://costco' || g || '.de', 'DE', 'Berlin', 52.52, 13.405,
                       'jobs_extracted', 10, false, 0, 1, 0, false, '{}'::json
                  FROM generate_series(1, 50) g
            """))
            conn.execute(text("""
                INSERT INTO job_feeds(company_id, provider, feed_url, status, enabled, attempt_count,
                                      source_revision, source_config, pending_search_scopes)
                SELECT id, 'greenhouse', 'https://boards.invalid/' || id, 'parsed', true, 1,
                       1, '{}'::json, '[]'::json
                  FROM companies
            """))
            conn.execute(text("""
                INSERT INTO jobs(feed_id, employer_company_id, external_id, title, url, description,
                                 location_text, is_remote, work_arrangement, employment_type,
                                 date_posted, raw_metadata, enrichment, first_seen_at, last_seen_at,
                                 is_active, missing_complete_scans)
                SELECT ((g - 1) % 50) + 1,
                       ((g - 1) % 50) + 1,
                       'ext-' || g,
                       'Software Engineer #' || g,
                       'https://costco' || (((g - 1) % 50) + 1) || '.de/jobs/' || g,
                       repeat('Build reliable backend systems. ', 30),
                       'Berlin, Germany',
                       (g % 4 = 0),
                       CASE WHEN g % 4 = 0 THEN 'remote' ELSE 'hybrid' END,
                       'full_time',
                       to_char(now() - ((g % 30) || ' days')::interval, 'YYYY-MM-DD'),
                       '{}'::json,
                       '{}'::json,
                       now() - ((g % 90) || ' hours')::interval,
                       now(),
                       true,
                       0
                  FROM generate_series(1, 3000) g
            """))
            conn.execute(text("""
                INSERT INTO job_locations(job_id, label, latitude, longitude, precision, country_code)
                SELECT id, 'Berlin, Germany', 52.52, 13.405, 'city', 'DE'
                  FROM jobs
            """))
            # Jobs 2001..2100 are vacancy twins of jobs 1..100.
            conn.execute(text("""
                INSERT INTO job_vacancy_groups(job_id, vacancy_group_id)
                SELECT id, CASE WHEN id BETWEEN 2001 AND 2100 THEN id - 2000 ELSE id END
                  FROM jobs
            """))
            conn.execute(text("""
                INSERT INTO profile_job_matches(profile_id, job_id, match_score, match_tier,
                                                match_uncertain, explanation, score_version)
                SELECT :pid, id, 40 + (id % 60), 'recommended', false,
                       jsonb_build_object('score', 40 + (id % 60), 'fit_tier', 'recommended',
                                          'matched_skills', jsonb_build_array('Python')),
                       'v3:cost'
                  FROM jobs WHERE id <= 2500
            """), {'pid': cls.profile_id})
            # 1,000 tracked Journey applications (jobs 1..1000)
            conn.execute(text("""
                INSERT INTO job_applications(profile_id, job_id, status, previous_status, auto_created,
                                             created_at, updated_at)
                SELECT :pid, g,
                       CASE WHEN g <= 300 THEN 'new'
                            WHEN g <= 500 THEN 'open'
                            WHEN g <= 800 THEN 'waiting_for_reply'
                            ELSE 'not_interested' END,
                       CASE WHEN g > 300 THEN 'new' ELSE NULL END,
                       (g <= 300),
                       now() - '5 days'::interval,
                       now() - ((g % 24) || ' hours')::interval
                  FROM generate_series(1, 1000) g
            """), {'pid': cls.profile_id})
            # 300 applied momentum events (jobs 501..800)
            conn.execute(text("""
                INSERT INTO application_momentum_events(profile_id, job_id, event_type, source,
                                                        occurred_at, is_legacy)
                SELECT :pid, g, 'applied', 'radius',
                       now() - ((g % 60) || ' days')::interval, false
                  FROM generate_series(501, 800) g
            """), {'pid': cls.profile_id})
            # 30 stale documents (jobs 1..30) to exercise stale_journey_summary without N+1
            body = json.dumps({'schema_version': 1, 'language': 'en', 'template': 'classic-serif-v1',
                               'page_format': 'a4', 'header': {'name': 'Jane'}, 'sections': []})
            conn.execute(text("""
                INSERT INTO application_documents(profile_id, job_id, kind, version, language,
                                                  body, findings, origin, stale_inputs, created_at)
                SELECT :pid, g, 'cv', 1, 'en', CAST(:body AS jsonb), '[]'::jsonb, 'ai', true, now()
                  FROM generate_series(1, 30) g
            """), {'pid': cls.profile_id, 'body': body})
            # Matched emails and auto-applications
            conn.execute(text("""
                INSERT INTO application_emails(account_id, folder, uidvalidity, uid, from_address,
                                               subject, received_at, snippet, kind, state, job_id,
                                               created_at, updated_at)
                SELECT 'acct', 'INBOX', 1, g, 'hr@costco.de', 'Update #' || g,
                       now() - '1 hour'::interval, 'Thanks', 'acknowledgement', 'info', g, now(), now()
                  FROM generate_series(501, 550) g
            """))
            conn.execute(text("""
                INSERT INTO auto_applications(profile_id, job_id, vacancy_key, company_keys, channel,
                                              target, mode, state, attempts, send_attempted,
                                              documents, log, created_at, updated_at, sent_at)
                SELECT :pid, g, 'vk-' || g, ARRAY['costco'], 'email', 'hr@costco.de',
                       'live', 'sent', 1, true, '{}'::jsonb, '[]'::jsonb, now(), now(), now()
                  FROM generate_series(501, 550) g
            """), {'pid': cls.profile_id})

            # Materialize 3,000-row Explore snapshot
            conn.execute(text("INSERT INTO job_search_state(id) VALUES (1) ON CONFLICT DO NOTHING"))
            criteria = {
                'matching_version': api.MATCHING_VERSION,
                'geography_version': search_snapshots.WORK_LOCATION_GEOGRAPHY_VERSION,
                'freshness_bucket': int(now.timestamp() // search_snapshots.SEARCH_SNAPSHOT_FRESHNESS_BUCKET_SECONDS),
                'company_id': None, 'query': None,
                'latitude': 52.52, 'longitude': 13.405, 'radius_km': 50,
                'place': 'Berlin', 'country': 'DE', 'location_scope': 'area_remote',
                'work_style': 'all', 'state': None, 'employer_country': None, 'profiles': [],
            }
            skey = search_snapshots.search_key(1, criteria)
            chash = search_snapshots._search_criteria_hash(criteria)
            conn.execute(text("""
                INSERT INTO job_search_snapshots(key, generation, payload, criteria_hash, created_at, is_prewarmed)
                VALUES (:key, 1, CAST(:payload AS json), :chash, now(), true)
            """), {
                'key': skey, 'chash': chash,
                'payload': json.dumps({'criteria': criteria, 'location': {'city': 'Berlin'}}),
            })
            conn.execute(text("""
                INSERT INTO job_search_results(snapshot_key, job_id, scope, scope_uncertain,
                                               posted_rank, discovered_rank, title_sort, company_sort, remote_sort)
                SELECT :key, id, CAST(:scope AS json), false,
                       extract(epoch FROM first_seen_at), extract(epoch FROM first_seen_at),
                       lower(title), 'costco ' || ((id - 1) % 50 + 1), is_remote
                  FROM jobs
            """), {'key': skey, 'scope': '{"eligible":true,"match_kind":"in_area","unknowns":[]}'})

        with cls.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
            conn.execute(text('VACUUM (ANALYZE)'))

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def _measure(self, fn):
        statements, loaded_jobs = [], []

        def capture(_conn, _cursor, stmt, params, _ctx, many):
            if not many:
                statements.append((stmt, params))

        def on_load(_session, instance):
            if isinstance(instance, models.Job):
                loaded_jobs.append(instance.id)

        with Session(self.engine) as session:
            event.listen(self.engine, 'before_cursor_execute', capture)
            event.listen(session, 'loaded_as_persistent', on_load)
            try:
                result = fn(session)
            finally:
                event.remove(self.engine, 'before_cursor_execute', capture)
                event.remove(session, 'loaded_as_persistent', on_load)
            session.rollback()
        return result, statements, loaded_jobs

    def test_journey_list_avoids_n_plus_one_and_full_job_hydration(self):
        page, statements, loaded_jobs = self._measure(
            lambda s: api.list_applications(
                profile_ids=str(self.profile_id), statuses='new', q=None,
                sort='match', offset=0, limit=40, session=s,
            )
        )
        self.assertEqual(page['total'], 300)
        self.assertEqual(len(page['items']), 40)
        self.assertEqual(page['counts']['new'], 300)
        self.assertEqual(page['counts']['open'], 200)
        # Bounded SQL round-trips (no N+1 across 30 stale docs or 1,000 applications).
        self.assertLessEqual(len(statements), 22, f'Unexpectedly high query count: {len(statements)}')
        # Never hydrate all 1,000 Job ORM rows; only the 40 displayed rows + 30 stale docs.
        self.assertLessEqual(len(set(loaded_jobs)), 80, f'Hydrated too many Job ORM rows: {len(set(loaded_jobs))}')

    def test_explore_outside_journey_hides_direct_and_twins_with_bounded_cost(self):
        page, statements, loaded_jobs = self._measure(
            lambda s: api.list_jobs(
                latitude=52.52, longitude=13.405, radius_km=50, company_id=None, query=None,
                place='Berlin', country_code='DE', location_scope='area_remote', work_style='all',
                sort='match', profile_id=self.profile_id, journey='outside', offset=0, limit=40, session=s,
            )
        )
        # 3,000 jobs minus 1,000 directly tracked (1..1000) minus 100 vacancy twins (2001..2100) = 1,900.
        self.assertEqual(page['total'], 1900)
        self.assertEqual(len(page['items']), 40)
        returned_ids = {item['id'] for item in page['items']}
        self.assertFalse(returned_ids & set(range(1, 1001)))
        self.assertFalse(returned_ids & set(range(2001, 2101)))
        # Nearby case: application_counts still reflects tracked jobs + twins in the snapshot.
        self.assertEqual(page['application_counts']['new'], 400)  # 300 direct + 100 twins of 1..100
        self.assertEqual(page['application_counts']['open'], 200)
        self.assertLessEqual(len(statements), 16)
        self.assertLessEqual(len(set(loaded_jobs)), 45)

        # Nearby edge case: offset beyond total still reports the exact total cleanly.
        beyond, _, _ = self._measure(
            lambda s: api.list_jobs(
                latitude=52.52, longitude=13.405, radius_km=50, company_id=None, query=None,
                place='Berlin', country_code='DE', location_scope='area_remote', work_style='all',
                sort='match', profile_id=self.profile_id, journey='outside', offset=5000, limit=40, session=s,
            )
        )
        self.assertEqual(beyond['total'], 1900)
        self.assertEqual(beyond['items'], [])

    def test_job_detail_does_not_hydrate_employer_history_jobs(self):
        detail, statements, loaded_jobs = self._measure(
            lambda s: api.get_job(
                520, session=s, profile_id=self.profile_id, latitude=52.52, longitude=13.405,
                radius_km=50, place='Berlin', country_code='DE', include_analysis=False,
            )
        )
        self.assertEqual(detail['id'], 520)
        self.assertIsNotNone(detail['employer_history'])
        self.assertIsNotNone(detail['emails'])
        self.assertLessEqual(len(statements), 15, f'Unexpectedly high query count: {len(statements)}')
        # employer_history must use scalar projections rather than hydrating all 300 applied Job rows.
        self.assertLessEqual(len(set(loaded_jobs)), 3, f'Hydrated too many Job rows: {loaded_jobs}')

    def test_canonical_application_states_handles_indexed_collisions_and_unindexed_rows(self):
        with Session(self.engine) as session:
            # Add a colliding application on twin job 2001 (same vacancy_group_id=1 as job 1, which is auto_created 'new')
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=2001, status='interview', previous_status='new',
                auto_created=False, created_at=utcnow(), updated_at=utcnow() + timedelta(minutes=1),
            ))
            session.flush()
            states = applications.canonical_application_states(session, [self.profile_id], vacancy_group_ids={1})
            self.assertEqual(len(states), 1)
            self.assertEqual(states[0].job_id, 2001)
            self.assertEqual(states[0].status, 'interview')

            # Unindexed job (no JobVacancyGroup row) sharing URL with job 2 falls back and still deduplicates.
            feed = session.get(models.Job, 2).feed
            unindexed = models.Job(
                feed=feed, external_id='unindexed-dup', title='Software Engineer #2',
                url=session.get(models.Job, 2).url + '?utm_source=test',
                description='Duplicate copy', is_active=True,
            )
            session.add(unindexed)
            session.flush()
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=unindexed.id, status='open', previous_status='new',
                auto_created=False, created_at=utcnow(), updated_at=utcnow() + timedelta(minutes=2),
            ))
            session.flush()
            deduped = applications.canonical_application_states(session, [self.profile_id], job_ids={2, unindexed.id})
            self.assertEqual(len(deduped), 1)
            self.assertEqual(deduped[0].job_id, unindexed.id)
            self.assertEqual(deduped[0].status, 'open')
            session.rollback()


if __name__ == '__main__':
    unittest.main()
