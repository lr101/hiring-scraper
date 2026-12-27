from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import types
import unittest
from unittest.mock import patch

from hiring_scraper.app import application_documents_v2 as documents
from hiring_scraper.app import application_pipeline as pipeline
from hiring_scraper.app import auto_preparation
from hiring_scraper.app import posting_fetch as pf
from hiring_scraper.app import search_snapshots
from hiring_scraper.app.application_pdf import RenderResult
from hiring_scraper.app.models import ApplicationMotivation, Company, Job, JobAnalysis, JobFeed, ProfileCV, UserProfile
from hiring_scraper.documents import CvDocument
from tests.test_application_pipeline import cv_reply, inputs, letter_reply, slot_letter_reply


class _FakeClient:
    def __init__(self, responses: dict[str, tuple[dict, bytes]]):
        self.responses = responses
        self.requested: list[str] = []

    def get(self, url: str):
        self.requested.append(url)
        if url in self.responses:
            return self.responses[url]
        return {'state': 'error', 'status': 404, 'final_url': url, 'content_type': 'text/html'}, b''


def _make_hooks():
    checkpoints: dict = {}
    published: list = []
    stages: list[str] = []

    def commit(key, checkpoint, outputs):
        published.extend(outputs)
        if checkpoint is not None:
            checkpoints[key] = checkpoint

    hooks = pipeline.StageHooks(checkpoints.get, commit, stages.append, lambda: False)
    return hooks, checkpoints, published, stages


