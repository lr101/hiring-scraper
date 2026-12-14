import unittest

from hiring_scraper.app import posting_fetch as pf


class _FakeClient:
    def __init__(self, responses: dict[str, tuple[dict, bytes]]):
        self.responses = responses
        self.requested: list[str] = []

    def get(self, url: str):
        self.requested.append(url)
        if url in self.responses:
            return self.responses[url]
        return {'state': 'error', 'status': 404, 'final_url': url, 'content_type': 'text/html'}, b''


class PostingFetchTests(unittest.TestCase):
    def setUp(self):
        with pf._CACHE_LOCK:
            pf._CACHE.clear()

    def test_needs_full_posting_fetch_detects_stubs_truncation_and_role_fragments(self):
        rich = 'A' * 1200 + ' We look forward to your application.'
        self.assertFalse(pf.needs_full_posting_fetch(rich, 'https://example.com/jobs/pm'))
        self.assertFalse(pf.needs_full_posting_fetch('Short stub', ''))
        self.assertFalse(pf.needs_full_posting_fetch('Short stub', 'ftp://example.com/jobs/pm'))

        self.assertTrue(pf.needs_full_posting_fetch('Short stub', 'https://example.com/jobs/pm'))
        self.assertTrue(pf.needs_full_posting_fetch(rich + ' ...', 'https://example.com/jobs/pm'))
        self.assertTrue(pf.needs_full_posting_fetch(rich + '\nDetails', 'https://example.com/jobs/pm'))
        self.assertTrue(pf.needs_full_posting_fetch(rich + '\nRead More', 'https://example.com/jobs/pm'))
        self.assertTrue(
            pf.needs_full_posting_fetch(rich, 'https://example.com/jobs#role-product-manager'),
        )

    def test_follows_same_site_detail_link_from_multi_role_card_and_ignores_nav_links(self):
        listing_html = b"""
        <html><body>
          <header><nav><a href="/products">Products</a><a href="/about">About</a></nav></header>
          <main>
            <div class="job-card">
              <div class="desc">
                <h3>Product Manager - Platform &amp; Creative Products</h3>
                <p>You will own multiple products end to end: discovery, delivery...</p>
              </div>
              <a href="/job/product-manager">Read More</a>
            </div>
            <div class="job-card">
              <div class="desc">
                <h3>Software Engineer</h3>
                <p>Backend heavy role...</p>
              </div>
              <a href="/job/software-engineer">Read More</a>
            </div>
          </main>
          <footer><a href="/privacy">Privacy</a></footer>
        </body></html>
        """
        detail_html = b"""
        <html><body>
          <header><nav><a href="/products">Products</a><a href="/pricing">Pricing</a></nav></header>
          <div class="cookie-banner">We use cookies to improve your experience.</div>
          <main>
            <h1>Product Manager - Platform &amp; Creative Products</h1>
            <h2>Position Overview</h2>
            <p>You will own multiple products end to end across discovery, delivery, and go-to-market for our creative integrations.</p>
            <h2>What You'll Do</h2>
            <ul>
              <li>Own product discovery and delivery in close partnership with engineering and design.</li>
              <li>Validate assumptions with users, buyers, and reseller partners across Figma and Adobe workflows.</li>
              <li>Optimize onboarding and activation flows to improve adoption and growth metrics.</li>
            </ul>
            <h2>What We're Looking For</h2>
            <ul>
              <li>Hands-on experience with user research, prototyping, and cross-functional stakeholder alignment.</li>
              <li>Clear English communication in a remote product team.</li>
            </ul>
            <h2>To apply for this position, fill the form below.</h2>
            <form><input name="email"/></form>
          </main>
          <footer>Copyright Example Corp</footer>
        </body></html>
        """
        client = _FakeClient({
            'https://example.com/jobs': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/jobs', 'content_type': 'text/html'},
                listing_html,
            ),
            'https://example.com/job/product-manager': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/job/product-manager', 'content_type': 'text/html'},
                detail_html,
            ),
        })
        fetched = pf.fetch_full_posting_description(
            'https://example.com/jobs#role-product-manager-platform-creative-products',
            job_title='Product Manager - Platform & Creative Products',
            existing_description='You will own multiple products end to end: discovery, delivery...',
            client_factory=lambda: client,
        )
        self.assertIsNotNone(fetched)
        self.assertEqual(client.requested, ['https://example.com/jobs', 'https://example.com/job/product-manager'])
        self.assertIn('Own product discovery and delivery', fetched)
        self.assertIn('Figma and Adobe workflows', fetched)
        self.assertNotIn('Pricing', fetched)
        self.assertNotIn('We use cookies', fetched)
        self.assertNotIn('To apply for this position', fetched)

    def test_degrades_gracefully_on_bot_challenge_login_wall_non_html_and_unrelated_page(self):
        for label, record, body in [
            (
                'non_html',
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/job.pdf', 'content_type': 'application/pdf'},
                b'%PDF-1.4 binary',
            ),
            (
                'bot_challenge',
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/job', 'content_type': 'text/html'},
                b'<html><title>Just a moment...</title><body>Checking your browser before accessing... cloudflare</body></html>',
            ),
            (
                'login_wall',
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/job', 'content_type': 'text/html'},
                b'<html><body><h1>Product Manager</h1><p>Please log in to continue viewing this job posting. ' + b'x' * 500 + b'</p></body></html>',
            ),
            (
                'unrelated_marketing_page',
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/products', 'content_type': 'text/html'},
                b'<html><body><h1>Our Enterprise Platform</h1><p>' + b'Marketing copy about cloud storage integrations. ' * 20 + b'</p></body></html>',
            ),
        ]:
            with self.subTest(label=label):
                with pf._CACHE_LOCK:
                    pf._CACHE.clear()
                client = _FakeClient({'https://example.com/job': (record, body)})
                result = pf.fetch_full_posting_description(
                    'https://example.com/job',
                    job_title='Product Manager',
                    existing_description='Short stub',
                    client_factory=lambda c=client: c,
                )
                self.assertIsNone(result)

    def test_bounds_oversized_posting_text(self):
        huge_body = (
            '<html><body><main><h1>Projektmanager</h1>'
            + '<p>Analyse von Prozessen und Anforderungen im Kundenprojekt. </p>' * 600
            + '</main></body></html>'
        ).encode('utf-8')
        client = _FakeClient({
            'https://example.com/jobs/pm': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/jobs/pm', 'content_type': 'text/html'},
                huge_body,
            ),
        })
        fetched = pf.fetch_full_posting_description(
            'https://example.com/jobs/pm',
            job_title='Projektmanager',
            existing_description='Stub',
            client_factory=lambda: client,
        )
        self.assertIsNotNone(fetched)
        self.assertLessEqual(len(fetched), pf.MAX_POSTING_CHARS)

    def test_cookie_class_on_body_does_not_wipe_page_and_heavy_scripts_do_not_truncate(self):
        heavy_script = '<script>' + ('var x = 1234567890;\n' * 35_000) + '</script>'
        body_html = (
            '<html><head>' + heavy_script + '</head>'
            '<body class="wp-singular borlabs-cookie has-cookie-banner">'
            '<div class="cookie-banner">Accept cookies</div>'
            '<main>'
            '<h1>Product Manager - Creative Platform</h1>'
            '<p>Own product discovery, user research, prototyping, and delivery across creative workflows '
            'with engineering, design, and partner teams across global markets. ' * 5 + '</p>'
            '</main></body></html>'
        ).encode('utf-8')
        client = _FakeClient({
            'https://example.com/jobs/pm': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://example.com/jobs/pm', 'content_type': 'text/html'},
                body_html,
            ),
        })
        fetched = pf.fetch_full_posting_description(
            'https://example.com/jobs/pm',
            job_title='Product Manager - Creative Platform',
            existing_description='Short stub',
            client_factory=lambda: client,
        )
        self.assertIsNotNone(fetched)
        self.assertIn('Own product discovery, user research', fetched)
        self.assertNotIn('Accept cookies', fetched)

    def test_multi_role_page_without_detail_link_stops_at_sibling_role_and_strips_dangling_tail(self):
        multi_html = (
            '<html><body><main>'
            '<h2>Product Manager - Platform</h2>'
            '<p>' + ('Lead product discovery, prioritization, and user interviews for platform products. ' * 6) + '</p>'
            '<p>What Yo</p>'
            '<h2>Software Engineer</h2>'
            '<p>Write Rust and Go backend microservices for distributed systems.</p>'
            '</main></body></html>'
        ).encode('utf-8')
        extracted = pf.extract_full_posting_text(
            multi_html,
            'https://example.com/jobs#role-product-manager-platform',
            job_title='Product Manager - Platform',
        )
        self.assertIn('Lead product discovery', extracted)
        self.assertNotIn('Rust and Go', extracted)
        self.assertFalse(extracted.endswith('What Yo'))


if __name__ == '__main__':
    unittest.main()
