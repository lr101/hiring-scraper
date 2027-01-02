from copy import deepcopy
from dataclasses import replace
import json
import types
import unittest
from unittest.mock import Mock, patch

from pydantic import ValidationError

from hiring_scraper.app import application_documents_v2 as documents
from hiring_scraper.app import application_pipeline as pipeline
from hiring_scraper.app.application_pdf import RenderResult
from hiring_scraper.app.models import ApplicationMotivation, Company, Job, JobAnalysis, JobFeed, ProfileCV, UserProfile
from hiring_scraper.documents import CvDocument
from tests.test_application_pipeline import cv_reply, inputs, letter_reply, slot_letter_reply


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


class ContactMetadataAndPostingRetentionTests(unittest.TestCase):
    def test_snapshot_inputs_whitelists_contact_metadata_and_salutation_uses_it(self):
        profile = UserProfile(id=1, name='Dara Finch', preferences={})
        job = Job(
            title='Projektmanager (m/w/d)',
            is_active=True,
            url='https://example.test/jobs/pm',
            description='Wir suchen Unterstützung für unsere Kundenprojekte.',
            feed=JobFeed(company=Company(name='Kestrel Werke GmbH')),
            raw_metadata={
                'contact_name': '  Frau Anna Müller  ',
                'contact_email': 'anna.mueller@kestrel.example',
                'recruiter': 'Herr Max Weber',
                'contact': {
                    'salutation': 'Frau',
                    'title': 'Dr.',
                    'name': 'Clara Berg',
                    'email': 'clara@kestrel.example',
                    'ignored_secret': 'do-not-leak',
                },
                'source_page_url': 'https://example.test/board',
                'scraper_debug': {'internal': True},
            },
        )
        session = types.SimpleNamespace(get=lambda model, _id: {
            UserProfile: profile,
            Job: job,
            ProfileCV: None,
            JobAnalysis: None,
            ApplicationMotivation: None,
        }[model])
        base_cv = inputs().base_cv
        with patch.object(documents, 'base_cv_document', return_value=(base_cv, 'stored', [])):
            fields, _ = documents.snapshot_inputs(session, 1, 2, 'de')

        raw_meta = fields['job']['raw_metadata']
        self.assertEqual(raw_meta['contact_name'], 'Frau Anna Müller')
        self.assertEqual(raw_meta['contact_email'], 'anna.mueller@kestrel.example')
        self.assertEqual(raw_meta['recruiter'], 'Herr Max Weber')
        self.assertEqual(raw_meta['contact'], {
            'salutation': 'Frau',
            'title': 'Dr.',
            'name': 'Clara Berg',
            'email': 'clara@kestrel.example',
        })
        self.assertNotIn('source_page_url', raw_meta)
        self.assertNotIn('scraper_debug', raw_meta)

        inp = pipeline.PreparationInput(**fields)
        self.assertEqual(pipeline._salutation(inp, 'Kestrel Werke GmbH', ''), 'Sehr geehrte Frau Müller,')

        nested_only = replace(inp, job={**inp.job, 'raw_metadata': {'contact': raw_meta['contact']}})
        self.assertEqual(pipeline._salutation(nested_only, 'Kestrel Werke GmbH', ''), 'Sehr geehrte Frau Dr. Berg,')

        recruiter_only = replace(inp, job={**inp.job, 'raw_metadata': {'recruiter': 'Herr Max Weber'}})
        self.assertEqual(pipeline._salutation(recruiter_only, 'Kestrel Werke GmbH', ''), 'Sehr geehrter Herr Weber,')

        job.raw_metadata = {'source_page_url': 'https://example.test/board'}
        with patch.object(documents, 'base_cv_document', return_value=(base_cv, 'stored', [])):
            plain_fields, _ = documents.snapshot_inputs(session, 1, 2, 'de')
        self.assertNotIn('raw_metadata', plain_fields['job'])
        plain_inp = pipeline.PreparationInput(**plain_fields)
        self.assertEqual(pipeline._salutation(plain_inp, 'Kestrel Werke GmbH', ''), 'Liebes Team von Kestrel Werke,')

    def test_run_prepare_preserves_fuller_fetched_posting_text_across_resume(self):
        base_inp = replace(inputs('fast'), language='de', job={
            'title': 'Projektmanager (m/w/d)',
            'company_name': 'Kestrel Werke GmbH',
            'location': 'Heidelberg',
            'url': 'https://example.test/jobs/pm',
            'description': 'Kurzer Auszug...',
        })
        base_inp.base_cv['language'] = 'de'
        fuller_description = (
            'Projektmanager (m/w/d) — Kennziffer 2026-PM-42\n'
            'Sie planen und koordinieren digitale Kundenprojekte, stimmen Anforderungen mit '
            'Fachabteilungen und externen Partnern ab und sichern verlässliche Meilensteine. '
            + ' '.join(['Ausführliche Projektbeschreibung mit klaren Aufgaben.'] * 12)
            + '\nAnsprechpartnerin: Frau Sabine Klein'
        )
        checkpoints: dict = {}
        published: list = []

        class FakeProgress:
            def __init__(self):
                self.record = {'published': {}, 'held': {}}

            def load(self, key):
                return checkpoints.get(key)

            def checkpoint(self, key, value):
                checkpoints[key] = value

            def __call__(self, _stage):
                pass

            def cancelled(self):
                return False

        class DummySession:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        def make_fields():
            return {
                'base_cv': deepcopy(base_inp.base_cv),
                'profile': {},
                'job': deepcopy(base_inp.job),
                'language': 'de',
                'mode': 'fast',
                'today': base_inp.today,
                'targets': {'duties': ['Kurzer Auszug'], 'requirements': []},
            }, 1

        def fake_publish(_pid, _jid, _progress, _digest, _req, key, checkpoint, outputs):
            if checkpoint is not None:
                checkpoints[key] = checkpoint
            published.extend(outputs)

        seen_descriptions: list[str] = []
        cv_calls = 0

        def flaky_generate(prompt, schema):
            nonlocal cv_calls
            job_block = json.loads(prompt.split('\n\nJOB\n', 1)[1].split('\n\n', 1)[0])
            seen_descriptions.append(job_block['description'])
            if 'LetterExamples' not in schema.get('$defs', {}):
                cv_calls += 1
                return cv_reply()
            raise pipeline.GenerationError('timeout', retryable=False)

        progress = FakeProgress()
        with patch.object(documents, 'SessionLocal', DummySession), \
                patch.object(documents, 'snapshot_inputs', side_effect=lambda *_: make_fields()), \
                patch.object(documents, '_photo', return_value=None), \
                patch.object(documents, '_publish_stage', side_effect=fake_publish), \
                patch('hiring_scraper.app.posting_fetch.fetch_full_posting_description', return_value=fuller_description) as fetch_full, \
                patch('hiring_scraper.app.posting_fetch.fetch_posting_contact_text', return_value=None), \
                patch('hiring_scraper.app.application_pdf.available', return_value=False), \
                patch.object(pipeline, 'codex_generate', return_value=flaky_generate):
            with self.assertRaises(pipeline.GenerationError):
                documents.run_prepare(1, {'job_id': 2, 'language': 'de', 'mode': 'fast'}, progress)

        self.assertEqual(fetch_full.call_count, 1)
        self.assertEqual(cv_calls, 1)
        self.assertIn('Kennziffer 2026-PM-42', seen_descriptions[0])
        self.assertTrue(any(key.startswith('posting_fetch:') for key in checkpoints))

        de_letter = letter_reply()
        de_letter['paragraphs'][0]['text'] = (
            'mich begeistert strukturierte Projektarbeit, die Teams klar durch anspruchsvolle Aufgaben führt. '
            'Bei Kestrel Werke spricht mich die enge Koordination digitaler Kundenprojekte besonders an.'
        )
        de_letter['paragraphs'][1]['text'] = (
            'Bei Sedge Workshop entwickelte ich gemeinsam mit Fachkräften einen öffentlichen Workshop für neue Gäste. '
            'Dabei klärte ich Anforderungen frühzeitig, strukturierte die Abläufe an jeder Station und begleitete '
            'die Umsetzung bis zu ruhigen Abläufen im laufenden Betrieb.'
        )
        de_letter['paragraphs'][2]['text'] = (
            'Ich kommuniziere sicher auf Deutsch und Englisch und arbeite verlässlich mit internen Teams sowie '
            'externen Partnern zusammen, damit Projektpläne und Meilensteine im Alltag greifen.'
        )
        de_letter['closing']['text'] = 'Ich freue mich auf ein persönliches Gespräch mit Ihnen.'
        de_letter['email_body'] = {
            'paragraphs': [
                'im Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen für die Stelle als Projektmanager.',
                'Bei eventuellen Rückfragen stehe ich Ihnen gerne zur Verfügung.',
            ],
            'sources': ['job'],
        }

        resumed_prompts: list[str] = []

        def resumed_generate(prompt, schema):
            resumed_prompts.append(prompt)
            return slot_letter_reply(schema, de_letter, duty='Digitale Kundenprojekte koordinieren')

        with patch.object(documents, 'SessionLocal', DummySession), \
                patch.object(documents, 'snapshot_inputs', side_effect=lambda *_: make_fields()), \
                patch.object(documents, '_photo', return_value=None), \
                patch.object(documents, '_publish_stage', side_effect=fake_publish), \
                patch('hiring_scraper.app.posting_fetch.fetch_full_posting_description', return_value=None) as fetch_retry, \
                patch('hiring_scraper.app.posting_fetch.fetch_posting_contact_text', return_value=None), \
                patch('hiring_scraper.app.application_pdf.available', return_value=False), \
                patch.object(pipeline, 'codex_generate', return_value=resumed_generate):
            result = documents.run_prepare(1, {'job_id': 2, 'language': 'de', 'mode': 'fast'}, progress)

        fetch_retry.assert_not_called()
        self.assertEqual(result['stage_states']['cv'], 'resumed')
        self.assertEqual(result['stage_states']['letter'], 'completed')
        self.assertEqual(len(resumed_prompts), 1)
        self.assertIn('Kennziffer 2026-PM-42', resumed_prompts[0])
        letter_body = next(body for kind, body, _ in reversed(published) if kind == 'letter')
        self.assertEqual(letter_body['salutation']['text'], 'Sehr geehrte Frau Klein,')
        self.assertEqual(letter_body['subject']['text'], 'Bewerbung als Projektmanager (Kennziffer 2026-PM-42)')
        self.assertIn('Kennziffer 2026-PM-42', letter_body['review_sources']['job'])

    def test_run_prepare_skips_contact_fetch_when_metadata_has_contact_and_keeps_fuller_contact_text(self):
        long_desc = 'A' * 950 + ' Projektmanager Aufgaben im Bereich Digitalisierung.'
        base_cv = inputs().base_cv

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

        captured_inputs: list[pipeline.PreparationInput] = []

        def fake_prepare(inp, *_args):
            captured_inputs.append(inp)
            return pipeline.PreparationResult(base_cv, {}, [], {}, {'cv': {'state': 'completed'}})

        fields_with_meta = {
            'base_cv': deepcopy(base_cv),
            'profile': {},
            'job': {
                'title': 'Projektmanager',
                'company_name': 'Kestrel GmbH',
                'location': 'Berlin',
                'url': 'https://example.test/jobs/pm',
                'description': long_desc,
                'raw_metadata': {'contact_name': 'Frau Anna Müller'},
            },
            'language': 'de',
            'mode': 'fast',
            'today': inputs().today,
            'targets': None,
        }
        with patch.object(documents, 'SessionLocal', DummySession), \
                patch.object(documents, 'snapshot_inputs', return_value=(deepcopy(fields_with_meta), 1)), \
                patch.object(documents, '_photo', return_value=None), \
                patch('hiring_scraper.app.posting_fetch.fetch_posting_contact_text') as fetch_contact, \
                patch('hiring_scraper.app.application_pdf.available', return_value=False), \
                patch.object(pipeline, 'codex_generate', return_value=Mock()), \
                patch.object(pipeline, 'prepare_documents', side_effect=fake_prepare):
            documents.run_prepare(1, {'job_id': 2, 'language': 'de', 'mode': 'fast'}, FakeProgress())
        fetch_contact.assert_not_called()

        fields_without_meta = deepcopy(fields_with_meta)
        fields_without_meta['job'].pop('raw_metadata')
        fuller_contact_page = (
            'Projektmanager bei Kestrel GmbH\n'
            + ' '.join(['Steuerung von Kundenprojekten und Lieferantenabstimmung.'] * 28)
            + '\nAnsprechpartnerin: Frau Laura Becker'
        )
        progress_no_meta = FakeProgress()
        with patch.object(documents, 'SessionLocal', DummySession), \
                patch.object(documents, 'snapshot_inputs', return_value=(deepcopy(fields_without_meta), 1)), \
                patch.object(documents, '_photo', return_value=None), \
                patch('hiring_scraper.app.posting_fetch.fetch_posting_contact_text', return_value=fuller_contact_page), \
                patch('hiring_scraper.app.application_pdf.available', return_value=False), \
                patch.object(pipeline, 'codex_generate', return_value=Mock()), \
                patch.object(pipeline, 'prepare_documents', side_effect=fake_prepare):
            documents.run_prepare(1, {'job_id': 2, 'language': 'de', 'mode': 'fast'}, progress_no_meta)
        self.assertIn('Lieferantenabstimmung', captured_inputs[-1].job['description'])
        self.assertIn('Frau Laura Becker', captured_inputs[-1].job['description'])

    def test_run_revise_preserves_fetched_posting_snapshot_from_review_sources(self):
        from tests.test_application_documents_v2_unit import letter as sample_letter

        body = sample_letter()
        full_job = 'Role\nEmployer\nDetailed fetched responsibilities covering CAD modeling, supplier reviews, and workshop facilitation. ' * 4
        body['review_sources'] = {'job': full_job}
        source_row = types.SimpleNamespace(body=body, revision='a' * 32, language='en')
        fields = {
            'base_cv': inputs().base_cv,
            'profile': {},
            'job': {'title': 'Role', 'company_name': 'Employer', 'location': '', 'description': 'Thin stub.'},
            'language': 'en',
            'mode': 'full',
            'today': inputs().today,
            'targets': None,
        }

        class DummySession:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        seen_inputs: list[pipeline.PreparationInput] = []

        def fake_revise(_body, _kind, _uid, _instr, inp, _gen):
            seen_inputs.append(inp)
            return {'text': 'Updated text.', 'sources': ['job'], 'findings': []}

        with patch.object(documents, 'SessionLocal', DummySession), \
                patch.object(documents, 'get_version', return_value=source_row), \
                patch.object(documents, 'snapshot_inputs', return_value=(fields, 1)), \
                patch.object(pipeline, 'codex_generate', return_value=Mock()), \
                patch.object(pipeline, 'revise_unit', side_effect=fake_revise):
            documents.run_revise(
                1,
                {'job_id': 2, 'document': 'letter', 'unit_id': 'u-p1', 'base_version': 1,
                 'base_revision': 'a' * 32, 'instruction': 'Tighten'},
                Mock(cancelled=Mock(return_value=False)),
            )
        self.assertIn('CAD modeling, supplier reviews', seen_inputs[0].job['description'])

    def test_posting_reference_code_extracted_and_included_in_subject(self):
        for text, expected in (
            ('Bitte unter Angabe der Kennziffer 2026-PM-42 bewerben.', '2026-PM-42'),
            ('Referenznummer: REF-8821', 'REF-8821'),
            ('Referenzcode AB-42', 'AB-42'),
            ('Referenz: P-2026-07', 'P-2026-07'),
            ('Ref.-Nr. 4711-B', '4711-B'),
            ('Kennziffer 2026-A1 (Ref.-Nr. 2026-A1)', '2026-A1'),
            ('Please quote Reference code: WD-2026-09.', 'WD-2026-09'),
            ('Berufserfahrene | Job-ID: 204517Arbeiten bei der Gruppe', '204517'),
            ('Kennziffer 2026Berlin angeben.', '2026'),
            ('Bitte unter Angabe der Kennziffer bewerben.', None),
            ('Referenzprojekte 2025 in der Industrie.', None),
            ('Kennziffer 2026-A1 oder Kennziffer 2026-B2 angeben.', None),
        ):
            with self.subTest(text=text):
                self.assertEqual(pipeline._extract_posting_reference(text), expected)

        base = CvDocument.model_validate(inputs().base_cv)
        inp_de = replace(
            inputs(),
            language='de',
            profile={'application_details': {'salutation': 'Frau'}},
            job={
                'title': 'Projektmanager (m/w/d)',
                'company_name': 'Kestrel GmbH',
                'location': 'Heidelberg',
                'description': 'Projekte steuern. Bitte geben Sie die Referenznummer 2026-PM-42 an.',
            },
        )
        reply = {**letter_reply(), 'subject': {'text': 'Bewerbung als Projektmanagerin'}}
        letter_de = pipeline._letter_draft(reply, inp_de, base)
        self.assertEqual(letter_de.subject.text, 'Bewerbung als Projektmanagerin (Kennziffer 2026-PM-42)')

        inp_en = replace(
            inputs(),
            language='en',
            job={
                'title': 'Workshop Designer',
                'company_name': 'Wren Museum',
                'location': 'Loam Bay',
                'description': 'Plan hands-on exhibits. Reference code: WD-2026-09.',
            },
        )
        letter_en = pipeline._letter_draft(letter_reply(), inp_en, base)
        self.assertEqual(letter_en.subject.text, 'Application: Workshop Designer (Ref. WD-2026-09)')

        inp_already_has_code = replace(
            inp_de,
            job={**inp_de.job, 'title': 'Projektmanager (m/w/d) - 2026-PM-42'},
        )
        letter_no_dup = pipeline._letter_draft(letter_reply(), inp_already_has_code, base)
        self.assertEqual(letter_no_dup.subject.text.count('2026-PM-42'), 1)