class LanguageDetectionLessonsTests(unittest.TestCase):
    def test_dutch_and_swedish_postings_with_english_nav_and_footer_stay_foreign(self):
        english_nav = '\n'.join([
            'Skip to main content',
            'Home',
            'Careers',
            'Jobs',
            'Apply now',
            'Save job',
            'Share this job',
            'Location: Amsterdam',
            'Job ID: 27700',
            'Accept all cookies',
        ])
        english_footer = (
            '\n\nAbout Vattenfall\n'
            + ' '.join([
                'We are looking for talented people who want to work with our international teams '
                'across Europe to deliver clean energy solutions for our customers and communities.'
            ] * 35)
            + '\n\nSimilar jobs\n'
            + ' '.join(['Apply for more exciting opportunities and join our company across roles.'] * 15)
        )
        dutch_body = ' '.join([
            'Wij zoeken een ervaren collega voor onze afdeling binnen de energietransitie. '
            'In deze functie werk je samen met klanten en collega teams aan nieuwe projecten. '
            'Jouw werkzaamheden en ervaring helpen ons om processen te verbeteren en doelen te bereiken. '
            'Solliciteer direct op deze vacature voor goede arbeidsvoorwaarden en salaris in Nederland.'
        ] * 5)
        dutch_job = types.SimpleNamespace(
            title='Project Coordinator Energietransitie',
            url='https://careers.vattenfall.com/en/jobs/project-coordinator-277/',
            raw_metadata={},
            description=f'{english_nav}\n\n{dutch_body}{english_footer}',
        )
        self.assertEqual(auto_preparation.posting_language_with_detail(dutch_job), ('other', 'nl'))

        swedish_short_body = ' '.join([
            'Vill du vara med och utveckla våra tjänster för kunder i Sverige? '
            'Vi söker någon som har erfarenhet av arbete tillsammans med kollegor inom projekt. '
            'I tjänsten kommer du att bidra med dina kunskaper och driva olika arbetsuppgifter framåt. '
            'Välkommen med din ansökan redan idag.'
        ] * 3)
        english_tail_without_heading = '\n\n' + ' '.join([
            'At our company we are looking for strong team players who have experience working with '
            'international stakeholders and want to join our organization for an exciting opportunity.'
        ] * 25)
        swedish_job = types.SimpleNamespace(
            title='Product Specialist till Vattenfall',
            url='https://careers.vattenfall.com/en/job/product-specialist-249',
            raw_metadata={},
            description=f'{english_nav}\n\n{swedish_short_body}{english_tail_without_heading}',
        )
        self.assertEqual(auto_preparation.posting_language_with_detail(swedish_job), ('other', 'sv'))

    def test_genuine_english_posting_on_foreign_domain_still_detects_english(self):
        en_on_nl = types.SimpleNamespace(
            title='Product Manager Energy Platform',
            url='https://careers.vattenfall.nl/jobs/product-manager-amsterdam',
            raw_metadata={},
            description=(
                'Welkom bij onze organisatie.\n\n'
                'We are looking for a Product Manager to join our international engineering and product team '
                'in Amsterdam. You will own product discovery, collaborate with stakeholders across markets, '
                'prioritize the roadmap, and deliver customer-facing digital services. '
                'Your qualifications include strong communication skills and hands-on product experience.'
            ),
        )
        self.assertEqual(auto_preparation.posting_language_with_detail(en_on_nl), ('en', None))

    def test_explicit_document_language_instructions_override_while_skill_requirements_do_not(self):
        german_body = ' '.join([
            'Wir suchen eine engagierte Verstärkung für unser Projektteam in Berlin. '
            'Zu Ihren Aufgaben gehören die Koordination von Kundenprojekten, die Abstimmung '
            'mit Fachabteilungen sowie die Weiterentwicklung unserer internen Prozesse. '
            'Sie bringen Berufserfahrung im Projektmanagement sowie Freude an Zusammenarbeit mit.'
        ] * 20)

        for directive in (
            'Bitte denken Sie daran, Ihren CV und weitere Bewerbungsunterlagen auf Englisch bereitzustellen.',
            'Bitte senden Sie Lebenslauf und Anschreiben auf Englisch an unser Recruiting-Team.',
            'Wir freuen uns auf Ihre englischsprachige Bewerbung über unser Portal.',
            'Bitte reichen Sie Ihre Unterlagen in englischer Sprache ein.',
        ):
            with self.subTest(directive=directive):
                job = types.SimpleNamespace(
                    title='Projektmanager (m/w/d)',
                    url='https://example.de/jobs/pm',
                    raw_metadata={},
                    description=f'{german_body}\n\nSo bewerben Sie sich:\n{directive}',
                )
                self.assertEqual(auto_preparation.posting_language_with_detail(job), ('en', None))

        en_requiring_de = types.SimpleNamespace(
            title='Project Coordinator',
            url='https://example.com/en/jobs/coordinator',
            raw_metadata={},
            description=(
                'We are looking for a project coordinator to work with our operations team across Europe. '
                'You will organize client milestones and coordinate with engineering partners.\n\n'
                'Please submit your CV and cover letter in German.'
            ),
        )
        self.assertEqual(auto_preparation.posting_language_with_detail(en_requiring_de), ('de', None))

        for non_override in (
            'Gute Englischkenntnisse in Wort und Schrift sowie sehr gute Deutschkenntnisse setzen wir voraus.',
            'Requirements: good English skills and structured collaboration across international teams.',
            'Das Bewerbungsgespräch findet auf Englisch statt.',
            'Sie erstellen technische Unterlagen auf Englisch für internationale Partner.',
            'Sie können Ihre Bewerbung auf Englisch oder Deutsch einreichen.',
        ):
            with self.subTest(non_override=non_override):
                job = types.SimpleNamespace(
                    title='Projektmanager (m/w/d)',
                    url='https://example.de/jobs/pm',
                    raw_metadata={},
                    description=f'{german_body}\n\nAnforderungen:\n{non_override}',
                )
                self.assertEqual(auto_preparation.posting_language_with_detail(job), ('de', None))

        en_either = types.SimpleNamespace(
            title='Product Manager',
            url='https://example.com/jobs/pm',
            raw_metadata={},
            description=(
                'We are looking for a Product Manager to lead our platform roadmap and collaborate with '
                'design and engineering teams. Feel free to apply in German or English.'
            ),
        )
        self.assertEqual(auto_preparation.posting_language_with_detail(en_either), ('en', None))


