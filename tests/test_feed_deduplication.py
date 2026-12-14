from __future__ import annotations

from datetime import timedelta
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from hiring_scraper.app import api, discovery_worker, employers
from hiring_scraper.app.feed_deduplication import (
    canonical_feed_descriptor,
    canonical_feed_key,
    canonical_feed_url,
    deduplicate_job_feeds,
)
from hiring_scraper.app.models import (
    AutoApplySendReceipt,
    Company,
    DiscoveryRun,
    Job,
    JobApplication,
    JobFeed,
    JobVacancyGroup,
    JobVacancyIdentity,
    UserProfile,
    utcnow,
)
from hiring_scraper.discovery import discover
from tests import pg


class _FixtureClient:
    def __init__(self, responses: dict[str, str]):
        self.responses = responses
        self.requests: list[str] = []

    def get(self, url: str, headers: dict | None = None):
        self.requests.append(url)
        body = self.responses.get(url)
        if body is None:
            return {"url": url, "final_url": url, "status": 404, "state": "http_error", "content_type": "text/html"}, b""
        content_type = "application/xml" if url.endswith("/xml") else "text/html"
        return {
            "url": url,
            "final_url": url,
            "status": 200,
            "state": "ok",
            "content_type": content_type,
        }, body.encode("utf-8")

    get_feed = get