class LetterEvidenceAndDutyGroundingTests(unittest.TestCase):
    def test_unmatched_career_evidence_exposed_for_motivation_and_standalone_examples(self):
        inp = inputs('fast')
        inp.profile['application_personalization'] = {
            'career_evidence': '\n'.join([
                'At Sedge Workshop, piloted family maker kits for weekend gallery sessions.',
                'Independent client project for Studio Nord: built an interactive exhibit guide for 120 visitors.',
                'Cross-role facilitation workshop connecting community volunteers and museum guides.',
            ]),
        }
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, response = pipeline._letter_contract(
            base, evidence, posting=inp.job['description'], profile=inp.profile,
        )
        letter_ev = pipeline._letter_evidence(
            base, evidence, posting=inp.job['description'], profile=inp.profile,
        )

        self.assertEqual(set(groups['work-1']['supplemental']), {'evidence:1'})
        self.assertIn('general_evidence', groups)
        self.assertEqual(set(groups['general_evidence']['entries']), {'2', '3'})
        self.assertIn('evidence:2', letter_ev)
        self.assertIn('evidence:3', letter_ev)
        self.assertNotIn('evidence:1', letter_ev)

        payload = {
            'subject': {'text': 'Designer'},
            'contact_name': '',
            'motivation': {
                'text': (
                    'Facilitating interactive visitor guides for community audiences matches what draws me to Wren Museum. '
                    'Your hands-on gallery tables invite families, students, and returning neighbors to learn by making '
                    'with accessible materials, and I want to help shape those tactile stations with your team.'
                ),
                'sources': ['evidence:3', 'job'],
            },
            'examples': {
                'work-1': {
                    'priority': 1,
                    'duty': 'Plan hands-on exhibits',
                    'anchor': 'cv:work-1:b1',
                    'text': (
                        'At Sedge Workshop I partnered with librarians to design a public craft workshop for local families '
                        'who rarely visited community maker tables. We simplified opening prompts, tested table layouts '
                        'with newcomers across several weekend sessions, and piloted family maker kits so visitors could '
                        'pick up unfamiliar tools and join in smoothly without waiting for repeated explanations.'
                    ),
                    'sources': ['cv:work-1:b1', 'evidence:1', 'job'],
                },
                'general_evidence': {
                    'priority': 2,
                    'duty': 'Design interactive exhibits',
                    'anchor': 'evidence:2',
                    'text': (
                        'In an independent client project for Studio Nord I created an interactive exhibit guide '
                        'serving 120 visitors across busy open-house sessions where guests previously stalled at '
                        'the entrance. By observing where people hesitated and testing clearer visual prompts directly '
                        'on the floor, I removed confusing steps, grouped tactile reference cards by station, and '
                        'made each activity straightforward to navigate independently.'
                    ),
                    'sources': ['evidence:2', 'job'],
                },
            },
            'fit': {
                'text': (
                    'I bring practical facilitation habits, calm collaboration with floor staff, and an iterative '
                    'approach to refining participatory gallery activities before launch.'
                ),
                'sources': ['job'],
            },
            'closing': {'text': 'I would welcome a conversation about your upcoming exhibits.'},
            'email_body': letter_reply()['email_body'],
        }
        letter = pipeline._letter_from_slots(payload, response, groups, evidence, inp, base, base)
        self.assertIn('evidence:3', letter.paragraphs[0].sources)
        self.assertIn('evidence:2', letter.paragraphs[2].sources)

        cross_item = deepcopy(payload)
        cross_item['examples']['general_evidence']['sources'] = ['evidence:2', 'evidence:3']
        with self.assertRaises(ValidationError):
            response.model_validate(cross_item)

    def test_general_evidence_pool_is_bounded_and_prioritizes_job_relevant_blocks(self):
        inp = inputs('fast')
        lines = [f'Unrelated community logistics event number {idx} covering archive shelving.' for idx in range(1, 16)]
        lines.extend([
            'Independent exhibit prototype project designing hands-on family discovery kits.',
            'Standalone interactive museum guide built for tactile hands-on craft exhibits.',
        ])
        inp.profile['application_personalization'] = {'career_evidence': '\n'.join(lines)}
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, _ = pipeline._letter_contract(base, evidence, posting=inp.job['description'], profile=inp.profile)
        entries = groups['general_evidence']['entries']
        self.assertEqual(len(entries), pipeline._MAX_GENERAL_EVIDENCE)
        texts = [' '.join(item['facts'].values()) for item in entries.values()]
        self.assertTrue(any('family discovery kits' in text for text in texts))
        self.assertTrue(any('tactile hands-on craft exhibits' in text for text in texts))

    def test_letter_evidence_includes_top_relevant_noted_skills_and_excludes_bare_skills(self):
        inp = inputs('fast')
        inp.job['description'] = 'Plan hands-on exhibits using Fusion 360 prototyping and Python automation.'
        inp.profile = {
            'skills': ['Excel', 'Jira', 'Slack', 'Figma', 'Fusion 360', 'Python'],
            'skill_evidence': {
                'Figma': {'context': 'Work', 'note': ''},
                'Fusion 360': {'context': 'Workshop', 'note': 'Modeled tactile exhibit trays and craft fixtures.'},
                'Python': {'context': 'Lab', 'note': 'Automated visitor feedback summaries and exhibit schedules.'},
                'Pottery': {'context': 'Hobby', 'note': 'Mixed ceramic glazes for weekend kilns.'},
                **{f'Tool{i}': {'context': 'Project', 'note': f'Built prototype {i} for exhibits and Python scripts.'}
                   for i in range(1, 11)},
            },
        }
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        letter_ev = pipeline._letter_evidence(
            base, evidence, posting=inp.job['description'], profile=inp.profile,
        )
        skill_keys = [key for key in letter_ev if key.startswith('skill:')]
        self.assertLessEqual(len(skill_keys), pipeline._MAX_LETTER_SKILL_EVIDENCE)
        self.assertIn('skill:fusion-360', skill_keys)
        self.assertIn('skill:python', skill_keys)
        self.assertNotIn('skill:excel', skill_keys)
        self.assertNotIn('skill:jira', skill_keys)
        self.assertNotIn('skill:figma', skill_keys)
        self.assertNotIn('skill:pottery', skill_keys)

        groups, response = pipeline._letter_contract(
            base, evidence, posting=inp.job['description'], profile=inp.profile,
        )
        ex_reply = slot_letter_reply(response.model_json_schema(), letter_reply(), duty='Plan hands-on exhibits')
        ex_reply['examples']['work-1']['sources'] = ['cv:work-1:b1', 'skill:fusion-360', 'job']
        response.model_validate(ex_reply)

    def test_example_duty_validation_rejects_ungrounded_duties_and_preserves_valid_duties_for_review(self):
        inp = replace(
            inputs('full'),
            targets={
                'duties': ['Plan hands-on exhibits for families'],
                'requirements': [{'text': 'Workshop facilitation', 'need': 'must', 'kind': 'skill'}],
            },
        )
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, response = pipeline._letter_contract(base, evidence, posting=inp.job['description'], targets=inp.targets)

        for bad_duty in ('', '   ', 'General tasks', 'Hospital tax auditing and payroll'):
            with self.subTest(bad_duty=bad_duty):
                bad_output = slot_letter_reply(response.model_json_schema(), letter_reply(), duty=bad_duty)
                with self.assertRaises(pipeline._InvalidResponse) as ctx:
                    pipeline._letter_from_slots(bad_output, response, groups, evidence, inp, base, base)
                self.assertIn('letter_ungrounded_duty', ctx.exception.codes)

        duty_map: dict[str, str] = {}
        ok_output = slot_letter_reply(response.model_json_schema(), letter_reply(), duty='Workshop facilitation')
        pipeline._letter_from_slots(ok_output, response, groups, evidence, inp, base, base, duty_map=duty_map)
        self.assertEqual(duty_map, {'u-letter-p2': 'Workshop facilitation'})

        de_inp = replace(
            inputs('fast'),
            language='de',
            job={
                'title': 'Projektmanager (m/w/d)',
                'company_name': 'Kestrel GmbH',
                'location': 'Berlin',
                'description': 'Sie koordinieren Kundenprojekte und stimmen Meilensteine ab.',
            },
        )
        self.assertTrue(pipeline._duty_matches_job_brief('Kundenprojektkoordination', de_inp))
        self.assertFalse(pipeline._duty_matches_job_brief('Krankenhausbuchhaltung', de_inp))

        hooks, checkpoints, _, _ = _make_hooks()
        review_prompts: list[str] = []

        def generate(prompt, schema):
            if 'Tailor the CV' in prompt:
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                return slot_letter_reply(schema, letter_reply(), duty='Plan hands-on exhibits')
            review_prompts.append(prompt)
            return {'findings': [], 'patches': []}

        pipeline.prepare_documents(inp, generate, hooks)
        self.assertEqual(len(review_prompts), 1)
        self.assertIn('LETTER EXAMPLE DUTIES', review_prompts[0])
        self.assertIn('Plan hands-on exhibits', review_prompts[0])
        letter_cp = next(val for key, val in checkpoints.items() if key.startswith('letter:'))
        self.assertEqual(letter_cp['example_duties'], {'u-letter-p2': 'Plan hands-on exhibits'})

    def test_concise_sharp_one_example_letter_passes_without_word_padding(self):
        inp = inputs('fast')
        inp.base_cv['sections'][1]['entries'].append({
            'id': 'work-2',
            'kind': 'work',
            'locked': {
                'company': 'Second Archive',
                'title': 'Assistant',
                'location': 'Port Alder',
                'start': '2019',
                'end': '2020',
                'current': False,
            },
            'units': [{'id': 'u-work-2-b1', 'text': 'Filed inventory sheets for storage rooms.'}],
        })
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, response = pipeline._letter_contract(base, evidence)
        concise_one = {
            'subject': {'text': 'Designer'},
            'contact_name': '',
            'motivation': {
                'text': (
                    'Hands-on gallery workshops sit right at the center of my design work. '
                    'Wren Museum invites visitors of all ages to learn by making with tactile materials, '
                    'and I want to help your team turn unfamiliar craft tools into welcoming stations for first-time guests.'
                ),
                'sources': ['cv:work-1:b1', 'job'],
            },
            'examples': {
                'work-1': {
                    'priority': 1,
                    'duty': 'Plan hands-on exhibits',
                    'anchor': 'cv:work-1:b1',
                    'text': (
                        'At Sedge Workshop visitors often hesitated before picking up unfamiliar tools at open tables '
                        'during busy weekend community sessions. Working alongside local librarians, I redesigned the '
                        'public workshop layout, simplified the opening visual prompts, reorganized the tabletop '
                        'materials into clear stations, and tested each activity directly with visiting families. '
                        'As a result, newcomers began exploring tools independently without waiting for repeated '
                        'explanations from nearby facilitators, and floor staff reported calmer transitions between stations.'
                    ),
                    'sources': ['cv:work-1:b1', 'job'],
                },
                'work-2': None,
            },
            'fit': {
                'text': (
                    'I communicate fluently in English and enjoy testing practical gallery layouts directly with '
                    'educators, volunteers, and floor staff before an exhibit opens.'
                ),
                'sources': ['job'],
            },
            'closing': {'text': 'I would welcome a conversation about your upcoming exhibits.'},
            'email_body': letter_reply()['email_body'],
        }
        body_words = (
            len(concise_one['motivation']['text'].split())
            + len(concise_one['examples']['work-1']['text'].split())
            + len(concise_one['fit']['text'].split())
        )
        self.assertGreaterEqual(body_words, pipeline._MIN_SINGLE_EXAMPLE_BODY_WORDS)
        self.assertLess(body_words, pipeline._MIN_LETTER_BODY_WORDS)
        doc = pipeline._letter_from_slots(concise_one, response, groups, evidence, inp, base, base)
        self.assertEqual(len(doc.paragraphs), 4)

        too_short_two_examples = deepcopy(concise_one)
        too_short_two_examples['fit'] = None
        too_short_two_examples['examples']['work-2'] = {
            'priority': 2,
            'duty': 'Design exhibits',
            'anchor': 'cv:work-2:b1',
            'text': 'At Second Archive I organized inventory sheets for storage rooms so teams found supplies faster.',
            'sources': ['cv:work-2:b1', 'job'],
        }
        two_ex_words = (
            len(too_short_two_examples['motivation']['text'].split())
            + len(too_short_two_examples['examples']['work-1']['text'].split())
            + len(too_short_two_examples['examples']['work-2']['text'].split())
        )
        self.assertLess(two_ex_words, pipeline._MIN_LETTER_BODY_WORDS)
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._letter_from_slots(too_short_two_examples, response, groups, evidence, inp, base, base)
        self.assertIn('letter_word_count', ctx.exception.codes)


