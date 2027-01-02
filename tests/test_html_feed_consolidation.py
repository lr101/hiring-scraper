import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import func, select, update
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import applications, discovery_worker, html_feed_consolidation as cleanup, worker
from hiring_scraper.app.models import (
    Company, DiscoveryRun, Job, JobApplication, JobFeed, ScanRun, UserProfile, utcnow,
)
from hiring_scraper.ats import fetch_feed, parse_feed
from hiring_scraper.discovery import discover
from hiring_scraper.feed_pages import canonical_page_url, classify_feed_page
from hiring_scraper.html_jobs import extract_html_jobs
from tests import pg


HOST = "https://acme.example"
SMALL_LISTINGS = (
    HOST + "/karriere/jobs/offene-stellen",
    "https://www.fc-union-berlin.de/de/jobs/teilzeit-86uR",
    "https://www.allguth.de/jobs/zentrale/",
    "https://www.agenturadmin.de/jobs/ausbildung2025/",
    "https://tlf.thueringen.de/stellenangebote/extern",
)
TITLES = ("Senior Engineer", "Product Designer", "Sales Manager", "Data Analyst", "Marketing Manager")


class FixtureClient:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url):
        body = self.pages.get(url)
        metadata = {"url": url, "final_url": url, "content_type": "text/html"}
        if body is None:
            return {**metadata, "status": 404, "state": "http_error"}, b""
        return {**metadata, "status": 200, "state": "ok"}, body.encode()


def listing(*jobs, next_url=None):
    cards = "".join(f'<article><a href="{url}">{title}</a><p>Vollzeit in Mainz. Jetzt bewerben.</p></article>'
                    for url, title in jobs)
    next_link = f'<a rel="next" href="{next_url}">Weiter</a>' if next_url else ""
    return f"<h1>Karriere</h1><h2>Offene Stellen</h2>{cards}{next_link}"


def posting(url, title, extra=""):
    schema = json.dumps({"@type": "JobPosting", "title": title, "url": url,
                         "description": "Deliver and maintain public services.", "datePosted": "2026-01-01"})
    return f'<h1>{title}</h1><script type="application/ld+json">{schema}</script>{extra}'


def posting_urls(count=5):
    return [(HOST + f"/stellenangebot/{title.lower().replace(' ', '-')}/{index}", title)
            for index, title in enumerate(TITLES[:count])]


def html_boards(pages, *, website=HOST + "/", name="Acme"):
    result = discover({"name": name, "website": website}, FixtureClient(pages))
    return [board for board in result["boards"] if board["provider"] == "html_jobs"]


class ClassifierTests(unittest.TestCase):
    def test_posting_needs_content_evidence(self):
        page = HOST + "/stellenangebot/engineer/1"
        self.assertEqual(classify_feed_page(page, job_urls={canonical_page_url(page + "/")}, job_count=1), "posting")
        self.assertEqual(classify_feed_page(page, classification="jobposting", jobposting_count=1, job_count=1),
                         "posting")
        self.assertEqual(classify_feed_page(page, listed_job_urls={canonical_page_url(page)}), "posting")
        # A detail-looking route alone, two postings, or two distinct job URLs are a listing.
        self.assertEqual(classify_feed_page(page, job_urls={canonical_page_url(HOST + "/apply")}, job_count=1),
                         "listing")
        self.assertEqual(classify_feed_page(page, classification="jobposting", jobposting_count=2, job_count=1),
                         "listing")
        two = {canonical_page_url(page), canonical_page_url(HOST + "/stellenangebot/designer/2")}
        self.assertEqual(classify_feed_page(page, job_urls=two, job_count=2, listed_job_urls=two), "listing")