class CanonicalFeedKeyTests(unittest.TestCase):
    def test_url_variants_collapse_to_same_key(self):
        base = canonical_feed_key(
            provider="html_jobs",
            feed_url="https://acme.example/karriere",
        )
        self.assertIsNotNone(base)
        variants = [
            "HTTPS://ACME.EXAMPLE:443/karriere/",
            "http://acme.example:80/karriere#openings",
            "https://acme.example/karriere?utm_source=osm&utm_medium=link",
            "https://acme.example./karriere/?gclid=abc&fbclid=xyz",
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                self.assertEqual(canonical_feed_key(provider="html_jobs", feed_url=variant), base)

    def test_html_provider_family_shares_canonical_key(self):
        keys = {
            canonical_feed_key(provider=provider, feed_url="https://acme.example/jobs/")
            for provider in ("html_jobs", "browser_html", "external_html", "schema_org")
        }
        self.assertEqual(len(keys), 1)
        rss_key = canonical_feed_key(provider="rss", feed_url="https://acme.example/jobs/")
        self.assertNotIn(rss_key, keys)

    def test_personio_unifies_de_and_com_for_same_tenant_while_preserving_posting_scopes(self):
        de_key = canonical_feed_key(
            provider="personio",
            feed_url="https://1komma5.jobs.personio.de/xml",
            board_url="https://1komma5.jobs.personio.de",
        )
        com_key = canonical_feed_key(
            provider="personio",
            feed_url="https://1KOMMA5.jobs.personio.com/xml/",
            board_url="https://1komma5.jobs.personio.com",
        )
        other_tenant = canonical_feed_key(
            provider="personio",
            feed_url="https://1nce.jobs.personio.de/xml",
            board_url="https://1nce.jobs.personio.de",
        )
        scope_a1 = canonical_feed_key(
            provider="personio",
            feed_url="https://1komma5.jobs.personio.de/xml",
            board_url="https://1komma5.jobs.personio.de/job/42",
            company_id=10,
        )
        scope_a2 = canonical_feed_key(
            provider="personio",
            feed_url="https://1komma5.jobs.personio.de/xml",
            board_url="https://1komma5.jobs.personio.de/job/99",
            company_id=10,
        )
        scope_b = canonical_feed_key(
            provider="personio",
            feed_url="https://1komma5.jobs.personio.de/xml",
            board_url="https://1komma5.jobs.personio.de/job/99",
            company_id=20,
        )
        self.assertEqual(de_key, com_key)
        self.assertNotEqual(de_key, other_tenant)
        self.assertNotEqual(de_key, scope_a1)
        self.assertEqual(scope_a1, scope_a2)
        self.assertNotEqual(scope_a1, scope_b)

    def test_lever_regions_location_filters_and_telekom_employers_stay_distinct(self):
        lever_us = canonical_feed_key(
            provider="lever",
            feed_url="https://api.lever.co/v0/postings/acme?limit=100&mode=json",
        )
        lever_us_reordered = canonical_feed_key(
            provider="lever",
            feed_url="https://api.lever.co/v0/postings/Acme?mode=json&limit=100",
        )
        lever_eu = canonical_feed_key(
            provider="lever",
            feed_url="https://api.eu.lever.co/v0/postings/acme?mode=json&limit=100",
        )
        self.assertEqual(lever_us, lever_us_reordered)
        self.assertNotEqual(lever_us, lever_eu)

        unfiltered = canonical_feed_key(
            provider="external_html",
            feed_url="https://board.example/jobs",
            source_config={},
        )
        berlin = canonical_feed_key(
            provider="external_html",
            feed_url="https://board.example/jobs",
            source_config={"location_filter": {"query": "Berlin", "radius_km": 35}},
        )
        munich = canonical_feed_key(
            provider="external_html",
            feed_url="https://board.example/jobs",
            source_config={"location_filter": {"query": "Munich", "radius_km": 35}},
        )
        self.assertNotEqual(unfiltered, berlin)
        self.assertNotEqual(berlin, munich)

        telekom_a = canonical_feed_key(
            provider="telekom",
            feed_url="https://careers.telekom.com/api/jobs-proxy/keyword_search?locale=de",
            company_id=1,
        )
        telekom_b = canonical_feed_key(
            provider="telekom",
            feed_url="https://careers.telekom.com/api/jobs-proxy/keyword_search?locale=de",
            company_id=2,
        )
        self.assertNotEqual(telekom_a, telekom_b)

    def test_excluded_feeds_have_no_canonical_key(self):
        self.assertIsNone(canonical_feed_key(provider="manual_job", feed_url="https://example.com/1"))
        self.assertIsNone(canonical_feed_key(
            provider="arbeitsagentur",
            feed_url="https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs",
            status="selected_search",
            company_source="arbeitsagentur",
        ))
        self.assertIsNone(canonical_feed_key(
            provider="personio",
            feed_url="https://acme.jobs.personio.de/xml",
            status="source_replaced",
        ))
        self.assertIsNone(canonical_feed_key(
            provider="personio",
            feed_url="https://acme.jobs.personio.de/xml",
            status="duplicate",
        ))
        managed_ba = canonical_feed_key(
            provider="arbeitsagentur",
            feed_url="https://www.arbeitsagentur.de/jobsuche/?adapter_query=abc123",
            source_config={"managed_adapter": True},
            company_source="managed_feed",
        )
        self.assertIsNotNone(managed_ba)
        self.assertEqual(canonical_feed_url("https://acme.example/jobs/?b=2&a=1"), "https://acme.example/jobs?a=1&b=2")
        self.assertIn("personio|acme", canonical_feed_descriptor(
            provider="personio", feed_url="https://acme.jobs.personio.com/xml",
        ))

    def test_discovery_fetches_personio_xml_once_when_site_links_both_de_and_com(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<workzag-jobs><position><id>101</id><name>Solar Engineer</name>"
            "<office>Hamburg</office><jobDescriptions><jobDescription>"
            "<name>Role</name><value>Build clean energy systems.</value>"
            "</jobDescription></jobDescriptions></position></workzag-jobs>"
        )
        client = _FixtureClient({
            "https://1komma5.example/": (
                '<a href="https://1komma5.jobs.personio.de/">Karriere DE</a>'
                '<a href="https://1komma5.jobs.personio.com/">Careers EN</a>'
            ),
            "https://1komma5.jobs.personio.de/xml": xml,
            "https://1komma5.jobs.personio.com/xml": xml,
        })
        result = discover({"name": "1KOMMA5°", "website": "https://1komma5.example/"}, client, max_pages=3)
        personio_boards = [board for board in result["boards"] if board.get("provider") == "personio"]
        self.assertEqual(len(personio_boards), 1)
        xml_fetches = [url for url in client.requests if url.endswith("/xml")]
        self.assertEqual(len(xml_fetches), 1)


class FeedDeduplicationDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)

    def _insert_raw_feed(self, session: Session, **values) -> int:
        defaults = {
            "provider": "personio",
            "status": "parsed",
            "enabled": True,
            "source_revision": 1,
            "attempt_count": 0,
            "source_config": {},
            "pending_search_scopes": [],
            "canonical_feed_key": None,
        }
        defaults.update(values)
        return int(session.execute(
            JobFeed.__table__.insert().values(**defaults).returning(JobFeed.id)
        ).scalar_one())

    def test_deduplicate_merges_duplicate_feeds_across_companies_and_is_idempotent(self):
        now = utcnow()
        earlier = now - timedelta(hours=20)
        with self.factory.begin() as session:
            c1 = Company(source="osm", source_id="node/1", name="1KOMMA5°", website_url="https://1komma5.com/")
            c2 = Company(source="osm", source_id="node/2", name="1KOMMA5°", website_url="https://1komma5grad.com/")
            c3 = Company(source="osm", source_id="node/3", name="1NCE", website_url="https://1nce.com/")
            ba1 = Company(source="arbeitsagentur", source_id="ba/1", name="BA Employer 1")
            ba2 = Company(source="arbeitsagentur", source_id="ba/2", name="BA Employer 2")
            session.add_all([c1, c2, c3, ba1, ba2])
            session.flush()

            f_old = self._insert_raw_feed(
                session, company_id=c1.id, provider="personio", tenant="1komma5",
                board_url="https://1komma5.jobs.personio.de",
                feed_url="https://1komma5.jobs.personio.de/xml",
                job_count=2, last_checked_at=earlier,
            )
            f_new = self._insert_raw_feed(
                session, company_id=c2.id, provider="personio", tenant="1komma5",
                board_url="https://1komma5.jobs.personio.com",
                feed_url="https://1komma5.jobs.personio.com/xml",
                job_count=3, last_checked_at=now,
            )
            f_other = self._insert_raw_feed(
                session, company_id=c3.id, provider="personio", tenant="1nce",
                board_url="https://1nce.jobs.personio.de",
                feed_url="https://1nce.jobs.personio.de/xml",
                job_count=1, last_checked_at=earlier,
            )
            f_ba1 = self._insert_raw_feed(
                session, company_id=ba1.id, provider="arbeitsagentur", tenant="ba/1",
                board_url="https://www.arbeitsagentur.de/jobsuche/",
                feed_url="https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs",
                status="selected_search",
            )
            f_ba2 = self._insert_raw_feed(
                session, company_id=ba2.id, provider="arbeitsagentur", tenant="ba/2",
                board_url="https://www.arbeitsagentur.de/jobsuche/",
                feed_url="https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs",
                status="selected_search",
            )

            session.add_all([
                Job(feed_id=f_old, external_id="shared-1", title="Engineer", url="https://1komma5.jobs.personio.de/job/1", last_seen_at=earlier),
                Job(feed_id=f_old, external_id="only-old", title="Legacy Role", url="https://1komma5.jobs.personio.de/job/9", is_active=False, closed_at=earlier, last_seen_at=earlier),
                Job(feed_id=f_new, external_id="shared-1", title="Engineer", url="https://1komma5.jobs.personio.com/job/1", last_seen_at=now),
                Job(feed_id=f_new, external_id="only-new", title="New Role", url="https://1komma5.jobs.personio.com/job/2", last_seen_at=now),
                Job(feed_id=f_other, external_id="1nce-1", title="IoT Engineer", url="https://1nce.jobs.personio.de/job/1", last_seen_at=earlier),
            ])

        with self.factory() as session:
            dry = deduplicate_job_feeds(session, dry_run=True)
            self.assertEqual(dry["duplicate_groups"], 1)
            self.assertEqual(dry["feeds_deleted"], 1)
            self.assertEqual(dry["jobs_reparented"], 1)
            self.assertEqual(dry["jobs_deleted"], 1)

        with self.factory.begin() as session:
            result = deduplicate_job_feeds(session, dry_run=False)
            self.assertEqual(result["duplicate_groups"], 1)
            self.assertEqual(result["feeds_deleted"], 1)
            self.assertEqual(result["feeds_retired"], 0)
            self.assertEqual(result["jobs_reparented"], 1)
            self.assertEqual(result["jobs_deleted"], 1)

        with self.factory.begin() as session:
            second = deduplicate_job_feeds(session, dry_run=False)
            self.assertEqual(second["duplicate_groups"], 0)
            self.assertEqual(second["feeds_deleted"], 0)
            self.assertEqual(second["jobs_deleted"], 0)

            remaining_ids = set(session.scalars(select(JobFeed.id)).all())
            self.assertEqual(remaining_ids, {f_new, f_other, f_ba1, f_ba2})
            winner_ext_ids = set(session.scalars(select(Job.external_id).where(Job.feed_id == f_new)).all())
            self.assertEqual(winner_ext_ids, {"shared-1", "only-new", "only-old"})
            winner = session.get(JobFeed, f_new)
            self.assertEqual(winner.job_count, 2)
            self.assertIsNotNone(winner.canonical_feed_key)

    def test_protected_user_jobs_and_vacancy_groups_survive_deduplication(self):
        now = utcnow()
        earlier = now - timedelta(hours=12)
        with self.factory.begin() as session:
            profile = UserProfile(name="Applicant", preferences={})
            c1 = Company(source="osm", source_id="node/10", name="Acme")
            c2 = Company(source="managed_feed", source_id="managed/11", name="Acme Managed")
            session.add_all([profile, c1, c2])
            session.flush()

            f_loser = self._insert_raw_feed(
                session, company_id=c1.id, provider="personio",
                board_url="https://acme.jobs.personio.de",
                feed_url="https://acme.jobs.personio.de/xml",
                job_count=3, last_checked_at=earlier,
            )
            f_winner = self._insert_raw_feed(
                session, company_id=c2.id, provider="personio",
                board_url="https://acme.jobs.personio.de",
                feed_url="https://acme.jobs.personio.de/xml",
                job_count=3, last_checked_at=now,
            )

            j_loser_swap = Job(feed_id=f_loser, external_id="swap-me", title="Backend", url="https://acme.jobs.personio.de/job/1", last_seen_at=earlier)
            j_winner_swap = Job(feed_id=f_winner, external_id="swap-me", title="Backend", url="https://acme.jobs.personio.de/job/1", last_seen_at=now)
            j_loser_vg = Job(feed_id=f_loser, external_id="vg-root", title="Frontend", url="https://acme.jobs.personio.de/job/2", last_seen_at=earlier)
            j_winner_vg = Job(feed_id=f_winner, external_id="vg-root", title="Frontend", url="https://acme.jobs.personio.de/job/2", last_seen_at=now)
            j_loser_both = Job(feed_id=f_loser, external_id="both-protected", title="Data", url="https://acme.jobs.personio.de/job/3", last_seen_at=earlier)
            j_winner_both = Job(feed_id=f_winner, external_id="both-protected", title="Data", url="https://acme.jobs.personio.de/job/3", last_seen_at=now)
            session.add_all([j_loser_swap, j_winner_swap, j_loser_vg, j_winner_vg, j_loser_both, j_winner_both])
            session.flush()

            session.add(JobApplication(profile_id=profile.id, job_id=j_loser_swap.id, status="waiting_for_reply", auto_created=False))
            session.add(JobVacancyGroup(job_id=j_loser_vg.id, vacancy_group_id=j_loser_vg.id))
            session.add(JobVacancyGroup(job_id=j_winner_vg.id, vacancy_group_id=j_loser_vg.id))
            session.add(JobVacancyIdentity(key_hash="a" * 64, vacancy_group_id=j_loser_vg.id))
            session.add(AutoApplySendReceipt(job_id=j_loser_both.id))
            session.add(AutoApplySendReceipt(job_id=j_winner_both.id))
            session.flush()
            ids = (f_loser, f_winner, j_loser_swap.id, j_winner_swap.id, j_loser_vg.id, j_winner_vg.id, j_loser_both.id, j_winner_both.id)

        f_loser, f_winner, j_loser_swap_id, j_winner_swap_id, j_loser_vg_id, j_winner_vg_id, j_loser_both_id, j_winner_both_id = ids
        with self.factory.begin() as session:
            summary = deduplicate_job_feeds(session, dry_run=False)
            self.assertEqual(summary["duplicate_groups"], 1)
            self.assertEqual(summary["feeds_retired"], 1)
            self.assertEqual(summary["feeds_deleted"], 0)

        with self.factory() as session:
            swapped = session.get(Job, j_loser_swap_id)
            self.assertIsNotNone(swapped)
            self.assertEqual(swapped.feed_id, f_winner)
            self.assertIsNone(session.get(Job, j_winner_swap_id))

            self.assertIsNone(session.get(Job, j_loser_vg_id))
            self.assertEqual(session.get(JobVacancyGroup, j_winner_vg_id).vacancy_group_id, j_winner_vg_id)
            self.assertEqual(session.get(JobVacancyIdentity, "a" * 64).vacancy_group_id, j_winner_vg_id)

            self.assertIsNotNone(session.get(Job, j_loser_both_id))
            self.assertIsNotNone(session.get(Job, j_winner_both_id))
            retired = session.get(JobFeed, f_loser)
            self.assertFalse(retired.enabled)
            self.assertEqual(retired.status, "duplicate")
            self.assertIsNone(retired.next_scan_at)
            self.assertIsNone(retired.canonical_feed_key)

            listed = api.list_feeds(session=session)
            self.assertEqual([item["id"] for item in listed["items"]], [f_winner])
            with self.assertRaises(HTTPException) as err:
                api.update_managed_feed(f_loser, api.ManagedFeedUpdate(enabled=True), session=session)
            self.assertEqual(err.exception.status_code, 409)

    def test_write_sites_prevent_creating_duplicate_feeds_across_companies(self):
        now = utcnow()
        with self.factory.begin() as session:
            c1 = Company(source="osm", source_id="w/1", name="1KOMMA5°", website_url="https://1komma5.com/", career_url="https://1komma5.com/karriere", career_status="career_page_found")
            c2 = Company(source="osm", source_id="w/2", name="1KOMMA5° Branch", website_url="https://1komma5grad.com/", career_url="https://1komma5.com/karriere/", career_status="career_page_found")
            session.add_all([c1, c2])
            session.flush()
            c1_id, c2_id = c1.id, c2.id

            existing = JobFeed(
                company_id=c1_id, provider="personio", tenant="1komma5",
                board_url="https://1komma5.jobs.personio.de",
                feed_url="https://1komma5.jobs.personio.de/xml",
                status="parsed", enabled=True, next_scan_at=now + timedelta(hours=6),
            )
            session.add(existing)
            session.flush()

            registered = employers._register_direct_feed(session, c2, "https://1komma5.jobs.personio.com/", now)
            self.assertTrue(registered)
            self.assertEqual(session.scalar(select(JobFeed.id).where(JobFeed.company_id == c2_id)), None)

            run = DiscoveryRun(company_id=c2_id, started_at=now, status="running")
            session.add(run)
            session.flush()
            run_id = run.id

        with patch.object(discovery_worker, "SessionLocal", self.factory):
            discovery_worker._persist_discovery(
                c2_id,
                run_id,
                {
                    "status": "jobs_feed_found",
                    "pages": [],
                    "boards": [{
                        "provider": "personio",
                        "tenant": "1komma5",
                        "board_url": "https://1komma5.jobs.personio.com",
                        "feed_url": "https://1komma5.jobs.personio.com/xml",
                        "feed_state": "parsed",
                        "complete": True,
                        "jobs": [{"id": "42", "title": "Solar Tech", "url": "https://1komma5.jobs.personio.com/job/42"}],
                    }],
                },
            )

        with self.factory.begin() as session:
            personio_feeds = session.scalars(select(JobFeed).where(JobFeed.provider == "personio")).all()
            self.assertEqual(len(personio_feeds), 1)
            self.assertEqual(personio_feeds[0].company_id, c1_id)

            discovery_worker._register_known_career_pages(session, now, [c1_id, c2_id])
            html_feeds = session.scalars(select(JobFeed).where(JobFeed.provider == "html_jobs")).all()
            self.assertEqual(len(html_feeds), 1)

        with self.factory() as session:
            with self.assertRaises(HTTPException) as err:
                api.create_managed_feed(
                    api.ManagedFeedCreate(
                        company_id=c2_id,
                        provider="ats",
                        feed_url="https://1komma5.jobs.personio.com/",
                    ),
                    session=session,
                )
            self.assertEqual(err.exception.status_code, 409)

        with self.factory.begin() as session:
            with self.assertRaises(IntegrityError):
                session.add(JobFeed(
                    company_id=c2_id, provider="personio", tenant="1komma5",
                    board_url="https://1komma5.jobs.personio.com",
                    feed_url="https://1komma5.jobs.personio.com/xml",
                    status="parsed", enabled=True,
                ))
                session.flush()