class PostingFetchDetailUrlLessonsTests(unittest.TestCase):
    def setUp(self):
        with pf._CACHE_LOCK:
            pf._CACHE.clear()
            pf._CONTACT_CACHE.clear()

    def test_synthetic_role_url_exposes_unambiguous_detail_url_and_keeps_legacy_caller_compatible(self):
        listing_html = b"""
        <html><body><main>
          <div class="job-card">
            <h3>IT Project Manager</h3>
            <p>Manage digital shipping programs across regional offices...</p>
            <a href="/jobs/111-it-project-manager">View Job</a>
          </div>
          <div class="job-card">
            <h3>Marine Operations Engineer</h3>
            <p>Coordinate fleet maintenance schedules...</p>
            <a href="/jobs/112-marine-operations">View Job</a>
          </div>
        </main></body></html>
        """
        detail_html = (
            '<html><body><main>'
            '<h1>IT Project Manager</h1>'
            '<p>'
            + ' '.join([
                'Lead international IT project delivery across logistics terminals, align technical '
                'requirements with business stakeholders, and manage vendor milestones end to end.'
            ] * 5)
            + '</p></main></body></html>'
        ).encode('utf-8')
        client = _FakeClient({
            'https://careers.msc.example/jobs': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://careers.msc.example/jobs', 'content_type': 'text/html'},
                listing_html,
            ),
            'https://careers.msc.example/jobs/111-it-project-manager': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://careers.msc.example/jobs/111-it-project-manager', 'content_type': 'text/html'},
                detail_html,
            ),
        })
        desc, detail_url = pf.fetch_posting_detail(
            'https://careers.msc.example/jobs#role-it-project-manager',
            job_title='IT Project Manager',
            existing_description='Short stub...',
            client_factory=lambda: client,
        )
        self.assertIsNotNone(desc)
        self.assertIn('international IT project delivery', desc)
        self.assertEqual(detail_url, 'https://careers.msc.example/jobs/111-it-project-manager')
        self.assertEqual(
            client.requested,
            ['https://careers.msc.example/jobs', 'https://careers.msc.example/jobs/111-it-project-manager'],
        )

        cached_desc, cached_url = pf.fetch_posting_detail(
            'https://careers.msc.example/jobs#role-it-project-manager',
            job_title='IT Project Manager',
            existing_description='A' * 1200,
            client_factory=lambda: client,
        )
        self.assertIsNone(cached_desc)
        self.assertEqual(cached_url, 'https://careers.msc.example/jobs/111-it-project-manager')
        self.assertEqual(len(client.requested), 2)

        legacy_desc = pf.fetch_full_posting_description(
            'https://careers.msc.example/jobs#role-it-project-manager',
            job_title='IT Project Manager',
            existing_description='Short stub...',
            client_factory=lambda: client,
        )
        self.assertEqual(legacy_desc, desc)

    def test_ambiguous_multi_title_listing_leaves_detail_url_unresolved(self):
        ambiguous_identical = b"""
        <html><body><main>
          <div class="job-card">
            <h3>IT Project Manager (m/w/d)</h3>
            <p>Hamburg office</p>
            <a href="/jobs/pm-hamburg">Read More</a>
          </div>
          <div class="job-card">
            <h3>IT Project Manager (m/w/d)</h3>
            <p>Munich office</p>
            <a href="/jobs/pm-munich">Read More</a>
          </div>
        </main></body></html>
        """
        client_identical = _FakeClient({
            'https://careers.msc.example/jobs': (
                {'state': 'ok', 'status': 200, 'final_url': 'https://careers.msc.example/jobs', 'content_type': 'text/html'},
                ambiguous_identical,
            ),
        })
        _desc, detail_url = pf.fetch_posting_detail(
            'https://careers.msc.example/jobs#role-it-project-manager',
            job_title='IT Project Manager (m/w/d)',
            existing_description='Short stub',
            client_factory=lambda: client_identical,
        )
        self.assertIsNone(detail_url)
        self.assertEqual(client_identical.requested, ['https://careers.msc.example/jobs'])

        ambiguous_variants = b"""
        <html><body><main>
          <div class="job-card">
            <h3>Senior Product Manager</h3>
            <a href="/jobs/senior-pm">Details</a>
          </div>
          <div class="job-card">
            <h3>Junior Product Manager</h3>
            <a href="/jobs/junior-pm">Details</a>
          </div>
        </main></body></html>
        """
        self.assertIsNone(
            pf._find_card_detail_url(
                ambiguous_variants.decode('utf-8'),
                'https://example.com/jobs',
                'Product Manager',
            )
        )

        exact_vs_senior = b"""
        <html><body><main>
          <div class="job-card">
            <h3><a href="/jobs/product-manager">Product Manager</a></h3>
            <a href="/jobs/product-manager">Read More</a>
          </div>
          <div class="job-card">
            <h3>Senior Product Manager</h3>
            <a href="/jobs/senior-product-manager">Read More</a>
          </div>
        </main></body></html>
        """
        self.assertEqual(
            pf._find_card_detail_url(
                exact_vs_senior.decode('utf-8'),
                'https://example.com/jobs',
                'Product Manager',
            ),
            'https://example.com/jobs/product-manager',
        )

        one_linked_one_inline = b"""
        <html><body><main>
          <div class="job-card">
            <h3>IT Project Manager</h3>
            <a href="/jobs/pm-1">Read More</a>
          </div>
          <div class="job-card">
            <h3>IT Project Manager</h3>
            <p>Inline only listing without link</p>
          </div>
        </main></body></html>
        """
        self.assertIsNone(
            pf._find_card_detail_url(
                one_linked_one_inline.decode('utf-8'),
                'https://example.com/jobs',
                'IT Project Manager',
            )
        )