class DiscoveryFoldingTests(unittest.TestCase):
    def test_listing_with_five_posting_pages_is_one_board(self):
        career = HOST + "/karriere/jobs"
        rows = posting_urls()
        pages = {HOST + "/": f'<a href="{career}">Karriere</a>', career: listing(*rows)}
        pages.update({url: posting(url, title) for url, title in rows})
        board, = html_boards(pages)
        self.assertEqual(board["feed_url"], career)
        self.assertEqual(board["html_page_kind"], "listing")
        self.assertTrue(board["complete"])
        self.assertEqual({job["url"] for job in board["jobs"]}, {url for url, _ in rows})
        self.assertEqual({job["raw_metadata"]["source_page_url"] for job in board["jobs"]}, {career})
        self.assertTrue(all("public services" in job.get("description", "") for job in board["jobs"]))

    def test_postings_not_on_the_listing_keep_their_own_boards(self):
        # Folding them would leave jobs no scan refreshes and make the listing partial.
        career = HOST + "/karriere/jobs"
        rows = posting_urls()
        links = "".join(f'<a href="{url}">Stellenangebot</a>' for url, _ in rows[3:])
        pages = {HOST + "/": f'<a href="{career}">Karriere</a>', career: listing(*rows[:3])}
        pages.update({url: posting(url, title) for url, title in rows})
        pages[rows[0][0]] = posting(*rows[0], extra=links)
        boards = {board["feed_url"]: board for board in html_boards(pages)}
        self.assertEqual(set(boards), {career, *(url for url, _ in rows[3:])})
        self.assertTrue(boards[career]["complete"])
        self.assertEqual({job["url"] for job in boards[career]["jobs"]}, {url for url, _ in rows[:3]})
        self.assertEqual({job["raw_metadata"]["source_page_url"] for job in boards[career]["jobs"]}, {career})
        for url, _ in rows[3:]:
            self.assertEqual([job["url"] for job in boards[url]["jobs"]], [url])

    def test_page_with_several_jobs_sharing_its_url_is_a_listing(self):
        # Microdata listings without per-job URLs give every job the page URL.
        page = HOST + "/karriere/ausbildung"
        self.assertEqual(classify_feed_page(page, job_urls={canonical_page_url(page)}, job_count=2), "listing")

    def test_posting_without_listing_ancestor_keeps_its_own_board(self):
        detail = HOST + "/stellenanzeige/engineer-j16008.html"
        apply_url = "https://apply.example/engineer"
        board, = html_boards({HOST + "/": f'<a href="{detail}">Karriere: Senior Engineer</a>',
                              detail: posting(apply_url, "Senior Engineer")})
        self.assertEqual((board["feed_url"], board["html_page_kind"]), (detail, "posting"))
        self.assertEqual([job["url"] for job in board["jobs"]], [apply_url])
        self.assertEqual(board["jobs"][0]["raw_metadata"]["source_page_url"], detail)

    def test_small_listings_with_detail_looking_urls_stay_listings(self):
        for url in SMALL_LISTINGS:
            for count in (2, 3):
                with self.subTest(url=url, count=count):
                    cards = [(f"/job/{title.lower().replace(' ', '-')}", title) for title in TITLES[:count]]
                    board, = html_boards({url: listing(*cards)}, website=url)
                    self.assertEqual((board["feed_url"], board["html_page_kind"]), (url, "listing"))
                    self.assertEqual(board["job_count"], count)

    def test_companies_sharing_a_homepage_register_no_homepage_feed(self):
        home = HOST + "/"
        for index in range(2):
            url = HOST + f"/stellenangebot/role-{index}"
            with self.subTest(company=index):
                board, = html_boards({home: f'<a href="{url}">Karriere</a>', url: posting(url, "Senior Engineer")},
                                     name=f"Branch {index}")
                self.assertEqual(board["feed_url"], url)