class FeedDeduplicationMigrationTests(unittest.TestCase):
    def setUp(self):
        base = make_url(pg.url())
        self.name = f"{base.database}_feed_dedup_{uuid4().hex[:8]}"
        self.admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with self.admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{self.name}" TEMPLATE template0'))
        self.addCleanup(self.drop)
        self.target = base.set(database=self.name).render_as_string(hide_password=False)
        self.config = Config()
        self.config.set_main_option("script_location", "hiring_scraper/app/migrations")
        self.config.set_main_option("sqlalchemy.url", self.target)

    def drop(self):
        with self.admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)'))
        self.admin.dispose()

    def test_migration_0061_deduplicates_existing_feeds_and_enforces_unique_index(self):
        with patch.dict(os.environ, {"DATABASE_URL": self.target}):
            command.upgrade(self.config, "0060_manual_recovery")
            engine = create_engine(self.target)
            try:
                with engine.begin() as connection:
                    c1 = connection.execute(text(
                        "INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count) "
                        "VALUES ('osm', '1', '1KOMMA5°', 'jobs_feed_found', 0) RETURNING id"
                    )).scalar_one()
                    c2 = connection.execute(text(
                        "INSERT INTO companies (source, source_id, name, career_status, discovery_attempt_count) "
                        "VALUES ('osm', '2', '1KOMMA5°', 'jobs_feed_found', 0) RETURNING id"
                    )).scalar_one()
                    f1 = connection.execute(text(
                        "INSERT INTO job_feeds (company_id, provider, tenant, board_url, feed_url, status, enabled, attempt_count, job_count, last_checked_at) "
                        "VALUES (:cid, 'personio', '1komma5', 'https://1komma5.jobs.personio.de', 'https://1komma5.jobs.personio.de/xml', 'parsed', TRUE, 0, 1, now() - interval '1 day') RETURNING id"
                    ), {"cid": c1}).scalar_one()
                    f2 = connection.execute(text(
                        "INSERT INTO job_feeds (company_id, provider, tenant, board_url, feed_url, status, enabled, attempt_count, job_count, last_checked_at) "
                        "VALUES (:cid, 'personio', '1komma5', 'https://1komma5.jobs.personio.de', 'https://1komma5.jobs.personio.de/xml', 'parsed', TRUE, 0, 2, now()) RETURNING id"
                    ), {"cid": c2}).scalar_one()
                    connection.execute(text(
                        "INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, enrichment, first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                        "VALUES (:fid, 'job-1', 'Role 1', 'https://1komma5.jobs.personio.de/job/1', FALSE, '{}', '{}', now(), now() - interval '1 day', TRUE, 0)"
                    ), {"fid": f1})
                    connection.execute(text(
                        "INSERT INTO jobs (feed_id, external_id, title, url, is_remote, raw_metadata, enrichment, first_seen_at, last_seen_at, is_active, missing_complete_scans) "
                        "VALUES (:fid, 'job-1', 'Role 1', 'https://1komma5.jobs.personio.de/job/1', FALSE, '{}', '{}', now(), now(), TRUE, 0), "
                        "(:fid, 'job-2', 'Role 2', 'https://1komma5.jobs.personio.de/job/2', FALSE, '{}', '{}', now(), now(), TRUE, 0)"
                    ), {"fid": f2})

                command.upgrade(self.config, "head")

                with engine.connect() as connection:
                    feeds = connection.execute(text(
                        "SELECT id, canonical_feed_key FROM job_feeds ORDER BY id"
                    )).all()
                    self.assertEqual(len(feeds), 1)
                    self.assertEqual(feeds[0][0], f2)
                    self.assertIsNotNone(feeds[0][1])
                    job_count = connection.execute(text("SELECT COUNT(*) FROM jobs")).scalar_one()
                    self.assertEqual(job_count, 2)

                command.downgrade(self.config, "0060_manual_recovery")
                command.upgrade(self.config, "head")
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