class ExplicitEmployerExtractionLessonsTests(unittest.TestCase):
    def test_prefers_explicit_arbeitgeber_or_employer_over_hosting_platform_and_clears_platform_metadata(self):
        pioneers = Company(
            id=10,
            name='Pioneers Club',
            category='coworking',
            domain='pioneersclub.de',
            website_url='https://pioneersclub.de',
        )
        now = datetime(2026, 3, 12, tzinfo=timezone.utc)
        job = Job(
            id=279,
            external_id='pioneers-279',
            title='Digitalisierungscoach (m/w/d)',
            url='https://pioneersclub.de/jobs/digitalisierungscoach',
            is_active=True,
            first_seen_at=now,
            last_seen_at=now,
            description=(
                'Digitalisierungscoach (m/w/d)\n'
                'Arbeitgeber: Sparkasse Bielefeld\n'
                'Standort: Bielefeld\n\n'
                'Begleiten Sie Teams bei der Einführung digitaler Arbeitsweisen.'
            ),
            raw_metadata={'hiring_organization': {'name': 'Pioneers Club'}},
            feed=JobFeed(company=pioneers, provider='html', board_url='https://pioneersclub.de/jobs', status='ok'),
            locations=[],
        )
        self.assertEqual(search_snapshots.job_employer_name(job), 'Sparkasse Bielefeld')
        rendered = search_snapshots.job_json(job)
        self.assertEqual(rendered['company_name'], 'Sparkasse Bielefeld')
        self.assertTrue(rendered['company_name_is_employer'])

        profile = UserProfile(id=1, name='Dara Finch', preferences={})
        session = types.SimpleNamespace(get=lambda model, _id: {
            UserProfile: profile,
            Job: job,
            ProfileCV: None,
            JobAnalysis: None,
            ApplicationMotivation: None,
        }[model])
        base_cv = inputs().base_cv
        with patch.object(documents, 'base_cv_document', return_value=(base_cv, 'stored', [])):
            fields, _ = documents.snapshot_inputs(session, 1, 279, 'de')
        self.assertEqual(fields['job']['company_name'], 'Sparkasse Bielefeld')
        self.assertNotIn('company_profile', fields['job'])
        self.assertNotIn('company_website', fields['job'])

    def test_explicit_employer_extraction_formats_and_normal_single_employer_unchanged(self):
        for text, expected in (
            ('**Arbeitgeber:** Sparkasse Bielefeld', 'Sparkasse Bielefeld'),
            ('Standort: Bielefeld | Arbeitgeber: Sparkasse Bielefeld | Vollzeit', 'Sparkasse Bielefeld'),
            ('Employer: Acme Mobility GmbH', 'Acme Mobility GmbH'),
            ('<dl><dt>Arbeitgeber</dt><dd>B. Braun Melsungen AG</dd></dl>', 'B. Braun Melsungen AG'),
            ('Employer: IS Solutions GmbH', 'IS Solutions GmbH'),
            ('Arbeitgeber:\nStadtwerke Bielefeld GmbH', 'Stadtwerke Bielefeld GmbH'),
            ('Arbeitgeber: Wir sind ein mittelständisches Familienunternehmen.', None),
            ('Employer: We are a fast-growing startup based in Berlin.', None),
            ('Arbeitgeber: Vertraulich', None),
            ('Employer: Equal Opportunity Employer', None),
            ('Arbeitgeber: attraktive Vergütung, 30 Tage Urlaub, Homeoffice', None),
            ('Arbeitgeber: Ein moderner Arbeitgeber im öffentlichen Dienst', None),
            ('Was wir als Arbeitgeber bieten:\nFlache Hierarchien', None),
        ):
            with self.subTest(text=text):
                self.assertEqual(search_snapshots.extract_explicit_employer_name(text), expected)

        kestrel = Company(
            id=11,
            name='Kestrel Werke GmbH',
            category='manufacturing',
            domain='kestrel.example',
            website_url='https://kestrel.example',
        )
        normal_job = Job(
            id=11,
            title='Projektmanager (m/w/d)',
            url='https://kestrel.example/jobs/pm',
            is_active=True,
            description=(
                'Was wir als Arbeitgeber bieten: 30 Tage Urlaub und flexible Arbeitszeiten.\n'
                'Arbeitgeber: Wir sind ein Familienunternehmen in Heidelberg.'
            ),
            feed=JobFeed(company=kestrel),
        )
        self.assertEqual(search_snapshots.job_employer_name(normal_job), 'Kestrel Werke GmbH')

        profile = UserProfile(id=1, name='Dara Finch', preferences={})
        session = types.SimpleNamespace(get=lambda model, _id: {
            UserProfile: profile,
            Job: normal_job,
            ProfileCV: None,
            JobAnalysis: None,
            ApplicationMotivation: None,
        }[model])
        base_cv = inputs().base_cv
        with patch.object(documents, 'base_cv_document', return_value=(base_cv, 'stored', [])):
            fields, _ = documents.snapshot_inputs(session, 1, 11, 'de')
        self.assertEqual(fields['job']['company_name'], 'Kestrel Werke GmbH')
        self.assertEqual(fields['job']['company_website'], 'https://kestrel.example/')
        self.assertIn('manufacturing', fields['job']['company_profile'])

        direct_employer = Company(id=12, name='Sparkasse Bielefeld eG')
        relational_job = Job(
            id=12,
            title='Analyst',
            is_active=True,
            description='Arbeitgeber: Other Name GmbH',
            employer_company=direct_employer,
            feed=JobFeed(company=kestrel),
        )
        self.assertEqual(search_snapshots.job_employer_name(relational_job), 'Sparkasse Bielefeld eG')

    def test_run_prepare_switches_company_when_fetched_posting_reveals_explicit_employer(self):
        base_cv = inputs('fast').base_cv

        class DummySession:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        class FakeProgress:
            def __init__(self):
                self.checkpoints: dict = {}
                self.record = {'published': {}, 'held': {}}

            def load(self, key):
                return self.checkpoints.get(key)

            def checkpoint(self, key, value):
                self.checkpoints[key] = value

            def __call__(self, _stage):
                pass

            def cancelled(self):
                return False

        captured: list[pipeline.PreparationInput] = []

        def fake_prepare(inp, *_args):
            captured.append(inp)
            return pipeline.PreparationResult(base_cv, {}, [], {}, {'cv': {'state': 'completed'}})

        fields = {
            'base_cv': deepcopy(base_cv),
            'profile': {},
            'job': {
                'title': 'Digitalisierungscoach (m/w/d)',
                'company_name': 'Pioneers Club',
                'company_profile': 'Industry/category: coworking | Website: https://pioneersclub.de/',
                'company_website': 'https://pioneersclub.de/',
                'location': 'Bielefeld',
                'url': 'https://pioneersclub.de/jobs/digitalisierungscoach',
                'description': 'Kurzer Auszug...',
            },
            'language': 'de',
            'mode': 'fast',
            'today': inputs('fast').today,
            'targets': None,
        }
        fuller = (
            'Digitalisierungscoach (m/w/d)\n'
            'Arbeitgeber: Sparkasse Bielefeld\n'
            + ' '.join(['Begleiten Sie Teams bei der Einführung moderner digitaler Arbeitsweisen.'] * 14)
        )
        progress = FakeProgress()
        with patch.object(documents, 'SessionLocal', DummySession), \
                patch.object(documents, 'snapshot_inputs', side_effect=lambda *_: (deepcopy(fields), 1)), \
                patch.object(documents, '_photo', return_value=None), \
                patch('hiring_scraper.app.posting_fetch.fetch_full_posting_description', return_value=fuller), \
                patch('hiring_scraper.app.posting_fetch.fetch_posting_contact_text', return_value=None), \
                patch('hiring_scraper.app.company_research.research_company_brief') as research_brief, \
                patch('hiring_scraper.app.application_pdf.available', return_value=False), \
                patch.object(pipeline, 'codex_generate', return_value=lambda *_: {}), \
                patch.object(pipeline, 'prepare_documents', side_effect=fake_prepare):
            documents.run_prepare(1, {'job_id': 279, 'language': 'de', 'mode': 'fast'}, progress)
            documents.run_prepare(1, {'job_id': 279, 'language': 'de', 'mode': 'fast'}, progress)

        research_brief.assert_not_called()
        self.assertEqual(len(captured), 2)
        for inp_seen in captured:
            self.assertEqual(inp_seen.job['company_name'], 'Sparkasse Bielefeld')
            self.assertNotIn('company_website', inp_seen.job)
            self.assertNotIn('company_profile', inp_seen.job)