class PromptDietAndReviewAlignmentTests(unittest.TestCase):
    def test_review_prompt_and_schema_align_on_coverage_category(self):
        review_prompt = (pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8')
        self.assertNotIn('`content` finding', review_prompt)
        self.assertIn('`coverage` finding', review_prompt)

        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        letter = pipeline._letter_draft(letter_reply(), inp, base)
        docs = {'cv': base, 'letter': letter}
        ground = lambda doc: pipeline._ground(doc, evidence, inp, base)

        _, findings, _, malformed = pipeline._review(
            {
                'findings': [
                    {
                        'document': 'letter',
                        'unit_id': 'u-letter-p1',
                        'category': 'coverage',
                        'severity': 'medium',
                        'message': 'Opening link relies on a general virtue rather than a concrete job task.',
                        'suggestion': 'Lead with the workshop design task instead.',
                        'claim': '',
                        'replacement': '',
                    },
                    {
                        'document': 'letter',
                        'unit_id': 'u-letter-p2',
                        'category': 'content',
                        'severity': 'medium',
                        'message': 'Second example is only loosely linked to the posting.',
                        'suggestion': 'Keep only the strongest work story.',
                        'claim': '',
                        'replacement': '',
                    },
                ],
                'patches': [],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(malformed, 0)
        self.assertEqual([f.code for f in findings], ['review_coverage', 'review_coverage'])

    def test_letter_prompt_diet_and_non_contradictory_opening_rules(self):
        letter_prompt = (pipeline.PROMPTS / 'letter.txt').read_text(encoding='utf-8')
        word_count = len(letter_prompt.split())
        self.assertLessEqual(word_count, int(2554 * 0.65))
        self.assertGreaterEqual(word_count, int(2554 * 0.50))
        self.assertNotIn('first name/nickname is fine and welcome', letter_prompt)
        self.assertIn('general_evidence', letter_prompt)


class BlockingLetterDefectsAndOverflowTests(unittest.TestCase):
    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_blocking_letter_defects_trigger_retry_while_advisory_checks_do_not(self):
        self.assertTrue(
            {'letter_cv_ngram_overlap', 'letter_duplicate_employer', 'letter_overbroad_visa'}
            <= pipeline._BLOCKING_PROSE_CODES
        )
        self.assertNotIn('letter_conditional_count', pipeline._BLOCKING_PROSE_CODES)

        inp_de = replace(inputs('fast'), language='de', profile={
            'application_details': {'additional_information': 'Ich habe eine deutsche Chancenkarte.'},
        })
        inp_de.base_cv['language'] = 'de'
        base_de = CvDocument.model_validate(inp_de.base_cv)

        overbroad_de = letter_reply()
        overbroad_de['paragraphs'][2]['text'] = (
            'Ich lebe in Heidelberg, spreche fließend Englisch und bin mit meiner Chancenkarte '
            'in Deutschland uneingeschränkt arbeitsberechtigt für eine langfristige Mitarbeit im Team.'
        )
        with self.assertRaises(pipeline._InvalidResponse) as de_ctx:
            pipeline._letter_draft(overbroad_de, inp_de, base_de)
        self.assertIn('letter_overbroad_visa', de_ctx.exception.codes)

        neutral_de = deepcopy(overbroad_de)
        neutral_de['paragraphs'][2]['text'] = (
            'Ich habe eine deutsche Chancenkarte, spreche fließend Englisch und arbeite mich '
            'zuverlässig in die praktische Abstimmung mit dem Team ein.'
        )
        ok_de = pipeline._letter_draft(neutral_de, inp_de, base_de)
        self.assertIn('Chancenkarte', ok_de.paragraphs[2].text)

        inp_en = inputs('fast')
        base_en = CvDocument.model_validate(inp_en.base_cv)
        overbroad_en = letter_reply()
        overbroad_en['paragraphs'][2]['text'] = (
            'With my Opportunity Card I have unrestricted work authorization in Germany and communicate '
            'clearly with cross-functional museum teams across weekend workshops.'
        )
        with self.assertRaises(pipeline._InvalidResponse) as en_ctx:
            pipeline._letter_draft(overbroad_en, inp_en, base_en)
        self.assertIn('letter_overbroad_visa', en_ctx.exception.codes)

        hooks, _, _, stages = _make_hooks()
        dup_letter = letter_reply()
        dup_letter['paragraphs'][2]['sources'].append('cv:work-1:i1')
        clean_letter = letter_reply()
        letter_prompts: list[str] = []
        replies = iter([cv_reply(), dup_letter, clean_letter])

        def generate(prompt, schema):
            if 'LetterExamples' in schema.get('$defs', {}):
                letter_prompts.append(prompt)
                return slot_letter_reply(schema, next(replies), duty='Plan hands-on exhibits')
            return next(replies)

        result = pipeline.prepare_documents(inp_en, generate, hooks)
        self.assertEqual(result.telemetry['attempts']['letter'], 2)
        self.assertEqual(result.telemetry['attempt_failures']['letter'][0]['reasons'], ['letter_duplicate_employer'])
        self.assertIn('same employer or CV entry', letter_prompts[1])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_letter_stage_retries_one_page_overflow_with_word_count_feedback(self):
        inp = inputs('fast')
        hooks, _, _, _ = _make_hooks()
        long_letter = letter_reply()
        long_letter['paragraphs'][1]['text'] += (
            ' Together with educators we also documented station transitions, reviewed setup timings across '
            'multiple weekend workshops, and shared practical material checklists so every volunteer could '
            'prepare tactile tables calmly before doors opened.'
        )
        concise_letter = letter_reply()
        expected_body_words = sum(len(p['text'].split()) for p in long_letter['paragraphs'])

        seen_letter_prompts: list[str] = []
        replies = iter([cv_reply(), long_letter, concise_letter])

        def generate(prompt, schema):
            if 'LetterExamples' in schema.get('$defs', {}):
                seen_letter_prompts.append(prompt)
                return slot_letter_reply(schema, next(replies), duty='Plan hands-on exhibits')
            return next(replies)

        render_calls: list[str] = []

        def render(kind, doc):
            render_calls.append(kind)
            if kind == 'letter':
                words = sum(len(p['text'].split()) for p in doc['paragraphs'] if p['role'] != 'close')
                pages = 2 if words >= expected_body_words else 1
                return RenderResult(b'', pages, '', [], pages > 1)
            return RenderResult(b'', 1, '', [], False)

        result = pipeline.prepare_documents(inp, generate, hooks, render)
        self.assertEqual(result.stages['letter']['state'], 'completed')
        self.assertEqual(result.telemetry['attempts']['letter'], 2)
        self.assertEqual(result.telemetry['attempt_failures']['letter'][0]['reasons'], ['letter_page_limit'])
        self.assertEqual(result.telemetry['render']['letter']['pages'], 1)
        self.assertEqual(render_calls, ['cv', 'letter', 'letter'])
        self.assertIn(f'{expected_body_words} body words', seen_letter_prompts[1])
        self.assertFalse(any(f['document'] == 'letter' and f['code'] == 'extra_page' for f in result.findings))

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_letter_overflow_exhaustion_falls_back_without_duplicating_extra_page(self):
        inp = inputs('fast')
        hooks, _, _, _ = _make_hooks()
        replies = iter([cv_reply(), letter_reply(), letter_reply(), letter_reply()])

        def generate(_prompt, schema):
            if 'LetterExamples' in schema.get('$defs', {}):
                return slot_letter_reply(schema, next(replies), duty='Plan hands-on exhibits')
            return next(replies)

        render_calls: list[str] = []

        def render(kind, _doc):
            render_calls.append(kind)
            pages = 2 if kind == 'letter' else 1
            return RenderResult(b'', pages, '', [], pages > 1)

        result = pipeline.prepare_documents(inp, generate, hooks, render)
        self.assertEqual(result.stages['letter']['state'], 'fallback')
        self.assertEqual(result.telemetry['attempts']['letter'], 3)
        self.assertEqual(render_calls, ['cv', 'letter', 'letter', 'letter'])
        extra_page_findings = [f for f in result.findings if f['document'] == 'letter' and f['code'] == 'extra_page']
        self.assertEqual(len(extra_page_findings), 1)


if __name__ == '__main__':
    unittest.main()
