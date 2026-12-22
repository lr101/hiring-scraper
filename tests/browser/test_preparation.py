import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright
from tests import pg

ROOT = Path(__file__).resolve().parents[2]


class ProductionPreparationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get('RADIUS_BROWSER_TESTS') != '1':
            raise unittest.SkipTest('Set RADIUS_BROWSER_TESTS=1 to run application browser tests')
        cls.playwright = sync_playwright().start()

    @classmethod
    def tearDownClass(cls):
        cls.playwright.stop()

    def setUp(self):
        if not (ROOT / 'frontend/dist/index.html').is_file():
            self.fail('Build the production frontend before running browser tests')
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        self.origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
        env = dict(os.environ, DATABASE_URL=pg.server_url(), HIRING_FRONTEND_DIR=str(ROOT / 'frontend/dist'), PYTHONPATH=str(ROOT))
        self.server_log = open(Path(directory.name) / 'server.log', 'w+')
        self.addCleanup(self.server_log.close)
        self.server = subprocess.Popen([sys.executable, str(Path(__file__).with_name('production_server.py')), '--fd', str(listener.fileno())], pass_fds=[listener.fileno()], env=env, stdout=self.server_log, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop_server)
        listener.close()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with urlopen(self.origin + '/health/ready', timeout=1):
                    break
            except OSError:
                if self.server.poll() is not None:
                    self.server_log.seek(0)
                    self.fail(self.server_log.read())
                time.sleep(.05)
        else:
            self.fail('Isolated production API did not become ready')
        browser = self.playwright.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        self.context = browser.new_context(service_workers='allow')
        self.addCleanup(self.context.close)
        self.context.set_default_timeout(10000)
        self.context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(self.origin + '/') else route.abort())
        self.page = self.context.new_page()
        if os.environ.get('RADIUS_BROWSER_TRACE_DIR'):
            self.context.tracing.start(screenshots=True, snapshots=True)
            self.addCleanup(self.save_trace)

    def save_trace(self):
        result = self._outcome.result
        if any(test is self for test, _ in result.failures + result.errors):
            directory = Path(os.environ['RADIUS_BROWSER_TRACE_DIR'])
            directory.mkdir(parents=True, exist_ok=True)
            self.context.tracing.stop(path=str(directory / f'{self.id()}.zip'))
        else:
            self.context.tracing.stop()

    def stop_server(self):
        self.server.terminate()
        try:
            self.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=5)

    def upload_base(self):
        from tests.test_tex_cv import source
        response = self.context.request.put(self.origin + '/api/v1/profiles/1/cv?filename=base.tex&language=en',
            data=source().encode(), headers={'Content-Type': 'application/x-tex'})
        self.assertTrue(response.ok, response.text())

    def setup_preparation(self):
        self.upload_base()
        self.page.goto(self.origin + '/jobs/1574/apply?profile_id=1')
        expect(self.page.get_by_role('heading', name='Prepare your application')).to_be_visible()

    def test_app_profile_details_survive_edit_and_reload(self):
        self.context.set_default_timeout(60000)
        self.page.goto(self.origin + '/profile')
        self.page.get_by_role('navigation', name='Profile setup').get_by_role('button', name='Application details', exact=False).click()
        self.page.get_by_label('First name', exact=True).fill('Alex')
        self.page.get_by_label('Last name', exact=True).fill('Example')
        self.page.get_by_label('Expected salary', exact=True).fill('75000')
        self.page.get_by_label('Salary currency (e.g. EUR)', exact=True).fill('EUR')
        self.page.get_by_label('Salary period (e.g. year)', exact=True).fill('year')
        self.page.get_by_role('button', name='Save profile', exact=True).click()
        expect(self.page.get_by_role('status')).to_contain_text('Profile saved', timeout=60000)
        expect(self.page.get_by_label('First name', exact=True)).to_have_value('Alex', timeout=60000)
        self.page.reload()
        expect(self.page.get_by_role('navigation', name='Profile setup').get_by_role('button', name='Application details', exact=False)).to_have_attribute('aria-current', 'step')
        expect(self.page.get_by_label('First name', exact=True)).to_have_value('Alex', timeout=60000)
    def test_journey_search_filters_roles_and_keeps_the_query_in_the_url(self):
        saved = self.context.request.put(self.origin + '/api/v1/profiles/1/applications/1574', data={'status': 'open'})
        self.assertTrue(saved.ok, saved.text())
        self.page.goto(self.origin + '/?profile_ids=1&statuses=all')
        role = self.page.locator('#journey-roles').get_by_text('Research project manager', exact=True)
        expect(role).to_be_visible(timeout=30000)
        search = self.page.get_by_role('searchbox', name='Search your Journey')
        search.fill('nowhere labs')
        expect(self.page.locator('#journey-roles').get_by_text('Nothing matches “nowhere labs”.')).to_be_visible()
        expect(role).to_be_hidden()
        self.assertIn('q=nowhere+labs', self.page.url)
        search.fill('research LABS')
        expect(role).to_be_visible()
        self.page.reload()
        expect(self.page.get_by_role('searchbox', name='Search your Journey')).to_have_value('research LABS')
        expect(role).to_be_visible()

    def test_journey_preview_actions_scroll_away_with_the_posting(self):
        saved = self.context.request.put(self.origin + '/api/v1/profiles/1/applications/1574', data={'status': 'open'})
        self.assertTrue(saved.ok, saved.text())
        self.page.set_viewport_size({'width': 1600, 'height': 500})
        self.page.goto(self.origin + '/?profile_ids=1&statuses=all')
        preview = self.page.get_by_role('complementary', name='Selected job')
        expect(preview.locator('.job-page-main')).to_be_visible(timeout=30000)
        # Documents use the full panel width, and generation can be started from here.
        panel = preview.get_by_role('region', name='Application status')
        expect(panel.locator('.documents-panel-status')).to_contain_text('No documents')
        expect(panel.get_by_role('button', name='Generate documents', exact=True)).to_be_enabled()
        widths = panel.evaluate("el => [el.querySelector('.job-status-documents').offsetWidth, el.querySelector('dl').offsetWidth]")
        self.assertEqual(widths[0], widths[1])
        # The gap between the actions and the posting must not shrink while the preview scrolls.
        gaps = preview.evaluate("""el => {
          const main = el.querySelector('.job-page-main');
          main.style.minHeight = '2000px';
          const gap = () => main.getBoundingClientRect().top
            - el.querySelector('.job-page-aside').getBoundingClientRect().bottom;
          const before = gap();
          el.scrollTop = 1200;
          return [before, gap(), el.scrollTop];
        }""")
        self.assertEqual(gaps[2], 1200)
        self.assertGreaterEqual(gaps[0], 0)
        self.assertAlmostEqual(gaps[1], gaps[0], delta=1)

        # The full job page keeps its actions in view beside the posting.
        self.page.goto(self.origin + '/jobs/1574?profile_id=1')
        expect(self.page.locator('.job-page-aside')).to_have_css('position', 'sticky', timeout=30000)

    def test_finish_after_browser_handoff_marks_applied_without_pdfs(self):
        self.upload_base()
        self.page.goto(self.origin + '/jobs/1574/apply?profile_id=1&tab=apply')
        self.page.get_by_role('button', name='Fill in your browser').click()
        expect(self.page.get_by_role('link', name='Open application form')).to_be_visible()
        finish = self.page.get_by_role('button', name='Finish', exact=True)
        expect(finish).to_be_visible()
        job_url = self.origin + '/api/v1/jobs/1574?profile_id=1&include_analysis=false'
        self.assertEqual(self.context.request.get(job_url).json()['application']['status'], 'open')

        self.page.route('**/profiles/1/applications/1574', lambda route: route.fulfill(
            status=503, json={'detail': 'Could not save. Try again.'}), times=1)
        finish.click()
        expect(self.page.get_by_text('Could not save. Try again.', exact=True)).to_be_visible()
        finish.click()
        workflow = self.page.get_by_role('navigation', name='Application workflow')
        expect(workflow.get_by_role('status')).to_have_text('Applied')
        self.assertEqual(self.context.request.get(job_url).json()['application']['status'], 'waiting_for_reply')
        self.page.reload()
        expect(workflow.get_by_role('status')).to_have_text('Applied')
        expect(finish).to_have_count(0)

    def test_preparation_downloads_a_verified_pdf(self):
        from pypdf import PdfReader
        from tests.test_application_documents_v2_unit import letter

        self.setup_preparation()
        endpoint = self.origin + '/api/v1/profiles/1/application-documents/letter?job_id=1574'
        saved = self.context.request.put(endpoint, data={'body': letter(), 'expected_version': 0})
        self.assertTrue(saved.ok, saved.text())

        application = self.page
        expect(application.get_by_role('heading', name=re.compile(r'Prepare your application|Base CV needs review'))).to_be_visible()
        with (
            application.expect_download(timeout=30000) as downloaded,
            application.expect_response(
                lambda response: '/letter/pdf?' in response.url and response.status != 202,
                timeout=30000,
            ) as rendered,
        ):
            with application.expect_response(lambda response: '/letter/pdf?' in response.url) as first:
                application.get_by_role('button', name='Download PDF', exact=True).click()
            self.assertEqual(first.value.status, 202)
            subprocess.run([sys.executable, '-c', (
                'from hiring_scraper.app.application_preparation_queue import process_render_once; '
                'from hiring_scraper.app.application_preparation_worker import render; '
                'assert process_render_once(render)'
            )], cwd=ROOT, check=True, timeout=25, env={**os.environ, 'DATABASE_URL': pg.url()})

            response = rendered.value
            self.assertEqual(response.status, 200, response.text() if not response.ok else '')

        artifact = downloaded.value
        self.assertEqual(artifact.suggested_filename, 'Cover_Letter_Research_Labs_Research.pdf')
        reader = PdfReader(artifact.path())
        self.assertEqual(len(reader.pages), 1)
        self.assertIn('I build reliable services.', reader.pages[0].extract_text())
        self.assertNotIn('Employer GmbH', reader.pages[0].extract_text())

    def test_document_editor_blocks_rich_drops_and_removes_rich_nodes(self):
        from tests.test_application_documents_v2_unit import letter

        self.upload_base()
        endpoint = self.origin + '/api/v1/profiles/1/application-documents/letter?job_id=1574'
        saved = self.context.request.put(endpoint, data={'body': letter(), 'expected_version': 0})
        self.assertTrue(saved.ok, saved.text())
        self.page.add_init_script("""(() => {
          const property = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'contentEditable');
          Object.defineProperty(HTMLElement.prototype, 'contentEditable', {
            ...property,
            set(value) { property.set.call(this, value === 'plaintext-only' ? 'true' : value); }
          });
        })();""")
        self.page.goto(self.origin + '/jobs/1574/apply?profile_id=1')
        toolbar = self.page.get_by_role('toolbar', name='Document editor controls')
        expect(toolbar.get_by_role('button', name='View', exact=True)).to_have_attribute('aria-pressed', 'true')
        expect(self.page.get_by_role('toolbar', name='Edit controls')).to_have_count(0)
        expect(self.page.get_by_role('region', name='AI section editor')).to_have_count(0)
        paragraph = self.page.locator('[data-editable-unit="u-p1"]')
        expect(paragraph).to_have_count(0)
        toolbar.get_by_role('button', name='Edit', exact=True).click()
        expect(self.page.get_by_role('toolbar', name='Edit controls').get_by_role('button', name='Undo last edit')).to_be_visible()
        expect(paragraph).to_have_attribute('contenteditable', 'true')
        result = paragraph.evaluate("""el => {
          const drop = new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: new DataTransfer()});
          drop.dataTransfer.setData('text/html', '<b>Fictional drop</b>');
          el.dispatchEvent(drop);
          el.append(document.createElement('b'));
          el.dispatchEvent(new InputEvent('input', {bubbles: true}));
          return [drop.defaultPrevented, el.childElementCount, el.textContent];
        }""")
        self.assertEqual(result, [True, 0, 'I build reliable services.'])

    def test_structured_document_conflict_preserves_the_local_edit(self):
        from tests.test_application_documents_v2_unit import letter

        self.upload_base()
        api = self.origin + '/api/v1/profiles/1/application-documents'
        endpoint = f'{api}/letter?job_id=1574'
        initial = self.context.request.put(endpoint, data={'body': letter(), 'expected_version': 0})
        self.assertTrue(initial.ok, initial.text())
        self.page.goto(self.origin + '/jobs/1574/apply?profile_id=1')
        toolbar = self.page.get_by_role('toolbar', name='Document editor controls')
        toolbar.get_by_role('button', name='Edit', exact=True).click()
        paragraph = self.page.locator('[data-editable-unit="u-p1"]')
        expect(paragraph).to_have_text('I build reliable services.')
        server_edit = self.context.request.put(endpoint, data={
            'body': letter(paragraph='A newer saved paragraph.'), 'expected_version': 1,
            'expected_revision': initial.json()['revision'],
        })
        self.assertTrue(server_edit.ok, server_edit.text())
        paragraph.fill('My reviewed paragraph.')
        expect(self.page.get_by_text('Your local edits are still here.', exact=False)).to_be_visible()
        expect(paragraph).to_have_text('My reviewed paragraph.')
        overwrite = self.page.get_by_role('button', name='Overwrite with my edits')
        expect(overwrite).to_be_enabled()
        overwrite.click()
        expect(self.page.get_by_text('Your local edits are still here.', exact=False)).to_have_count(0)
        expect(self.page.get_by_text('Saved', exact=True)).to_be_visible()
        saved = self.context.request.get(f'{api}?job_id=1574').json()['letter']
        self.assertEqual(saved['version'], 3)
        body = saved['body']
        self.assertEqual(body['paragraphs'][0]['text'], 'My reviewed paragraph.')