class PostingCadenceParseTests(unittest.TestCase):
    def test_single_posting_is_an_expected_partial_read(self):
        page = HOST + "/stellenangebot/engineer/1"
        for body in (posting(page, "Senior Engineer"), posting("https://apply.example/1", "Senior Engineer")):
            parsed = parse_feed("html_jobs", body.encode(), page)
            self.assertFalse(parsed["complete"])
            self.assertTrue(parsed.get("expected_partial"))
        partial = parse_feed("html_jobs", listing(("/job/a", "Senior Engineer"), ("/job/b", "Data Analyst"),
                                                  next_url="?seite=2").encode(), HOST + "/jobs")
        self.assertFalse(partial["complete"])
        self.assertNotIn("expected_partial", partial)


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        self.factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def company(self, session, name, career=None, website=None):
        company = Company(name=name, source="osm", source_id=name, career_url=career, website_url=website)
        session.add(company)
        session.flush()
        return company

    def feed(self, session, company, url, **kwargs):
        fields = {"provider": "html_jobs", "status": "parsed", "next_scan_at": utcnow(), **kwargs}
        feed = JobFeed(company_id=company.id, board_url=url, feed_url=url, **fields)
        session.add(feed)
        session.flush()
        return feed

    def job(self, session, feed, url, external_id, title="Senior Engineer", **kwargs):
        job = Job(feed_id=feed.id, title=title, url=url, external_id=external_id, **kwargs)
        session.add(job)
        session.flush()
        return job

    def persist_scan(self, feed_id, url, pages, metadata=None):
        metadata_, body = fetch_feed(FixtureClient(pages), "html_jobs", url, url)
        metadata_.update(metadata or {})
        with self.factory.begin() as session:
            run = ScanRun(feed_id=feed_id, status="running")
            session.add(run)
            session.flush()
            run_id = run.id
        with patch.object(worker, "SessionLocal", self.factory):
            worker._persist_result(feed_id, run_id, metadata_, body)

    def persist_discovery(self, company_id, pages):
        with self.factory.begin() as session:
            company = session.get(Company, company_id)
            result = discover({"name": company.name, "website": company.website_url}, FixtureClient(pages))
            session.add(run := DiscoveryRun(company_id=company.id, status="running"))
            session.flush()
            run_id = run.id
        with patch.object(discovery_worker, "SessionLocal", self.factory):
            return discovery_worker._persist_discovery(company_id, run_id, result)

    def state(self, job_id):
        with self.factory() as session:
            job = session.get(Job, job_id)
            return job.is_active, job.missing_complete_scans


@patch.object(applications, 'JOB_CLOSE_MIN_MISSING_HOURS', 0)
class ClosureOwnershipTests(DatabaseCase):
    career = HOST + "/jobs"
    detail = HOST + "/stellenangebot/folded/1"

    def setUp(self):
        super().setUp()
        # The id the listing card yields, so the folded row is the same job when listed.
        card, = [job for job in extract_html_jobs(self.page((self.detail, "Werkstudent Marketing"))[self.career],
                                                  self.career)["jobs"] if job["url"] == self.detail]
        with self.factory.begin() as session:
            company = self.company(session, "Acme", self.career, website=HOST + "/")
            feed = self.feed(session, company, self.career)
            self.folded = self.job(session, feed, self.detail, card["id"], title="Werkstudent Marketing",
                                   raw_metadata={"source_page_url": self.detail}).id
            self.legacy = self.job(session, feed, HOST + "/job/legacy", "legacy", title="Legacy Role").id
            self.listed = self.job(session, feed, HOST + "/job/listed", "listed", title="Listed Role",
                                   raw_metadata={"source_page_url": self.career + "/"}).id
            self.company_id, self.feed_id = company.id, feed.id

    def page(self, *extra):
        return {self.career: listing(("/job/engineer", "Senior Engineer"), ("/job/designer", "Product Designer"),
                                     *extra)}

    def test_complete_listing_scans_close_only_jobs_the_listing_owns(self):
        for count in (1, 2):
            self.persist_scan(self.feed_id, self.career, self.page())
            self.assertEqual(self.state(self.folded), (True, 0))
            self.assertEqual(self.state(self.legacy), (count == 1, count))
            self.assertEqual(self.state(self.listed), (count == 1, count))
        with self.factory() as session:
            stamped = {job.url: job.raw_metadata.get("source_page_url") for job in session.get(JobFeed, self.feed_id).jobs}
        self.assertEqual(stamped[HOST + "/job/engineer"], self.career)

    def test_per_request_redirect_targets_neither_block_closure_nor_rewrite_jobs(self):
        # Career sites that redirect to ?sid=… must still close dropped jobs like main.
        self.persist_scan(self.feed_id, self.career, self.page(("/job/dropped", "Werkstudent Vertrieb")),
                          metadata={"final_url": self.career + "?sid=1"})
        with self.factory() as session:
            dropped = session.scalar(select(Job.id).where(Job.url == HOST + "/job/dropped"))
            engineer = session.scalar(select(Job).where(Job.url == HOST + "/job/engineer"))
            stamped = engineer.raw_metadata, engineer.source_content_hash
        self.assertEqual(stamped[0]["source_page_url"], self.career)
        for count in (1, 2):
            self.persist_scan(self.feed_id, self.career, self.page(),
                              metadata={"final_url": self.career + f"?sid={count + 1}"})
            self.assertEqual(self.state(dropped), (count == 1, count))
        with self.factory() as session:
            engineer = session.scalar(select(Job).where(Job.url == HOST + "/job/engineer"))
            self.assertEqual((engineer.raw_metadata, engineer.source_content_hash), stamped)

    def test_folded_job_seen_on_the_listing_becomes_closable(self):
        self.persist_scan(self.feed_id, self.career, self.page((self.detail, "Werkstudent Marketing")))
        with self.factory() as session:
            job, = session.scalars(select(Job).where(Job.url == self.detail))
            self.assertEqual((job.id, job.raw_metadata["source_page_url"]), (self.folded, self.career))
        for count in (1, 2):
            self.persist_scan(self.feed_id, self.career, self.page())
            self.assertEqual(self.state(self.folded), (count == 1, count))

    def test_discovery_complete_path_respects_page_ownership(self):
        home = HOST + "/"
        for count in (1, 2):
            self.persist_discovery(self.company_id, {home: f'<a href="{self.career}">Karriere</a>', **self.page()})
            self.assertEqual(self.state(self.folded), (True, 0))
            self.assertEqual(self.state(self.listed), (count == 1, count))


