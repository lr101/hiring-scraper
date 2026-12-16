import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import discovery_worker, worker
from hiring_scraper.app.models import (
    Company, DiscoveryRun, Job, JobFeed, ScanRun, utcnow,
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

    def test_postings_adding_jobs_make_the_listing_board_partial(self):
        career = HOST + "/karriere/jobs"
        rows = posting_urls()
        links = "".join(f'<a href="{url}">Stellenangebot</a>' for url, _ in rows[3:])
        pages = {HOST + "/": f'<a href="{career}">Karriere</a>', career: listing(*rows[:3])}
        pages.update({url: posting(url, title) for url, title in rows})
        pages[rows[0][0]] = posting(*rows[0], extra=links)
        board, = html_boards(pages)
        self.assertFalse(board["complete"])
        sources = {job["url"]: job["raw_metadata"]["source_page_url"] for job in board["jobs"]}
        self.assertEqual(set(sources), {url for url, _ in rows})
        self.assertEqual({sources[url] for url, _ in rows[:3]}, {career})
        self.assertEqual([sources[url] for url, _ in rows[3:]], [url for url, _ in rows[3:]])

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


if __name__ == "__main__":
    unittest.main()
