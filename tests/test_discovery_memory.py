"""One company's crawl must fit the discovery worker's memory budget.

Production workers have 768 MB. A career site linked a 1.5 MB PDF from a
"Jobs" tag page; discovery parsed it as HTML, its ``<x`` byte runs opened ~900
tags that never closed, and per-element text copies took the worker to 4 GB.
"""
import random
import tracemalloc
import unittest
from unittest.mock import patch

from hiring_scraper import discovery
from hiring_scraper.discovery import _is_markup, discover
from hiring_scraper.html_jobs import extract_html_jobs
from hiring_scraper.html_tree import MAX_DEPTH, MAX_NODES, _TreeParser
from tests.perf_baseline import assert_within_baselines

# Generous for a 1.5 MB page (a few copies of it plus the tree); the unbounded
# reader needed gigabytes for the same input. The committed baselines
# (tests/perf_baselines.json) hold every peak to ±15 %.
EXTRACTION_PEAK_BYTES = 150 * 2**20


def _depth(node):
    deepest, pending = 0, [(node, 1)]
    while pending:
        node, depth = pending.pop()
        deepest = max(deepest, depth)
        pending.extend((child, depth + 1) for child in node.children if not isinstance(child, str))
    return deepest


def _broken_markup(size=1_500_000, tags=900, seed=7):
    """Deterministic markup shaped like that PDF: ~900 tags that never close, text between them."""
    rng = random.Random(seed)
    words = ["Stelle", "Pflege", "Mitarbeiter", "(m/w/d)", "Vollzeit", "Karlsruhe", "Team", "Jobs", "und", "mit"]
    text = " ".join(rng.choice(words) for _ in range(size // 7))
    step = len(text) // tags
    return "<html><body>" + "".join(f"<{rng.choice('abipqsuw')}>" + text[index:index + step]
                                    for index in range(0, len(text), step))


def _listing(jobs=300, seed=11):
    """A well-formed career listing: job cards with title link, place, hours and a short teaser."""
    rng = random.Random(seed)
    roles = ["Pflegefachkraft", "Softwareentwickler", "Elektroniker", "Erzieher", "Buchhalter", "Lagerist", "Koch",
             "Vertriebsmitarbeiter"]
    towns = ["Karlsruhe", "Ettlingen", "Bruchsal", "Pforzheim", "Rastatt"]
    teaser = "Wir bieten ein starkes Team, faire Bezahlung und Weiterbildung. " * 3
    cards = "".join(
        f'<li class="job-card"><h3><a href="/karriere/stellen/{index}-{role.lower()}">{role} (m/w/d)</a></h3>'
        f'<p class="meta"><span>{rng.choice(towns)}</span> | <span>{rng.choice(["Vollzeit", "Teilzeit"])}</span></p>'
        f'<p>{teaser}</p></li>' for index, role in ((index, rng.choice(roles)) for index in range(jobs)))
    nav = "".join(f'<li><a href="/seite-{index}">Seite {index}</a></li>' for index in range(40))
    return (f'<!doctype html><html><head><title>Karriere bei Acme</title></head><body><header><nav><ul>{nav}</ul>'
            f'</nav></header><main><h1>Offene Stellen</h1><ul class="jobs">{cards}</ul></main>'
            f'<footer>Impressum</footer></body></html>')


class _SiteClient:
    """Serves fixed bodies with their content types; everything else is a 404."""
    max_requests = 100

    def __init__(self, bodies):
        self.bodies, self.records = bodies, []

    def get(self, url):
        if url not in self.bodies:
            return {"state": "http_error", "status": 404, "final_url": url}, b""
        content_type, body = self.bodies[url]
        return {"state": "ok", "status": 200, "final_url": url, "content_type": content_type}, body

    get_feed = get


def _peak(function, *args, **kwargs):
    # Warm up first: lazy imports and regex compilation would otherwise make the
    # peak depend on which tests ran before.
    function(*args, **kwargs)
    tracemalloc.start()
    try:
        result = function(*args, **kwargs)
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


class DocumentBodiesTests(unittest.TestCase):
    def test_documents_are_not_markup(self):
        pdf = b"%PDF-1.3\r%\xe2\xe3\xcf\xd3\r\n1 0 obj <</Type/Catalog>>"
        self.assertFalse(_is_markup("application/pdf", b"<html>"))
        self.assertFalse(_is_markup("application/octet-stream", pdf))
        self.assertFalse(_is_markup("text/html", pdf), "a mislabelled download is still a PDF")
        self.assertFalse(_is_markup("", b"\x89PNG\r\n\x1a\n"))
        self.assertFalse(_is_markup("", b"<p>\x00\x01binary"))
        self.assertFalse(_is_markup("application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK"))
        self.assertTrue(_is_markup("text/html; charset=utf-8", b"<html><h1>Jobs</h1></html>"))
        self.assertTrue(_is_markup("", b"  <!doctype html><title>Karriere</title>"))
        self.assertTrue(_is_markup("application/xml", b"<?xml version='1.0'?><urlset/>"))
        self.assertTrue(_is_markup("text/xml", "<?xml version='1.0'?><urlset/>".encode("utf-16")),
                        "UTF-16 text has NUL bytes but is not binary")

    def test_linked_pdf_is_recorded_as_a_document_without_reading_it(self):
        # Served where discovery always looks (a fallback career path), mislabelled as a download.
        home, pdf = "https://acme.example/", "https://acme.example/karriere"
        bodies = {
            home: ("text/html", b"<html><title>Acme</title><p>Willkommen</p></html>"),
            pdf: ("application/octet-stream", b"%PDF-1.3\r" + _broken_markup(50_000).encode()),
        }

        with patch.object(discovery, "inspect_page", wraps=discovery.inspect_page) as inspect:
            result = discover({"name": "Acme", "website": home}, _SiteClient(bodies), max_pages=6, max_depth=2)
        pages = {page["url"]: page for page in result["pages"]}
        self.assertEqual(pages[pdf]["classification"], "document")
        self.assertNotIn(pdf, [call.args[0] for call in inspect.call_args_list])


class BrokenMarkupTests(unittest.TestCase):
    def test_unclosed_tags_nest_no_deeper_than_a_browser(self):
        parser = _TreeParser()
        parser.feed("<div>" * 2000 + "<br/><div/>deep text")
        parser.close()
        self.assertLessEqual(_depth(parser.root), MAX_DEPTH + 1)
        self.assertEqual(parser.root.text(), "deep text")
        # A self-closing tag at the cap must not close an ancestor of the same name.
        self.assertEqual(len(parser.stack), MAX_DEPTH)

    def test_an_end_tag_below_the_depth_cap_closes_nothing_above_it(self):
        parser = _TreeParser()
        # The hidden <div> is the deepest retained element; the <div> inside it
        # has no stack entry, and its end tag must not close the hidden one.
        parser.feed("<div>" * (MAX_DEPTH - 2) + "<div hidden><div>x</div>secret</div>shown")
        parser.close()
        self.assertEqual(parser.root.text(), "shown")

    def test_a_page_wider_than_the_node_budget_is_read_as_partial(self):
        body = "<html><body><h1>Jobs</h1>" + "<p>Text<br>" * 300_000
        parser = _TreeParser()
        parser.feed(body)
        self.assertTrue(parser.truncated)
        self.assertEqual(parser.nodes, MAX_NODES)
        result, peak = _peak(extract_html_jobs, body, "https://acme.example/jobs")
        self.assertFalse(result["complete"], "jobs missing from an unread tail must not be closed")
        assert_within_baselines(self, {
            "memory.extract_html_jobs.wide_page_300k_elements.peak_kib": (peak / 1024, "KiB")})

    def test_element_text_is_unchanged_by_the_flat_walk(self):
        parser = _TreeParser()
        parser.feed('<div> Pflege\u00a0kraft <span hidden>x</span><b>(m/w/d)</b>\u200b<p> in  <i>Karls\u00adruhe</i></p>'
                    '<p>\u00a0</p></div>')
        parser.close()
        self.assertEqual(parser.root.text(), "Pflege kraft (m/w/d) in Karlsruhe")
        self.assertEqual(parser.root.text(limit=12), "Pflege kraft")
        self.assertEqual(parser.root.text(limit=500), "Pflege kraft (m/w/d) in Karlsruhe")

    def test_extracting_broken_markup_stays_within_the_memory_budget(self):
        _, peak = _peak(extract_html_jobs, _broken_markup(), "https://acme.example/jobs")
        self.assertLess(peak, EXTRACTION_PEAK_BYTES, f"peak {peak / 2**20:.0f} MB")
        assert_within_baselines(self, {
            "memory.extract_html_jobs.broken_markup_1_5mb.peak_kib": (peak / 1024, "KiB")})


class MemoryBaselineTests(unittest.TestCase):
    """Peaks of the healthy path, so a regression in ordinary parsing shows up too."""

    def test_reading_a_career_listing_stays_at_its_baseline(self):
        result, peak = _peak(extract_html_jobs, _listing(), "https://acme.example/karriere/stellen")
        self.assertGreater(len(result["jobs"]), 100, "the listing is read")
        assert_within_baselines(self, {
            "memory.extract_html_jobs.listing_300_cards.peak_kib": (peak / 1024, "KiB")})

    def test_one_company_crawl_stays_at_its_baseline(self):
        # A homepage, its career listing, a linked PDF and broken markup on another career path.
        home = "https://acme.example/"
        site = _SiteClient({
            home: ("text/html", b'<html><title>Acme GmbH</title><a href="/karriere">Karriere</a>'
                                b'<a href="/jobs">Jobs</a><a href="/careers">Careers</a></html>'),
            home + "karriere": ("text/html", _listing().encode()),
            home + "jobs": ("application/pdf", b"%PDF-1.3\r" + _broken_markup().encode()),
            home + "careers": ("text/html", _broken_markup(500_000).encode()),
        })
        result, peak = _peak(discover, {"name": "Acme GmbH", "website": home}, site, max_pages=12, max_depth=3)
        self.assertEqual({page["url"]: page.get("classification") for page in result["pages"]}[home + "jobs"],
                         "document")
        assert_within_baselines(self, {
            "memory.discover.one_company.peak_kib": (peak / 1024, "KiB")})

if __name__ == "__main__":
    unittest.main()