class PostingCadenceTests(DatabaseCase):
    def scheduled_in(self, feed_id):
        with self.factory() as session:
            feed = session.get(JobFeed, feed_id)
            return feed.status, feed.last_error, feed.next_scan_at - utcnow()

    def test_posting_feed_uses_the_normal_cadence_and_partial_listing_retries_hourly(self):
        detail = HOST + "/stellenangebot/engineer/1"
        career = HOST + "/jobs"
        with self.factory.begin() as session:
            company = self.company(session, "Acme")
            posting_feed = self.feed(session, company, detail, status="incomplete")
            listing_feed = self.feed(session, company, career)
            posting_id, listing_id = posting_feed.id, listing_feed.id
        self.persist_scan(posting_id, detail, {detail: posting(detail, "Senior Engineer")})
        status, error, due = self.scheduled_in(posting_id)
        self.assertEqual((status, error), ("incomplete", None))
        self.assertGreater(due, timedelta(hours=2))
        with self.factory() as session:
            job, = session.get(JobFeed, posting_id).jobs
            self.assertTrue(job.is_active)
        # An unchanged reply keeps the posting cadence.
        self.persist_scan(posting_id, detail, {}, metadata={"state": "not_modified", "status": 304})
        self.assertGreater(self.scheduled_in(posting_id)[2], timedelta(hours=2))

        self.persist_scan(listing_id, career, {career: listing(("/job/a", "Senior Engineer"),
                                                               ("/job/b", "Data Analyst"), next_url="?seite=2")})
        status, error, due = self.scheduled_in(listing_id)
        self.assertEqual(status, "incomplete")
        self.assertIsNotNone(error)
        self.assertLess(due, timedelta(hours=1, minutes=16))
        self.persist_scan(listing_id, career, {}, metadata={"state": "not_modified", "status": 304})
        self.assertLess(self.scheduled_in(listing_id)[2], timedelta(hours=1, minutes=16))