class ReviewResolutionAndPortalEmailBanLessonsTests(unittest.TestCase):
    def _docs_and_ground(self, inp=None, reply=None):
        inp = inp or inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        letter = pipeline._letter_draft(reply or letter_reply(), inp, base)
        docs = {'cv': base, 'letter': letter}
        ground = lambda doc: pipeline._ground(doc, evidence, inp, base)
        return inp, base, evidence, docs, ground

    def test_high_review_grounding_with_removed_claim_or_quote_is_cleared_while_unverified_stays_blocking(self):
        reply = letter_reply()
        reply['paragraphs'][0]['text'] = (
            'What I enjoy most is turning tactile museum tables into welcoming spaces for visitors. '
            'I am drawn to Wren Museum because your exhibits ask visitors to make something for themselves. '
            'I am eager to design activities that make it easy for visitors to try a new material, '
            'ask a question and take that interest home with them across generations.'
        )
        clean_p1 = (
            'I am drawn to Wren Museum because your exhibits ask visitors to make something for themselves. '
            'I am eager to design activities that make it easy for visitors to try a new material, '
            'ask a question and take that interest home with them across generations of visiting families.'
        )
        inp, base, evidence, docs, ground = self._docs_and_ground(reply=reply)

        for field_name, claim_value in (('claim', 'What I enjoy most'), ('quote', '"What I enjoy most"')):
            with self.subTest(field_name=field_name):
                reviewed, findings, applied, malformed = pipeline._review(
                    {
                        'findings': [{
                            'document': 'letter',
                            'unit_id': 'u-letter-p1',
                            'category': 'grounding',
                            'severity': 'high',
                            'message': 'Invented personal preference not stated in evidence.',
                            'suggestion': 'Remove the personal preference opener.',
                            field_name: claim_value,
                            'replacement': '',
                        }],
                        'patches': [{
                            'document': 'letter',
                            'unit_id': 'u-letter-p1',
                            'kind': 'rephrase',
                            'text': clean_p1,
                        }],
                    },
                    docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
                )
                self.assertEqual(malformed, 0)
                self.assertEqual(len(applied), 1)
                self.assertNotIn('What I enjoy most', reviewed['letter'].paragraphs[0].text)
                self.assertEqual([f for f in findings if f.severity == 'high'], [])

        _, kept_no_claim, applied_no_claim, _ = pipeline._review(
            {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Unsupported motivation claim.',
                    'suggestion': 'Tighten opening.',
                    'claim': '',
                    'replacement': '',
                }],
                'patches': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'kind': 'rephrase',
                    'text': clean_p1,
                }],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(len(applied_no_claim), 1)
        self.assertEqual(len([f for f in kept_no_claim if f.severity == 'high']), 1)

        unrelated_edit = reply['paragraphs'][0]['text'].replace('across generations', 'across community visits')
        _, kept_still_present, _, _ = pipeline._review(
            {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Invented personal preference.',
                    'suggestion': 'Remove preference.',
                    'claim': 'What I enjoy most',
                    'replacement': '',
                }],
                'patches': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'kind': 'rephrase',
                    'text': unrelated_edit,
                }],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(len([f for f in kept_still_present if f.severity == 'high']), 1)

        other_unit_edit = (
            'At Sedge Workshop I worked with librarians to design a public workshop. '
            'That work shaped how I set visitors up to participate with clear visual prompts and approachable table layouts. '
            'Clear table choices help people join in at their own pace without repeated explanations.'
        )
        _, kept_other_unit, _, _ = pipeline._review(
            {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Invented personal preference.',
                    'suggestion': 'Remove preference.',
                    'claim': 'What I enjoy most',
                    'replacement': '',
                }],
                'patches': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p2',
                    'kind': 'rephrase',
                    'text': other_unit_edit,
                }],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(len([f for f in kept_other_unit if f.severity == 'high']), 1)

        existing_high_ground = lambda doc: [
            pipeline._finding(
                'letter',
                'unsupported_number',
                'Unsupported number remains on paragraph 1.',
                unit_id='u-letter-p1',
                severity='high',
            )
        ] if isinstance(doc, pipeline.LetterDocument) else []
        _, kept_ground_failed, _, _ = pipeline._review(
            {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Invented personal preference.',
                    'suggestion': 'Remove preference.',
                    'claim': 'What I enjoy most',
                    'replacement': '',
                }],
                'patches': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'kind': 'rephrase',
                    'text': clean_p1,
                }],
            },
            docs, existing_high_ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(len([f for f in kept_ground_failed if f.severity == 'high']), 1)

    def test_finding_replacement_without_explicit_patch_routes_through_valid_review_edit(self):
        reply = letter_reply()
        reply['paragraphs'][0]['text'] = (
            'What I enjoy most is planning tactile museum tables for visiting families. '
            'I am drawn to Wren Museum because your exhibits ask visitors to make something for themselves. '
            'I am eager to design activities that make it easy for visitors to try a new material, '
            'ask a question and take that interest home with them across generations.'
        )
        fixed_p1 = (
            'I am drawn to Wren Museum because your exhibits ask visitors to make something for themselves. '
            'I am eager to design activities that make it easy for visitors to try a new material, '
            'ask a question and take that interest home with them across generations of visiting families.'
        )
        inp, base, evidence, docs, ground = self._docs_and_ground(reply=reply)

        reviewed, findings, applied, malformed = pipeline._review(
            {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Invented personal preference not in evidence.',
                    'suggestion': 'Remove the invented preference.',
                    'claim': 'What I enjoy most',
                    'replacement': fixed_p1,
                }],
                'patches': [],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(malformed, 0)
        self.assertEqual(applied, [{'document': 'letter', 'unit_id': 'u-letter-p1', 'kind': 'replacement'}])
        self.assertEqual(reviewed['letter'].paragraphs[0].text, fixed_p1)
        self.assertEqual([f for f in findings if f.severity == 'high'], [])

        for bad_replacement in (
            'Short fragment only',
            "I'm drawn to Wren Museum because your exhibits ask visitors to make something for themselves. "
            "I'm eager to design activities that make it easy for visitors to try a new material, "
            "ask a question and take that interest home with them across generations of visiting families.",
        ):
            with self.subTest(bad_replacement=bad_replacement[:30]):
                untouched, bad_findings, bad_applied, _ = pipeline._review(
                    {
                        'findings': [{
                            'document': 'letter',
                            'unit_id': 'u-letter-p1',
                            'category': 'grounding',
                            'severity': 'high',
                            'message': 'Invented personal preference.',
                            'suggestion': 'Remove preference.',
                            'claim': 'What I enjoy most',
                            'replacement': bad_replacement,
                        }],
                        'patches': [],
                    },
                    docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
                )
                self.assertEqual(bad_applied, [])
                self.assertEqual(untouched['letter'].paragraphs[0].text, reply['paragraphs'][0]['text'])
                self.assertEqual(len([f for f in bad_findings if f.severity == 'high']), 1)

        untouched_content, content_findings, content_applied, _ = pipeline._review(
            {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Invented personal preference.',
                    'suggestion': 'Remove preference.',
                    'claim': 'What I enjoy most',
                    'replacement': fixed_p1,
                }],
                'patches': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'kind': 'content',
                    'text': fixed_p1,
                }],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(content_applied, [])
        self.assertEqual(untouched_content['letter'].paragraphs[0].text, reply['paragraphs'][0]['text'])
        self.assertTrue(any(f.severity == 'high' for f in content_findings))

    def test_overflow_revert_restores_high_grounding_finding(self):
        inp = inputs('full')
        hooks, _, _, _ = _make_hooks()
        draft_letter = letter_reply()
        draft_letter['paragraphs'][0]['text'] = (
            'What I enjoy most is planning tactile museum tables for visiting families. '
            'I am drawn to Wren Museum because your exhibits ask visitors to make something for themselves. '
            'I am eager to design activities that make it easy for visitors to try a new material, '
            'ask a question and take that interest home with them across generations.'
        )
        overflow_patch = (
            'I am drawn to Wren Museum because your exhibits ask visitors to make something for themselves. '
            'I am eager to design activities that make it easy for visitors to try a new material, '
            'ask a question and take that interest home with them across generations of visiting families '
            'and community learners throughout the entire season.'
        )

        def render(kind, doc):
            if kind == 'letter':
                overflows = 'entire season' in doc['paragraphs'][0]['text']
                return RenderResult(b'', 2 if overflows else 1, '', [], overflows)
            return RenderResult(b'', 1, '', [], False)

        def generate(prompt, schema):
            if 'Tailor the CV' in prompt:
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                return slot_letter_reply(schema, draft_letter, duty='Plan hands-on exhibits')
            return {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'category': 'grounding',
                    'severity': 'high',
                    'message': 'Invented personal preference.',
                    'suggestion': 'Remove preference.',
                    'claim': 'What I enjoy most',
                    'replacement': '',
                }],
                'patches': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-p1',
                    'kind': 'rephrase',
                    'text': overflow_patch,
                }],
            }

        result = pipeline.prepare_documents(inp, generate, hooks, render)
        self.assertEqual(result.telemetry['applied_patches'], [])
        self.assertIn('What I enjoy most', result.letter['paragraphs'][0]['text'])
        self.assertTrue(any(
            f['document'] == 'letter' and f['code'] == 'review_grounding' and f['severity'] == 'high'
            for f in result.findings
        ))

    def test_portal_only_email_ban_sets_email_allowed_false_across_letter_and_review(self):
        for forbidden_text in (
            'Bitte nutzen Sie unser Karriereportal. Bewerbungen per E-Mail können leider nicht berücksichtigt werden.',
            'Bewerbungen per E-Mail oder Post werden nicht berücksichtigt.',
            'Bewerbungen per E-Mail können wir aus Datenschutzgründen nicht berücksichtigen.',
            'Keine E-Mail-Bewerbungen.',
            'Please apply online. Applications sent by e-mail or post cannot be considered.',
            'We do not accept applications by email.',
        ):
            with self.subTest(forbidden_text=forbidden_text):
                self.assertFalse(pipeline.posting_allows_email(forbidden_text))

        for allowed_text in (
            'Plan hands-on exhibits for our museum team.',
            'Bitte senden Sie Ihre Bewerbung per E-Mail an jobs@example.de.',
            'Bewerbungen per Post werden nicht berücksichtigt. Bitte bewerben Sie sich per E-Mail.',
            'Unvollständige Bewerbungen können nicht berücksichtigt werden.',
            'Bitte bewerben Sie sich über unser Portal. Bei Rückfragen erreichen Sie uns per E-Mail.',
        ):
            with self.subTest(allowed_text=allowed_text):
                self.assertTrue(pipeline.posting_allows_email(allowed_text))

        inp = replace(
            inputs('full'),
            job={
                'title': 'Designer',
                'company_name': 'ITDZ Berlin',
                'location': 'Berlin',
                'description': (
                    'Plan hands-on exhibits for digital public services. '
                    'Bewerbungen per E-Mail können leider nicht berücksichtigt werden.'
                ),
            },
        )
        hooks, _, _, _ = _make_hooks()
        seen_prompts: dict[str, str] = {}

        def generate(prompt, schema):
            if 'Tailor the CV' in prompt:
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                seen_prompts['letter'] = prompt
                payload = slot_letter_reply(schema, letter_reply(), duty='Plan hands-on exhibits')
                payload['email_body'] = None
                return payload
            seen_prompts['review'] = prompt
            return {
                'findings': [{
                    'document': 'letter',
                    'unit_id': 'u-letter-email',
                    'category': 'format',
                    'severity': 'high',
                    'message': 'Unused email body for portal-only role.',
                    'suggestion': '',
                    'claim': '',
                    'replacement': '',
                }],
                'patches': [],
            }

        result = pipeline.prepare_documents(inp, generate, hooks)
        self.assertIn('EMAIL ALLOWED\nfalse', seen_prompts['letter'])
        self.assertIn('EMAIL ALLOWED\nfalse', seen_prompts['review'])
        self.assertNotIn('EMAIL BODY\n', seen_prompts['review'])
        self.assertEqual(result.letter['email_body'], '')
        self.assertFalse(any(f['severity'] == 'high' for f in result.findings))

        allowed_hooks, _, _, _ = _make_hooks()
        allowed_prompts: dict[str, str] = {}

        def generate_allowed(prompt, schema):
            if 'Tailor the CV' in prompt:
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                allowed_prompts['letter'] = prompt
                return slot_letter_reply(schema, letter_reply(), duty='Plan hands-on exhibits')
            allowed_prompts['review'] = prompt
            return {'findings': [], 'patches': []}

        allowed_result = pipeline.prepare_documents(inputs('full'), generate_allowed, allowed_hooks)
        self.assertIn('EMAIL ALLOWED\ntrue', allowed_prompts['letter'])
        self.assertIn('EMAIL ALLOWED\ntrue', allowed_prompts['review'])
        self.assertIn('EMAIL BODY\n', allowed_prompts['review'])
        self.assertTrue(bool(allowed_result.letter['email_body'].strip()))

    def test_prompts_encode_action_only_examples_anti_invention_and_claim_quoting_concisely(self):
        letter_prompt = (pipeline.PROMPTS / 'letter.txt').read_text(encoding='utf-8')
        review_prompt = (pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8')

        self.assertIn('action-only example', letter_prompt)
        self.assertIn('what I enjoy most', letter_prompt)
        self.assertIn('`weil`, `dafür`', letter_prompt)
        self.assertIn('EMAIL ALLOWED', letter_prompt)
        self.assertLessEqual(len(letter_prompt.split()), int(2554 * 0.65))

        self.assertIn('Action-only examples are valid', review_prompt)
        self.assertIn('what I enjoy most', review_prompt)
        self.assertIn('`weil`, `dafür`', review_prompt)
        self.assertIn('quote the exact unsupported `claim` verbatim', review_prompt)
        self.assertIn('EMAIL ALLOWED', review_prompt)


if __name__ == '__main__':
    unittest.main()