class CleanupTests(DatabaseCase):
    career = HOST + "/karriere/jobs"

    def accurat(self, session, *, count=5, career=None, active_detail=False):
        """A listing whose active cards link to posting feeds; their own rows are closed by default."""
        company = self.company(session, "Accurat", career if career is not None else self.career)
        target = self.feed(session, company, self.career)
        sources = []
        for index, (url, title) in enumerate(posting_urls(count)):
            self.job(session, target, url, f"card-{index}", title=title, raw_metadata={"source_page_url": self.career})
            source = self.feed(session, company, url, status="incomplete")
            self.job(session, source, url, f"detail-{index}", title=title, raw_metadata={"source_page_url": url},
                     is_active=active_detail)
            sources.append(source.id)
        return company, target, sources

    def run_cleanup(self, **kwargs):
        with self.factory() as session:
            return cleanup.consolidate_html_feeds(session, **kwargs)

    def jobs_snapshot(self):
        with self.factory() as session:
            return session.execute(select(Job.id, Job.feed_id, Job.external_id, Job.url, Job.raw_metadata,
                                          Job.is_active, Job.missing_complete_scans).order_by(Job.id)).all()

    def feeds_snapshot(self):
        with self.factory() as session:
            return session.execute(select(JobFeed.id, JobFeed.status, JobFeed.enabled, JobFeed.next_scan_at,
                                          JobFeed.last_error).order_by(JobFeed.id)).all()

    def enabled(self, *feed_ids):
        with self.factory() as session:
            return [session.get(JobFeed, feed_id).enabled for feed_id in feed_ids]

    def test_dead_linked_postings_are_retired_and_jobs_stay_untouched(self):
        with self.factory.begin() as session:
            _, target, sources = self.accurat(session)
            session.add(profile := UserProfile(name="Applicant", preferences={}))
            session.flush()
            first_job = session.scalar(select(Job.id).where(Job.feed_id == sources[0]))
            session.add(JobApplication(job_id=first_job, profile_id=profile.id, status="interview"))
            target_id = target.id
        jobs, feeds = self.jobs_snapshot(), self.feeds_snapshot()
        report = self.run_cleanup()
        self.assertEqual(report["feeds_to_retire"], 5)
        self.assertEqual(report["postings_self_reference"], 5)
        self.assertEqual((jobs, feeds), (self.jobs_snapshot(), self.feeds_snapshot()))
        self.assertEqual(self.run_cleanup(dry_run=False)["feeds_to_retire"], 5)
        self.assertEqual(jobs, self.jobs_snapshot())
        with self.factory() as session:
            for feed_id in sources:
                feed = session.get(JobFeed, feed_id)
                self.assertEqual((feed.status, feed.enabled, feed.next_scan_at), ("source_replaced", False, None))
                self.assertIn(f"listing feed {target_id}", feed.last_error)
            self.assertTrue(session.get(JobFeed, target_id).enabled)
            self.assertEqual(session.scalar(select(JobApplication.status)), "interview")
        self.assertEqual(self.run_cleanup(dry_run=False)["feeds_to_retire"], 0)

    def test_postings_repeated_by_the_listing_are_merged_unless_you_used_them(self):
        with self.factory.begin() as session:
            _, target, live = self.accurat(session, count=3, active_detail=True)
            session.add(profile := UserProfile(name="Applicant", preferences={}))
            session.flush()
            jobs = {job.external_id: job for job in session.scalars(select(Job))}
            session.add(JobApplication(job_id=jobs["detail-0"].id, profile_id=profile.id, status="interview"))
            session.add(JobApplication(job_id=jobs["detail-1"].id, profile_id=profile.id, status="new",
                                       auto_created=True))
            jobs["detail-1"].first_seen_at = seen = utcnow() - timedelta(days=9)
            listing_url = target.feed_url
        before = self.jobs_snapshot(), self.feeds_snapshot()
        expected = {"feeds_to_retire": 2, "duplicate_jobs_to_delete": 2, "skipped_protected_jobs": 1}
        report = self.run_cleanup()
        self.assertEqual({key: report[key] for key in expected}, expected)
        self.assertEqual(before, (self.jobs_snapshot(), self.feeds_snapshot()))
        report = self.run_cleanup(dry_run=False)
        self.assertEqual({key: report[key] for key in expected}, expected)
        self.assertEqual(self.enabled(*live), [True, False, False])
        with self.factory() as session:
            jobs = {job.external_id: job for job in session.scalars(select(Job))}
            self.assertEqual(set(jobs), {"card-0", "card-1", "card-2", "detail-0"})
            self.assertTrue(all(job.is_active for job in jobs.values()))
            self.assertEqual(jobs["card-1"].first_seen_at, seen)
            self.assertEqual(jobs["card-1"].feed.feed_url, listing_url)
            self.assertEqual(session.scalars(select(JobApplication.status).where(
                JobApplication.job_id == jobs["detail-0"].id)).all(), ["interview"])
        self.assertEqual(self.run_cleanup(dry_run=False)["feeds_to_retire"], 0)

    def result_pages(self, session, *, source="test"):
        company = self.company(session, "Accurat", self.career)
        company.source = source
        target = self.feed(session, company, self.career, status="windowed")
        for index in range(4):
            self.job(session, target, HOST + f"/job/{index}", f"card-{index}", title=TITLES[index])
        feeds = []
        for query, rows in (("?seite=2", (2, 3)), ("?ort=mainz", (0, 1)), ("?ort=berlin", (0, 9))):
            feed = self.feed(session, company, self.career + query)
            for index in rows:
                self.job(session, feed, HOST + f"/job/{index}", f"{query}-{index}", title=(*TITLES, *TITLES)[index])
            feeds.append(feed.id)
        return feeds

    def test_result_pages_and_filtered_searches_are_retired_once_the_listing_shows_every_job(self):
        with self.factory.begin() as session:
            page, covered, uncovered = self.result_pages(session)
            unrelated = self.feed(session, session.scalar(select(Company)), self.career + "?mandant=2").id
        report = self.run_cleanup(dry_run=False)
        self.assertEqual((report["result_pages"], report["filtered_searches"]), (1, 2))
        self.assertEqual((report["feeds_to_retire"], report["duplicate_jobs_to_delete"]), (2, 4))
        self.assertEqual(self.enabled(page, covered, uncovered, unrelated), [False, False, True, True])
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Job)), 6)

    def test_feeds_you_added_yourself_are_never_treated_as_result_pages(self):
        with self.factory.begin() as session:
            feeds = self.result_pages(session, source="managed_feed")
        self.assertEqual(self.run_cleanup(dry_run=False)["feeds_to_retire"], 0)
        self.assertEqual(self.enabled(*feeds), [True] * 3)

    def test_twin_that_changes_before_the_lock_is_kept(self):
        with self.factory.begin() as session:
            page, covered, _ = self.result_pages(session)
        original = cleanup.reserve_job_source_rows

        def close_card(session, ids):
            original(session, ids)
            session.execute(update(Job).where(Job.external_id == "card-0").values(is_active=False))

        with patch.object(cleanup, "reserve_job_source_rows", close_card):
            self.assertEqual(self.run_cleanup(dry_run=False)["feeds_to_retire"], 1)
        self.assertEqual(self.enabled(page, covered), [False, True])

    def test_uncovered_shared_and_unlisted_postings_are_kept(self):
        with self.factory.begin() as session:
            company, target, _ = self.accurat(session, count=1)
            uncovered = self.feed(session, company, HOST + "/stellenangebot/uncovered/7")
            self.job(session, uncovered, uncovered.feed_url, "uncovered")
            shared_url = HOST + "/job/application.html"
            shared = self.feed(session, company, shared_url)
            self.job(session, shared, shared_url, "shared", title="Data Analyst")
            self.job(session, target, shared_url, "shared-a", title="Data Analyst")
            other = self.feed(session, company, HOST + "/karriere/ausbildung")
            self.job(session, other, shared_url, "shared-b", title="Azubi Kaufmann")
            self.job(session, other, HOST + "/job/azubi-2", "azubi-2", title="Azubi IT")
            kept = [uncovered.id, shared.id]
            lonely = self.company(session, "Lonely")
            alone = self.feed(session, lonely, HOST + "/stellenangebot/alone/1")
            self.job(session, alone, alone.feed_url, "alone")
            disabled = self.feed(session, lonely, HOST + "/karriere", enabled=False)
            self.job(session, disabled, alone.feed_url, "card", title="Senior Engineer")
            self.job(session, disabled, HOST + "/job/other", "other", title="Other")
            kept.append(alone.id)
        report = self.run_cleanup(dry_run=False)
        self.assertEqual(report["feeds_to_retire"], 1)
        self.assertEqual(report["skipped_active_jobs"], 2)
        self.assertEqual(report["skipped_no_enabled_listing"], 1)
        self.assertEqual(self.enabled(*kept), [True, True, True])

    def test_unhealthy_listing_does_not_cover_postings(self):
        with self.factory.begin() as session:
            _, target, sources = self.accurat(session, count=1)
            target.status = "failed"
        report = self.run_cleanup(dry_run=False)
        self.assertEqual((report["feeds_to_retire"], report["skipped_no_enabled_listing"]), (0, 1))
        self.assertEqual(self.enabled(*sources), [True])

    def test_career_url_feed_and_other_companies_are_never_retired(self):
        with self.factory.begin() as session:
            detail = posting_urls(1)[0][0]
            company, target, sources = self.accurat(session, count=1, career=detail)
            other = self.company(session, "Other")
            foreign = self.feed(session, other, HOST + "/stellenangebot/foreign/9")
            self.job(session, foreign, foreign.feed_url, "foreign")
            self.job(session, target, foreign.feed_url, "foreign-card", title="Senior Engineer")
            ids = [*sources, foreign.id]
        report = self.run_cleanup(dry_run=False)
        self.assertEqual(report["feeds_to_retire"], 0)
        self.assertEqual(report["skipped_no_enabled_listing"], 1)
        self.assertEqual(self.enabled(*ids), [True, True])

    def test_dead_posting_needs_an_active_listing_card_linking_to_it(self):
        with self.factory.begin() as session:
            company, target, _ = self.accurat(session, count=1)
            linked = self.feed(session, company, HOST + "/stellenangebot/expired/3")
            self.job(session, linked, linked.feed_url, "expired", is_active=False)
            self.job(session, target, linked.feed_url, "expired-card", title="Expired Role")
            stale = self.feed(session, company, HOST + "/stellenangebot/stale/6")
            self.job(session, stale, stale.feed_url, "stale", is_active=False)
            self.job(session, target, stale.feed_url, "stale-card", title="Stale Role", is_active=False)
            unlinked = self.feed(session, company, HOST + "/stellenangebot/gone/4")
            self.job(session, unlinked, unlinked.feed_url, "gone", is_active=False)
            linked_id, stale_id, unlinked_id = linked.id, stale.id, unlinked.id
        self.run_cleanup(dry_run=False)
        # Only a card the listing still shows proves the page is that listing's posting.
        self.assertEqual(self.enabled(linked_id, stale_id, unlinked_id), [False, True, True])
        with self.factory.begin() as session:
            company = session.scalar(select(Company).where(Company.name == "Accurat"))
            bare = self.feed(session, company, HOST + "/stellenangebot/bare/5")
            bare_id = bare.id
        self.run_cleanup(dry_run=False)
        self.assertEqual(self.enabled(bare_id), [True])

    def test_interrupted_run_resumes_and_batches_are_bounded(self):
        with self.factory.begin() as session:
            _, _, first = self.accurat(session, count=5)
            company = self.company(session, "Second")
            target = self.feed(session, company, HOST + "/second/jobs")
            url = HOST + "/second/stellenangebot/1"
            self.job(session, target, url, "card")
            source = self.feed(session, company, url)
            self.job(session, source, url, "detail", is_active=False)
            second = source.id
        original = cleanup._retire
        calls = []

        def interrupt(session, company_ids, limit):
            calls.append(limit)
            result = original(session, company_ids, limit)
            if len(calls) == 2:
                raise RuntimeError("interrupted before commit")
            return result

        with patch.object(cleanup, "_retire", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.run_cleanup(dry_run=False, batch_size=1, max_feeds_per_transaction=3)
        # The first transaction (three feeds, at the limit) committed; the second rolled back.
        self.assertEqual(self.enabled(*first, second), [False, False, False, True, True, True])
        report = self.run_cleanup(dry_run=False, batch_size=1, max_feeds_per_transaction=3)
        self.assertEqual(report["feeds_to_retire"], 3)
        self.assertEqual(report["companies_scanned"], 2)
        self.assertEqual(self.enabled(*first, second), [False] * 6)
        self.assertEqual(self.run_cleanup(dry_run=False)["feeds_to_retire"], 0)

    def test_discovery_keeps_retired_postings_retired_and_revives_new_listings(self):
        home, career = HOST + "/", self.career
        rows = posting_urls()
        links = "".join(f'<a href="{url}">Stellenangebot</a>' for url, _ in rows[3:])
        pages = {home: f'<a href="{career}">Karriere</a>', career: listing(*rows[:3])}
        pages.update({url: posting(url, title) for url, title in rows})
        pages[rows[0][0]] = posting(*rows[0], extra=links)
        with self.factory.begin() as session:
            company = self.company(session, "Acme", website=home)
            retired = self.feed(session, company, rows[4][0], status="source_replaced", enabled=False)
            company_id, retired_id = company.id, retired.id
        self.persist_discovery(company_id, pages)
        with self.factory() as session:
            feeds = {feed.feed_url: feed for feed in session.scalars(
                select(JobFeed).where(JobFeed.company_id == company_id))}
            # Card postings enrich the listing; the unlisted posting keeps its own feed.
            self.assertEqual(set(feeds), {career, rows[3][0], rows[4][0]})
            self.assertEqual(feeds[career].status, "parsed")
            self.assertEqual({job.url: job.raw_metadata["source_page_url"] for job in feeds[career].jobs},
                             {url: career for url, _ in rows[:3]})
            self.assertEqual([job.url for job in feeds[rows[3][0]].jobs], [rows[3][0]])
            retired = feeds[rows[4][0]]
            self.assertEqual((retired.status, retired.enabled, retired.jobs), ("source_replaced", False, []))
        # The retired page now lists several jobs: discovery scans it again.
        self.persist_discovery(company_id, {home: f'<a href="{rows[4][0]}">Karriere</a>',
                                            rows[4][0]: listing(("/job/a", "Senior Engineer"),
                                                                ("/job/b", "Data Analyst"))})
        with self.factory() as session:
            feed = session.get(JobFeed, retired_id)
            self.assertTrue(feed.enabled)
            self.assertNotEqual(feed.status, "source_replaced")
            self.assertEqual(sorted(job.url for job in feed.jobs), [HOST + "/job/a", HOST + "/job/b"])

    def test_limits_reject_values_beyond_the_bounds(self):
        for kwargs in ({"batch_size": 0}, {"batch_size": cleanup.MAX_BATCH_SIZE + 1},
                       {"max_feeds_per_transaction": cleanup.MAX_FEEDS_LIMIT + 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_cleanup(**kwargs)
        self.assertEqual(self.run_cleanup(batch_size=cleanup.MAX_BATCH_SIZE,
                                          max_feeds_per_transaction=cleanup.MAX_FEEDS_LIMIT)["feeds_to_retire"], 0)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.main(["--batch-size", str(cleanup.MAX_BATCH_SIZE + 1)])

    def test_cli_dry_run_reports_and_changes_nothing(self):
        with self.factory.begin() as session:
            self.accurat(session, count=2)
            for index in range(2):
                company = self.company(session, f"Branch {index}")
                feed = self.feed(session, company, HOST + f"/stellenanzeige/engineer-j1600{index}.html")
                self.job(session, feed, "https://apply.example/engineer", f"branch-{index}")
        feeds = self.feeds_snapshot()
        output = io.StringIO()
        with patch.object(cleanup, "SessionLocal", self.factory), redirect_stdout(output):
            self.assertEqual(cleanup.main([]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual((report["companies_scanned"], report["html_feeds"], report["feeds_to_retire"]), (3, 5, 2))
        self.assertEqual(report["cross_company_shared_job_url_groups"], 1)
        self.assertEqual(feeds, self.feeds_snapshot())


if __name__ == "__main__":
    unittest.main()
