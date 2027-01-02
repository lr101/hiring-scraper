import json
import unittest
from urllib.parse import urlsplit
from copy import deepcopy
from dataclasses import replace
from datetime import date
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from hiring_scraper.app.profiles import ProfileRequest
from hiring_scraper.app import application_pipeline as pipeline
from hiring_scraper.app.application_pdf import RenderResult
from hiring_scraper.documents import CvDocument
from hiring_scraper.documents.text import letter_text


def tearDownModule():
    from hiring_scraper.app.application_pdf import _RENDERER
    _RENDERER.shutdown()


def inputs(mode='full'):
    cv = CvDocument.model_validate({
        'language': 'en',
        'header': {'name': 'Dara Finch', 'contacts': [{'kind': 'location', 'text': 'Port Alder'}]},
        'headline': {'id': 'u-headline', 'text': 'Workshop designer'},
        'sections': [
            {'id': 's-profile', 'title': 'Profile', 'kind': 'profile'},
            {'id': 's-work', 'title': 'Experience', 'kind': 'experience', 'entries': [{
                'id': 'work-1', 'kind': 'work',
                'locked': {'company': 'Sedge Workshop', 'title': 'Designer',
                           'location': 'Port Alder', 'start': '2020', 'end': '2022'},
                'intro': [{'id': 'u-intro', 'text': 'Public workshops and exhibits.'}],
                'units': [{'id': 'u-base-bullet', 'text': 'Designed a workshop with librarians.'}],
            }]},
            {'id': 's-skills', 'title': 'Skills', 'kind': 'skills',
             'units': [{'id': 'u-skill', 'text': 'Facilitation'}]},
        ],
    })
    return pipeline.PreparationInput(
        cv.model_dump(), {}, {'title': 'Designer', 'company_name': 'Wren Museum',
                              'location': 'Loam Bay', 'description': 'Plan hands-on exhibits.'},
        'en', mode, date(2026, 3, 12),
    )


def profile_paragraph():
    profile = cv_reply()['profile']
    return ' '.join(sentence['text'] for sentence in profile.values() if sentence)


def cv_reply():
    return {
        'headline': {'text': 'Exhibit and workshop designer', 'sources': ['cv:headline']},
        'profile': {
            'first': {
                'sources': ['cv:headline'],
                'text': 'Workshop designer focused on public participation, hands-on craft tables, and welcoming community gallery experiences for varied visitor groups.',
            },
            'second': {
                'sources': ['cv:work-1:b1'],
                'text': 'Partnered with local librarians to plan an accessible community activity with clear tabletop instructions and practical materials.',
            },
            'third': {
                'sources': ['cv:work-1:b1'],
                'text': 'Brings structured facilitation habits and iterative prototyping so newcomers can begin exploring unfamiliar craft tools independently right away.',
            },
            'fourth': None,
        },
        'entries': {'work-1': {
            'order': ['u-base-bullet'],
            'bullets': {
                'u-base-bullet': {
                    'relevance': 'high',
                    'text': 'Designed a public workshop with librarians.',
                    'source': 'cv:work-1:b1',
                },
            },
        }},
        'skills': [{'section_id': 's-skills', 'unit_ids': ['u-skill']}],
    }


def draft_cv(reply, base, evidence=None, posting=''):
    _, response, slot_map = pipeline._cv_contract(base, evidence)
    return pipeline._cv_from_slots(reply, response, slot_map, base, evidence=evidence)


def letter_reply():
    return {
        'subject': {'text': 'Designer'},
        'contact_name': '',
        'paragraphs': [
            {'role': 'motivation', 'sources': ['job'],
             'text': 'I am drawn to the museum because your exhibits ask visitors to make something for themselves. '
                     'I am eager to design activities that make it easy for visitors to try a new material, '
                     'ask a question and take that interest home with them. '
                     'Your commitment to welcoming families and newcomers into tactile gallery spaces matches '
                     'how I approach educational design, turning unfamiliar tools and raw craft supplies into '
                     'approachable hands-on experiences that spark lasting curiosity across generations long '
                     'after a single afternoon visit concludes.'},
            {'role': 'experience', 'sources': ['cv:work-1:b1'],
             'text': 'At Sedge Workshop I worked with librarians to design a public workshop. '
                     'That experience is the reason I am interested in how exhibit teams set visitors up '
                     'to participate with clear visual prompts and approachable table layouts. '
                     'A small decision about what to put on the table can make it easier for people to join '
                     'in at their own pace without waiting for repeated explanations from nearby facilitators.'},
            {'role': 'bring', 'sources': ['job'],
             'text': 'I am curious how your staff test activities with visitors before an exhibit opens. '
                     'My focus is on the practical details, from the way the first instruction '
                     'is worded to how people know they are welcome to explore the materials. '
                     'I also ask the floor staff what they hear when people get stuck during an activity. '
                     'Bringing that observant, collaborative habit into your team will keep every hands-on '
                     'exhibit clear, inviting, dependable, and resilient across busy weekend schedules, '
                     'seasonal workshops, and varied community audiences.'},
        ],
        'closing': {'text': 'I would welcome a conversation about your upcoming exhibits.'},
        'email_body': {
            'paragraphs': [
                'I am applying for the Designer role at Wren Museum. Your hands-on gallery workshops caught my attention right away.',
                'I have attached my CV and cover letter for your review and would be glad to hear from you.',
            ],
            'sources': ['job'],
        },
    }


def slot_letter_reply(schema, reply, *, duty='Plan hands-on exhibits'):
    defs = schema['$defs']
    fields = defs['LetterExamples']['properties']
    examples = dict.fromkeys(fields)
    fit = None
    for paragraph in reply['paragraphs'][1:]:
        if paragraph['role'] == 'bring':
            fit = {'text': paragraph['text'], 'sources': list(paragraph['sources'])}
            continue
        source = paragraph['sources'][0]
        for slot, field in fields.items():
            if any(source in anchor.get('enum', [anchor.get('const')])
                   for option in field['anyOf'] if '$ref' in option
                   for anchor in [defs[option['$ref'].rsplit('/', 1)[-1]]['properties']['anchor']]):
                examples[slot] = {
                    'anchor': source, 'priority': 1, 'duty': duty,
                    'text': paragraph['text'], 'sources': list(paragraph['sources']),
                }
                break
    return {'subject': reply['subject'], 'contact_name': reply['contact_name'],
            'motivation': {'text': reply['paragraphs'][0]['text'], 'sources': list(reply['paragraphs'][0]['sources'])},
            'examples': examples, 'fit': fit, 'closing': reply['closing'],
            'email_body': reply.get('email_body', letter_reply()['email_body'])}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.inp = inputs()
        self.checkpoints = {}
        self.published = []
        self.stages = []
        self.hooks = pipeline.StageHooks(self.checkpoints.get, self.commit_stage,
                                         self.stages.append, lambda: False)

    def commit_stage(self, key, checkpoint, outputs):
        self.published.extend(outputs)
        if checkpoint is not None:
            self.checkpoints[key] = checkpoint

    def _default_duty(self):
        targets = self.inp.targets if isinstance(self.inp.targets, dict) else {}
        for item in targets.get('duties') or ():
            text = item.get('text') if isinstance(item, dict) else item
            if isinstance(text, str) and text.strip():
                return text.strip()
        for item in targets.get('requirements') or ():
            if isinstance(item, dict) and str(item.get('text') or '').strip():
                return str(item['text']).strip()
        desc = str(self.inp.job.get('description') or '').strip()
        title = str(self.inp.job.get('title') or '').strip()
        return title or desc or 'Plan hands-on exhibits'

    def prepare(self, generate, hooks, render=None):
        def generate_for_schema(prompt, schema):
            reply = generate(prompt, schema)
            if 'LetterExamples' in schema.get('$defs', {}) and 'paragraphs' in reply:
                return slot_letter_reply(schema, reply, duty=self._default_duty())
            return reply

        return pipeline.prepare_documents(self.inp, generate_for_schema, hooks, render)

    def run_with(self, cv=None, letter=None, review=None, render=None):
        replies = iter((cv if cv is not None else cv_reply(), letter or letter_reply(),
                        review or {'findings': [], 'patches': []}))
        return self.prepare(lambda prompt, schema: next(replies), self.hooks, render)

    def test_review_payload_snapshots_cited_evidence_and_original_bullet(self):
        result = self.run_with()
        bullet = result.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(bullet['original_text'], 'Designed a workshop with librarians.')
        self.assertEqual(result.cv['review_sources']['cv:work-1:b1'], bullet['original_text'])
        self.assertIn('Plan hands-on exhibits.', result.letter['review_sources']['job'])
        self.assertEqual(result.telemetry['attempts'], {'cv': 1, 'letter': 1, 'review': 1})

    def test_keywords_are_planned_from_evidence_and_checked_after_review_and_resume(self):
        self.inp = replace(self.inp, profile={'skills': ['public workshop', 'Power BI', 'Java']},
                           targets={'requirements': [
                               {'text': 'JavaScript and Kubernetes', 'need': 'must'},
                               {'text': 'Power BI', 'need': 'nice'},
                               {'text': 'Public workshop', 'need': 'must'},
                           ], 'duties': ['Facilitation']})
        prompts = []
        replies = iter([cv_reply(), letter_reply(), {'findings': [], 'patches': [{
            'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase',
            'text': 'Planned a workshop with librarians.',
        }]}])

        def generate(prompt, schema):
            prompts.append(prompt)
            return next(replies)

        result = self.prepare(generate, self.hooks)
        plan = json.loads(prompts[0].split('\n\nKEYWORD PLAN\n')[1].split('\n\n')[0])
        self.assertEqual([item['term'] for item in plan], ['Public workshop', 'Facilitation', 'Power BI'])
        self.assertEqual(plan[0]['source'], 'skill:public-workshop')
        self.assertIn('\n\nKEYWORD PLAN\n', prompts[1])
        self.assertIn('\n\nMISSING CV KEYWORDS\n', prompts[2])
        self.assertEqual(result.telemetry['cv_keywords'], {
            'present': ['Facilitation'], 'added': [], 'missing': ['Public workshop', 'Power BI'],
        })
        self.assertTrue(any(f['code'] == 'review_coverage' and 'Public workshop' in f['message']
                            for f in self.published[-2][2]))
        resumed = self.prepare(lambda *_: self.fail('unexpected regeneration'), self.hooks)
        self.assertEqual(resumed.telemetry['cv_keywords'], result.telemetry['cv_keywords'])
        self.assertEqual(resumed.findings, result.findings)

    def test_job_motivation_and_form_of_address_reach_only_the_letter(self):
        self.inp = replace(self.inp, profile={
            'job_motivation': 'I visit the museum with my nieces every month.',
            'application_details': {'salutation': 'Frau'},
        })
        prompts = []
        replies = iter([cv_reply(), letter_reply(), {'findings': [], 'patches': []}])

        def generate(prompt, schema):
            prompts.append(prompt)
            return next(replies)

        self.prepare(generate, self.hooks)
        cv_evidence = json.loads(prompts[0].split('\n\nEVIDENCE\n')[1].split('\n\nJOB\n')[0])
        letter_evidence = json.loads(prompts[1].split('\n\nEVIDENCE\n')[1].split('\n\nJOB\n')[0])
        self.assertNotIn('profile:job_motivation', cv_evidence)
        self.assertNotIn('profile:form_of_address', cv_evidence)
        self.assertEqual(letter_evidence['profile:job_motivation'], 'I visit the museum with my nieces every month.')
        self.assertEqual(letter_evidence['profile:form_of_address'], 'Frau')
        job = json.loads(prompts[1].split('\n\nJOB\n')[1].split('\n\n')[0])
        self.assertNotIn('job_motivation', json.dumps(job))
        unchanged = pipeline.input_digest(inputs())
        self.assertNotEqual(pipeline.input_digest(self.inp), unchanged)

    def test_review_can_add_missing_term_using_a_cited_source_and_clear_the_note(self):
        self.inp.base_cv['sections'][1]['entries'][0]['units'][0]['text'] = 'Designed a public workshop with librarians.'
        self.inp = replace(self.inp, targets={'requirements': [{'text': 'Public workshop', 'need': 'must'}]})
        reply = cv_reply()
        reply['entries']['work-1']['bullets']['u-base-bullet']['text'] = 'Planned a workshop with librarians.'
        result = self.run_with(cv=reply, review={'findings': [], 'patches': [{
            'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase',
            'text': 'Planned a public workshop with librarians.',
        }]})
        self.assertTrue(any('Public workshop' in f['message'] for f in self.published[0][2]))
        self.assertEqual(result.telemetry['cv_keywords']['present'], ['Public workshop'])
        self.assertFalse(any('Public workshop' in f['message'] for f in result.findings))

    def test_fast_keyword_check_excludes_benefits_waivers_and_unverified_tools(self):
        self.inp = replace(inputs('fast'), profile={'skills': ['Power BI', 'Figma', 'Trello', 'public workshop']},
                           job={**self.inp.job, 'description': 'Requirements\nPower BI and AutoCAD required. '
                                'No Trello experience required.\nResponsibilities\nRun a public workshop.\nBenefits\nFigma training.'})
        result = self.run_with()
        self.assertEqual(result.telemetry['cv_keywords'], {
            'present': ['public workshop'], 'added': ['public workshop'], 'missing': ['Power BI'],
        })
        self.assertTrue(any('Power BI' in f['message'] and f['severity'] == 'info' for f in result.findings))
        self.assertEqual(result.telemetry['attempts'], {'cv': 1, 'letter': 1})

    def test_keyword_plan_is_bounded_and_prioritizes_required_terms(self):
        for size in (20, 21):
            skills = [f'Tool{i}' for i in range(size)]
            self.inp = replace(inputs('fast'), profile={'skills': skills}, targets={'requirements': [
                {'text': term, 'need': 'nice' if i == 0 else 'must'} for i, term in enumerate(skills)
            ]})
            self.checkpoints.clear()
            report = self.run_with().telemetry['cv_keywords']
            self.assertEqual(report['missing'], (skills[1:] + skills[:1])[:20])

    def test_german_keyword_plan_keeps_compounds_and_excludes_negative_evidence(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        base.sections[-1].units[0].text = 'Werkzeuge · Power BI, C++, Kanban'
        base.sections[1].entries[0].units[0].text = 'Keine Erfahrung mit Figma.'
        plan = pipeline.keywords.keyword_plan(base, pipeline.build_evidence(base, {}), {},
            'Anforderungen\nPower BI, C++ und Figma erforderlich.\nIhre Aufgaben\nKanban einsetzen.\n'
            'Wir bieten\nSchulungen zu Salesforce.')
        self.assertEqual([item['term'] for item in plan], ['Power BI', 'C++', 'Kanban'])

    def test_keyword_plan_avoids_substring_false_positives_and_deduplicates_inflections(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        base.headline.text = ''
        base.sections[1].entries[0].locked = base.sections[1].entries[0].locked.model_copy(update={'title': 'Analyst'})
        base.sections[1].entries[0].units[0].text = (
            'Redesigned onboarding and analyzed Nutzerabläufe, Anforderungen, and Umweltbewertung.'
        )
        plan = pipeline.keywords.keyword_plan(
            base,
            pipeline.build_evidence(base, {}),
            {},
            'Responsibilities\n'
            '- Work closely with designers during the Einführungs- und Umsetzungsphase.\n'
            '- Analyse Abläufe und Optimierung von Abläufen sowie Anforderungen und Bewertung.\n',
        )
        terms = [item['term'].casefold() for item in plan]
        self.assertNotIn('designers', terms)
        self.assertNotIn('einführungs', terms)
        self.assertNotIn('bewertung', terms)
        self.assertIn('anforderungen', terms)
        self.assertEqual(sum(1 for t in terms if t.startswith('abläuf')), 1)

    def test_revise_warns_only_when_last_visible_keyword_disappears(self):
        self.inp = replace(self.inp, targets={'requirements': [{'text': 'librarians', 'need': 'must'}]})
        def shorten(text):
            def generate(prompt, schema):
                self.assertIn('KEYWORD PLAN', prompt)
                return {'text': text, 'sources': ['cv:work-1:b1']}
            return pipeline.revise_unit(self.inp.base_cv, 'cv', 'u-base-bullet', 'Shorten this.',
                                        self.inp, generate)['findings']
        self.assertFalse(shorten('Ran a workshop with librarians.'))
        findings = shorten('Ran a workshop.')
        self.assertEqual([(f['code'], f['unit_id']) for f in findings], [('review_coverage', 'u-base-bullet')])
        self.inp.base_cv['sections'][-1]['units'][0]['text'] = 'Training for librarians'
        self.assertFalse(shorten('Ran a workshop.'))

    def test_wording_finding_marks_claim_and_offers_whole_unit_replacement(self):
        report = {'document': 'cv', 'unit_id': 'u-headline', 'category': 'grounding',
                  'severity': 'medium', 'message': 'Check the scope of the role.',
                  'suggestion': 'Use the base title.', 'claim': 'Exhibit',
                  'replacement': 'Workshop designer'}
        result = self.run_with(review={'findings': [report], 'patches': []})
        finding = next(f for f in result.findings if f['message'] == report['message'])
        self.assertEqual(finding['claim'], 'Exhibit')
        self.assertEqual(finding['replacement'], 'Workshop designer')
        self.assertEqual(result.cv['headline']['text'], cv_reply()['headline']['text'])

    def test_input_digest_changes_with_effective_voice(self):
        initial = pipeline.input_digest(self.inp)
        for personalization in (
            {'voice_notes': 'Fictional preference for short sentences'},
            {'wording_to_avoid': ['rock star']},
            {'style_exemplars': [{'language': 'en', 'kind': 'letter', 'text': 'Fictional sample.'}]},
        ):
            with self.subTest(personalization=personalization):
                changed = replace(self.inp, profile={'application_personalization': personalization})
                self.assertNotEqual(pipeline.input_digest(changed), initial)

    def test_stage_order_checkpoints_and_publication(self):
        expected = iter([('cv', cv_reply()), ('letter', letter_reply()),
                         ('review', {'findings': [], 'patches': []})])

        def generate(prompt, schema):
            stage, reply = next(expected)
            self.assertEqual(self.stages[-1], stage)
            self.assertFalse(schema['additionalProperties'])
            self.assertEqual(set(schema['required']), set(schema['properties']))
            return reply

        result = self.prepare(generate, self.hooks)
        self.assertEqual(self.stages, ['cv', 'letter', 'review', 'finalize'])
        self.assertEqual([kind for kind, *_ in self.published], ['cv', 'letter', 'cv', 'letter'])
        self.assertEqual(self.published[-1][1], result.letter)
        self.assertEqual(set(self.checkpoints), {f'{s}:{pipeline.input_digest(self.inp)}'
                                                for s in ['cv', 'letter', 'review']})
        self.published.clear()
        resumed = self.prepare(lambda *_: self.fail('generation on resume'), self.hooks)
        self.assertEqual((resumed.cv, resumed.letter, resumed.findings), (result.cv, result.letter, result.findings))
        self.assertEqual(self.published, [])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_retries_retryable_and_invalid_response(self):
        self.inp.mode = 'fast'
        attempts = []

        def generate(prompt, schema):
            attempts.append(prompt)
            match len(attempts):
                case 1:
                    raise pipeline.GenerationError('busy', retryable=True)
                case 2:
                    return {'headline': 42}
                case 3:
                    self.assertIn('Your previous answer was rejected:', prompt)
                    return cv_reply()
                case _:
                    return letter_reply()

        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.telemetry['attempts'], {'cv': 3, 'letter': 1})
        self.assertEqual([p[0] for p in self.published], ['cv', 'letter'])

    def test_non_retryable_propagates(self):
        def generate(*_):
            raise pipeline.GenerationError('unauthorized')

        with self.assertRaises(pipeline.GenerationError) as error:
            self.prepare(generate, self.hooks)
        self.assertEqual(error.exception.code, 'unauthorized')
        self.assertEqual(self.stages, ['cv'])
        self.assertEqual(self.published, [])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_timeout_propagates_without_publishing_the_base_cv(self):
        def generate(*_):
            raise pipeline.GenerationError('timeout', retryable=True)

        with self.assertRaises(pipeline.GenerationError) as error:
            self.prepare(generate, self.hooks)
        self.assertEqual(error.exception.code, 'timeout')
        self.assertEqual(self.stages, ['cv'])
        self.assertEqual(self.published, [])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_review_timeout_retains_the_two_drafts_and_retries_only_review(self):
        def generate(*_):
            stage = self.stages[-1]
            if stage == 'review':
                raise pipeline.GenerationError('timeout', retryable=True)
            return cv_reply() if stage == 'cv' else letter_reply()

        with self.assertRaises(pipeline.GenerationError) as error:
            self.prepare(generate, self.hooks)
        self.assertEqual(error.exception.code, 'timeout')
        self.assertEqual([kind for kind, *_ in self.published], ['cv', 'letter'])

        def review(*_):
            self.assertEqual(self.stages[-1], 'review')
            return {'findings': [], 'patches': []}

        resumed = self.prepare(review, self.hooks)
        self.assertEqual(resumed.stages['cv']['state'], 'resumed')
        self.assertEqual(resumed.stages['letter']['state'], 'resumed')
        self.assertEqual(resumed.stages['review']['state'], 'completed')

    def test_cv_checkpoint_survives_non_retryable_letter_failure(self):
        def generate(prompt, schema):
            if self.stages[-1] == 'cv':
                return cv_reply()
            raise pipeline.GenerationError('not_connected')

        with self.assertRaises(pipeline.GenerationError):
            self.prepare(generate, self.hooks)
        self.assertEqual([p[0] for p in self.published], ['cv'])
        replies = iter([letter_reply(), {'findings': [], 'patches': []}])
        result = self.prepare(lambda *_: next(replies), self.hooks)
        self.assertEqual(result.stages['cv']['state'], 'resumed')
        self.assertEqual([p[0] for p in self.published], ['cv', 'letter', 'cv', 'letter'])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_locked_facts_and_unknown_ids(self):
        cv = cv_reply()
        cv['skills'].append({'section_id': 's-unknown', 'unit_ids': []})
        cv['skills'][0]['unit_ids'].append('u-unknown')
        cv['headline']['sources'].append('cv:unknown')
        unknown_id = cv_reply()
        unknown_id['skills'].append({'section_id': 's-unknown', 'unit_ids': []})
        replies = iter([cv, unknown_id, cv_reply(), letter_reply(), {'findings': [], 'patches': []}])
        result = self.prepare(lambda *_: next(replies), self.hooks)
        base = self.inp.base_cv
        entry = result.cv['sections'][1]['entries'][0]
        self.assertEqual(entry['locked'], base['sections'][1]['entries'][0]['locked'])
        self.assertEqual(entry['intro'], base['sections'][1]['entries'][0]['intro'])
        self.assertEqual(result.cv['header'], base['header'])
        self.assertEqual(entry['units'][0]['origin'], 'ai')
        self.assertEqual(result.cv['headline']['origin'], 'ai')
        self.assertEqual(result.letter['sender']['name'], base['header']['name'])
        self.assertEqual(result.letter['signature'], base['header']['name'])
        self.assertEqual(result.letter['recipient_lines'], [])
        self.assertEqual(result.letter['place_date'], 'Port Alder, 12 March 2026')
        self.assertEqual(result.letter['closing']['origin'], 'source')
        self.assertEqual(result.telemetry['attempts']['cv'], 3)
        self.assertEqual([item['reasons'] for item in result.telemetry['attempt_failures']['cv']],
                         [['review_grounding'], ['cv_unknown_id']])

    def test_letter_uses_posting_contact_and_cleans_sender(self):
        self.inp.base_cv['header']['name'] = 'DARA VON FINCH'
        self.inp.job.update(company_name='Wren Museum (Wren Museum GmbH)',
                            location='Loam Bay Hybrid (Wren Museum GmbH)',
                            description='Questions? Contact Morgan Alder from our recruiting team.')
        reply = letter_reply()
        reply['contact_name'] = 'Morgan Alder'
        result = self.run_with(letter=reply)
        self.assertEqual(result.letter['recipient_lines'], [])
        self.assertEqual(result.letter['sender']['name'], 'Dara von Finch')
        self.assertEqual(result.letter['signature'], 'Dara von Finch')
        self.assertEqual(result.letter['salutation']['text'], 'Dear Morgan Alder,')

    def test_new_documents_use_a4_and_greeting_strips_company_suffixes(self):
        self.inp.base_cv['page'] = 'letter'
        base = CvDocument.model_validate(self.inp.base_cv)
        for company, expected in [
            ('Wren Museum GmbH & Co. KG', 'Dear Wren Museum Hiring Team,'),
            ('Alder Labs GmbH', 'Dear Alder Labs Hiring Team,'),
            ('Bramble Tech AG', 'Dear Bramble Tech Hiring Team,'),
            ('Cedar Systems SE', 'Dear Cedar Systems Hiring Team,'),
            ('Dune Works Inc.', 'Dear Dune Works Hiring Team,'),
            ('Elm Studio B.V.', 'Dear Elm Studio Hiring Team,'),
            ('Fern Society e.V.', 'Dear Fern Society Hiring Team,'),
            ('Gorse Partners Ltd.', 'Dear Gorse Partners Hiring Team,'),
        ]:
            with self.subTest(company=company):
                self.inp.job['company_name'] = company
                letter = pipeline._letter_draft(letter_reply(), self.inp, base)
                self.assertEqual(letter.page, 'a4')
                self.assertEqual(letter.salutation.text, expected)
                self.assertNotIn('-Hiring', letter.salutation.text)
                self.assertNotIn('-Recruiting', letter.salutation.text)
        self.inp.job['company_name'] = 'Wren Museum GmbH & Co. KG'
        result = self.run_with()
        self.assertEqual(result.cv['page'], 'a4')
        self.assertEqual(result.letter['page'], 'a4')

    def test_duplicate_employer_safety_net_flags_legacy_style_paragraphs(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        duplicate = letter_reply()
        duplicate['paragraphs'][2]['sources'].append('cv:work-1:i1')
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._letter_draft(duplicate, self.inp, base)
        self.assertIn('letter_duplicate_employer', ctx.exception.codes)
        issues = pipeline._letter_prose_issues(ctx.exception.candidate, base, base, 'Wren Museum')
        self.assertIn('letter_duplicate_employer', {issue.code for issue in issues})

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_advisory_style_reaches_review_without_retry_and_can_be_fixed(self):
        cv = cv_reply()
        cv['profile']['first']['text'] = 'Workshop designer creating workshops. The workshops welcome visitors.'
        letter = letter_reply()
        letter['paragraphs'][2]['text'] += ' I would help.'
        original = letter['paragraphs'][2]['text']
        repeat = ' I would also listen.'
        letter['paragraphs'][2]['text'] += repeat

        def generate(prompt, schema):
            stage = self.stages[-1]
            if stage == 'cv':
                return cv
            if stage == 'letter':
                return letter
            findings = json.loads(prompt.split('\nFINDINGS\n')[1].split('\n\n')[0])
            self.assertTrue(any(f['severity'] == 'medium' and 'repeats a content word' in f['message']
                                for f in findings))
            self.assertTrue(any(f['severity'] == 'medium' and 'more than one conditional' in f['message']
                                for f in findings))
            return {'findings': [], 'patches': [
                {'document': 'letter', 'unit_id': 'u-letter-p3', 'kind': 'rephrase', 'text': original},
            ]}

        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.telemetry['attempts'], {'cv': 1, 'letter': 1, 'review': 1})
        self.assertEqual(result.letter['paragraphs'][2]['text'], original)
        self.assertFalse(any('more than one conditional' in f['message'] for f in result.findings))

    def test_letter_checks_german_conditionals_and_english_contractions_vs_possessives(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        possessive = letter_reply()
        possessive['paragraphs'][0]['text'] += " The museum's visitors explore new tools."
        letter = pipeline._letter_draft(possessive, self.inp, base)
        self.assertIn("museum's", letter.paragraphs[0].text)
        for bad in ("We don't rush visitors.", "It's a practical approach.", "Let's test the layout."):
            with self.subTest(bad=bad):
                draft = letter_reply()
                draft['paragraphs'][1]['text'] += ' ' + bad
                with self.assertRaises(pipeline._InvalidResponse):
                    pipeline._letter_draft(draft, self.inp, base)
        self.inp.language = 'de'
        reply = letter_reply()
        reply['paragraphs'][2]['text'] += (
            ' Ich würde prüfen, wie Besucher die Stationen nutzen, und wir würden das Feedback auswerten.'
        )
        letter = pipeline._letter_draft(reply, self.inp, base)
        issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertTrue({'letter_conditional_count'} <= {issue.code for issue in issues})

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_retries_explicit_first_person_and_preserves_project_lead_in(self):
        self.inp.mode = 'fast'
        entry = self.inp.base_cv['sections'][1]['entries'][0]
        entry['units'][0]['lead_in'] = 'Exhibit:'
        cv = cv_reply()
        first_person = deepcopy(cv)
        first_person['profile']['first']['text'] = "I'm a workshop designer."
        extra_bullet = deepcopy(cv)
        extra_bullet['entries']['work-1']['bullets']['u-extra'] = {
            'relevance': 'high', 'text': 'Worked with visiting teachers.', 'source': 'cv:work-1:b1',
        }
        replies = iter([first_person, extra_bullet, cv, letter_reply()])
        result = self.prepare(lambda *_: next(replies), self.hooks)
        self.assertEqual(result.telemetry['attempts']['cv'], 3)
        self.assertEqual(result.cv['sections'][1]['entries'][0]['units'][0]['lead_in'], 'Exhibit:')

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_headline_length_and_roman_numeral_profile_check(self):
        self.inp.mode = 'fast'
        long_headline = cv_reply()
        long_headline['headline']['text'] = 'Workshop and Public Exhibition Designer Focused on Interactive Museum Activities'
        roman_ok = cv_reply()
        roman_ok['profile']['first']['text'] = 'Workshop designer experienced in Phase I exhibition concepts and facilitation.'
        prompts = []

        def generate(prompt, schema):
            prompts.append(prompt)
            return replies[len(prompts) - 1]

        replies = [long_headline, roman_ok, letter_reply()]
        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.telemetry['attempts']['cv'], 2)
        self.assertIn('headline', prompts[1].lower())
        self.assertIn('Phase I', result.cv['sections'][0]['units'][0]['text'])

    def test_base_cv_keeps_distinct_bullets_after_labelled_projects(self):
        self.inp.base_cv['sections'][1]['entries'][0]['units'] = [
            {'id': 'u-p1', 'lead_in': 'Lantern Project:', 'text': 'Built tactile models for visitors',
             'sources': ['cv:work-1:b1']},
            {'id': 'u-p2', 'lead_in': '', 'text': 'Tested prototypes with school groups.',
             'sources': ['cv:work-1:b2']},
            {'id': 'u-p3', 'lead_in': 'Archive Map:', 'text': 'Catalogued workshop drawings.',
             'sources': ['cv:work-1:b3']},
        ]
        normalized = pipeline._new_cv(CvDocument.model_validate(self.inp.base_cv))
        units = normalized.sections[1].entries[0].units
        self.assertEqual([unit.id for unit in units], ['u-p1', 'u-p2', 'u-p3'])

    def test_rewritten_bullet_flags_omitted_distinctive_details(self):
        self.inp.base_cv['sections'][1]['entries'][0]['units'][0]['text'] = (
            'Designed a multilingual workshop with librarians and illustrated activity cards.'
        )
        result = self.run_with()
        self.assertTrue(any(f['code'] == 'review_coverage' and f['severity'] == 'info'
                            and f['unit_id'] == 'u-base-bullet' for f in result.findings))

    def test_review_cannot_reintroduce_letter_contractions_or_first_person_cv_profile(self):
        result = self.run_with(review={'findings': [], 'patches': [
            {'document': 'letter', 'unit_id': 'u-letter-closing', 'kind': 'rephrase',
             'text': 'I’d welcome a conversation about your upcoming exhibits.'},
            {'document': 'cv', 'unit_id': 'u-ai-profile-1', 'kind': 'rephrase',
             'text': 'I design workshops focused on public participation.'},
        ]})
        self.assertEqual(result.telemetry['applied_patches'], [])
        self.assertEqual(result.cv['sections'][0]['units'][0]['text'], profile_paragraph())
        self.assertEqual(result.letter['paragraphs'][-1]['text'], letter_reply()['closing']['text'])

    def test_cv_slot_contract_forbids_dropping_a_project_and_supports_keep_action(self):
        self.inp.mode = 'fast'
        self.inp.base_cv['sections'][1]['entries'].append({
            'id': 'work-2', 'kind': 'work',
            'locked': {'company': 'Alder Studio', 'title': 'Exhibit Designer', 'start': '2018', 'end': '2020'},
            'intro': [{'id': 'u-work2-intro', 'text': 'Selected projects: Wayfinding & Lighting'}],
            'units': [
                {'id': 'u-work2-p1', 'lead_in': 'Wayfinding:', 'text': 'Mapped gallery signage with visitors.'},
                {'id': 'u-work2-p2', 'lead_in': 'Lighting:', 'text': 'Tested display lamps with curators.'},
            ],
        })
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, slot_map = pipeline._cv_contract(base)
        incomplete = cv_reply()
        incomplete['entries']['work-2'] = {
            'order': ['u-work2-p1'],
            'bullets': {
                'u-work2-p1': {
                    'relevance': 'high',
                    'text': 'Mapped gallery signage with museum visitors.', 'source': 'cv:work-2:b1',
                },
            },
        }
        with self.assertRaises(ValidationError):
            response.model_validate(incomplete)

        complete = deepcopy(incomplete)
        complete['entries']['work-2']['order'] = ['u-work2-p2', 'u-work2-p1']
        complete['entries']['work-2']['bullets']['u-work2-p2'] = {'relevance': 'low'}
        result = self.run_with(cv=complete)
        self.assertEqual(result.telemetry['attempts']['cv'], 1)
        self.assertEqual(result.telemetry['attempt_failures'], {})
        entry = result.cv['sections'][1]['entries'][1]
        self.assertEqual([u['id'] for u in entry['units']], ['u-work2-p2', 'u-work2-p1'])
        kept, rewritten = entry['units']
        self.assertEqual(kept['origin'], 'source')
        self.assertEqual(kept['sources'], ['cv:work-2:b2'])
        self.assertEqual(kept['lead_in'], 'Lighting:')
        self.assertEqual(kept['text'], 'Tested display lamps with curators.')
        self.assertEqual(rewritten['origin'], 'ai')
        self.assertEqual(rewritten['lead_in'], 'Wayfinding:')

    def test_generated_cv_enables_available_portrait(self):
        self.inp.base_cv['photo'] = False
        self.assertTrue(self.run_with().cv['photo'])

    def test_cv_slot_order_omission_still_retains_every_base_bullet(self):
        units = self.inp.base_cv['sections'][1]['entries'][0]['units']
        units.append({'id': 'u-visit', 'text': 'Surveyed visiting teachers about exhibition access.'})
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, slot_map = pipeline._cv_contract(base)
        reply = cv_reply()
        reply['entries']['work-1']['order'] = ['u-visit']
        reply['entries']['work-1']['bullets']['u-visit'] = {'relevance': 'low'}
        doc, _ = pipeline._cv_from_slots(reply, response, slot_map, base)
        self.assertEqual([u.id for u in doc.sections[1].entries[0].units], ['u-visit', 'u-base-bullet'])
        self.assertEqual(doc.sections[1].entries[0].units[0].origin, 'source')
        self.assertEqual(doc.sections[1].entries[0].units[0].sources, ['cv:work-1:b2'])

    def test_cv_rewrite_cites_base_source_and_preserves_project_lead_in(self):
        self.inp.base_cv['sections'][1]['entries'][0]['units'][0]['lead_in'] = 'Gallery Guide:'
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, slot_map = pipeline._cv_contract(base)
        reply = cv_reply()
        reply['entries']['work-1']['bullets']['u-base-bullet'] = {
            'relevance': 'high',
            'text': 'Gallery Guide: Designed a public workshop with librarians.',
            'source': 'cv:work-1:b1',
        }
        doc, _ = pipeline._cv_from_slots(reply, response, slot_map, base)
        bullet = doc.sections[1].entries[0].units[0]
        self.assertEqual(bullet.sources, ['cv:work-1:b1'])
        self.assertEqual(bullet.lead_in, 'Gallery Guide:')
        self.assertEqual(bullet.text, 'Designed a public workshop with librarians.')

    def test_cv_skill_order_retains_omitted_units_verbatim(self):
        skills = self.inp.base_cv['sections'][2]['units']
        skills.extend([
            {'id': 'u-python', 'text': 'Python (Basics)'},
            {'id': 'u-figma', 'text': 'Figma'},
            {'id': 'u-retired', 'text': 'An older skill', 'hidden': True},
        ])
        reply = cv_reply()
        reply['skills'][0]['unit_ids'] = ['u-figma', 'u-figma']
        base = CvDocument.model_validate(self.inp.base_cv)
        doc, _ = draft_cv(reply, base)
        original = base.sections[2].units
        self.assertEqual(doc.sections[2].units, [original[2], *original[:2], original[3]])
        reply['skills'][0]['hidden_ids'] = ['u-python']
        with self.assertRaises(ValidationError):
            draft_cv(reply, base)

    def test_cv_skills_section_allows_grounded_updates_and_preserves_lead_in(self):
        self.inp.base_cv['sections'][2]['layout'] = 'bullets'
        self.inp.base_cv['sections'][2]['units'] = [
            {'id': 'u-skill', 'lead_in': 'Methods:', 'text': 'Facilitation, Prototyping'},
            {'id': 'u-tools', 'text': 'Tools · Figma, Trello'},
        ]
        self.inp = replace(
            self.inp,
            mode='fast',
            profile={'skills': ['Power BI', 'User research']},
            targets={'requirements': [{'text': 'Power BI', 'need': 'must'}, {'text': 'User research', 'need': 'must'}]},
        )
        reply = cv_reply()
        reply['skills'] = [{
            'section_id': 's-skills',
            'unit_ids': ['u-tools', 'u-skill'],
            'updates': [
                {
                    'unit_id': 'u-skill',
                    'text': 'Methods: User research, Facilitation, Prototyping',
                    'sources': ['cv:s-skills:u1', 'skill:user-research'],
                },
                {
                    'unit_id': 'u-tools',
                    'text': 'Tools · Power BI, Figma, Trello',
                    'sources': ['cv:s-skills:u2', 'skill:power-bi'],
                },
            ],
        }]
        result = self.run_with(cv=reply)
        units = result.cv['sections'][2]['units']
        self.assertEqual([u['id'] for u in units], ['u-tools', 'u-skill'])
        self.assertEqual(units[0]['text'], 'Tools · Power BI, Figma, Trello')
        self.assertEqual(units[0]['origin'], 'ai')
        self.assertEqual(units[0]['original_text'], 'Tools · Figma, Trello')
        self.assertEqual(units[1]['lead_in'], 'Methods:')
        self.assertEqual(units[1]['text'], 'User research, Facilitation, Prototyping')
        self.assertEqual(units[1]['origin'], 'ai')
        self.assertEqual(result.telemetry['cv_keywords']['present'], ['Power BI', 'User research'])
        self.assertFalse(any(f['code'] == 'review_coverage' and 'Power BI' in f['message'] for f in result.findings))

        unchanged_reply = cv_reply()
        unchanged_reply['skills'] = [{
            'section_id': 's-skills',
            'unit_ids': ['u-skill', 'u-tools'],
            'updates': [{
                'unit_id': 'u-tools',
                'text': 'Tools · Figma, Trello',
                'sources': ['cv:s-skills:u2'],
            }],
        }]
        base = CvDocument.model_validate(self.inp.base_cv)
        doc, _ = draft_cv(unchanged_reply, base)
        self.assertEqual(doc.sections[2].units[1].origin, 'source')

    def test_cv_skills_section_bounds_added_skills_and_rejects_ungrounded_sources(self):
        self.inp.base_cv['sections'][2]['layout'] = 'inline'
        self.inp.base_cv['sections'][2]['units'].append({'id': 'u-hidden-skill', 'text': 'Hidden', 'hidden': True})
        base = CvDocument.model_validate(self.inp.base_cv)
        profile = {
            'skills': ['Figma', 'Trello', 'HubSpot', 'Salesforce', 'Python'],
            'application_personalization': {'personal_story': 'I enjoy hiking.'},
        }
        evidence = pipeline.build_evidence(base, profile)

        at_limit = cv_reply()
        at_limit['skills'] = [{
            'section_id': 's-skills',
            'unit_ids': ['u-skill'],
            'added': [
                {'text': 'Facilitation', 'sources': ['cv:s-skills:u1']},
                {'text': 'Figma', 'sources': ['skill:figma']},
                {'text': 'Trello', 'sources': ['skill:trello']},
                {'text': 'HubSpot', 'sources': ['skill:hubspot']},
            ],
        }]
        doc, _ = draft_cv(at_limit, base, evidence=evidence)
        visible = [u.text for u in doc.sections[2].units if not u.hidden]
        self.assertEqual(visible, ['Facilitation', 'Figma', 'Trello', 'HubSpot'])
        self.assertTrue(doc.sections[2].units[-1].hidden)

        over_limit = cv_reply()
        over_limit['skills'] = [{
            'section_id': 's-skills',
            'unit_ids': ['u-skill'],
            'added': [
                {'text': name, 'sources': [f'skill:{name.lower()}']}
                for name in ('Figma', 'Trello', 'HubSpot', 'Salesforce', 'Python')
            ],
        }]
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            draft_cv(over_limit, base, evidence=evidence)
        self.assertEqual(ctx.exception.code, 'cv_too_many_added_skills')

        for bad_source in ('job', 'profile:personal_story', 'skill:nonexistent'):
            bad = cv_reply()
            bad['skills'] = [{
                'section_id': 's-skills',
                'unit_ids': ['u-skill'],
                'updates': [{'unit_id': 'u-skill', 'text': 'Figma', 'sources': [bad_source]}],
            }]
            with self.assertRaises(pipeline._InvalidResponse) as ctx:
                draft_cv(bad, base, evidence=evidence)
            self.assertEqual(ctx.exception.code, 'cv_invalid_skill_source')

        for bad_updates, expected_code in (
            ([{'unit_id': 'u-hidden-skill', 'text': 'Figma', 'sources': ['skill:figma']}], 'cv_unknown_skill_unit'),
            ([{'unit_id': 'u-missing', 'text': 'Figma', 'sources': ['skill:figma']}], 'cv_unknown_skill_unit'),
            ([
                {'unit_id': 'u-skill', 'text': 'Figma', 'sources': ['skill:figma']},
                {'unit_id': 'u-skill', 'text': 'Trello', 'sources': ['skill:trello']},
            ], 'cv_duplicate_skill_update'),
        ):
            bad = cv_reply()
            bad['skills'] = [{'section_id': 's-skills', 'unit_ids': ['u-skill'], 'updates': bad_updates}]
            with self.assertRaises(pipeline._InvalidResponse) as ctx:
                draft_cv(bad, base, evidence=evidence)
            self.assertEqual(ctx.exception.code, expected_code)

    def test_review_can_patch_grouped_skill_row_and_keeps_inline_competency_guard(self):
        self.inp.base_cv['sections'][2]['layout'] = 'bullets'
        self.inp.base_cv['sections'][2]['units'] = [
            {'id': 'u-skill', 'text': 'Tools · Figma, Trello, HubSpot, Salesforce, Excel'},
        ]
        self.inp = replace(
            self.inp,
            profile={'skills': ['Power BI']},
            targets={'requirements': [{'text': 'Power BI', 'need': 'must'}]},
        )
        reply = cv_reply()
        reply['skills'] = [{
            'section_id': 's-skills',
            'unit_ids': ['u-skill'],
            'updates': [{
                'unit_id': 'u-skill',
                'text': 'Tools · Figma, HubSpot, Trello, Salesforce, Excel',
                'sources': ['cv:s-skills:u1', 'skill:power-bi'],
            }],
        }]
        result = self.run_with(cv=reply, review={'findings': [], 'patches': [{
            'document': 'cv',
            'unit_id': 'u-skill',
            'kind': 'rephrase',
            'text': 'Tools · Power BI, Figma, HubSpot, Trello, Salesforce, Excel',
        }]})
        self.assertEqual(
            result.cv['sections'][2]['units'][0]['text'],
            'Tools · Power BI, Figma, HubSpot, Trello, Salesforce, Excel',
        )
        self.assertEqual(result.telemetry['cv_keywords']['present'], ['Power BI'])

        self.checkpoints.clear()
        self.inp.base_cv['sections'][2]['layout'] = 'inline'
        self.inp.base_cv['sections'][2]['units'] = [{'id': 'u-skill', 'text': 'Facilitation'}]
        inline_reply = cv_reply()
        inline_reply['skills'] = [{
            'section_id': 's-skills',
            'unit_ids': ['u-skill'],
            'updates': [{
                'unit_id': 'u-skill',
                'text': 'Power BI',
                'sources': ['skill:power-bi'],
            }],
        }]
        inline_result = self.run_with(cv=inline_reply, review={'findings': [], 'patches': [{
            'document': 'cv',
            'unit_id': 'u-skill',
            'kind': 'rephrase',
            'text': 'Structured enterprise business intelligence analytics dashboards and Power BI',
        }]})
        self.assertEqual(inline_result.cv['sections'][2]['units'][0]['text'], 'Power BI')

    def test_study_degree_moves_to_the_header_without_losing_the_intro_details(self):
        self.inp.base_cv['sections'].append({
            'id': 's-education', 'kind': 'education', 'title': 'Education', 'entries': [
                {
                    'id': 'study-1', 'kind': 'study', 'label': 'HOCHSCHULE',
                    'locked': {'company': 'University', 'title': 'Alder Institute',
                               'start': '2018', 'end': '2020'},
                    'intro': [{'id': 'u-study-intro', 'text': 'M.Sc. Design – Focus on museum accessibility.'}],
                    'units': [
                        {'id': 'u-study-sub', 'text': 'Selected projects:'},
                        {'id': 'u-study-p1', 'lead_in': 'Wayfinding:', 'text': 'Mapped gallery signage with visitors.'},
                    ],
                },
                {
                    'id': 'study-2', 'kind': 'study', 'label': 'PRAKTIKUM',
                    'locked': {'company': 'INTERNSHIP', 'title': 'Applied Craft Fellowship',
                               'start': '2019', 'end': '2019'},
                    'intro': [],
                },
            ],
        })
        result = self.run_with(cv=cv_reply())
        entry1, entry2 = result.cv['sections'][-1]['entries']
        self.assertEqual(entry1['label'], '')
        self.assertEqual(entry1['locked']['company'], 'Alder Institute')
        self.assertEqual(entry1['locked']['title'], 'M.Sc. Design')
        self.assertEqual(entry1['intro'][0]['text'], 'Focus on museum accessibility.')
        self.assertEqual(entry1['intro'][1]['text'], 'Selected projects:')
        self.assertEqual(len(entry1['units']), 1)
        self.assertEqual(entry1['units'][0]['origin'], 'source')
        self.assertEqual(entry1['units'][0]['text'], 'Mapped gallery signage with visitors.')
        self.assertEqual(entry2['label'], '')
        self.assertEqual(entry2['locked']['company'], 'Applied Craft Fellowship')
        self.assertEqual(entry2['locked']['title'], 'Internship')

    def test_letter_omits_company_and_city_addressee_but_keeps_sender_and_date(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        for location in ('Loam Bay, CA-US, United States', 'Fully Remote (Canada)', ''):
            with self.subTest(location=location):
                self.inp.job['location'] = location
                letter = pipeline._letter_draft(letter_reply(), self.inp, base)
                self.assertEqual(letter.recipient_lines, [])
                self.assertTrue(letter.sender.name)
                self.assertEqual(letter.place_date, 'Port Alder, 12 March 2026')
                lines = letter_text(letter).splitlines()
                self.assertNotIn('Wren Museum', lines)
                self.assertNotIn('Loam Bay', lines)

    def test_letter_validates_full_name_and_localizes_team_greeting(self):
        self.inp.job['description'] = 'Recruiting: Morgan. Collaborate with designer Avery Frost.'
        base = CvDocument.model_validate(self.inp.base_cv)
        for description, name, language, expected in [
            ('Recruiting: Morgan. Collaborate with designer Avery Frost.', 'Morgan', 'en', 'Dear Morgan,'),
            ('Recruiting: Morgan. Collaborate with designer Avery Frost.', 'Morgan', 'de', 'Liebes Team von Wren Museum,'),
            ('Recruiting: Morgan. Collaborate with designer Avery Frost.', 'Morgan Frost', 'de', 'Liebes Team von Wren Museum,'),
            ('Recruiting: Morgan. Collaborate with designer Avery Frost.', '', 'de', 'Liebes Team von Wren Museum,'),
            ('Kontakt: Morgan Alder', 'Morgan Alder', 'de', 'Guten Tag Morgan Alder,'),
            ('Kontakt: Morgan Alder', '', 'de', 'Guten Tag Morgan Alder,'),
            ('Ansprechpartnerin: Robin Hale, Tel. 0221 123', 'Robin Hale', 'de', 'Sehr geehrte Frau Hale,'),
            ('Ansprechpartnerin: Robin Hale, Tel. 0221 123', '', 'de', 'Sehr geehrte Frau Hale,'),
            ('Ihre Ansprechpartnerin für diese Stelle ist Dr. Anna Müller.', '', 'de', 'Sehr geehrte Frau Dr. Müller,'),
            ('Ihr Ansprechpartner Robin Hale', 'Robin Hale', 'de', 'Sehr geehrter Herr Hale,'),
            ('Ansprechpartnerin: Anna von Berg', 'Anna von Berg', 'de', 'Sehr geehrte Frau von Berg,'),
            ('Ansprechpartner:in: Robin Hale', 'Robin Hale', 'de', 'Guten Tag Robin Hale,'),
            ('Ansprechpartnerin: Avery Frost. Fragen an Robin Hale', 'Robin Hale', 'de', 'Guten Tag Robin Hale,'),
            ('Ansprechpartnerin: Robin Hale', 'Kim Hale', 'de', 'Sehr geehrte Frau Hale,'),
            ('Ansprechpartnerin: Robin', 'Robin', 'de', 'Liebes Team von Wren Museum,'),
            ('Kontakt: Personalabteilung', '', 'de', 'Liebes Team von Wren Museum,'),
            ('Kontakt: Frau Michele Wagner', 'Michele Wagner', 'de', 'Sehr geehrte Frau Wagner,'),
            ('Kontakt: Frau Michele Wagner', 'Wagner', 'de', 'Sehr geehrte Frau Wagner,'),
            ('Ansprechpartner: Herrn Dr. Max Mustermann', 'Max Mustermann', 'de', 'Sehr geehrter Herr Dr. Mustermann,'),
            ('Kontakt\nAnna Müller\nHR Manager\nanna.mueller@wren.de', '', 'de', 'Guten Tag Anna Müller,'),
            ('Kontakt: Morgan Alder', 'Morgan Alder', 'en', 'Dear Morgan Alder,'),
            ('Contact: Sarah Jenkins', '', 'en', 'Dear Sarah Jenkins,'),
        ]:
            with self.subTest(name=name, language=language, description=description):
                self.inp.job['description'] = description
                self.inp.language = language
                reply = {**letter_reply(), 'contact_name': name}
                letter = pipeline._letter_draft(reply, self.inp, base)
                self.assertEqual(letter.salutation.text, expected)
        # Single-word and noisy company names format cleanly as warm German team salutations.
        self.inp.job['description'] = 'Wir suchen Verstärkung für unser Team.'
        self.inp.language = 'de'
        self.assertEqual(pipeline._salutation(self.inp, 'XPOSE360', ''), 'Liebes XPOSE360-Team,')
        self.assertEqual(pipeline._salutation(self.inp, 'OnlineDialog GmbH', ''), 'Liebes OnlineDialog-Team,')
        self.assertEqual(pipeline._salutation(self.inp, 'Infodas GmbH', ''), 'Liebes Infodas-Team,')
        self.assertEqual(pipeline._salutation(self.inp, 'Karriere - Stellenangebote I Plasmatreat GmbH', ''), 'Liebes Team,')
        self.assertEqual(pipeline._salutation(self.inp, '', ''), 'Liebes Team,')

    def test_email_alone_does_not_supply_a_first_name(self):
        self.inp.job['description'] = 'Recruiting: Morgan@example.test'
        self.assertEqual(pipeline._salutation(self.inp, 'Wren Museum', 'Morgan'),
                         'Dear Wren Museum Hiring Team,')

    def test_letter_checks_company_back_references_and_repeated_phrases(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        reply = letter_reply()
        reply['paragraphs'][1]['text'] += ' Wren Museum would benefit from clear instructions for visitors.'
        reply['paragraphs'][2]['text'] += ' For Wren Museum, I could write clear instructions for visitors.'
        letter = pipeline._letter_draft(reply, self.inp, base)
        issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertTrue({'letter_company_mentions', 'letter_repeated_phrase'} <= {issue.code for issue in issues})

    def test_letter_checks_consecutive_openings_and_experience_length(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        reply = letter_reply()
        reply['paragraphs'][1]['text'] = (
            'I planned a workshop. I invited librarians. I demonstrated the first activity. '
            'The group then tried the activity independently, with sheets of paper and samples laid out '
            'on tables near the entrance to the public gallery. Everyone finished a small model to take home, '
            'where they could try the same activity with friends.'
        )
        letter = pipeline._letter_draft(reply, self.inp, base)
        issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertTrue({'letter_repeated_opening', 'letter_experience_length'} <= {issue.code for issue in issues})

    def test_german_letter_checks_repeated_fronted_first_person_openings(self):
        self.inp.language = 'de'
        base = CvDocument.model_validate(self.inp.base_cv)
        reply = letter_reply()
        reply['paragraphs'][1]['text'] += (
            ' Mit zwei Werkstätten plante ich eine Ausstellung. '
            'Im Anschluss erstellte ich Modelle. '
            'Für die Eröffnung lud ich die Nachbarschaft ein.'
        )
        letter = pipeline._letter_draft(reply, self.inp, base)
        issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertTrue({'letter_repeated_opening'} <= {issue.code for issue in issues})

    def test_cv_rejects_a_separate_projects_summary(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        reply = cv_reply()
        reply['profile'] = [
            reply['profile'],
            {'text': 'Selected projects: Library workshop.', 'sources': ['cv:work-1:b1']},
        ]
        with self.assertRaises(ValidationError):
            draft_cv(reply, base)

    def test_cv_checks_repeated_profile_terms_and_phrases_within_an_entry(self):
        self.inp.base_cv['sections'][1]['entries'][0]['units'].append(
            {'id': 'u-guide', 'text': 'Prepared a guide for visiting librarians.'},
        )
        base = CvDocument.model_validate(self.inp.base_cv)
        reply = cv_reply()
        reply['profile']['first']['text'] = (
            'Designer focused on visitor workshops. The work connects workshops to exhibits. '
            'Each workshop starts with a concrete goal.'
        )
        reply['entries']['work-1'] = {
            'order': ['u-base-bullet', 'u-guide'],
            'bullets': {
                'u-base-bullet': {
                    'relevance': 'high',
                    'text': 'Designed activities for library visitors after hours.',
                    'source': 'cv:work-1:b1',
                },
                'u-guide': {
                    'relevance': 'high',
                    'text': 'Prepared a guide for library visitors after hours.',
                    'source': 'cv:work-1:b2',
                },
            },
        }
        doc, _ = draft_cv(reply, base)
        codes = {issue.code for issue in pipeline._cv_prose_issues(doc)}
        self.assertTrue({'cv_profile_repetition', 'cv_repeated_bullet_phrase'} <= codes)

    def test_cv_normalizes_legacy_internship_titles_and_preserves_tailored_qualified_skill_order(self):
        for language, label, qualifier in [('en', 'Internship', 'Basics'), ('de', 'Praktikum', 'Grundlagen')]:
            with self.subTest(language=language):
                data = deepcopy(self.inp.base_cv)
                data['language'] = language
                entry = data['sections'][1]['entries'][0]
                entry.update(kind='study', label=label)
                entry['locked']['title'] = entry['locked']['company']
                units = data['sections'][2]['units']
                units.insert(0, {'id': 'u-basics', 'lead_in': qualifier + ':', 'text': 'Clay & Glazes'})
                base = CvDocument.model_validate(data)
                normalized = pipeline._new_cv(base)
                self.assertEqual(normalized.sections[1].entries[0].locked.title, label)
                self.assertEqual([u.text for u in normalized.sections[2].units],
                                 ['Clay & Glazes', 'Facilitation'])
                self.assertEqual(normalized.sections[2].units[0].lead_in, qualifier + ':')
                reply = cv_reply()
                reply['entries'] = {}
                reply['skills'][0]['unit_ids'].insert(0, 'u-basics')
                drafted, _ = draft_cv(reply, base)
                self.assertEqual(drafted.sections[2].units[0].id, 'u-basics')
                self.assertEqual(drafted.sections[2].units[0].text, 'Clay & Glazes')
                self.assertEqual(drafted.sections[2].units[0].lead_in, qualifier + ':')

    def test_cv_profile_run_on_and_cross_paragraph_letter_conditionals_flagged(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        reply = cv_reply()
        reply['profile']['first']['text'] = (
            'Exhibition designer with practical studio experience coordinating community workshops, '
            'building clear prototype displays, testing accessible visitor guidance, documenting '
            'repeatable setup routines, and aligning local library partners across regional cultural '
            'programmes and seasonal family events.'
        )
        doc, _ = draft_cv(reply, base)
        codes = {issue.code for issue in pipeline._cv_prose_issues(doc)}
        self.assertIn('cv_profile_run_on', codes)

        letter_data = letter_reply()
        letter_data['paragraphs'][0]['text'] += ' I would value joining the programme.'
        letter_data['paragraphs'][2]['text'] += ' I would bring structured prototyping habits.'
        letter = pipeline._letter_draft(letter_data, self.inp, base)
        letter_issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertTrue(any(
            issue.code == 'letter_conditional_count' and issue.unit_id == 'u-letter-p3'
            for issue in letter_issues
        ))

    def test_grounding_finding_stays_visible_without_a_rewrite_or_retry(self):
        review = {'findings': [{
            'document': 'letter', 'unit_id': 'u-letter-p2', 'category': 'grounding',
            'severity': 'high', 'message': 'The claim exceeds its citations.', 'suggestion': '',
        }], 'patches': []}
        result = self.run_with(review=review)
        self.assertEqual(result.telemetry['attempts']['review'], 1)
        self.assertEqual(result.letter['paragraphs'][1]['text'], letter_reply()['paragraphs'][1]['text'])
        self.assertTrue(any(f['code'] == 'review_grounding' and f['severity'] == 'high'
                            for f in result.findings))

    def test_letter_receives_one_evidence_slot_per_employer_and_no_tailored_text(self):
        self.inp.mode = 'fast'
        entries = self.inp.base_cv['sections'][1]['entries']
        duplicate_employer = deepcopy(entries[0])
        duplicate_employer.update(id='work-2', units=[{
            'id': 'u-other-bullet', 'text': 'Set up tactile objects for gallery talks.',
        }])
        duplicate_employer['locked']['company'] = 'Sedge Workshop GmbH'
        duplicate_employer['intro'] = []
        other_employer = deepcopy(duplicate_employer)
        other_employer.update(id='work-3', units=[{
            'id': 'u-third-bullet', 'text': 'Catalogued tools in the public archive.',
        }])
        other_employer['locked']['company'] = 'Woodlark Archive'
        other_employer['locked']['location'] = 'North Cove'
        entries.extend([duplicate_employer, other_employer])
        self.inp.profile['application_personalization'] = {
            'career_evidence': '\n'.join([
                'At Woodlark Archive, grouped donated materials by use.',
                'At Sedge Workshop, supported weekend programs.',
                'Helped catalogue exhibit labels.',
            ]),
        }
        cv = cv_reply()
        cv['entries']['work-1']['bullets']['u-base-bullet']['text'] = (
            'Designed library activities for hands-on workshops.'
        )
        cv['entries']['work-2'] = {
            'order': ['u-other-bullet'],
            'bullets': {'u-other-bullet': {'relevance': 'low'}},
        }
        cv['entries']['work-3'] = {
            'order': ['u-third-bullet'],
            'bullets': {'u-third-bullet': {'relevance': 'low'}},
        }

        def generate(prompt, schema):
            if self.stages[-1] == 'cv':
                return cv
            props = schema['$defs']['LetterExamples']['properties']
            self.assertEqual(set(props), {'work-1', 'work-3', 'general_evidence'})
            self.assertNotIn(cv['entries']['work-1']['bullets']['u-base-bullet']['text'], prompt)
            self.assertIn(duplicate_employer['units'][0]['text'], prompt)
            self.assertIn(other_employer['units'][0]['text'], prompt)
            work_slots = json.loads(prompt.split('\nWORK SLOTS\n')[1].split('\n\n')[0])
            self.assertEqual(work_slots, ['work-1', 'work-3'])
            groups = json.loads(prompt.split('\nEXAMPLE SLOTS\n')[1])
            self.assertEqual(set(groups['work-3']['supplemental']), {'evidence:1'})
            self.assertEqual(groups['work-3']['entries']['work-3']['location'], 'North Cove')
            self.assertEqual(groups['work-1']['supplemental'], {})
            self.assertIn('Helped catalogue exhibit labels.', prompt)
            self.assertEqual(set(groups['general_evidence']['entries']), {'2', '3'})
            return {
                'subject': {'text': 'Designer'}, 'contact_name': '',
                'motivation': {'text': letter_reply()['paragraphs'][0]['text'], 'sources': ['job']},
                'examples': {'work-1': {
                    'anchor': 'cv:work-1:b1', 'priority': 1, 'duty': 'Plan hands-on exhibits',
                    'text': letter_reply()['paragraphs'][1]['text'], 'sources': ['cv:work-1:b1'],
                }, 'work-3': None, 'general_evidence': None},
                'fit': {'text': letter_reply()['paragraphs'][2]['text'], 'sources': ['job']},
                'closing': letter_reply()['closing'],
                'email_body': letter_reply()['email_body'],
            }

        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.telemetry['attempts'], {'cv': 1, 'letter': 1})
        self.assertEqual(result.telemetry['attempt_failures'], {})
        self.assertEqual(result.letter['paragraphs'][1]['sources'], ['cv:work-1:b1', 'job'])

    def test_letter_contract_attaches_multiline_evidence_to_multi_entry_employer_and_standalone_projects(self):
        base_raw = deepcopy(self.inp.base_cv)
        base_raw['sections'][1]['entries'] = [
            {
                'id': 'work-3',
                'kind': 'work',
                'locked': {
                    'company': 'Mirai Innovation Research Institute',
                    'title': 'Head of International Affairs & Executive Assistant to the CEO',
                    'location': 'Remote',
                    'start': '2020-11',
                    'end': '2021-06',
                },
                'intro': [],
                'units': [{
                    'id': 'u-mirai-intl',
                    'text': 'Represented the institute in partnership talks with universities and moderated hackathons.',
                }],
            },
            {
                'id': 'work-4',
                'kind': 'work',
                'locked': {
                    'company': 'Mirai Innovation Research Institute',
                    'title': 'Researcher',
                    'location': 'Osaka, Japan',
                    'start': '2020-03',
                    'end': '2020-10',
                },
                'intro': [],
                'units': [{
                    'id': 'u-mirai-osaka',
                    'text': 'Built a Python and MATLAB pipeline for an EEG and eye-tracking prototype.',
                }],
            },
        ]
        base_raw['sections'].extend([
            {
                'id': 's-studienprojekte',
                'kind': 'list',
                'title': 'Studienprojekte',
                'entries': [],
                'units': [
                    {
                        'id': 'u-proj-1',
                        'text': 'Entwicklung eines Toasters und einer Heißluftfritteuse (zwei Projekte mit Whirlpool) · Nutzerinterviews, Fokusgruppen und Fusion 360.',
                    },
                    {
                        'id': 'u-proj-2',
                        'text': 'Prozessverbesserung (Projekt mit John Deere) · Stakeholder zu berufsbedingten Umzügen befragt und RACI-Matrix erstellt.',
                    },
                    {
                        'id': 'u-proj-3',
                        'text': 'Inklusive Lernmaterialien mit RFID (Sozialdienstprojekt) · Koordination von 15 Studierenden in Fusion 360 und 3D-Druck.',
                    },
                    {
                        'id': 'u-proj-4',
                        'text': 'CNC-Schneidemaschine (Hochschulprojekt im Team) · Bauteile in SOLIDWORKS modelliert und die Maschine mit aufgebaut.',
                    },
                ],
            },
            {
                'id': 's-zertifikate',
                'kind': 'list',
                'title': 'Zertifikate',
                'entries': [],
                'units': [
                    {'id': 'u-cert-1', 'text': 'Certified SOLIDWORKS Associate (CSWA)'},
                ],
            },
        ])
        base = CvDocument.model_validate(base_raw)
        evidence = pipeline.build_evidence(
            base,
            {
                'application_personalization': {
                    'career_evidence': '\n'.join([
                        '### Paid work',
                        '',
                        '**Mirai Innovation Research Institute (Mirai México) — Head of International Affairs & Executive Assistant to the CEO, remote (11/2020–06/2021).**',
                        '- Actions: coached about 15 students on project presentations and wrote bilingual newsletters.',
                        '',
                        '**Mirai Innovation Research Institute — Research Intern (EMFUTECH) → Researcher, Osaka, Japan (03/2020–10/2020).**',
                        '- Actions: wavelet-based EEG signal cleaning combined with eye-tracking data and automated PDF reports.',
                        '- Did not: build the C# user interface.',
                        '',
                        'At Mirai Innovation Research Institute, collaborated with international colleagues.',
                        '',
                        '### Academic projects',
                        '',
                        '**Toaster and air-fryer development — two projects with Whirlpool (two semesters).** Usability tests, ergonomics evaluation, and 3D-printed prototypes.',
                        '',
                        '**Employee relocation process improvement — project with John Deere.** Project charter, WBS, RACI matrix, and Gantt chart.',
                        '',
                        '**Inclusive educational resources with RFID — social service project.** Basis of a co-authored Springer HCII 2023 paper.',
                        '',
                        '**CNC cutter — team project.** Personally led 3D modeling in SolidWorks, bill of materials, and supplier research.',
                        '',
                        'Aufenthaltsstatus: Lebt in Heidelberg mit deutscher Chancenkarte.',
                        'Unrelated note about community book clubs.',
                    ]),
                },
            },
        )

        groups, response = pipeline._letter_contract(base, evidence)
        self.assertEqual(pipeline._work_slots(groups), ['work-3'])
        self.assertEqual(pipeline._work_slots({k: v for k, v in groups.items() if k != 'work-3'}), [])
        mirai_group = groups['work-3']
        self.assertEqual(mirai_group['supplemental'], {})
        self.assertEqual(set(mirai_group['entries']['work-3']['supplemental']), {'evidence:1'})
        self.assertEqual(set(mirai_group['entries']['work-4']['supplemental']), {'evidence:2'})
        # Ambiguous Mirai line (evidence:3) must not attach to either entry or group.
        self.assertNotIn('evidence:3', mirai_group['entries']['work-3']['supplemental'])
        self.assertNotIn('evidence:3', mirai_group['entries']['work-4']['supplemental'])

        # All four standalone projects uniquely receive their matching career_evidence block.
        self.assertEqual(set(groups['cv:s-studienprojekte:u1']['supplemental']), {'evidence:4'})
        self.assertEqual(set(groups['cv:s-studienprojekte:u2']['supplemental']), {'evidence:5'})
        self.assertEqual(set(groups['cv:s-studienprojekte:u3']['supplemental']), {'evidence:6'})
        self.assertEqual(set(groups['cv:s-studienprojekte:u4']['supplemental']), {'evidence:7'})
        # SOLIDWORKS cert does not accidentally steal CNC project evidence.
        self.assertEqual(groups['cv:s-zertifikate:u1']['supplemental'], {})
        letter_ev = pipeline._letter_evidence(base, evidence)
        self.assertIn('evidence:8', letter_ev)
        self.assertIn('evidence:3', letter_ev)
        self.assertIn('evidence:9', letter_ev)
        self.assertEqual(set(groups['general_evidence']['entries']), {'3', '9'})
        for slot_name, group in groups.items():
            self.assertNotIn('evidence:8', group['supplemental'])
            if slot_name != 'general_evidence':
                self.assertNotIn('evidence:9', group['supplemental'])

        valid_reply = {
            'subject': {'text': 'UX Researcher'},
            'contact_name': '',
            'motivation': {'text': 'Short motivation.', 'sources': ['job']},
            'examples': {
                'work-3': {
                    'anchor': 'cv:work-4:b1',
                    'priority': 1,
                    'duty': 'Run attention studies',
                    'text': 'In Osaka I cleaned EEG signals with wavelets.',
                    'sources': ['cv:work-4:b1', 'evidence:2'],
                },
                'cv:s-studienprojekte:u1': {
                    'anchor': 'cv:s-studienprojekte:u1',
                    'priority': 2,
                    'duty': 'Run usability tests',
                    'text': 'In two Whirlpool projects I ran usability tests and built 3D-printed prototypes.',
                    'sources': ['cv:s-studienprojekte:u1', 'evidence:4'],
                },
                'cv:s-studienprojekte:u2': None,
                'cv:s-studienprojekte:u3': None,
                'cv:s-studienprojekte:u4': None,
                'cv:s-zertifikate:u1': None,
                'general_evidence': None,
            },
            'fit': {'text': 'German Chancenkarte.', 'sources': ['evidence:8', 'job']},
            'closing': {'text': 'Looking forward to talking.'},
            'email_body': {'paragraphs': ['Opening.', 'Attached is my CV.'], 'sources': ['job']},
        }
        response.model_validate(valid_reply)

        cross_entry_reply = deepcopy(valid_reply)
        cross_entry_reply['examples']['work-3']['sources'] = ['cv:work-4:b1', 'evidence:1']
        with self.assertRaises(pipeline.ValidationError):
            response.model_validate(cross_entry_reply)

    def test_letter_receives_the_matchers_posting_targets(self):
        self.inp.targets = {'duties': ['Teach CAD'], 'requirements': [
            {'text': 'Engineering qualification', 'need': 'must', 'kind': 'qualification'},
        ]}
        prompts = []
        replies = iter((cv_reply(), letter_reply(), {'findings': [], 'patches': []}))

        def generate(prompt, schema):
            prompts.append(prompt)
            return next(replies)

        self.prepare(generate, self.hooks)
        self.assertIn('\n\nTARGETS\n', prompts[1])
        targets = json.loads(prompts[1].split('\n\nTARGETS\n', 1)[1].split('\n\n', 1)[0])
        self.assertEqual(targets, {'source': 'matcher', 'duties': ['Teach CAD'], 'requirements': [
            {'text': 'Engineering qualification', 'need': 'must', 'kind': 'qualification'},
        ]})

    def test_letter_can_select_a_fixed_project_and_cite_a_credential(self):
        self.inp.base_cv['sections'].extend([
            {'id': 's-projects', 'kind': 'list', 'title': 'Study projects', 'units': [
                {'id': 'u-cad-project', 'text': 'In a study project, taught CAD to 15 students.'},
                {'id': 'u-other-project', 'text': 'Built a research prototype in Python.'},
                {'id': 'u-hidden-project', 'text': 'Used CATIA.', 'hidden': True},
            ]},
            {'id': 's-certs', 'kind': 'list', 'title': 'Certifications', 'units': [
                {'id': 'u-cad-cert', 'text': 'Certified SOLIDWORKS Associate (CSWA).'},
            ]},
        ])
        self.inp.targets = {'duties': ['Plan hands-on exhibits', 'Teach CAD']}
        base = CvDocument.model_validate(self.inp.base_cv)
        evidence = pipeline.build_evidence(base)
        groups, response = pipeline._letter_contract(base, evidence)
        self.assertIn('cv:s-projects:u1', groups)
        output = slot_letter_reply(response.model_json_schema(), letter_reply())
        output['motivation']['text'] += ' I hold the Certified SOLIDWORKS Associate (CSWA) certification.'
        output['motivation']['sources'].append('cv:s-certs:u1')
        output['examples']['work-1']['priority'] = 2
        output['examples']['cv:s-projects:u1'] = {
            'anchor': 'cv:s-projects:u1', 'priority': 1, 'duty': 'Teach CAD',
            'text': 'During a study project I taught CAD to 15 students. I would bring this practical teaching experience to your workshops.',
            'sources': ['cv:s-projects:u1', 'job'],
        }
        doc = pipeline._letter_from_slots(output, response, groups, evidence, self.inp, base, base)
        self.assertIn('study project', doc.paragraphs[1].text)
        self.assertIn('cv:s-projects:u1', doc.paragraphs[1].sources)
        self.assertIn('cv:s-certs:u1', doc.paragraphs[0].sources)
        self.assertNotIn('cv:s-projects:u3', evidence)
        for source in ('cv:s-projects:u2', 'cv:work-1:b1', 'cv:s-projects:u3'):
            with self.subTest(source=source):
                candidate = deepcopy(output)
                candidate['examples']['cv:s-projects:u1']['sources'][0] = source
                with self.assertRaises(ValidationError):
                    response.model_validate(candidate)

    def test_letter_response_schema_rejects_cross_entry_citations(self):
        entries = self.inp.base_cv['sections'][1]['entries']
        other = deepcopy(entries[0])
        other.update(id='work-2', intro=[], units=[{
            'id': 'u-archive-bullet', 'text': 'Logged donated books.',
        }])
        other['locked']['company'] = 'Sedge Workshop GmbH'
        entries.append(other)
        base = CvDocument.model_validate(self.inp.base_cv)
        evidence = pipeline.build_evidence(base, self.inp.profile)
        groups, response = pipeline._letter_contract(base, evidence)
        self.assertEqual(list(groups), ['work-1'])
        output = slot_letter_reply(response.model_json_schema(), letter_reply())
        response.model_validate(output)
        without_duty = deepcopy(output)
        del without_duty['examples']['work-1']['duty']
        with self.assertRaises(ValidationError):
            response.model_validate(without_duty)
        output['examples']['work-1']['sources'][0] = 'cv:work-2:b1'
        with self.assertRaises(ValidationError):
            response.model_validate(output)

    def test_letter_flags_repeated_content_stems_and_repeated_bridge_verbs(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        for language, first, second, code in (
            ('en', 'I converted sketches into tactile prototypes.',
             'Converting the sketches to tactile prototypes would suit this role.', 'letter_repeated_motif'),
            ('de', 'Daran möchte ich anknüpfen.', 'Im Museum knüpfe ich an diese Arbeit an.', 'letter_repeated_bridge'),
        ):
            with self.subTest(language=language):
                self.inp.language = language
                letter = pipeline._letter_draft(letter_reply(), self.inp, base)
                letter.paragraphs[0].text = first
                letter.paragraphs[1].text = second
                issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
                self.assertIn((code, 'u-letter-p2'), {(issue.code, issue.unit_id) for issue in issues})

    def test_profile_flags_adjacent_repeated_experience(self):
        self.assertTrue(pipeline.editorial.repeated_profile_term(
            'Designer with experience in gallery exhibits. Workshop experience includes tactile displays.'
        ))
        self.assertFalse(pipeline.editorial.repeated_profile_term(
            'Designer with experience in gallery exhibits. Workshop planning includes tactile displays.'
        ))

    def test_en_subject_uses_posting_title(self):
        result = self.run_with()
        self.assertEqual(result.letter['subject']['text'], 'Application: Designer')

    def test_cv_flags_dropped_alphanumeric_source_detail(self):
        unit = pipeline.Unit(id='u-project', text='Built CAD prototypes.', sources=['cv:study-1:b1'])
        missing = pipeline.editorial.omitted_critical_details(
            unit, {'cv:study-1:b1': 'Built 3D CAD prototypes.'}, 'study-1',
        )
        self.assertEqual(missing, {'3d'})

    def test_review_patch_rejects_newly_introduced_repeated_letter_ending(self):
        patched_p3 = (
            'I am curious how your staff test activities with visitors before an exhibit opens. '
            'I am eager to bring practical setup habits to your gallery floor.'
        )
        result = self.run_with(review={
            'findings': [],
            'patches': [{'document': 'letter', 'unit_id': 'u-letter-p3', 'kind': 'rephrase', 'text': patched_p3}],
        })
        self.assertEqual(result.telemetry['applied_patches'], [])
        self.assertEqual(result.letter['paragraphs'][2]['text'], letter_reply()['paragraphs'][2]['text'])

    def test_cv_schema_scopes_rewrites_and_profile_sentences(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, _ = pipeline._cv_contract(base)
        draft = cv_reply()
        draft['profile'] = {
            'first': {'text': 'Workshop designer focused on public participation.', 'sources': ['cv:headline']},
            'second': {'text': 'Designed activities with library staff.', 'sources': ['cv:work-1:b1']},
            'third': None,
            'fourth': None,
        }
        draft['skills'][0] = {'section_id': 's-skills', 'unit_ids': ['u-skill']}
        bullets = draft['entries']['work-1']['bullets']
        bullets['u-base-bullet'] = {'relevance': 'high', 'text': 'Designed a hands-on workshop with librarians.',
                                    'source': 'cv:work-1:b1'}
        response.model_validate(draft)
        for relevance in ('medium', 'low'):
            candidate = deepcopy(draft)
            candidate['entries']['work-1']['bullets']['u-base-bullet']['relevance'] = relevance
            response.model_validate(candidate)
        for key, value in [('source', 'cv:work-1:i1'), ('support', ['job'])]:
            candidate = deepcopy(draft)
            candidate['entries']['work-1']['bullets']['u-base-bullet'][key] = value
            with self.assertRaises(ValidationError):
                response.model_validate(candidate)
        draft['profile']['second']['sources'] = ['job']
        with self.assertRaises(ValidationError):
            response.model_validate(draft)

    def test_profile_sentence_cannot_mix_work_and_study_entry_sources(self):
        base_data = deepcopy(self.inp.base_cv)
        entry = deepcopy(base_data['sections'][1]['entries'][0])
        entry.update(id='study-1', kind='study', intro=[], units=[
            {'id': 'u-study-test', 'text': 'Prototyped a gallery sign as a design student.'},
        ])
        base_data['sections'].append({
            'id': 's-edu', 'title': 'Education', 'kind': 'education', 'entries': [entry],
        })
        base = CvDocument.model_validate(base_data)
        _, response, _ = pipeline._cv_contract(base)
        draft = cv_reply()
        response.model_validate(draft)
        study_profile = deepcopy(draft)
        study_profile['profile']['third'] = {
            'text': 'Prototyped a gallery sign during university studies.', 'sources': ['cv:study-1:b1'],
        }
        response.model_validate(study_profile)
        draft['profile']['second']['sources'].append('cv:study-1:b1')
        with self.assertRaises(ValidationError):
            response.model_validate(draft)

    def test_review_auto_applies_safe_bullet_rephrase_and_leaves_content_or_regressing_edits_manual(self):
        result = self.run_with(review={'findings': [], 'patches': [{
            'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase',
            'text': 'Planned a public workshop with librarians.',
        }]})
        bullet = result.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(bullet['text'], 'Planned a public workshop with librarians.')
        self.assertEqual(result.telemetry['applied_patches'], [
            {'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase'},
        ])

        self.setUp()
        manual = self.run_with(review={'findings': [], 'patches': [{
            'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase',
            'text': 'Designed a technical software workshop with librarians.',
        }]})
        bullet = manual.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(bullet['text'], 'Designed a public workshop with librarians.')
        self.assertEqual(manual.telemetry['applied_patches'], [])
        self.assertTrue(any(f['unit_id'] == bullet['id'] for f in manual.findings))

    def test_unknown_entry_or_dropped_bullet_is_rejected_by_cv_schema(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, _ = pipeline._cv_contract(base)

        unknown_entry = cv_reply()
        unknown_entry['entries']['invented'] = unknown_entry['entries'].pop('work-1')
        with self.assertRaises(ValidationError):
            response.model_validate(unknown_entry)

        dropped_bullet = cv_reply()
        dropped_bullet['entries']['work-1']['bullets'] = {}
        with self.assertRaises(ValidationError):
            response.model_validate(dropped_bullet)

    def test_cv_bullets_can_be_dropped_added_and_merged(self):
        units = self.inp.base_cv['sections'][1]['entries'][0]['units']
        units.append({'id': 'u-visit', 'text': 'Surveyed visiting teachers about exhibition access.'})
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, slot_map = pipeline._cv_contract(base)
        reply = cv_reply()
        entry = reply['entries']['work-1']
        entry['order'] = ['u-base-bullet', 'u-visit']
        entry['bullets']['u-base-bullet']['support'] = ['cv:work-1:b2']
        entry['bullets']['u-visit'] = {'relevance': 'low', 'drop': True}
        entry['added'] = [
            {'text': 'Led workshop sessions for teachers.', 'sources': ['cv:work-1:b2'], 'after': 'start'},
            {'text': 'Shared survey results with library staff.', 'sources': ['cv:work-1:b2'], 'after': None},
        ]
        doc, findings = pipeline._cv_from_slots(reply, response, slot_map, base)
        units = doc.sections[1].entries[0].units
        visible = [u for u in units if not u.hidden]
        self.assertEqual([u.text for u in visible], [
            'Led workshop sessions for teachers.', 'Designed a public workshop with librarians.',
            'Shared survey results with library staff.'])
        self.assertTrue(all(u.origin == 'ai' for u in visible))
        self.assertEqual(visible[1].sources, ['cv:work-1:b1', 'cv:work-1:b2'])
        dropped = [u for u in units if u.hidden]
        self.assertEqual([(u.id, u.origin) for u in dropped], [('u-visit', 'source')])
        self.assertTrue(any(f.unit_id == 'u-visit' for f in findings))
        self.assertEqual(len({u.id for u in units}), len(units))
        before = doc.model_copy(deep=True)
        self.assertEqual(pipeline._check_cv_coverage(doc, base, restore=True), [])
        self.assertEqual(doc, before)

    def test_added_cv_bullet_must_cite_evidence_of_its_entry(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        _, response, _ = pipeline._cv_contract(base)
        for sources in ([], ['job'], ['cv:headline']):
            reply = cv_reply()
            reply['entries']['work-1']['added'] = [{'text': 'New.', 'sources': sources}]
            with self.assertRaises(ValidationError):
                response.model_validate(reply)

    def test_auto_apply_requires_untouched_ai_unit_and_no_new_high_finding(self):
        patches = [
            ('cv', 'u-headline', 'Workshop and exhibit designer', 'rephrase'),
            ('cv', 'u-headline', 'Another headline', 'shorten'),
            ('cv', 'u-base-bullet', 'Designed 17 workshops.', 'shorten'),
            ('cv', 'u-intro', 'Different work.', 'rephrase'),
            ('letter', 'u-letter-p1', 'Different motivation.', 'content'),
            ('letter', 'u-missing', 'Unknown target.', 'rephrase'),
        ]
        result = self.run_with(review={'findings': [], 'patches': [
            dict(document=d, unit_id=u, text=t, kind=k) for d, u, t, k in patches
        ]})
        self.assertEqual(result.cv['headline']['text'], patches[0][2])
        self.assertEqual(result.cv['headline']['sources'], ['cv:headline'])
        self.assertEqual(len(result.telemetry['applied_patches']), 1)
        self.assertEqual(result.letter['paragraphs'][0]['text'], letter_reply()['paragraphs'][0]['text'])
        self.assertEqual(len(result.findings), 5)
        self.assertNotIn('unsupported_number', [f['code'] for f in result.findings])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_render_findings_and_final_render_of_patched_unit(self):
        rendered = []

        def render(kind, doc):
            rendered.append(kind)
            return RenderResult(b'', 3, '', [{'code': 'glyphs', 'status': 'failed', 'detail': '1 glyph'}],
                                True, {'beyond_limit_units': ['u-headline'] if kind == 'cv' else []})

        review = {'findings': [], 'patches': [{
            'document': 'cv', 'unit_id': 'u-headline', 'kind': 'shorten', 'text': 'Workshop designer',
        }]}
        replies = iter([cv_reply(), cv_reply(), cv_reply(), letter_reply(), letter_reply(), letter_reply(), review])
        result = self.prepare(lambda *_: next(replies), self.hooks, render)
        self.assertEqual(rendered, ['cv', 'cv', 'cv', 'letter', 'letter', 'letter', 'cv'])
        self.assertEqual({f['code'] for f in result.findings}, {'extra_page', 'review_format', 'overflow'})
        self.assertEqual(result.telemetry['render']['cv']['pages'], 3)

    def test_layout_repair_requires_grounded_shortening_and_a_clean_render(self):
        self.inp = replace(self.inp, profile={'skills': ['public workshop']},
                           targets={'requirements': [{'text': 'public workshop', 'need': 'must'}]})
        result = self.run_with()
        bodies = {'letter': result.letter, 'cv': result.cv}
        targets = {'cv': {'pages': 3, 'limit': 2, 'issues': ['page_count']}}
        checks = [{'code': c, 'status': 'passed'} for c in (
            'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present')]
        render = Mock(return_value=RenderResult(b'fake', 2, '', checks, False))
        bullet = result.cv['sections'][1]['entries'][0]['units'][0]
        def repair(text, unit_id=bullet['id']):
            reply = {'findings': [], 'patches': [{'kind': 'shorten', 'document': 'cv',
                                                  'unit_id': unit_id, 'text': text}]}
            return pipeline.repair_layout(self.inp, bodies, targets, 1, lambda *_: reply, render)
        self.assertFalse(repair('Led 80 projects.'))
        self.assertFalse(repair('Designer', 'u-headline'))
        self.assertFalse(repair('Built Kubernetes clusters.'))
        render.assert_not_called()
        shorter = 'Designed a workshop with librarians.'
        repaired = repair(shorter)
        self.assertEqual(set(repaired), {'cv'})
        report, notes = pipeline.audit_repaired_cv(self.inp, result.cv, repaired['cv'])
        self.assertEqual(report['missing'], ['public workshop'])
        self.assertEqual([note['code'] for note in notes], ['review_coverage'])
        render.return_value = RenderResult(b'fake', 3, '', checks, True)
        self.assertFalse(repair(shorter))
        self.assertTrue(render.called)
        self.assertEqual(bullet['text'], 'Designed a public workshop with librarians.')

    def test_review_cannot_push_a_fitting_cv_over_two_pages(self):
        def render(kind, doc):
            pages = 1
            if kind == 'cv':
                pages = 3 if doc['headline']['text'] == 'Public exhibit and workshop designer' else 2
            return RenderResult(b'', pages, '', [], pages > 2)

        result = self.run_with(render=render, review={'findings': [], 'patches': [{
            'document': 'cv', 'unit_id': 'u-headline', 'kind': 'rephrase',
            'text': 'Public exhibit and workshop designer',
        }]})
        self.assertEqual(result.telemetry['applied_patches'], [])
        self.assertEqual(result.telemetry['render']['cv']['pages'], 2)

    def test_review_patch_normalizes_german_salutation_opening_and_clears_resolved_findings(self):
        from hiring_scraper.documents import editorial

        self.assertEqual(
            editorial.normalize_de_salutation_opening('Guten Tag Michele Wagner,', 'Mich reizt diese Aufgabe.'),
            'mich reizt diese Aufgabe.',
        )
        self.assertEqual(
            editorial.normalize_de_salutation_opening('Guten Tag Michele Wagner,', 'Ihre Stelle passt genau.'),
            'Ihre Stelle passt genau.',
        )
        self.assertEqual(
            editorial.normalize_de_salutation_opening('Guten Tag Michele Wagner,', 'Projekte im digitalen Umfeld.'),
            'Projekte im digitalen Umfeld.',
        )

        self.inp = replace(self.inp, language='de')
        de_letter = letter_reply()
        de_letter['contact_name'] = 'Michele Wagner'
        de_letter['paragraphs'][0]['text'] = 'an dieser Stelle reizt mich die Verbindung aus Technik und Design.'
        review_out = {
            'findings': [
                {
                    'document': 'cv', 'unit_id': 'u-base-bullet', 'category': 'coverage',
                    'severity': 'medium', 'message': 'Tighten wording for the workshop bullet.',
                    'suggestion': 'Planned a public workshop with librarians.',
                },
                {
                    'document': 'letter', 'unit_id': 'u-letter-p1', 'category': 'style',
                    'severity': 'medium', 'message': 'Make the opening punchier.',
                    'suggestion': 'Mich reizt die Verbindung aus Workshops und Planung.',
                },
                {
                    'document': 'cv', 'unit_id': 'u-base-bullet', 'category': 'grounding',
                    'severity': 'high', 'message': 'Double-check workshop audience.',
                    'suggestion': '',
                },
                {
                    'document': 'cv', 'unit_id': None, 'category': 'coverage',
                    'severity': 'medium', 'message': 'Mention overall project scope in summary.',
                    'suggestion': '',
                },
            ],
            'patches': [
                {
                    'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase',
                    'text': 'Planned a public workshop with librarians.',
                },
                {
                    'document': 'letter', 'unit_id': 'u-letter-p1', 'kind': 'rephrase',
                    'text': 'Mich reizt die Verbindung aus Workshops und Planung.',
                },
            ],
        }
        result = self.run_with(letter=de_letter, review=review_out)
        self.assertTrue(result.letter['salutation']['text'].endswith(','))
        self.assertEqual(
            result.letter['paragraphs'][0]['text'],
            'mich reizt die Verbindung aus Workshops und Planung.',
        )
        self.assertEqual(len(result.telemetry['applied_patches']), 2)
        messages = [f['message'] for f in result.findings]
        self.assertNotIn('Tighten wording for the workshop bullet.', messages)
        self.assertNotIn('Make the opening punchier.', messages)
        self.assertIn('Double-check workshop audience.', messages)
        self.assertIn('Mention overall project scope in summary.', messages)

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_retries_overflow_without_dropping_bullets(self):
        self.inp.mode = 'fast'
        shorter = cv_reply()
        shorter['entries']['work-1']['bullets']['u-base-bullet'] = {'relevance': 'low'}
        replies = iter([cv_reply(), shorter, letter_reply()])

        def render(kind, doc):
            pages = 1
            if kind == 'cv':
                bullet = doc['sections'][1]['entries'][0]['units'][0]
                pages = 3 if 'public' in bullet['text'] else 2
            return RenderResult(b'', pages, '', [], pages > 2)

        result = self.prepare(lambda *_: next(replies), self.hooks, render)
        self.assertEqual(result.telemetry['attempts']['cv'], 2)
        self.assertEqual(result.telemetry['render']['cv']['pages'], 2)
        self.assertEqual(result.cv['sections'][1]['entries'][0]['units'][0]['sources'], ['cv:work-1:b1'])
        self.assertEqual(result.cv['sections'][1]['entries'][0]['units'][0]['origin'], 'source')

    def test_personalization_is_separated_from_facts(self):
        self.inp.mode = 'fast'
        self.inp.profile['application_personalization'] = {
            'career_evidence': 'Led a seminar on clay glazes.',
            'voice_notes': 'Use direct verbs.',
            'wording_to_avoid': 'team player',
            'style_exemplars': [
                {'language': 'de', 'kind': 'letter', 'text': 'German-only sample'},
                {'language': 'en', 'kind': 'cv_summary', 'text': 'CV summary exemplar'},
            ] + [
                {'language': 'en', 'kind': 'letter', 'text': f'Example {n}'} for n in range(4)
            ],
        }
        variant = deepcopy(self.inp)
        variant.profile['application_personalization']['voice_notes'] = 'Other voice.'
        self.assertNotEqual(pipeline.input_digest(self.inp), pipeline.input_digest(variant))

        def generate(prompt, schema):
            self.assertIn('tone only', prompt)
            self.assertIn('team player', prompt)
            self.assertNotIn('German-only sample', prompt)
            if self.stages[-1] == 'cv':
                self.assertIn('CV summary exemplar', prompt)
                self.assertNotIn('Example 0', prompt)
                self.assertEqual(json.loads(prompt.split('\nEVIDENCE\n')[1].split('\n\n')[0])['evidence:1'],
                                 'Led a seminar on clay glazes.')
            else:
                self.assertIn('Example 2', prompt)
                self.assertNotIn('Example 3', prompt)
                self.assertNotIn('CV summary exemplar', prompt)
                self.assertIn('Led a seminar on clay glazes.', prompt)
            return cv_reply() if self.stages[-1] == 'cv' else letter_reply()

        self.prepare(generate, self.hooks)

    def test_revise_unit_returns_findings_and_preserves_input(self):
        before = deepcopy(self.inp.base_cv)
        revision = pipeline.revise_unit(before, 'cv', 'u-headline', 'Make it more specific.', self.inp,
                                        lambda *_: {'text': 'Designed 17 workshops', 'sources': ['cv:headline']})
        self.assertEqual(revision['unit_id'], 'u-headline')
        self.assertIn('unsupported_number', [f['code'] for f in revision['findings']])
        self.assertEqual(before, self.inp.base_cv)
        with self.assertRaises(KeyError):
            pipeline.revise_unit(before, 'cv', 'u-missing', '', self.inp, lambda *_: self.fail('unknown unit'))

    def test_revise_units_revises_multiple_sections_together_and_checks_bounds(self):
        before = deepcopy(self.inp.base_cv)
        outcome = pipeline.revise_units(
            before,
            'cv',
            ['u-headline', 'u-base-bullet'],
            'Tighten wording across both.',
            self.inp,
            lambda *_: {
                'revisions': [
                    {'unit_id': 'u-headline', 'text': 'Workshop Facilitator', 'sources': ['cv:headline']},
                    {'unit_id': 'u-base-bullet', 'text': 'Built reliable community systems.', 'sources': ['cv:u-base-bullet']},
                ],
            },
        )
        self.assertEqual([item['unit_id'] for item in outcome['revisions']], ['u-headline', 'u-base-bullet'])
        self.assertEqual(outcome['revisions'][0]['text'], 'Workshop Facilitator')
        self.assertEqual(before, self.inp.base_cv)
        with self.assertRaises(KeyError):
            pipeline.revise_units(before, 'cv', ['u-headline', 'u-missing'], 'Edit', self.inp,
                                  lambda *_: self.fail('unknown unit'))
        with self.assertRaises(ValueError):
            pipeline.revise_units(before, 'cv', [], 'Edit', self.inp, lambda *_: self.fail('empty'))
        with self.assertRaises(ValueError):
            pipeline.revise_units(before, 'cv', [f'u-{i}' for i in range(pipeline.MAX_REVISE_UNITS + 1)],
                                  'Edit', self.inp, lambda *_: self.fail('too many'))

    @patch('hiring_scraper.app.codex_runtime.generate')
    def test_codex_adapter_uses_runtime_defaults_and_maps_errors(self, runtime):
        cancelled = Mock(return_value=False)
        generate = pipeline.codex_generate(model='example-model', cancelled=cancelled)
        schema = {'type': 'object'}
        runtime.return_value = {}
        self.assertEqual(generate('Fictional prompt', schema), {})
        runtime.assert_called_once_with('Fictional prompt', schema, model='example-model', cancelled=cancelled)

        for status, retryable in [(401, False), (409, True), (429, False), (502, True), (503, False), (504, True)]:
            with self.subTest(status=status):
                runtime.side_effect = HTTPException(status, 'Provider detail')
                with self.assertRaises(pipeline.GenerationError) as error:
                    generate('Fictional prompt', schema)
                self.assertEqual(error.exception.retryable, retryable)
                self.assertNotIn('Provider detail', str(error.exception))

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_letter_ngram_ignores_proper_names_quoted_titles_and_stopword_runs(self):
        self.inp.mode = 'fast'
        long_org = 'Northern Harbor Botanical Conservatory and Research Institute'
        quoted = '"Handbook of Inclusive Tactile Museum Guideways for Families"'
        self.inp.base_cv['sections'][1]['entries'][0]['locked']['company'] = long_org
        cv = cv_reply()
        cv['entries']['work-1']['bullets']['u-base-bullet']['text'] = (
            f'Co-authored {quoted} at {long_org}, guided stewardship of a city-wide catalog and archive initiative, '
            'brought curators, archivists, printers, and docents together to test gallery guides, '
            'and worked with the team on the design of the public gallery.'
        )
        ok_letter = letter_reply()
        ok_letter['paragraphs'][1]['text'] = (
            f'While contributing to {quoted} at {long_org}, I handled stewardship of a citywide catalog and archive initiative. '
            'In that effort I brought curators, archivists, printers, and docents together to review tactile prompts. '
            'Later I worked with the team on the design of the visitor tables to see which prompts invited curiosity. '
            'That work directly informs how I structure clear interactive activities for museum guests.'
        )
        result = self.run_with(cv=cv, letter=ok_letter)
        self.assertEqual(result.telemetry['attempts']['letter'], 1)
        self.assertEqual(result.telemetry['attempt_failures'], {})

        self.checkpoints.clear()
        cv2 = cv_reply()
        copied_clause = 'built modular tactile exhibition kits with visiting schoolteachers and curators'
        cv2['entries']['work-1']['bullets']['u-base-bullet']['text'] = f'Successfully {copied_clause}.'
        bad_letter = letter_reply()
        bad_letter['paragraphs'][1]['text'] += f' I {copied_clause}.'
        clean_letter = letter_reply()
        seen_prompts = []
        replies = iter([cv2, bad_letter, clean_letter])

        def generate_retry(prompt, schema):
            seen_prompts.append(prompt)
            return next(replies)

        result2 = self.prepare(generate_retry, self.hooks)
        self.assertEqual(result2.telemetry['attempts']['letter'], 2)
        self.assertEqual(result2.telemetry['attempt_failures']['letter'][0]['reasons'], ['letter_cv_ngram_overlap'])
        self.assertIn('repeats phrasing from the CV', seen_prompts[-1])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_letter_fallback_publishes_best_attempt_after_prose_or_timeout_exhaustion(self):
        best_attempt = letter_reply()
        best_attempt['paragraphs'][1]['text'] += " I'd adapt the setup."
        worse_attempt = letter_reply()
        worse_attempt['paragraphs'][1]['text'] += " I'd adapt it, I would test it, and I would refine it."
        fixed_text = letter_reply()['paragraphs'][1]['text'] + ' I would adapt the setup.'
        calls = {'letter': 0}

        def generate(prompt, schema):
            stage = self.stages[-1]
            if stage == 'cv':
                return cv_reply()
            if stage == 'letter':
                calls['letter'] += 1
                if calls['letter'] == 1:
                    return best_attempt
                if calls['letter'] == 2:
                    return worse_attempt
                raise pipeline.GenerationError('timeout', retryable=True)
            return {
                'findings': [],
                'patches': [{'document': 'letter', 'unit_id': 'u-letter-p2', 'kind': 'rephrase', 'text': fixed_text}],
            }

        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.stages['letter']['state'], 'fallback')
        self.assertEqual(result.telemetry['attempts']['letter'], 3)
        self.assertEqual(result.telemetry['attempt_failures']['letter'], [
            {'attempt': 1, 'code': 'invalid_response', 'reasons': ['letter_contraction']},
            {'attempt': 2, 'code': 'invalid_response', 'reasons': ['letter_contraction']},
            {'attempt': 3, 'code': 'timeout', 'reasons': ['timeout']},
        ])
        self.assertEqual(result.letter['paragraphs'][1]['text'], fixed_text)
        self.assertEqual([f for f in result.findings if f['document'] == 'letter' and f['code'] == 'review_style'], [])
        self.assertNotIn('adapt the setup', json.dumps(result.telemetry))

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_prose_fallback_publishes_best_attempt_and_letter_uses_original_evidence(self):
        self.inp.mode = 'fast'
        long_cv = cv_reply()
        long_cv['headline']['text'] = 'Exhibit, Workshop and Participatory Museum Activity Designer for Public Spaces'
        long_cv['entries']['work-1']['bullets']['u-base-bullet']['text'] = (
            'Tailored bullet that should not replace base CV units on fallback.'
        )
        letter_prompts = []

        def generate(prompt, schema):
            if self.stages[-1] == 'cv':
                return long_cv
            letter_prompts.append(prompt)
            return letter_reply()

        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.stages['cv']['state'], 'fallback')
        self.assertEqual(result.cv['headline']['text'], long_cv['headline']['text'])
        self.assertTrue(any(f['code'] == 'review_format' and f['unit_id'] == 'u-headline' for f in result.findings))
        self.assertEqual(len(result.telemetry['attempt_failures']['cv']), 3)
        self.assertTrue(all(
            item['reasons'] == ['cv_headline_too_long'] for item in result.telemetry['attempt_failures']['cv']
        ))
        self.assertIn('Designed a workshop with librarians.', letter_prompts[0])
        self.assertNotIn('Tailored bullet that should not replace', letter_prompts[0])

    def test_prompt_omits_job_url(self):
        self.inp.mode = 'fast'
        self.inp.job['url'] = 'https://jobs.example.test/designer-j9876.html'
        seen_prompts = []

        def generate(prompt, schema):
            seen_prompts.append(prompt)
            return cv_reply() if self.stages[-1] == 'cv' else letter_reply()

        self.prepare(generate, self.hooks)
        self.assertTrue(seen_prompts)
        for prompt in seen_prompts:
            self.assertNotIn('j9876', prompt)
            self.assertNotIn('jobs.example.test', prompt)

    def test_profile_voice_rejects_imperatives_and_verb_first_fragments(self):
        from hiring_scraper.documents import editorial

        self.assertIsNotNone(editorial.profile_voice_issue('Combine visitor interviews with prototyping.', 'en'))
        self.assertIsNotNone(editorial.profile_voice_issue(
            'Workshop designer with museum roots. Turn feedback into clear plans.', 'en',
        ))
        self.assertIsNone(editorial.profile_voice_issue(
            'Exhibition designer with a background in civic workshops. Strong experience across visitor research.', 'en',
        ))
        self.assertIsNone(editorial.profile_voice_issue(
            'Design engineer focused on participatory museum programs.', 'en',
        ))
        self.assertIsNone(editorial.profile_voice_issue(
            'Selected projects: Wayfinding prototype and library workshop series.', 'en',
        ))
        self.assertIsNotNone(editorial.profile_voice_issue('Bringe Erfahrung in der Werkstattplanung mit.', 'de'))
        self.assertIsNotNone(editorial.profile_voice_issue(
            'Ausstellungsplanerin mit Schwerpunkt Beteiligung. Verfüge über Praxis in Prototypen.', 'de',
        ))
        self.assertIsNone(editorial.profile_voice_issue(
            'Ausstellungsplanerin mit Erfahrung in Besucherforschung und Prototypenbau.', 'de',
        ))
        self.assertIsNone(editorial.profile_voice_issue(
            'Relevante Projekte: Orientierungssystem und Werkstattreihe.', 'de',
        ))

    def test_repeated_opening_verbs_anchor_a_finding_to_an_ai_bullet(self):
        self.inp.base_cv['sections'][1]['entries'][0]['units'] = [
            {'id': f'u-w1-b{i}', 'text': f'Built museum exhibit guide {i} with librarians.'}
            for i in range(1, 5)
        ]
        bad_cv = cv_reply()
        bad_cv['entries']['work-1'] = {
            'order': [f'u-w1-b{i}' for i in range(1, 5)],
            'bullets': {
                f'u-w1-b{i}': {
                    'relevance': 'high',
                    'text': f'Coordinated museum exhibit guide {i} with librarians.',
                    'source': f'cv:work-1:b{i}',
                }
                for i in range(1, 5)
            },
        }
        bad_cv['entries']['work-1']['bullets']['u-w1-b4']['text'] = (
            'Designed museum exhibit guide 4 with librarians.'
        )
        base = CvDocument.model_validate(self.inp.base_cv)
        evidence = pipeline.build_evidence(base, self.inp.profile)
        drafted, _ = draft_cv(bad_cv, base, evidence, self.inp.job['description'])
        findings = [issue for issue in pipeline._cv_prose_issues(drafted) if issue.code == 'cv_repeated_opening_verb']
        self.assertEqual([issue.unit_id for issue in findings], ['u-w1-b3'])

        good_cv = cv_reply()
        good_cv['entries']['work-1'] = {
            'order': [f'u-w1-b{i}' for i in range(1, 5)],
            'bullets': {
                'u-w1-b1': {'relevance': 'high', 'text': 'Coordinated museum exhibit guide 1 with librarians.', 'source': 'cv:work-1:b1'},
                'u-w1-b2': {'relevance': 'high', 'text': 'Structured museum exhibit guide 2 with librarians.', 'source': 'cv:work-1:b2'},
                'u-w1-b3': {'relevance': 'high', 'text': 'Mapped museum exhibit guide 3 with librarians.', 'source': 'cv:work-1:b3'},
                'u-w1-b4': {'relevance': 'high', 'text': 'Designed museum exhibit guide 4 with librarians.', 'source': 'cv:work-1:b4'},
            },
        }
        doc, _ = draft_cv(good_cv, base, evidence, self.inp.job['description'])
        self.assertEqual(len(doc.sections[1].entries[0].units), 4)

    def test_german_compound_hyphen_and_awkward_verb_checks(self):
        from hiring_scraper.documents import editorial

        self.assertTrue(editorial.missing_german_compound_hyphens(
            'Analysierte Markt und Nutzerbedürfnisse für neue Ausstellungsformate.',
        ))
        self.assertFalse(editorial.missing_german_compound_hyphens(
            'Analysierte Markt- und Nutzerbedürfnisse für neue Ausstellungsformate.',
        ))
        self.assertTrue(editorial.missing_german_compound_hyphens(
            'Stimmte Entwicklungs und Fertigungsteams ab.',
        ))
        self.assertFalse(editorial.missing_german_compound_hyphens(
            'Stimmte Entwicklungs- und Fertigungsteams ab.',
        ))
        self.assertFalse(editorial.missing_german_compound_hyphens(
            'Arbeitete mit Designern und Besuchergruppen im Museum.',
        ))
        self.assertTrue(editorial.has_awkward_de_verb_phrase(
            'Leitete die Koordination zwischen Werkstatt und Kuratorium.',
        ))
        self.assertFalse(editorial.has_awkward_de_verb_phrase(
            'Koordinierte die Zusammenarbeit zwischen Werkstatt und Kuratorium.',
        ))

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_new_qualifiers_and_unsupported_numbers_require_corrected_drafts(self):
        self.inp.mode = 'fast'
        cv = cv_reply()
        cv['entries']['work-1']['bullets']['u-base-bullet']['text'] = (
            'Designed a technical software workshop with librarians for public exhibits.'
        )
        letter = letter_reply()
        letter['paragraphs'][1]['text'] += ' The workshop attracted 860 visitors.'
        replies = iter([cv, cv_reply(), letter, letter_reply()])
        result = self.prepare(lambda *_: next(replies), self.hooks)
        self.assertEqual(result.telemetry['attempts'], {'cv': 2, 'letter': 2})
        self.assertEqual(result.telemetry['attempt_failures'], {
            'cv': [{'attempt': 1, 'code': 'invalid_response', 'reasons': ['unsupported_qualifier']}],
            'letter': [{'attempt': 1, 'code': 'invalid_response', 'reasons': ['unsupported_number']}],
        })
        self.assertNotIn('860', self.published[1][1]['paragraphs'][1]['text'])

    def test_competency_supports_german_compounds_and_rejects_long_phrases(self):
        from hiring_scraper.documents import editorial

        self.assertTrue(editorial.supports_competency(
            'Marktrecherche',
            ['Führte Recherche im Markt für modulare Systeme durch.'],
            'Gesucht wird Erfahrung in Marktrecherche und Produktentwicklung.',
        ))
        self.assertTrue(editorial.supports_competency(
            'Kostenkalkulation',
            ['Erstellte Kalkulation der Kosten für Baugruppen.'],
            'Verantwortung für Kostenkalkulation und Lieferanten.',
        ))
        self.assertFalse(editorial.supports_competency(
            'Strukturierte Analyse von Markt und Anforderungen im Team',
            ['Analysierte Markt und Anforderungen im Team.'],
            'Analyse von Markt und Anforderungen',
        ))

    def test_letter_flags_repeated_endings_and_normalizes_german_salutation_case(self):
        from hiring_scraper.documents import editorial

        self.assertEqual(
            editorial.normalize_de_salutation_opening(
                'Sehr geehrte Damen und Herren,',
                'Mit meiner Erfahrung im Ausstellungsbau unterstütze ich Ihr Team.',
            ),
            'mit meiner Erfahrung im Ausstellungsbau unterstütze ich Ihr Team.',
        )
        self.assertEqual(
            editorial.normalize_de_salutation_opening(
                'Sehr geehrte Damen und Herren,',
                'Ausstellungen für die Öffentlichkeit reizen mich besonders.',
            ),
            'Ausstellungen für die Öffentlichkeit reizen mich besonders.',
        )
        self.assertEqual(
            editorial.normalize_de_salutation_opening(
                'Guten Tag Morgan Alder,',
                'Sie suchen eine Planerin für modulare Werkstätten.',
            ),
            'Sie suchen eine Planerin für modulare Werkstätten.',
        )

        base = CvDocument.model_validate(self.inp.base_cv)
        reply = letter_reply()
        reply['paragraphs'][1]['text'] += ' This experience prepares me for your program team.'
        reply['paragraphs'][2]['text'] += ' This experience supports your launch schedule.'
        letter = pipeline._letter_draft(reply, self.inp, base)
        issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertTrue({'letter_repeated_ending'} <= {issue.code for issue in issues})

    def test_third_person_cv_pronouns_rejected_and_distinct_labelled_reordering_allowed(self):
        from hiring_scraper.documents import editorial

        self.assertTrue(editorial.has_third_person_applicant(
            'Präzisierte Anforderungen aus der Prüfung, die sie koordinierte.', 'de',
        ))
        self.assertFalse(editorial.has_third_person_applicant(
            'Koordinierte Konzeptprüfungen und präzisierte Anforderungen.', 'de',
        ))
        self.assertTrue(editorial.has_third_person_applicant(
            'Built prototypes that she tested with gallery visitors.', 'en',
        ))
        self.assertFalse(editorial.has_third_person_applicant(
            'Built prototypes and tested them with gallery visitors.', 'en',
        ))

        self.inp.base_cv['sections'][1]['entries'][0]['units'] = [
            {'id': 'u-w1-b1', 'lead_in': '', 'text': 'Participated in an annual gallery seminar.'},
            {'id': 'u-w1-b2', 'lead_in': 'Wayfinding:', 'text': 'Built tactile museum signage.'},
        ]
        base = CvDocument.model_validate(self.inp.base_cv)
        evidence = pipeline.build_evidence(base, self.inp.profile)
        reordered = cv_reply()
        reordered['entries']['work-1'] = {
            'order': ['u-w1-b2', 'u-w1-b1'],
            'bullets': {
                'u-w1-b1': {'relevance': 'low'},
                'u-w1-b2': {
                    'relevance': 'high',
                    'text': 'Built tactile museum signage for visitors.',
                    'source': 'cv:work-1:b2',
                },
            },
        }
        doc, _ = draft_cv(reordered, base, evidence, self.inp.job['description'])
        units = doc.sections[1].entries[0].units
        self.assertEqual([u.id for u in units], ['u-w1-b2', 'u-w1-b1'])
        self.assertEqual(units[0].origin, 'ai')
        self.assertEqual(units[0].lead_in, 'Wayfinding:')
        self.assertEqual(units[1].origin, 'source')
        self.assertEqual(units[1].text, 'Participated in an annual gallery seminar.')
        self.assertEqual(units[1].sources, ['cv:work-1:b1'])

    def test_cv_keep_action_stays_verbatim_and_review_cannot_patch_it(self):
        cv = cv_reply()
        cv['entries']['work-1']['bullets']['u-base-bullet'] = {'relevance': 'low'}
        result = self.run_with(
            cv=cv,
            review={
                'findings': [],
                'patches': [{
                    'document': 'cv',
                    'unit_id': 'u-base-bullet',
                    'kind': 'rephrase',
                    'text': 'Oversaw public workshops with librarians.',
                }],
            },
        )
        bullet = result.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(bullet['origin'], 'source')
        self.assertEqual(bullet['text'], 'Designed a workshop with librarians.')
        self.assertEqual(bullet['sources'], ['cv:work-1:b1'])
        self.assertEqual(result.telemetry['applied_patches'], [])

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_retries_once_when_all_high_relevance_bullets_kept_verbatim(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        _, cv_response, _ = pipeline._cv_contract(base)
        schema = pipeline._all_required(cv_response.model_json_schema())
        bullet_any_of = schema['$defs']['CvBullets1']['properties']['u-base-bullet']['anyOf']
        self.assertTrue(bullet_any_of[0]['$ref'].endswith('/CvRewrite1Bullet1'))
        self.assertTrue(bullet_any_of[1]['$ref'].endswith('/_KeepBullet'))

        cv_prompt = (pipeline.PROMPTS / 'cv.txt').read_text(encoding='utf-8')
        entries_block = cv_prompt.split('Entries (work experience only: one slot per base bullet, plus new bullets)', 1)[1]
        self.assertLess(entries_block.index('- Rewrite ('), entries_block.index('- Keep ('))

        all_kept_high = cv_reply()
        all_kept_high['entries']['work-1']['bullets']['u-base-bullet'] = {'relevance': 'high'}
        tailored = cv_reply()
        prompts = []
        replies = iter([all_kept_high, tailored, letter_reply()])
        self.inp = inputs(mode='fast')

        def generate(prompt, _schema):
            prompts.append(prompt)
            return next(replies)

        result = self.prepare(generate, self.hooks)
        self.assertEqual(result.telemetry['attempts']['cv'], 2)
        self.assertEqual(result.stages['cv']['state'], 'completed')
        self.assertEqual(result.telemetry['cv_bullets'], {'tailored': 1, 'kept': 0, 'added': 0, 'dropped': 0})
        self.assertIn('u-base-bullet', prompts[1])
        self.assertIn('No experience bullets were tailored', prompts[1])
        bullet = result.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(bullet['origin'], 'ai')
        self.assertEqual(bullet['text'], 'Designed a public workshop with librarians.')

    @patch.object(pipeline, 'SLEEP', lambda _: None)
    def test_cv_accepts_verbatim_bullets_after_single_nudge_or_without_high_relevance(self):
        all_kept_high = cv_reply()
        all_kept_high['entries']['work-1']['bullets']['u-base-bullet'] = {'relevance': 'high'}
        self.inp = inputs(mode='fast')
        replies = iter([all_kept_high, deepcopy(all_kept_high), letter_reply()])
        result = self.prepare(lambda _prompt, _schema: next(replies), self.hooks)
        self.assertEqual(result.telemetry['attempts']['cv'], 2)
        self.assertEqual(result.stages['cv']['state'], 'completed')
        self.assertEqual(result.telemetry['cv_bullets'], {'tailored': 0, 'kept': 1, 'added': 0, 'dropped': 0})
        self.assertEqual(result.cv['sections'][1]['entries'][0]['units'][0]['origin'], 'source')

        self.checkpoints.clear()
        self.published.clear()
        self.stages.clear()
        all_kept_medium = cv_reply()
        all_kept_medium['entries']['work-1']['bullets']['u-base-bullet'] = {'relevance': 'medium'}
        medium_replies = iter([all_kept_medium, letter_reply()])
        medium_result = self.prepare(lambda _prompt, _schema: next(medium_replies), self.hooks)
        self.assertEqual(medium_result.telemetry['attempts']['cv'], 1)
        self.assertEqual(medium_result.stages['cv']['state'], 'completed')
        self.assertEqual(medium_result.telemetry['cv_bullets'], {'tailored': 0, 'kept': 1, 'added': 0, 'dropped': 0})

    def test_letter_subjects_are_deterministic_for_de_and_en(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        for language, title, expected in [
            ('de', 'Ausstellungsplanerin (m/w/d)', 'Bewerbung als Ausstellungsplanerin'),
            ('de', 'Bewerbung als Ausstellungsplanerin', 'Bewerbung als Ausstellungsplanerin'),
            ('de', 'Produktmanagement', 'Bewerbung im Bereich Produktmanagement'),
            ('de', 'Marketing Specialist (m/w/d)', 'Bewerbung als Marketing Specialist'),
            ('en', 'Workshop Designer (m/w/n)', 'Application: Workshop Designer'),
            ('en', 'Application for Workshop Designer', 'Application: Workshop Designer'),
            ('en', 'Product Manager - Platform & Creative Products', 'Application: Product Manager, Platform & Creative Products'),
        ]:
            with self.subTest(language=language, title=title):
                self.inp.language = language
                self.inp.job['title'] = title
                letter = pipeline._letter_draft(letter_reply(), self.inp, base)
                self.assertEqual(letter.subject.text, expected)

        from hiring_scraper.documents.schema import Unit

        no_headline_base = deepcopy(self.inp.base_cv)
        no_headline_base['headline'] = {'id': 'u-headline', 'text': '', 'origin': 'source', 'sources': []}
        base_empty = CvDocument.model_validate(no_headline_base)
        cv_clean = base_empty.model_copy(deep=True)
        cv_clean.headline = Unit(
            id='u-headline', text='IT Business Analyst / Requirements Engineer', origin='source', sources=['job']
        )
        self.inp.language = 'de'
        self.inp.job['title'] = '(Junior) IT Business Analyst / Requirements Engineer (w/m/d) - Standort Ulm'
        letter_clean = pipeline._letter_draft(letter_reply(), self.inp, base_empty, cv_clean)
        self.assertEqual(letter_clean.subject.text, 'Bewerbung als IT Business Analyst / Requirements Engineer')

    def test_letter_motivation_sources_do_not_trigger_duplicate_employer_and_fit_cites_languages(self):
        self.inp.profile['language_levels'] = {'English': 'C1', 'German': 'native'}
        base = CvDocument.model_validate(self.inp.base_cv)
        evidence = pipeline.build_evidence(base, self.inp.profile)
        groups, response = pipeline._letter_contract(base, evidence)
        self.assertIn('profile:language_levels', evidence)
        reply = {
            'subject': {'text': 'Designer'},
            'contact_name': '',
            'motivation': {
                'text': letter_reply()['paragraphs'][0]['text'],
                'sources': ['cv:work-1:b1', 'job'],
            },
            'examples': {'work-1': {
                'anchor': 'cv:work-1:b1',
                'priority': 1,
                'duty': 'Plan hands-on exhibits',
                'text': letter_reply()['paragraphs'][1]['text'],
                'sources': ['cv:work-1:b1'],
            }},
            'fit': {
                'text': letter_reply()['paragraphs'][2]['text'],
                'sources': ['profile:language_levels', 'job'],
            },
            'closing': letter_reply()['closing'],
            'email_body': letter_reply()['email_body'],
        }
        letter = pipeline._letter_from_slots(reply, response, groups, evidence, self.inp, base, base)
        self.assertEqual(letter.paragraphs[0].sources, ['cv:work-1:b1', 'job'])
        self.assertEqual(letter.paragraphs[2].sources, ['profile:language_levels', 'job'])
        issues = pipeline._letter_prose_issues(letter, base, base, 'Wren Museum')
        self.assertNotIn('letter_duplicate_employer', {issue.code for issue in issues})

    def test_letter_rejects_dashes_and_semicolons_while_allowing_compound_hyphens(self):
        base = CvDocument.model_validate(self.inp.base_cv)
        for bad_text in (
            'My German is B2; I attend a C1 course.',
            'I solved the scheduling bottleneck — faster delivery followed.',
            'I improved onboarding – visitors stayed longer.',
            'I improved onboarding - visitors stayed longer.',
        ):
            with self.subTest(bad_text=bad_text):
                reply = letter_reply()
                reply['paragraphs'][2]['text'] = bad_text
                with self.assertRaises(pipeline._InvalidResponse) as ctx:
                    pipeline._letter_draft(reply, self.inp, base)
                self.assertIn('letter_forbidden_punctuation', ctx.exception.codes)

        self.inp.job['company_name'] = 'Wren-Harbor Museum'
        ok_reply = letter_reply()
        ok_reply['paragraphs'][0]['text'] = (
            'Wren-Harbor Museum builds hands-on exhibits for cross-functional teams. '
            + ok_reply['paragraphs'][0]['text']
        )
        letter = pipeline._letter_draft(ok_reply, self.inp, base)
        self.assertEqual(
            [issue for issue in pipeline._letter_prose_issues(letter, base, base, 'Wren-Harbor Museum')
             if issue.code == 'letter_forbidden_punctuation'],
            [],
        )

        self.inp.job['company_name'] = 'Wren Museum'
        result = self.run_with(review={
            'findings': [],
            'patches': [{
                'document': 'letter',
                'unit_id': 'u-letter-p3',
                'kind': 'rephrase',
                'text': 'My German is B2; I attend a C1-Kurs.',
            }],
        })
        self.assertEqual(result.telemetry['applied_patches'], [])

    def test_letter_preserves_visa_status_and_language_sections_in_prompt_and_contract(self):
        self.inp.mode = 'fast'
        self.inp.base_cv['sections'].extend([
            {'id': 's-visa', 'kind': 'text', 'title': 'Work Authorization', 'layout': 'paragraphs', 'units': [
                {'id': 'u-visa', 'text': 'Valid residence permit with unrestricted work authorization in Germany.'},
            ]},
            {'id': 's-languages', 'kind': 'list', 'title': 'Sprachen', 'layout': 'bullets', 'units': [
                {'id': 'u-lang-de', 'text': 'Deutsch: B2, aktuell im Deutschkurs auf Niveau C1'},
            ]},
        ])
        self.inp.profile.update({
            'language_levels': {'German': 'B2', 'English': 'C1'},
            'application_details': {
                'additional_information': 'Available full time in Heidelberg.',
                'preferences': {
                    'authorization_country': 'Germany',
                    'authorized_to_work': True,
                    'sponsorship_required': False,
                },
            },
        })
        prompts = []

        def generate(prompt, schema):
            prompts.append(prompt)
            if self.stages[-1] == 'cv':
                return cv_reply()
            self.assertNotIn('cv:s-languages:u1', schema['$defs']['LetterExamples']['properties'])
            fit_sources = schema['$defs']['LetterFit']['properties']['sources']['items']['enum']
            for expected_id in (
                'profile:language_levels',
                'profile:work_authorization',
                'profile:additional_information',
                'cv:s-visa:u1',
                'cv:s-languages:u1',
            ):
                self.assertIn(expected_id, fit_sources)
            reply = slot_letter_reply(schema, letter_reply())
            reply['fit'] = {
                'text': (
                    'I hold a valid residence permit with unrestricted work authorization in Germany and need no visa sponsorship. '
                    'My German is currently at B2 level and I attend a C1 course.'
                ),
                'sources': ['cv:s-visa:u1', 'cv:s-languages:u1', 'profile:work_authorization', 'profile:language_levels'],
            }
            return reply

        result = self.prepare(generate, self.hooks)
        letter_prompt = prompts[1]
        evidence_block = json.loads(letter_prompt.split('\n\nEVIDENCE\n', 1)[1].split('\n\nJOB\n', 1)[0])
        self.assertIn('profile:work_authorization', evidence_block)
        self.assertIn('profile:language_levels', evidence_block)
        self.assertIn('profile:additional_information', evidence_block)
        self.assertIn('cv:s-visa:u1', evidence_block)
        self.assertIn('cv:s-languages:u1', evidence_block)
        self.assertEqual(result.telemetry['attempts'], {'cv': 1, 'letter': 1})
        self.assertEqual([f for f in result.findings if f['document'] == 'letter' and f['severity'] == 'high'], [])

    def test_letter_prompts_cover_problem_context_visa_preservation_and_punctuation_rules(self):
        letter_prompt = pipeline._instructions('letter')
        review_prompt = pipeline._instructions('review')
        self.assertIn('concrete shared method', letter_prompt)
        self.assertIn('Never self-disqualify from missing evidence', letter_prompt)
        self.assertIn('never use en-dashes, em-dashes, semicolons, or standalone spaced hyphens', letter_prompt)
        self.assertIn('hands-on', letter_prompt)
        self.assertIn('verified work authorization', letter_prompt)
        self.assertIn('NEVER remove or alter verified work authorization', review_prompt)

    def test_cv_profile_sentences_are_separated_by_full_stops(self):
        reply = cv_reply()
        reply['profile']['first']['text'] = reply['profile']['first']['text'].rstrip('.')
        result = self.run_with(cv=reply)
        text = result.cv['sections'][0]['units'][0]['text']
        self.assertIn('varied visitor groups. Partnered with local librarians', text)
        self.assertIn('practical materials. Brings structured', text)
        self.assertNotIn('..', text)

    def test_review_patch_rejects_cv_profile_style_regressions(self):
        result = self.run_with(review={
            'findings': [],
            'patches': [{
                'document': 'cv',
                'unit_id': 'u-ai-profile-1',
                'kind': 'rephrase',
                'text': 'Combine visitor interviews with public workshop prototyping.',
            }],
        })
        self.assertEqual(result.telemetry['applied_patches'], [])
        self.assertEqual(
            result.cv['sections'][0]['units'][0]['text'],
            profile_paragraph(),
        )

    def test_prompts_dir_override_and_env_var(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory

        default_inp = inputs()
        default_digest = pipeline.input_digest(default_inp)
        with TemporaryDirectory() as tmp:
            alt = Path(tmp)
            (alt / 'common.txt').write_text('CUSTOM COMMON PROMPT', encoding='utf-8')
            for stage in ('cv', 'letter', 'review', 'revise', 'answers'):
                (alt / f'{stage}.txt').write_text(f'CUSTOM {stage.upper()} PROMPT', encoding='utf-8')

            explicit_inp = inputs()
            explicit_inp.prompts_dir = alt
            self.assertNotEqual(pipeline.input_digest(explicit_inp), default_digest)

            seen_prompts = []

            def generate(prompt, schema):
                seen_prompts.append(prompt)
                if len(seen_prompts) == 1:
                    return cv_reply()
                if len(seen_prompts) == 2:
                    return slot_letter_reply(schema, letter_reply())
                return {'findings': [], 'patches': []}

            hooks = pipeline.StageHooks(lambda _: None, lambda *_: None, lambda _: None, lambda: False)
            pipeline.prepare_documents(explicit_inp, generate, hooks)
            self.assertEqual(len(seen_prompts), 3)
            self.assertTrue(seen_prompts[0].startswith('CUSTOM COMMON PROMPT\n\nCUSTOM CV PROMPT'))
            self.assertTrue(seen_prompts[1].startswith('CUSTOM COMMON PROMPT\n\nCUSTOM LETTER PROMPT'))
            self.assertTrue(seen_prompts[2].startswith('CUSTOM COMMON PROMPT\n\nCUSTOM REVIEW PROMPT'))

            with patch.dict(os.environ, {'RADIUS_PROMPTS_DIR': str(alt)}):
                env_inp = inputs()
                self.assertEqual(pipeline.input_digest(env_inp), pipeline.input_digest(explicit_inp))
                self.assertEqual(
                    pipeline._instructions('cv'),
                    'CUSTOM COMMON PROMPT\n\nCUSTOM CV PROMPT',
                )
            self.assertEqual(pipeline.input_digest(inputs()), default_digest)
            self.assertNotIn('CUSTOM COMMON PROMPT', pipeline._instructions('cv'))

    def test_cv_generation_leaves_education_section_unchanged_while_tailoring_work_entries(self):
        self.inp.base_cv['sections'].append({
            'id': 's-education', 'kind': 'education', 'title': 'Education', 'entries': [{
                'id': 'study-1', 'kind': 'study',
                'locked': {'company': 'Alder Institute', 'title': 'B.Sc. Design', 'start': '2018', 'end': '2020'},
                'intro': [{'id': 'u-study-intro', 'text': 'Focus on museum accessibility.'}],
                'units': [
                    {'id': 'u-study-p1', 'lead_in': 'Wayfinding:', 'text': 'Mapped gallery signage with visitors.'},
                    {'id': 'u-study-p2', 'lead_in': 'Lighting:', 'text': 'Tested display lamps with curators.'},
                ],
            }],
        })
        base = CvDocument.model_validate(self.inp.base_cv)
        entries_prompt, response, slot_map = pipeline._cv_contract(base)
        self.assertEqual([item['entry_id'] for item in entries_prompt], ['work-1'])
        self.assertEqual(list(slot_map), ['work-1'])
        with_study = cv_reply()
        with_study['entries']['study-1'] = {
            'order': ['u-study-p2', 'u-study-p1'],
            'bullets': {
                'u-study-p1': {'relevance': 'high', 'text': 'Changed.', 'source': 'cv:study-1:b1'},
                'u-study-p2': {'relevance': 'low'},
            },
        }
        with self.assertRaises(ValidationError):
            response.model_validate(with_study)

        prompts = []
        replies = iter([
            cv_reply(),
            letter_reply(),
            {
                'findings': [],
                'patches': [
                    {'document': 'cv', 'unit_id': 'u-study-p1', 'kind': 'rephrase', 'text': 'Rewritten uni bullet.'},
                    {'document': 'cv', 'unit_id': 'u-study-intro', 'kind': 'shorten', 'text': 'Museum focus.'},
                    {'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase',
                     'text': 'Planned a public workshop with librarians.'},
                ],
            },
        ])

        def generate(prompt, schema):
            prompts.append(prompt)
            reply = next(replies)
            return slot_letter_reply(schema, reply) if len(prompts) == 2 else reply

        result = self.prepare(generate, self.hooks)
        self.assertIn('EDUCATION\n', prompts[0])
        self.assertIn('"entry_id":"study-1"', prompts[0].split('EDUCATION\n', 1)[1])
        self.assertNotIn('"entry_id":"study-1"', prompts[0].split('ENTRIES\n', 1)[1].split('\n\nSKILLS\n', 1)[0])

        work_bullet = result.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(work_bullet['origin'], 'ai')
        self.assertEqual(work_bullet['text'], 'Planned a public workshop with librarians.')

        edu_entry = result.cv['sections'][-1]['entries'][0]
        self.assertEqual(edu_entry['intro'], [
            {'id': 'u-study-intro', 'text': 'Focus on museum accessibility.', 'lead_in': '',
             'origin': 'source', 'sources': [], 'role': '', 'hidden': False,
             'original_text': None, 'ai_edited': False, 'reviewed_text': None},
        ])
        self.assertEqual([u['id'] for u in edu_entry['units']], ['u-study-p1', 'u-study-p2'])
        self.assertEqual([u['text'] for u in edu_entry['units']], [
            'Mapped gallery signage with visitors.',
            'Tested display lamps with curators.',
        ])
        self.assertEqual([u['lead_in'] for u in edu_entry['units']], ['Wayfinding:', 'Lighting:'])
        self.assertTrue(all(u['origin'] == 'source' and not u['hidden'] for u in edu_entry['units']))
        self.assertEqual(result.telemetry['applied_patches'], [
            {'document': 'cv', 'unit_id': 'u-base-bullet', 'kind': 'rephrase'},
        ])
        self.assertFalse(any(f['unit_id'] in {'u-study-p1', 'u-study-intro'} for f in result.findings))

        repair_bodies = {'cv': deepcopy(result.cv), 'letter': deepcopy(result.letter)}
        repair_bodies['cv']['sections'][-1]['entries'][0]['units'][0]['origin'] = 'ai'
        repaired = pipeline.repair_layout(
            self.inp, repair_bodies, {'cv': {'pages': 3}}, 1,
            lambda _prompt, _schema: {
                'findings': [],
                'patches': [{'document': 'cv', 'unit_id': 'u-study-p1', 'kind': 'shorten', 'text': 'Mapped signage.'}],
            },
            lambda _kind, _doc: RenderResult(pages=2, telemetry={}, checks=[]),
        )
        self.assertEqual(repaired, {})

    def test_cv_generation_keeps_study_entry_unchanged_inside_combined_experience_section(self):
        self.inp.mode = 'fast'
        self.inp.base_cv['sections'][1]['title'] = 'Experience and education'
        self.inp.base_cv['sections'][1]['entries'].append({
            'id': 'study-1', 'kind': 'study',
            'locked': {'company': 'University of Karlsruhe', 'title': 'BSc Computer Science',
                       'start': '2014-10', 'end': '2018-07'},
            'units': [{'id': 'u-study-coursework', 'text': 'Coursework included databases and statistics.'}],
        })
        base = CvDocument.model_validate(self.inp.base_cv)
        entries_prompt, _, slot_map = pipeline._cv_contract(base)
        self.assertEqual([item['entry_id'] for item in entries_prompt], ['work-1'])
        self.assertEqual(list(slot_map), ['work-1'])
        result = self.run_with(cv=cv_reply())
        work_entry, study_entry = result.cv['sections'][1]['entries']
        self.assertEqual(work_entry['units'][0]['origin'], 'ai')
        self.assertEqual(study_entry['units'][0]['origin'], 'source')
        self.assertEqual(study_entry['units'][0]['text'], 'Coursework included databases and statistics.')

    def test_cv_generation_with_only_education_entries_succeeds(self):
        self.inp.mode = 'fast'
        self.inp.base_cv['sections'] = [
            self.inp.base_cv['sections'][0],
            {
                'id': 's-education', 'kind': 'education', 'title': 'Education', 'entries': [{
                    'id': 'study-1', 'kind': 'study',
                    'locked': {'company': 'Alder Institute', 'title': 'B.Sc. Design', 'start': '2018', 'end': '2020'},
                    'units': [{'id': 'u-study-p1', 'text': 'Mapped gallery signage with visitors.'}],
                }],
            },
            self.inp.base_cv['sections'][2],
        ]
        base = CvDocument.model_validate(self.inp.base_cv)
        entries_prompt, _, slot_map = pipeline._cv_contract(base)
        self.assertEqual(entries_prompt, [])
        self.assertEqual(slot_map, {})
        reply = cv_reply()
        reply['entries'] = {}
        reply['profile'] = {
            'first': {'text': 'Exhibition designer focused on participatory visitor guides.', 'sources': ['cv:headline']},
            'second': {'text': 'Mapped gallery signage with visitors during university design studies.',
                       'sources': ['cv:study-1:b1']},
            'third': {'text': 'Brings structured facilitation skills for community museum programmes.',
                      'sources': ['cv:s-skills:u1']},
            'fourth': None,
        }
        study_letter = letter_reply()
        study_letter['paragraphs'][1] = {
            'role': 'education', 'sources': ['cv:study-1:b1'],
            'text': (
                'During my design studies at Alder Institute I mapped gallery signage with visitors. '
                'That study project is the reason I am interested in how exhibit teams set visitors up '
                'to participate with clear visual prompts and approachable table layouts. '
                'A small decision about signage can make it easier for people to explore '
                'at their own pace without waiting for repeated explanations from nearby facilitators.'
            ),
        }
        study_letter['email_body'] = {
            'paragraphs': [
                'For the Designer role, I bring hands-on gallery signage experience from Alder Institute.',
                'I have attached my CV and cover letter for your review and would be glad to hear from you.',
            ],
            'sources': ['cv:study-1:b1', 'job'],
        }
        result = self.run_with(cv=reply, letter=study_letter)
        self.assertEqual(result.stages['cv']['state'], 'completed')
        study_unit = result.cv['sections'][1]['entries'][0]['units'][0]
        self.assertEqual(study_unit['origin'], 'source')
        self.assertEqual(study_unit['text'], 'Mapped gallery signage with visitors.')


class CvFormatTests(unittest.TestCase):
    def test_pillar_headline_keeps_separator_and_part_count(self):
        from hiring_scraper.documents.schema import Unit
        base = CvDocument.model_validate(inputs().base_cv)
        base.headline = Unit(id=base.headline.id, text='Product Development | User Research & Requirements | Project Coordination')
        shape = pipeline.cv_format(base)
        self.assertEqual((shape['headline']['separator'], shape['headline']['segments']), (' | ', 3))
        self.assertGreaterEqual(shape['headline']['max_chars'], len(base.headline.text))
        _, response, slot_map = pipeline._cv_contract(base)
        reply = cv_reply()
        reply['headline'] = {'segments': ['Product Discovery', 'User Research', 'Workshop Coordination'],
                             'sources': ['cv:headline']}
        doc, _ = pipeline._cv_from_slots(reply, response, slot_map, base)
        self.assertEqual(doc.headline.text, 'Product Discovery | User Research | Workshop Coordination')
        reply['headline']['segments'] = ['Only', 'Two']
        with self.assertRaises(ValidationError):
            pipeline._cv_from_slots(reply, response, slot_map, base)

    def test_profile_sentences_stay_in_the_base_paragraph_layout(self):
        from hiring_scraper.documents.schema import Unit
        base = CvDocument.model_validate(inputs().base_cv)
        base.sections[0].units = [Unit(id='u-profile', text='Designer of workshops. Works with libraries. Builds exhibits.')]
        self.assertEqual(
            pipeline.cv_format(base)['profile'],
            {'paragraphs': 1, 'sentences': 3, 'words': {'min': 51, 'max': 75}},
        )
        base_short = CvDocument.model_validate(inputs().base_cv)
        base_short.sections[0].units = [Unit(id='u-profile', text='Workshop designer with library experience.')]
        self.assertEqual(
            pipeline.cv_format(base_short)['profile'],
            {'paragraphs': 1, 'sentences': 3, 'words': {'min': 51, 'max': 75}},
        )
        base_four = CvDocument.model_validate(inputs().base_cv)
        base_four.sections[0].units = [Unit(id='u-profile', text='One. Two. Three. Four.')]
        self.assertEqual(
            pipeline.cv_format(base_four)['profile'],
            {'paragraphs': 1, 'sentences': 4, 'words': {'min': 68, 'max': 100}},
        )
        _, response, slot_map = pipeline._cv_contract(base)
        schema = pipeline._all_required(response.model_json_schema())
        first_branch = schema['$defs']['CvProfileSentence1']
        self.assertEqual(list(first_branch['properties'].keys()), ['sources', 'text'])
        self.assertIn('cv:work-1:b1', first_branch['properties']['sources']['items']['enum'])

        evidence = pipeline.build_evidence(
            base,
            {
                'experience_years': 5,
                'application_personalization': {'career_evidence': 'Ran seasonal craft sessions with regional libraries.'},
            },
        )
        _, rich_response, _ = pipeline._cv_contract(base, evidence)
        rich_schema = pipeline._all_required(rich_response.model_json_schema())
        branch_enums = rich_schema['$defs']['CvProfileSentence1']['properties']['sources']['items']['enum']
        self.assertIn('profile:experience_years', branch_enums)
        self.assertTrue(any(src.startswith('evidence:') for src in branch_enums))

        reply = cv_reply()
        doc, _ = pipeline._cv_from_slots(reply, response, slot_map, base)
        profile = [unit for unit in doc.sections[0].units if not unit.hidden]
        base_profile = [unit for unit in base.sections[0].units if not unit.hidden]
        self.assertEqual(len(profile), len(base_profile))
        self.assertEqual(len(pipeline.editorial.sentences(profile[0].text)), 3)

    def test_profile_thin_finding_review_word_floor_and_locked_title_qualifier(self):
        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        base.sections[1].entries[0].locked.title = 'Software Engineer'
        evidence = pipeline.build_evidence(base, {'experience_years': 5})
        _, response, slot_map = pipeline._cv_contract(base, evidence)

        thin_reply = cv_reply()
        thin_reply['profile'] = {
            'first': {'sources': ['cv:headline'], 'text': 'Workshop designer with facilitation skills.'},
            'second': None,
            'third': None,
            'fourth': None,
        }
        thin_doc, _ = pipeline._cv_from_slots(thin_reply, response, slot_map, base)
        self.assertIn('cv_profile_thin', [issue.code for issue in pipeline._cv_prose_issues(thin_doc)])

        full_reply = cv_reply()
        full_reply['profile']['first'] = {
            'sources': ['cv:work-1:b1'],
            'text': 'Software engineer focused on public participation, hands-on craft tables, and welcoming community gallery experiences for varied visitor groups.',
        }
        full_doc, _ = pipeline._cv_from_slots(full_reply, response, slot_map, base)
        self.assertNotIn('cv_profile_thin', [issue.code for issue in pipeline._cv_prose_issues(full_doc)])
        self.assertEqual(pipeline._qualifier_findings(full_doc, evidence), [])

        letter = pipeline._letter_draft(letter_reply(), inp, base)
        docs = {'cv': full_doc, 'letter': letter}
        target_unit = full_doc.sections[0].units[0]
        too_short = pipeline.apply_patch(
            full_doc,
            target_unit.id,
            'Software engineer in workshops. Planned public tables. Guides newcomers.',
            'ai',
        )
        self.assertFalse(
            pipeline._valid_review_edit(
                too_short, docs, target_unit, base, evidence,
                inp.job['description'], inp.job['company_name'],
            )
        )
        self.assertTrue(
            pipeline.editorial.has_third_person_applicant(
                'Im Kundenbetrieb dokumentierte sie Kernprozesse und senkte Rückfragen um 30 Prozent.', 'de',
            )
        )
        self.assertTrue(
            pipeline.editorial.has_third_person_applicant(
                'Geschäfts- und Nutzeranforderungen übersetzte sie gemeinsam mit Produkt-Teams in Spezifikationen.', 'de',
            )
        )
        self.assertFalse(
            pipeline.editorial.has_third_person_applicant(
                'Dokumentierte Kernprozesse im Kundenbetrieb und senkte offene Rückfragen um 30 Prozent.', 'de',
            )
        )
        self.assertFalse(
            pipeline.editorial.has_third_person_applicant(
                'Erhob Geschäfts- und Nutzeranforderungen und übersetzte sie mit Figma in Spezifikationen.', 'de',
            )
        )

    def test_missing_or_hidden_base_headline_skips_headline_generation(self):
        from hiring_scraper.documents.schema import Unit

        for headline in (
            Unit(id='u-headline', text=''),
            Unit(id='u-headline', text='Workshop designer', hidden=True),
        ):
            base = CvDocument.model_validate(inputs().base_cv)
            base.headline = headline
            self.assertIsNone(pipeline.cv_format(base)['headline'])
            _, response, slot_map = pipeline._cv_contract(base)
            self.assertNotIn('headline', response.model_json_schema()['properties'])
            reply = cv_reply()
            reply.pop('headline')
            reply['profile']['first'] = {
                'text': 'Designed a public workshop for the city library.',
                'sources': ['cv:work-1:b1'],
            }
            doc, _ = pipeline._cv_from_slots(reply, response, slot_map, base)
            self.assertEqual(doc.headline.text, headline.text)
            self.assertEqual(doc.headline.origin, 'source')
            self.assertEqual(doc.headline.hidden, headline.hidden)
            if not headline.text:
                self.assertNotIn('u-headline', [u['id'] for u in pipeline._units(doc)])
                self.assertIn('u-headline', [u['id'] for u in pipeline._units(doc, include_empty_headline=True)])

    def test_prepare_documents_without_base_headline_uses_cleaned_target_job_title(self):
        inp = inputs(mode='full')
        inp.base_cv['headline']['text'] = ''
        inp.job['title'] = 'Digital Product Owner (m/w/d)'
        no_headline_cv = cv_reply()
        no_headline_cv.pop('headline')
        no_headline_cv['profile']['first'] = {
            'text': 'Designed a public workshop for the city library.',
            'sources': ['cv:work-1:b1'],
        }
        seen_schemas = []
        seen_prompts = []

        def fake_generate(prompt, schema):
            seen_prompts.append(prompt)
            seen_schemas.append(schema)
            if len(seen_schemas) == 1:
                return no_headline_cv
            if len(seen_schemas) == 2:
                return slot_letter_reply(schema, letter_reply())
            return {'findings': [], 'patches': []}

        hooks = pipeline.StageHooks(lambda _: None, lambda *_: None, lambda _: None, lambda: False)
        result = pipeline.prepare_documents(inp, fake_generate, hooks)
        self.assertNotIn('headline', seen_schemas[0]['properties'])
        self.assertEqual(result.cv['headline']['text'], 'Digital Product Owner')
        self.assertEqual(result.cv['headline']['origin'], 'source')
        self.assertEqual(result.cv['headline']['sources'], ['job'])

        self.assertEqual(pipeline._target_job_headline('Projektleiter (w/m/d) für Produktentwicklung'),
                         'Projektleiter für Produktentwicklung')
        self.assertEqual(pipeline._target_job_headline('Product Lead (all genders)'), 'Product Lead')
        self.assertEqual(pipeline._target_job_headline('Vehicle Test Engineer (f/m/d)'), 'Vehicle Test Engineer')


class TailoringContractTests(unittest.TestCase):
    def setUp(self):
        self.base = CvDocument.model_validate(inputs().base_cv)
        profile = {'skills': ['Exhibit planning'],
                   'skill_evidence': {'Exhibit planning': {'context': 'professional',
                                                           'note': 'Planned exhibits at Sedge Workshop.'}}}
        self.evidence = pipeline.build_evidence(self.base, profile)
        _, self.response, self.slot_map = pipeline._cv_contract(self.base, self.evidence)

    def reply(self, **bullet):
        reply = cv_reply()
        reply['entries']['work-1']['bullets']['u-base-bullet'].update(bullet)
        return reply

    def test_summary_can_cite_fixed_projects_and_credentials_without_changing_them(self):
        data = self.base.model_dump()
        data['sections'].extend([
            {'id': 's-projects', 'kind': 'list', 'title': 'Study projects', 'units': [
                {'id': 'u-project-one', 'text': 'Built CAD models in SolidWorks as a design student.'},
                {'id': 'u-project-two', 'text': 'Taught Fusion 360 to 15 students.'},
                {'id': 'u-hidden-project', 'text': 'Used CATIA.', 'hidden': True},
            ]},
            {'id': 's-credentials', 'kind': 'list', 'title': 'Certifications', 'units': [
                {'id': 'u-cswa', 'text': 'Certified SOLIDWORKS Associate (CSWA)'},
            ]},
        ])
        base = CvDocument.model_validate(data)
        evidence = pipeline.build_evidence(base)
        _, response, slots = pipeline._cv_contract(base, evidence)
        reply = cv_reply()
        reply['profile']['first'] = {
            'text': 'Certified SOLIDWORKS Associate (CSWA).', 'sources': ['cv:s-credentials:u1'],
        }
        reply['profile']['second'] = {
            'text': 'Built CAD models in SolidWorks as a design student.', 'sources': ['cv:s-projects:u1'],
        }
        try:
            doc, _ = pipeline._cv_from_slots(reply, response, slots, base)
        except ValidationError:
            self.fail('Summary slots must accept citations of visible fixed projects and credentials.')
        self.assertIn('cv:s-credentials:u1', doc.sections[0].units[0].sources)
        self.assertEqual(doc.sections[-2:], base.sections[-2:])
        self.assertFalse(any(f.severity == 'high' for f in pipeline.check_document(
            doc, evidence, language='en', profile={}, base_cv=base,
        )))
        for extra in ('cv:s-projects:u2', 'cv:work-1:b1', 'cv:s-projects:u3', 'job'):
            with self.subTest(extra=extra):
                candidate = deepcopy(reply)
                candidate['profile']['second']['sources'].append(extra)
                with self.assertRaises(ValidationError):
                    response.model_validate(candidate)
        reply['entries']['work-1']['bullets']['u-base-bullet']['support'] = ['cv:s-projects:u1']
        with self.assertRaises(ValidationError):
            response.model_validate(reply)

    def test_cv_prompt_identifies_the_section_of_fixed_summary_evidence(self):
        inp = inputs()
        inp.base_cv['sections'].append({
            'id': 's-projects', 'kind': 'list', 'title': 'Study projects', 'units': [
                {'id': 'u-project', 'text': 'Taught CAD in a study project.'},
            ],
        })
        prompts = []
        replies = iter((cv_reply(), letter_reply(), {'findings': [], 'patches': []}))

        def generate(prompt, schema):
            prompts.append(prompt)
            reply = next(replies)
            return slot_letter_reply(schema, reply) if 'paragraphs' in reply else reply

        pipeline.prepare_documents(inp, generate, pipeline.StageHooks(lambda _: None, lambda *_: None,
                                                                     lambda _: None, lambda: False))
        self.assertIn('SUMMARY EVIDENCE\n', prompts[0])
        context = json.loads(prompts[0].split('SUMMARY EVIDENCE\n', 1)[1].split('\n\n', 1)[0])
        self.assertIn({'section_id': 's-projects', 'section_title': 'Study projects', 'kind': 'list',
                       'source': 'cv:s-projects:u1', 'text': 'Taught CAD in a study project.'}, context)

    def test_review_prompt_supplies_targets_and_cv_structure_for_ats_auditing(self):
        inp = replace(inputs(), targets={
            'duties': [{'line': 1, 'text': 'Plan hands-on exhibits'}],
            'requirements': [{'text': 'Museum pedagogy', 'need': 'must', 'kind': 'skill'}],
        })
        inp.base_cv['header']['contacts'] = [
            {'kind': 'email', 'text': 'robin@example.test'},
            {'kind': 'location', 'text': 'Leipzig, Germany'},
        ]
        inp.base_cv['sections'][1]['title'] = 'My Journey'
        prompts = []
        replies = iter((cv_reply(), letter_reply(), {'findings': [], 'patches': []}))

        def generate(prompt, schema):
            prompts.append(prompt)
            reply = next(replies)
            return slot_letter_reply(schema, reply) if 'paragraphs' in reply else reply

        pipeline.prepare_documents(inp, generate, pipeline.StageHooks(lambda _: None, lambda *_: None,
                                                                     lambda _: None, lambda: False))
        review_prompt = prompts[2]
        self.assertIn('\n\nTARGETS\n', review_prompt)
        targets = json.loads(review_prompt.split('\n\nTARGETS\n', 1)[1].split('\n\n', 1)[0])
        self.assertEqual(targets, {
            'source': 'matcher',
            'duties': ['Plan hands-on exhibits'],
            'requirements': [{'text': 'Museum pedagogy', 'need': 'must', 'kind': 'skill'}],
        })
        self.assertIn('\n\nCV STRUCTURE\n', review_prompt)
        structure_raw = review_prompt.split('\n\nCV STRUCTURE\n', 1)[1].split('\n\n', 1)[0]
        self.assertNotIn('robin@example.test', structure_raw)
        structure = json.loads(structure_raw)
        self.assertEqual(structure['contacts'], ['email', 'location'])
        exp = next(section for section in structure['sections'] if section['id'] == 's-work')
        self.assertEqual(exp['title'], 'My Journey')
        self.assertEqual(exp['entries'][0]['start'], '2020')
        self.assertEqual(exp['entries'][0]['end'], '2022')
        self.assertFalse(exp['entries'][0]['current'])
        documents = json.loads(review_prompt.split('\n\nDOCUMENTS\n', 1)[1].split('\n\n', 1)[0])
        bullet = next(unit for unit in documents['cv'] if unit['id'] == 'u-base-bullet')
        self.assertEqual(bullet['context']['section_title'], 'My Journey')

    def test_context_gaps_do_not_claim_the_posting_requires_a_tool(self):
        reply = cv_reply()
        reply['gaps'] = [{'term': 'CATIA', 'need': 'context'}]
        try:
            _, findings = pipeline._cv_from_slots(reply, self.response, self.slot_map, self.base)
        except ValidationError:
            self.fail('Role-context gaps must be distinguishable from explicit requirements.')
        self.assertEqual(len(findings), 1)
        self.assertIn('role or company context', findings[0].message)
        self.assertNotIn('nice-to-have', findings[0].message)
        self.assertNotIn('must-have', findings[0].message)

    def test_keywords_are_checked_across_summary_and_fixed_sections(self):
        reply = cv_reply()
        doc, _ = pipeline._cv_from_slots(reply, self.response, self.slot_map, self.base)
        reply['keywords'] = ['public participation', 'Facilitation', 'Power BI']
        self.assertEqual(pipeline.keyword_coverage(reply, doc), {
            'used': ['public participation', 'Facilitation'], 'claimed_missing': ['Power BI'],
        })
        self.response.model_validate(reply)

    def test_keyword_matches_respect_token_boundaries_and_ignore_hidden_units(self):
        doc = self.base.model_copy(deep=True)
        doc.sections[-1].units[0].text = 'JavaScript, C++, SAP, Power BI'
        doc.sections[1].entries[0].units[0].hidden = True
        self.assertEqual(pipeline.keyword_coverage(
            {'keywords': ['Java', 'C', 'C++', 'SAP', 'sap', 'librarians', 'Power BI']}, doc),
            {'used': ['C++', 'SAP', 'Power BI'], 'claimed_missing': ['Java', 'C', 'librarians']})

    def test_rewrite_cites_its_base_bullet_first_then_support(self):
        reply = self.reply(text='Planned hands-on exhibits and designed a workshop with librarians.',
                           support=['skill:exhibit-planning'], keywords=['hands-on exhibits'])
        doc, _ = pipeline._cv_from_slots(reply, self.response, self.slot_map, self.base)
        unit = doc.sections[1].entries[0].units[0]
        self.assertEqual(unit.sources, ['cv:work-1:b1', 'skill:exhibit-planning'])
        self.assertEqual(unit.origin, 'ai')
        coverage = pipeline.keyword_coverage({**reply, 'entries': {'work-1': {'bullets': {
            'u-base-bullet': {'keywords': ['hands-on exhibits', 'museum pedagogy']}}}}}, doc)
        self.assertEqual(coverage, {'used': ['hands-on exhibits'], 'claimed_missing': ['museum pedagogy']})

    def test_unchanged_rewrite_stays_a_kept_source_bullet(self):
        reply = self.reply(text='Designed a workshop with librarians.', support=['skill:exhibit-planning'])
        doc, _ = pipeline._cv_from_slots(reply, self.response, self.slot_map, self.base)
        unit = doc.sections[1].entries[0].units[0]
        self.assertEqual((unit.origin, unit.sources), ('source', ['cv:work-1:b1']))

    def test_relevant_bullet_can_be_kept_verbatim(self):
        reply = cv_reply()
        reply['entries']['work-1']['bullets']['u-base-bullet'] = {'relevance': 'high'}
        doc, _ = pipeline._cv_from_slots(reply, self.response, self.slot_map, self.base)
        unit = doc.sections[1].entries[0].units[0]
        self.assertEqual((unit.origin, unit.text), ('source', 'Designed a workshop with librarians.'))

    def test_gaps_become_notes_unless_the_cv_already_shows_them(self):
        reply = cv_reply()
        reply['gaps'] = [{'term': 'Museum pedagogy', 'need': 'must'}, {'term': 'librarians', 'need': 'nice'},
                         {'term': 'museum pedagogy', 'need': 'must'}]
        _, findings = pipeline._cv_from_slots(reply, self.response, self.slot_map, self.base)
        self.assertEqual([(f.code, f.unit_id, f.severity) for f in findings], [('review_coverage', None, 'info')])
        self.assertIn('“Museum pedagogy” as a must-have', findings[0].message)

    def test_schema_asks_for_every_property(self):
        schema = pipeline._all_required(self.response.model_json_schema())
        rewrite = next(value for name, value in schema['$defs'].items() if name.startswith('CvRewrite'))
        self.assertEqual(set(rewrite['required']), set(rewrite['properties']))
        self.assertIn('support', rewrite['required'])
        self.assertIn('gaps', schema['required'])

    def test_targets_come_from_the_matcher_or_fall_back_to_the_posting(self):
        self.assertEqual(pipeline.posting_targets(inputs())['source'].split(':')[0], 'none')
        inp = replace(inputs(), targets={'duties': [{'line': 1, 'text': ' Plan  exhibits '}],
                                         'requirements': [{'text': 'Museum pedagogy', 'need': 'nice', 'kind': 'skill'}]})
        self.assertEqual(pipeline.posting_targets(inp), {
            'source': 'matcher', 'duties': ['Plan exhibits'],
            'requirements': [{'text': 'Museum pedagogy', 'need': 'nice', 'kind': 'skill'}]})


class QuoteTests(unittest.TestCase):
    def test_quotes_the_original_wording_of_a_matched_phrase(self):
        text = 'Koordinierte rund 1.200 Lieferungen pro Monat mit Disponenten.'
        self.assertEqual(pipeline._quoted(text, ('1', '200', 'lieferungen', 'pro')), '1.200 Lieferungen pro')


class ApplicationEmailPromptAndValidationTests(unittest.TestCase):
    def test_letter_prompt_guides_short_friendly_job_focused_email_without_phone(self):
        prompt = pipeline._instructions('letter')
        self.assertIn('`email_body`', prompt)
        self.assertIn('im Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen', prompt)
        self.assertIn('Do not explain why', prompt)
        self.assertIn('`contact_name`', prompt)
        self.assertIn('attached CV and cover letter', prompt)
        self.assertIn('NO previous jobs or CV bullets in `email_body`', prompt)
        self.assertIn('separate sentence', prompt)
        self.assertIn('phone', prompt)
        self.assertNotIn('NO bureaucratic hurdle or risk', prompt)

    def test_letter_softens_uppercase_company_styling_but_keeps_short_acronyms(self):
        inp = inputs()
        raw = deepcopy(inp.base_cv)
        text = json.dumps(raw).replace('Sedge Workshop', 'SEDGE WORKSHOP')
        inp = replace(inp, base_cv=json.loads(text), job={**inp.job, 'company_name': 'WREN MUSEUM'})
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, response = pipeline._letter_contract(base, evidence)
        output = json.loads(json.dumps(slot_letter_reply(response.model_json_schema(), letter_reply()))
                            .replace('Sedge Workshop', 'SEDGE WORKSHOP')
                            .replace('Wren Museum', 'WREN MUSEUM'))
        letter = pipeline._letter_from_slots(output, response, groups, evidence, inp, base, base)
        prose = ' '.join([*(p.text for p in letter.paragraphs), letter.email_body])
        self.assertIn('At Sedge Workshop I worked', prose)
        self.assertIn('Wren Museum', letter.email_body)
        self.assertNotIn('SEDGE', prose)
        self.assertNotIn('WREN', prose)

        styled = pipeline._styled_caps_words(['BASF SE', 'DATEV eG', 'HONEYWELL', 'Block X Block', 'DIGITAL CONNECT GMBH'])
        self.assertEqual(styled, {'HONEYWELL': 'Honeywell', 'DIGITAL': 'Digital', 'CONNECT': 'Connect'})
        self.assertEqual(
            pipeline._soften_caps('Bei HONEYWELL und BASF, nicht HONEYWELLS.', styled),
            'Bei Honeywell und BASF, nicht HONEYWELLS.',
        )
        self.assertEqual(pipeline._soften_caps('Unchanged text.', {}), 'Unchanged text.')

    def test_letter_prompt_asks_for_a_connected_german_letter(self):
        letter_prompt = (pipeline.PROMPTS / 'letter.txt').read_text(encoding='utf-8')
        review_prompt = (pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8')
        self.assertIn('Apply a swap test', letter_prompt)
        self.assertIn('Choose the evidence BEFORE the opening', letter_prompt)
        self.assertIn('Use at most one academic example', letter_prompt)
        self.assertIn('concrete use case', letter_prompt)
        self.assertIn('Do not tell how the applicant found the job', letter_prompt)
        self.assertIn('rhetorical questions', review_prompt)
        self.assertIn('multiple academic examples', review_prompt)
        self.assertIn('Stay fair to former colleagues', letter_prompt)
        self.assertIn('explain legal pathways', letter_prompt)
        self.assertIn('legal-pathway explanations', review_prompt)
        self.assertIn('blaming colleagues', review_prompt)
        self.assertIn('most ONE example paragraph may end with a forward-looking sentence', letter_prompt)
        self.assertIn('replace English business jargon with natural German', letter_prompt)
        self.assertIn('ALL CAPS', letter_prompt)
        self.assertIn('ALL-CAPS company names', review_prompt)

    def test_motivation_suggestions_need_applicant_evidence_and_skip_the_saved_note(self):
        inp = replace(inputs(), profile={'job_motivation': 'Saved earlier.',
                                         'application_personalization': {'personal_story': 'I grew up near a museum.'}},
                      job={**inputs().job, 'company_research': 'The museum runs a weekly craft lab.'})
        prompts = []

        def generate(prompt, schema):
            prompts.append((prompt, schema))
            return {'ideas': [
                {'text': '  I grew up near a museum and   now design workshops. ', 'sources': ['profile:personal_story', 'job']},
                {'text': 'The museum runs a weekly craft lab.', 'sources': ['job']},
                {'text': 'x' * (pipeline.MAX_MOTIVATION_CHARS + 1), 'sources': ['cv:work-1:b1']},
                {'text': 'Librarian workshops match your craft lab.', 'sources': ['cv:work-1:b1', 'cv:work-1:b1', 'job']},
                {'text': 'Fourth reason.', 'sources': ['cv:work-1:b1']},
                {'text': 'Fifth reason.', 'sources': ['cv:work-1:b1']},
            ]}

        ideas = pipeline.suggest_motivations(inp, generate)
        self.assertEqual(ideas, [
            {'text': 'I grew up near a museum and now design workshops.', 'sources': ['profile:personal_story', 'job']},
            {'text': 'Librarian workshops match your craft lab.', 'sources': ['cv:work-1:b1', 'job']},
            {'text': 'Fourth reason.', 'sources': ['cv:work-1:b1']},
        ])
        prompt, schema = prompts[0]
        self.assertIn('suggest up to three short, different reasons', prompt)
        self.assertIn('weekly craft lab', prompt)
        self.assertNotIn('Saved earlier.', prompt)
        self.assertNotIn('profile:job_motivation', json.dumps(schema))

        with self.assertRaises(pipeline.GenerationError) as invalid:
            pipeline.suggest_motivations(inp, lambda *_: {'ideas': [{'text': 'Made up.', 'sources': ['profile:invented']}]})
        self.assertEqual(invalid.exception.code, 'invalid_response')

    def test_letter_subject_uses_the_applicants_form_only_for_a_pure_suffix_variant(self):
        variant = pipeline._is_gendered_title_variant
        self.assertTrue(variant('Bewerbung als IT-Projektmanager Infrastruktur und Systeme',
                                'Bewerbung als IT-Projektmanagerin Infrastruktur und Systeme'))
        self.assertTrue(variant('Bewerbung als Projektmanager', 'Bewerbung als  Projektmanager:in'))
        self.assertFalse(variant('Bewerbung als Projektmanager', 'Bewerbung als Projektmanager'))
        self.assertFalse(variant('Bewerbung als Projektmanager', 'Bewerbung als Projektleiterin'))
        self.assertFalse(variant('Bewerbung als Projektmanager', 'Bewerbung als Projektmanagerin bei Wren'))

        def subject(profile, proposed):
            inp = replace(inputs(), profile=profile, language='de',
                          job={**inputs().job, 'title': 'IT-Projektmanager (m/w/d)'})
            base = CvDocument.model_validate(inp.base_cv)
            reply = {**letter_reply(), 'subject': {'text': proposed}}
            try:
                return pipeline._letter_draft(reply, inp, base).subject.text
            except pipeline._InvalidResponse as error:
                return error.candidate.subject.text

        frau = {'application_details': {'salutation': 'Frau'}}
        self.assertEqual(subject(frau, 'Bewerbung als IT-Projektmanagerin'), 'Bewerbung als IT-Projektmanagerin')
        self.assertEqual(subject(frau, 'Bewerbung als IT-Leiterin'), 'Bewerbung als IT-Projektmanager')
        self.assertEqual(subject({}, 'Bewerbung als IT-Projektmanagerin'), 'Bewerbung als IT-Projektmanager')

    def test_letter_prompt_steers_away_from_template_letter_signs(self):
        letter_prompt = (pipeline.PROMPTS / 'letter.txt').read_text(encoding='utf-8')
        review_prompt = (pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8')
        self.assertIn('Write like a person, not a template', letter_prompt)
        self.assertIn('Strongest evidence + link to the employer', letter_prompt)
        self.assertIn('Repetitive abstract bridge formulas', letter_prompt)
        self.assertIn('continues the opening\'s evidence with new facts', letter_prompt)
        self.assertIn('robotic, or bureaucratic openings', review_prompt)
        # Copyable connector formulas from earlier prompt versions ended up in every letter.
        for formula in ('Am meisten reizt mich dabei', 'reizt mich besonders, weil', 'Gerade deshalb ...",'):
            self.assertNotIn(formula, letter_prompt)

    def test_letter_plan_names_only_offered_slots_and_stays_out_of_the_letter(self):
        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, response = pipeline._letter_contract(base, evidence)
        output = slot_letter_reply(response.model_json_schema(), letter_reply())
        without_plan = pipeline._letter_from_slots(output, response, groups, evidence, inp, base, base)
        output['evidence_plan'] = {
            'main_work': 'Plan exhibits', 'product_and_users': 'Museum visitors', 'comparison': 'work-1 is closest',
            'opening_slot': next(iter(groups)), 'second_slot': None,
        }
        planned = pipeline._letter_from_slots(output, response, groups, evidence, inp, base, base)
        self.assertEqual(planned.model_dump(), without_plan.model_dump())
        output['evidence_plan']['opening_slot'] = 'work-unknown'
        with self.assertRaises(ValidationError):
            pipeline._letter_from_slots(output, response, groups, evidence, inp, base, base)

    def test_letter_from_slots_populates_and_validates_email_body(self):
        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        groups, response = pipeline._letter_contract(base, evidence)
        output = slot_letter_reply(response.model_json_schema(), letter_reply())
        letter = pipeline._letter_from_slots(output, response, groups, evidence, inp, base, base)
        self.assertIn('Designer role', letter.email_body)
        self.assertIn('attached my CV and cover letter', letter.email_body)
        self.assertIn('\n\n', letter.email_body)

        bad_number = deepcopy(output)
        bad_number['email_body']['paragraphs'][0] = 'With 12 years leading museum teams, I am applying for the Designer role.'
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._letter_from_slots(bad_number, response, groups, evidence, inp, base, base)
        self.assertIn('unsupported_number', ctx.exception.codes)

        for bad_paragraphs, expected_code in (
            ([], 'letter_email_empty'),
            (['One.', 'Two.', 'Three.'], 'letter_email_paragraph_count'),
            ([' '.join(['word'] * 135)], 'letter_email_too_long'),
            (['Dear Hiring Team, I am applying for the Designer role.', 'CV attached.'], 'letter_email_boilerplate'),
            (['Sehr geehrter Herr Müller, ich bewerbe mich als Designer.', 'Lebenslauf im Anhang.'], 'letter_email_boilerplate'),
            (['I am applying for the Designer role.', 'CV attached. Kind regards,'], 'letter_email_boilerplate'),
            (['I am applying for the Designer role.', 'CV attached. Kind regards, Ada'], 'letter_email_boilerplate'),
            (['I am applying for the Designer role.', 'CV attached. Dara Finch'], 'letter_email_boilerplate'),
            (['I am applying. Call me at +49 1575 6866959.', 'CV attached.'], 'letter_email_boilerplate'),
            (['I am applying for the Designer role. See https://example.com/cv.', 'CV attached.'], 'letter_email_boilerplate'),
            (['I am applying for the Designer (m/w/d) role.', 'CV attached.'], 'letter_email_boilerplate'),
            (['This role excites me.', 'My CV and cover letter are attached.'], 'letter_email_opening'),
            (['Working with people matters to me. My CV is attached.', 'I look forward to speaking.'], 'letter_email_opening'),
            (['Planning museum workshops appeals to me because hands-on learning brings people together.',
              'My CV and cover letter are attached.'], 'letter_email_opening'),
            (['I am applying for the Designer role.', 'I look forward to speaking with you soon.'], 'letter_email_missing_attachment'),
        ):
            with self.subTest(expected_code=expected_code, bad_paragraphs=bad_paragraphs):
                bad = deepcopy(output)
                bad['email_body']['paragraphs'] = bad_paragraphs
                with self.assertRaises(pipeline._InvalidResponse) as err:
                    pipeline._letter_from_slots(bad, response, groups, evidence, inp, base, base)
                self.assertIn(expected_code, err.exception.codes)

    def test_german_email_body_normalizes_lowercase_opening_after_comma_salutation(self):
        inp = replace(inputs(), language='de')
        base = CvDocument.model_validate({**inp.base_cv, 'language': 'de'})
        reply = letter_reply()
        reply['email_body'] = {
            'paragraphs': [
                'Im Anhang dieser E-Mail finden Sie meine Bewerbungsunterlagen für die Stelle als Designerin.',
                'Bei eventuellen Rückfragen stehe ich Ihnen gerne zur Verfügung.',
            ],
            'sources': ['job'],
        }
        letter = pipeline._letter_draft(reply, inp, base)
        self.assertTrue(letter.email_body.startswith('im Anhang dieser E-Mail'))
        self.assertIn('für die Stelle als Designerin.', letter.email_body)

        for bad_opening in (
            'Die Planung und Koordination von Produktentwicklungsprojekten spricht mich an, weil dabei Anforderungen und Teamabstimmung zusammenkommen.',
            'Ihre Stelle klingt interessant.',
        ):
            with self.subTest(bad_opening=bad_opening):
                abrupt = letter_reply()
                abrupt['email_body'] = {
                    'paragraphs': [
                        bad_opening,
                        'Lebenslauf und Anschreiben finden Sie im Anhang.',
                    ],
                    'sources': ['job'],
                }
                with self.assertRaises(pipeline._InvalidResponse) as err:
                    pipeline._letter_draft(abrupt, inp, base)
                self.assertIn('letter_email_opening', err.exception.codes)

    def test_letter_evidence_includes_salary_and_review_receives_email_body(self):
        inp = inputs()
        inp.profile['application_details'] = {
            'preferences': {
                'salary_amount': '58000',
                'salary_currency': 'EUR',
                'salary_period': 'year',
            },
        }
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        self.assertIn('profile:salary', evidence)
        letter_ev = pipeline._letter_evidence(base, evidence)
        self.assertEqual(letter_ev.get('profile:salary'), evidence['profile:salary'])

        review_prompts = []

        def fake_generate(prompt, schema):
            if 'Tailor the CV' in prompt:
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                return slot_letter_reply(schema, letter_reply())
            review_prompts.append(prompt)
            return {'findings': [], 'patches': []}

        hooks = pipeline.StageHooks(lambda _: None, lambda *_: None, lambda *_: None, lambda: False)
        pipeline.prepare_documents(inp, fake_generate, hooks)
        self.assertEqual(len(review_prompts), 1)
        self.assertIn('EMAIL BODY', review_prompts[0])
        self.assertIn('attached my CV and cover letter', review_prompts[0])

    def test_personal_story_and_career_goals_reach_letter_only_and_strip_ai_job_search_meta(self):
        inp = inputs()
        inp.profile['application_personalization'] = {
            'personal_story': 'Originally from Mexico, living in Heidelberg; I love animals and collaborative teams.',
            'career_goals': 'Grow into project coordination through a structured Trainee program.',
        }
        inp.profile['application_details'] = {
            'additional_information': (
                'Ich lebe in Heidelberg und habe eine deutsche Chancenkarte. '
                'In meiner Jobsuche nutze ich KI-Werkzeuge im Human-in-the-Loop-Ansatz: '
                'Sie unterstützen Recherche und Strukturierung, während finale Entscheidungen bei mir liegen.'
            ),
        }
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        self.assertIn('profile:personal_story', evidence)
        self.assertIn('profile:career_goals', evidence)

        letter_ev = pipeline._letter_evidence(base, evidence)
        self.assertEqual(letter_ev.get('profile:personal_story'), evidence['profile:personal_story'])
        self.assertEqual(letter_ev.get('profile:career_goals'), evidence['profile:career_goals'])
        self.assertIn('Chancenkarte', letter_ev.get('profile:additional_information', ''))
        self.assertNotIn('Human-in-the-Loop', letter_ev.get('profile:additional_information', ''))
        self.assertNotIn('KI-Werkzeuge', letter_ev.get('profile:additional_information', ''))

        # Personal story reaches the letter prompt (and is citeable) while staying out of the CV prompt.
        seen_prompts: dict[str, str] = {}

        def fake_generate(prompt, schema):
            if 'Tailor the CV' in prompt:
                seen_prompts['cv'] = prompt
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                seen_prompts['letter'] = prompt
                return slot_letter_reply(schema, letter_reply())
            seen_prompts['review'] = prompt
            return {'findings': [], 'patches': []}

        hooks = pipeline.StageHooks(lambda _: None, lambda *_: None, lambda *_: None, lambda: False)
        pipeline.prepare_documents(inp, fake_generate, hooks)
        self.assertNotIn('profile:personal_story', seen_prompts['cv'])
        self.assertNotIn('love animals', seen_prompts['cv'])
        self.assertIn('profile:personal_story', seen_prompts['letter'])
        self.assertIn('profile:career_goals', seen_prompts['letter'])
        self.assertIn('Trainee, Junior, Graduate', seen_prompts['letter'])
        self.assertIn('1 to 3 concise factual sentences', seen_prompts['letter'])
        self.assertIn('220 to 320 words', seen_prompts['letter'])
        self.assertIn('never repeat city/origin facts', seen_prompts['letter'])
        evidence_section = seen_prompts['letter'].split('\nEVIDENCE\n', 1)[1]
        self.assertNotIn('Human-in-the-Loop', evidence_section)
        self.assertNotIn('KI-Werkzeuge', evidence_section)


class GermanCvQualityRegressionTests(unittest.TestCase):
    def test_voice_passes_custom_instructions_to_prompt(self):
        inp = replace(inputs(), profile={
            **inputs().profile,
            'custom_instructions': 'CV rules: no semicolons. Put VP briefing bullet first.',
        })
        voice = pipeline._voice(inp)
        self.assertEqual(voice['custom_instructions'], 'CV rules: no semicolons. Put VP briefing bullet first.')

    def test_voice_keeps_every_custom_instruction_the_profile_form_accepts(self):
        limit = ProfileRequest.model_fields['custom_instructions'].metadata[0].max_length
        text = 'x' * (limit - 4) + ' end'
        prompt = pipeline._prompt('letter', replace(inputs(), profile={**inputs().profile, 'custom_instructions': text}), {})
        self.assertIn(text, prompt)
        oversized = replace(inputs(), profile={**inputs().profile, 'custom_instructions': 'x' * (limit + 1)})
        self.assertEqual(len(pipeline._voice(oversized)['custom_instructions']), limit)

    def test_letter_opening_leads_with_the_closest_evidence_and_only_relevant_stories(self):
        letter_prompt = ' '.join((pipeline.PROMPTS / 'letter.txt').read_text(encoding='utf-8').split())
        review_prompt = ' '.join((pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8').split())
        self.assertIn('Surprise, travel, personal circumstances, and a shared subject word are not relevance', letter_prompt)
        self.assertIn('This rule outranks any story VOICE suggests', letter_prompt)
        self.assertIn('Never withhold the result to create suspense', letter_prompt)
        self.assertIn('Prefer paid work when two examples are equally close', letter_prompt)
        self.assertIn('study project, labelled as such', letter_prompt)
        self.assertIn('When VOICE asks for a personal introduction, the first sentence gives it', letter_prompt)
        self.assertIn('Without that request, leave the name out', letter_prompt)
        self.assertIn('Keep a one-sentence personal introduction', review_prompt)
        self.assertIn('Never add dialogue, feelings, reactions, causes', letter_prompt)
        self.assertIn('not that someone used it', letter_prompt)
        self.assertIn('study project leads when its task, users, or kind of product is clearly closer', letter_prompt)
        self.assertIn('study project may lead when it is clearly closer', review_prompt)
        self.assertNotIn('naming no former employer', letter_prompt)
        self.assertIn('Do not replace concrete work with a general statement of interest', review_prompt)
        self.assertIn('shows no work or judgment JOB needs', review_prompt)
        self.assertNotIn('what energizes them', letter_prompt)
        self.assertNotIn('what drives them', letter_prompt)

    def test_plain_strips_soft_hyphens_and_reading_order_ignores_soft_hyphens(self):
        from hiring_scraper.app.application_pdf import _reading_order_check

        cleaned = pipeline._plain('Coach\u00adte etwa 15 Studierende\u200b für Präsentationen.')
        self.assertEqual(cleaned, 'Coachte etwa 15 Studierende für Präsentationen.')

        doc = CvDocument.model_validate({
            **inputs().base_cv,
            'language': 'de',
            'headline': {'id': 'u-headline', 'text': ''},
            'sections': [{
                'id': 's-work',
                'title': 'Berufserfahrung',
                'kind': 'experience',
                'entries': [{
                    'id': 'work-1',
                    'kind': 'work',
                    'locked': {'company': 'Institut', 'title': 'Koordinatorin', 'location': 'Berlin', 'start': '2021-01', 'end': '2022-01', 'current': False},
                    'units': [{'id': 'u-b1', 'text': 'Coach\u00adte etwa 15 Studierende für Projektpräsentationen.', 'origin': 'ai'}],
                }],
            }],
        })
        check = _reading_order_check(doc, 'Berufserfahrung Institut Koordinatorin Coachte etwa 15 Studierende für Projektpräsentationen.')
        self.assertEqual(check['status'], 'passed')

    def test_cv_never_leaves_entry_empty_when_all_bullets_dropped(self):
        base_data = deepcopy(inputs().base_cv)
        base_data['sections'][1]['entries'][0]['units'].append(
            {'id': 'u-visit', 'text': 'Surveyed visiting teachers about exhibition access.'},
        )
        base = CvDocument.model_validate(base_data)
        _, response, slot_map = pipeline._cv_contract(base)
        reply = cv_reply()
        reply['entries']['work-1'] = {
            'order': ['u-base-bullet', 'u-visit'],
            'bullets': {
                'u-base-bullet': {'relevance': 'low', 'drop': True},
                'u-visit': {'relevance': 'low', 'drop': True},
            },
            'added': [],
        }
        doc, findings = pipeline._cv_from_slots(reply, response, slot_map, base)
        visible = [u for u in doc.sections[1].entries[0].units if not u.hidden]
        hidden = [u for u in doc.sections[1].entries[0].units if u.hidden]
        self.assertEqual([u.id for u in visible], ['u-base-bullet'])
        self.assertEqual([u.id for u in hidden], ['u-visit'])
        self.assertFalse(any(f.unit_id == 'u-base-bullet' and 'left out' in f.message for f in findings))

    def test_german_third_person_and_calque_detection_without_plural_false_positives(self):
        from hiring_scraper.documents import editorial

        self.assertTrue(editorial.has_third_person_applicant(
            'Als Researcherin entwickelte sie eine Datenpipeline in Python und MATLAB.', 'de',
        ))
        self.assertTrue(editorial.has_third_person_applicant(
            'Entwickelte einen Prototyp, nachdem sie für das Programm ausgewählt worden war.', 'de',
        ))
        self.assertFalse(editorial.has_third_person_applicant(
            'Coachte etwa 15 Studierende für Projektpräsentationen und unterstützte sie bei Bewerbungsgesprächen.', 'de',
        ))
        for bad in (
            'Informierte auf Auswahl der Teamleitung den neuen Vice President über Kundenprobleme.',
            'Standardisierte Standard Operating Procedures (SOPs) für die Dokumentation.',
            'Bündelte Anforderungen aus CEO, HR, Vertrieb und Operations.',
            'Verkürzte die Schulung und machte echte Kundentickets früh zum Lernbestandteil.',
        ):
            with self.subTest(bad=bad):
                self.assertTrue(editorial.has_awkward_de_verb_phrase(bad))

    def test_cv_forbids_semicolons_when_requested_in_profile(self):
        inp = replace(inputs(), profile={
            **inputs().profile,
            'custom_instructions': 'CV rules: max 2 pages, no semicolons.',
        })
        self.assertTrue(pipeline._forbids_cv_semicolons(inp.profile))
        base = CvDocument.model_validate(inp.base_cv)
        _, response, slot_map = pipeline._cv_contract(base)
        reply = cv_reply()
        reply['entries']['work-1']['bullets']['u-base-bullet']['text'] = (
            'Designed a public workshop with librarians; new visitors joined early.'
        )
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._cv_from_slots(reply, response, slot_map, base, forbid_semicolons=True)
        self.assertIn('cv_forbidden_semicolon', ctx.exception.codes)

    def test_review_auto_applies_rephrase_on_multi_sentence_profile_preserving_sentence_count(self):
        base_data = deepcopy(inputs().base_cv)
        base_data['language'] = 'de'
        base_data['sections'][0]['units'] = [{
            'id': 'u-ai-profile-1',
            'text': (
                'Ausstellungsplanerin mit Erfahrung in Besucherforschung. '
                'Entwicklung von Prototypen für Workshops. '
                'Koordination interdisziplinärer Projekte.'
            ),
            'origin': 'ai',
            'sources': ['cv:work-1:b1'],
        }]
        inp = replace(inputs(), base_cv=base_data, language='de')
        base = CvDocument.model_validate(base_data)
        evidence = pipeline.build_evidence(base, inp.profile)
        doc = base.model_copy(deep=True)
        doc.sections[0].units[0].origin = 'ai'
        doc.sections[0].units[0].sources = ['cv:work-1:b1']
        letter = pipeline._letter_draft(letter_reply(), inp, base)
        docs = {'cv': doc, 'letter': letter}

        good_patch = {
            'findings': [],
            'patches': [{
                'document': 'cv',
                'unit_id': doc.sections[0].units[0].id,
                'kind': 'rephrase',
                'text': (
                    'Ausstellungsplanerin mit Fokus auf Besucherforschung. '
                    'Entwicklung praxisnaher Prototypen für Workshops. '
                    'Abstimmung interdisziplinärer Projektteams.'
                ),
            }],
        }
        reviewed, _, applied, _ = pipeline._review(
            good_patch, docs, lambda d: [], base, evidence, inp.job['description'],
        )
        self.assertEqual(len(applied), 1)
        self.assertIn('Abstimmung interdisziplinärer Projektteams.', reviewed['cv'].sections[0].units[0].text)

        bad_patch = {
            'findings': [],
            'patches': [{
                'document': 'cv',
                'unit_id': doc.sections[0].units[0].id,
                'kind': 'rephrase',
                'text': 'Ausstellungsplanerin mit Fokus auf Besucherforschung. Abstimmung interdisziplinärer Projektteams.',
            }],
        }
        _, _, applied_bad, _ = pipeline._review(
            bad_patch, docs, lambda d: [], base, evidence, inp.job['description'],
        )
        self.assertEqual(applied_bad, [])

    def test_german_letter_allows_compound_hyphens_and_rejects_dashes_semicolons_and_spaced_hyphens(self):
        from hiring_scraper.documents import editorial

        ok_de = (
            'Im Arbeitsalltag kommuniziere ich sicher auf Englisch (C2) und Deutsch (B2, laufender C1-Kurs). '
            'Im Studienprojekt habe ich 3D-Druck, CAD-Modelle sowie Markt- und Nutzerbedürfnisse verknüpft.'
        )
        self.assertEqual(editorial.forbidden_letter_punctuation(ok_de, language='de'), [])

        for bad_de in (
            'Ich besitze eine Chancenkarte; der Wechsel gelingt direkt.',
            'Ich besitze eine Chancenkarte — der Wechsel gelingt direkt.',
            'Ich besitze eine Chancenkarte – der Wechsel gelingt direkt.',
            'Ich besitze eine Chancenkarte - der Wechsel gelingt direkt.',
        ):
            with self.subTest(bad_de=bad_de):
                self.assertTrue(editorial.forbidden_letter_punctuation(bad_de, language='de'))

        self.assertEqual(editorial.forbidden_letter_punctuation('I led hands-on, cross-functional prototypes.', language='en'), [])
        self.assertTrue(editorial.forbidden_letter_punctuation('I led prototypes - visitors engaged longer.', language='en'))

    def test_cv_reorders_standalone_project_list_section_per_job(self):
        base_data = deepcopy(inputs().base_cv)
        base_data['language'] = 'de'
        base_data['sections'].append({
            'id': 's-studienprojekte',
            'title': 'Studienprojekte',
            'kind': 'list',
            'layout': 'bullets',
            'units': [
                {'id': 'u-proj-1', 'lead_in': 'Whirlpool:', 'text': 'Nutzerinterviews und Prototyping.'},
                {'id': 'u-proj-2', 'lead_in': 'John Deere:', 'text': 'Ist-/Soll-Prozessmodellierung und RACI.'},
                {'id': 'u-proj-3', 'lead_in': 'CNC-Schneidemaschine:', 'text': '3D-Modellierung in SolidWorks.'},
            ],
        })
        base = CvDocument.model_validate(base_data)
        _, response, slot_map = pipeline._cv_contract(base)
        self.assertIn('project_sections', response.model_json_schema()['properties'])
        reply = cv_reply()
        reply['project_sections'] = [
            {'section_id': 's-studienprojekte', 'unit_ids': ['u-proj-2', 'u-proj-3', 'u-proj-1']},
        ]
        doc, _ = pipeline._cv_from_slots(reply, response, slot_map, base)
        proj_section = next(s for s in doc.sections if s.id == 's-studienprojekte')
        self.assertEqual([u.id for u in proj_section.units], ['u-proj-2', 'u-proj-3', 'u-proj-1'])

    def test_letter_sender_omits_linkedin_and_web_links_while_cv_keeps_them(self):
        base_data = deepcopy(inputs().base_cv)
        base_data['header']['contacts'] = [
            {'kind': 'location', 'text': 'Karlsruhe, Deutschland'},
            {'kind': 'email', 'text': 'applicant@example.test', 'href': 'mailto:applicant@example.test'},
            {'kind': 'link', 'text': 'LinkedIn', 'href': 'https://www.linkedin.com/in/example'},
            {'kind': 'link', 'text': 'Portfolio', 'href': 'https://portfolio.example.test'},
        ]
        inp = replace(inputs(), base_cv=base_data)
        base = CvDocument.model_validate(base_data)
        letter = pipeline._letter_draft(letter_reply(), inp, base)
        self.assertEqual(
            letter.sender.lines,
            ['Karlsruhe, Deutschland', 'applicant@example.test'],
        )
        self.assertEqual(
            [c.text for c in base.header.contacts],
            ['Karlsruhe, Deutschland', 'applicant@example.test', 'LinkedIn', 'Portfolio'],
        )

    def test_german_cv_profile_detects_clunky_participle_tail_and_prompt_bans_zeugma(self):
        from hiring_scraper.documents import editorial

        clunky = (
            'Kundenfälle in Salesforce sowie Discovery-Gespräche, Präsentationen und die Steuerung '
            'von Umfang, Aufgaben und Zeitplan in Projekten bearbeitet.'
        )
        clean_nominal = (
            'Durchführung von Discovery-Gesprächen und Kundenpräsentationen sowie '
            'Steuerung von Projektumfang, Aufgaben und Zeitplan.'
        )
        clean_short_participle = 'Kundenfälle in Salesforce priorisiert und bearbeitet.'
        self.assertTrue(editorial.has_clunky_de_participle_tail(clunky))
        self.assertFalse(editorial.has_clunky_de_participle_tail(clean_nominal))
        self.assertFalse(editorial.has_clunky_de_participle_tail(clean_short_participle))

        base_data = deepcopy(inputs().base_cv)
        base_data['language'] = 'de'
        base_data['sections'][0]['units'] = [{
            'id': 'u-ai-profile-1',
            'text': clunky,
            'origin': 'ai',
            'sources': ['cv:work-1:b1'],
        }]
        doc = CvDocument.model_validate(base_data)
        codes = [issue.code for issue in pipeline._cv_prose_issues(doc)]
        self.assertIn('cv_de_clunky_profile_sentence', codes)
        self.assertNotIn('cv_de_clunky_profile_sentence', pipeline._BLOCKING_PROSE_CODES)

        cv_prompt = (pipeline.PROMPTS / 'cv.txt').read_text(encoding='utf-8')
        review_prompt = (pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8')
        self.assertIn('Partizip II', cv_prompt)
        self.assertIn('Nominalstil', cv_prompt)
        self.assertIn('Partizip-II', review_prompt)

    def test_company_brief_keeps_product_use_case_ahead_of_long_marketing_metadata(self):
        from hiring_scraper.app import company_research

        detail = 'Dispatchers can share route changes with drivers while keeping customer records private.'
        metadata = 'Reliable logistics solutions for international partners. ' * 20
        html = f'<meta name="description" content="{metadata}"><h1>Route Desk</h1><p>{detail}</p>'
        brief, _ = company_research.extract_page_brief(html.encode(), 'https://routes.example/', max_chars=800)
        self.assertIn('Route Desk', brief)
        self.assertIn(detail, brief)
        self.assertLessEqual(len(brief), 800)
        meta_only = b'<meta name="description" content="Regional freight services">'
        self.assertEqual(company_research.extract_page_brief(meta_only, 'https://routes.example/')[0],
                         'Regional freight services')

    def test_company_research_flows_into_letter_prompt_and_grounding_without_changing_digest(self):
        from types import SimpleNamespace
        from hiring_scraper.app import company_research

        fake_company = SimpleNamespace(
            category='Industrial Automation',
            employee_count=4200,
            location_label='Karlsruhe',
            state='Baden-Württemberg',
            country_code='DE',
            website_url='https://kestrel-automation.example',
            domain='kestrel-automation.example',
        )
        fake_job = SimpleNamespace(
            employer_company=fake_company,
            feed=None,
            raw_metadata={},
            url='https://boards.greenhouse.io/kestrel/jobs/123',
        )
        profile_summary, website = company_research.employer_metadata(fake_job)
        self.assertIn('Industrial Automation', profile_summary)
        self.assertIn('4,200 employees', profile_summary)
        self.assertEqual(website, 'https://kestrel-automation.example/')

        home_html = (
            b'<html><head><title>Kestrel Automation</title>'
            b'<meta name="description" content="Modular robotics and vision systems for European factories.">'
            b'</head><body><nav>Cookies akzeptieren Datenschutz</nav>'
            b'<h1>Precision robotics for mid-sized manufacturing lines</h1>'
            b'<p>Kestrel Automation builds modular vision-guided assembly cells used across 14 countries.</p>'
            b'<a href="/about-us">About us</a></body></html>'
        )
        about_html = (
            b'<html><head><title>About Kestrel</title></head><body>'
            b'<h1>Independent engineering partner since 1998</h1>'
            b'<p>Our interdisciplinary teams bridge mechanical design, embedded software and plant rollout.</p>'
            b'</body></html>'
        )

        class StubClient:
            def __init__(self):
                self.calls = []

            def get(self, url):
                self.calls.append(url)
                if url.endswith('/about-us'):
                    return {'state': 'ok', 'content_type': 'text/html; charset=utf-8', 'final_url': url}, about_html
                return {'state': 'ok', 'content_type': 'text/html; charset=utf-8', 'final_url': url}, home_html

        stub = StubClient()
        company_research._CACHE.clear()
        brief = company_research.research_company_brief(
            'https://kestrel-automation.example', company_name='Kestrel Automation', client_factory=lambda: stub,
        )
        self.assertIn('Modular robotics and vision systems', brief)
        self.assertIn('Independent engineering partner since 1998', brief)
        self.assertNotIn('Cookies akzeptieren', brief)
        self.assertEqual(len(stub.calls), 2)

        self.assertEqual(company_research.research_company_brief('https://www.stepstone.de/job/1'), '')

        product_home = (
            b'<html><head><title>Kestrel</title></head><body>'
            b'<a href="/karriere/produktmanager">Produktmanager Jobs</a>'
            b'<a href="/produkte">Unsere Produkte</a><a href="/ueber-uns">\xc3\x9cber uns</a>'
            b'<p>Kestrel Automation builds modular vision-guided assembly cells used across 14 countries.</p>'
            b'</body></html>'
        )
        products_html = (
            b'<html><head><title>Produkte</title></head><body>'
            b'<h1>VisionCell 4 and FlexGrip grippers</h1>'
            b'<p>VisionCell 4 inspects welded aluminium frames at line speed for e-bike makers.</p>'
            b'</body></html>'
        )
        product_calls = []

        class ProductClient:
            def get(self, url):
                product_calls.append(url)
                page = {'/produkte': products_html, '/ueber-uns': about_html}.get(urlsplit(url).path, product_home)
                return {'state': 'ok', 'content_type': 'text/html', 'final_url': url}, page

        company_research._CACHE.clear()
        product_brief = company_research.research_company_brief(
            'https://kestrel-products.example', client_factory=ProductClient,
        )
        self.assertIn('Products page (https://kestrel-products.example/produkte)', product_brief)
        self.assertIn('VisionCell 4 inspects welded aluminium frames', product_brief)
        self.assertIn('Independent engineering partner since 1998', product_brief)
        self.assertNotIn('karriere', ' '.join(product_calls))
        self.assertEqual(len(product_calls), 3)
        self.assertLessEqual(len(product_brief), company_research._MAX_BRIEF_CHARS)

        from unittest.mock import patch
        long_home = (
            b'<html><head><title>Kestrel</title></head><body><p>'
            + (b'Precision modular industrial automation systems across Europe. ' * 25)
            + b'</p><a href="/about-us">About us</a></body></html>'
        )
        seen_urls = []

        def fake_client_get(self, url):
            seen_urls.append(url)
            if url.endswith('/about-us'):
                return {'state': 'ok', 'content_type': 'text/html', 'final_url': url}, about_html
            return {'state': 'ok', 'content_type': 'text/html', 'final_url': url}, long_home

        company_research._CACHE.clear()
        with patch.object(company_research.Client, 'get', fake_client_get):
            real_client_brief = company_research.research_company_brief(
                'https://kestrel-real.example', company_name='Kestrel'
            )
        self.assertIn('Independent engineering partner since 1998', real_client_brief)
        self.assertEqual(len(seen_urls), 2)

        inp_a = inputs()
        inp_a.job['company_profile'] = profile_summary
        digest_before = pipeline.input_digest(inp_a)
        inp_a.job['company_research'] = brief
        self.assertEqual(pipeline.input_digest(inp_a), digest_before)

        base = CvDocument.model_validate(inp_a.base_cv)
        evidence = pipeline.build_evidence(base, inp_a.profile)
        letter_prompt = pipeline._prompt('letter', inp_a, evidence)
        cv_prompt = pipeline._prompt('cv', inp_a, evidence)
        self.assertIn('company_profile', letter_prompt)
        self.assertIn('company_research', letter_prompt)
        self.assertIn('Modular robotics and vision systems', letter_prompt)
        self.assertNotIn('company_research', cv_prompt)

        from hiring_scraper.documents.schema import LetterDocument, Sender, Unit
        letter_doc = LetterDocument(
            language='en', page='a4',
            sender=Sender(name='Ada', lines=['Karlsruhe']),
            recipient_lines=['Kestrel Automation'],
            place_date='Karlsruhe, 12 March 2026',
            subject=Unit(id='u-sub', text='Application for Engineer', origin='ai', sources=['job']),
            salutation=Unit(id='u-sal', text='Dear Kestrel Automation Hiring Team,'),
            paragraphs=[Unit(
                id='u-p1', role='motivation', origin='ai', sources=['job'],
                text='Scaling modular robotics across 14 countries with 4,200 employees creates exciting coordination work.',
            )],
            closing=Unit(id='u-close', text='Kind regards,'),
            signature='Ada',
        )
        findings = pipeline._ground(letter_doc, evidence, inp_a, base)
        self.assertEqual([f for f in findings if f.code == 'unsupported_number'], [])

    def test_cv_without_base_headline_uses_ai_target_job_title_and_strips_gender_tags(self):
        base_data = deepcopy(inputs().base_cv)
        base_data['headline'] = {'id': 'u-headline', 'text': '', 'origin': 'source', 'sources': []}
        base = CvDocument.model_validate(base_data)
        _, response, slot_map = pipeline._cv_contract(base)
        schema = pipeline._all_required(response.model_json_schema())
        self.assertIn('target_job_title', schema['properties'])
        self.assertIn('target_job_title', schema['required'])
        self.assertNotIn('headline', schema['properties'])

        reply = cv_reply()
        reply.pop('headline', None)
        reply['profile']['first']['sources'] = ['cv:work-1:b1']
        reply['target_job_title'] = 'Product Owner Digitalisierung'
        doc, _ = pipeline._cv_from_slots(
            reply, response, slot_map, base,
            target_title='Product Owner Digitalisierung (m/w/n) - Remote / Karlsruhe (Ref. 123)',
        )
        self.assertEqual(doc.headline.text, 'Product Owner Digitalisierung')
        self.assertEqual(doc.headline.origin, 'source')

        reply_leaked = dict(reply, target_job_title='Junior Product Manager (m/w/n)')
        doc_leaked, _ = pipeline._cv_from_slots(reply_leaked, response, slot_map, base)
        self.assertEqual(doc_leaked.headline.text, 'Junior Product Manager')

        reply_fallback = dict(reply)
        reply_fallback.pop('target_job_title', None)
        doc_fallback, _ = pipeline._cv_from_slots(
            reply_fallback, response, slot_map, base,
            target_title='Produktmanager Innovation (w/m/n)',
        )
        self.assertEqual(doc_fallback.headline.text, 'Produktmanager Innovation')

    def test_classify_invalid_response_and_broad_ats_prompts(self):
        from hiring_scraper.app import application_preparation_queue as queue

        code, retryable, msg = queue.classify(pipeline.GenerationError('invalid_response', 'bad', retryable=True))
        self.assertEqual((code, retryable), ('invalid_response', True))
        self.assertEqual(msg, 'The AI service returned an invalid response.')

        code_to, retryable_to, msg_to = queue.classify(pipeline.GenerationError('timeout', 'slow', retryable=True))
        self.assertEqual((code_to, retryable_to), ('timeout', True))
        self.assertEqual(msg_to, 'The AI service did not answer in time.')

        cv_prompt = (pipeline.PROMPTS / 'cv.txt').read_text(encoding='utf-8')
        letter_prompt = (pipeline.PROMPTS / 'letter.txt').read_text(encoding='utf-8')
        review_prompt = (pipeline.PROMPTS / 'review.txt').read_text(encoding='utf-8')
        self.assertIn('role-family coverage', cv_prompt)
        self.assertIn('Wikipedia', letter_prompt)
        self.assertIn('role-family', letter_prompt)
        self.assertIn('role-family coverage', review_prompt)
        self.assertIn('Präteritum to Nominalstil', cv_prompt)
        self.assertIn('NEVER leave all `examples` slots `null`', letter_prompt)
        self.assertIn('never pad the letter with a weak second employer', letter_prompt)
        self.assertIn('Returning empty `findings` and `patches`', review_prompt)

    def test_letter_missing_examples_reports_available_slots_and_profile_flags_cefr_leak(self):
        base_data = deepcopy(inputs().base_cv)
        base_data['language'] = 'de'
        base_data['sections'][0]['units'] = [{
            'id': 'u-ai-profile-1',
            'text': 'Ingenieurin für Innovation. Deutschkenntnisse auf B2-Niveau, C1-Kurs laufend.',
            'origin': 'ai',
            'sources': ['cv:work-1:b1'],
        }]
        doc = CvDocument.model_validate(base_data)
        codes = [issue.code for issue in pipeline._cv_prose_issues(doc)]
        self.assertIn('cv_profile_language_level', codes)
        self.assertNotIn('cv_profile_language_level', pipeline._BLOCKING_PROSE_CODES)

        inp_two = inputs()
        inp_two.base_cv['sections'][1]['entries'].append({
            'id': 'work-2',
            'kind': 'work',
            'locked': {
                'company': 'Second Co',
                'title': 'Analyst',
                'location': 'Berlin',
                'start': '2021-01',
                'end': '2022-06',
                'current': False,
            },
            'units': [{'id': 'u-work-2-b1', 'text': 'Built analytics dashboards for product teams.'}],
        })
        base_two = CvDocument.model_validate(inp_two.base_cv)
        evidence_two = pipeline.build_evidence(base_two, inp_two.profile)
        groups, letter_response = pipeline._letter_contract(base_two, evidence_two)
        self.assertGreaterEqual(len(groups), 2)
        all_null_examples = {slot: None for slot in groups}
        bad_output = {
            'subject': {'text': 'Application for Role'},
            'contact_name': '',
            'motivation': {'text': 'A strong motivation opening without examples.', 'sources': ['cv:work-1:b1', 'job']},
            'examples': all_null_examples,
            'fit': {'text': 'Authorized to work in Germany with English C2.', 'sources': ['cv:work-1:b1', 'job']},
            'closing': {'text': 'I look forward to speaking with you.'},
            'email_body': {
                'paragraphs': ['I am applying for this role.', 'CV and cover letter are attached.'],
                'sources': ['cv:work-1:b1', 'job'],
            },
        }
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._letter_from_slots(bad_output, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        self.assertIn('letter_missing_examples', ctx.exception.codes)
        self.assertIn('populate 1 or 2 non-null slots inside the `examples` object', str(ctx.exception))

        short_one_example = deepcopy(bad_output)
        first_slot = next(slot for slot, info in groups.items() if 'work-1' in info['entries'])
        second_slot = next(slot for slot, info in groups.items() if 'work-2' in info['entries'])
        first_anchor = 'cv:work-1:b1'
        second_anchor = 'cv:work-2:b1'
        short_one_example['motivation'] = {
            'text': (
                'Building clear public craft exhibits matches the participatory museum work I have led with '
                'librarians and local educators. Wren Museum focuses on tactile visitor learning, and I bring '
                'verified exhibit design, workshop facilitation, and hands-on prototyping experience directly '
                'aligned with planning accessible public activities for diverse community groups.'
            ),
            'sources': ['cv:work-1:b1', 'job'],
        }
        short_one_example['examples'][first_slot] = {
            'priority': 1,
            'duty': 'Exhibit planning',
            'anchor': first_anchor,
            'text': (
                'During our seasonal redesign at Sedge Workshop, visitor instructions caused frequent bottlenecks at the craft tables whenever new families arrived. '
                'I redesigned the activity sequence together with library staff, simplified the opening prompts, and ran public workshop sessions so guests could explore materials independently without waiting for repeated explanations. '
                'After the revision, floor staff reported smoother transitions between stations, fewer stalled tables, and steadier participation across weekend community workshops. '
                'This hands-on facilitation experience directly supports your upcoming participatory exhibit calendar.'
            ),
            'sources': [first_anchor, 'job'],
        }
        short_one_example['fit'] = {
            'text': (
                'I am authorized to work in Germany and communicate fluently in English while strengthening my '
                'German in daily project work across cross-functional museum and community workshop teams.'
            ),
            'sources': ['job'],
        }
        letter_concise_one = pipeline._letter_from_slots(short_one_example, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        self.assertEqual(len(letter_concise_one.paragraphs), 4)

        too_short_one = deepcopy(short_one_example)
        too_short_one['motivation']['text'] = 'Building clear public craft exhibits matches my workshop background.'
        too_short_one['examples'][first_slot]['text'] = 'At Sedge Workshop I simplified public workshop guides with library staff so families joined in calmly.'
        too_short_one['fit'] = None
        with self.assertRaises(pipeline._InvalidResponse) as thin_ctx:
            pipeline._letter_from_slots(too_short_one, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        self.assertIn('letter_word_count', thin_ctx.exception.codes)

        rich_one_example = deepcopy(short_one_example)
        rich_one_example['examples'][first_slot]['text'] += (
            ' Along the way I tested each new prompt layout with visiting families, documented where '
            'children paused before picking up tools, and shared a short facilitation checklist with '
            'weekend staff so every workshop opened calmly and predictably.'
        )
        letter_one = pipeline._letter_from_slots(rich_one_example, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        self.assertEqual(len(letter_one.paragraphs), 4)

        two_examples = deepcopy(short_one_example)
        two_examples['examples'][second_slot] = {
            'priority': 2,
            'duty': 'Design hands-on exhibits',
            'anchor': second_anchor,
            'text': (
                'At Second Co, product teams lacked a clear view of which onboarding steps slowed users down across weekly feature releases and partner demos. '
                'I built analytics dashboards that highlighted recurring drop-off points, grouped visitor friction patterns by workflow stage, and reviewed the findings directly with stakeholders before each planning cycle. '
                'Those structured feedback loops gave teams a reliable basis for refining workflows, and I apply the same disciplined observation when iterating on participatory visitor exhibits.'
            ),
            'sources': [second_anchor, 'job'],
        }
        letter_two = pipeline._letter_from_slots(two_examples, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        self.assertEqual(len(letter_two.paragraphs), 5)

        short_two_paragraphs = deepcopy(short_one_example)
        short_two_paragraphs['fit'] = None
        short_two_paragraphs['motivation']['text'] = 'Building clear public craft exhibits matches my workshop experience.'
        short_two_paragraphs['examples'][first_slot]['text'] = 'At Sedge Workshop I redesigned public craft workshops with librarians.'
        with self.assertRaises(pipeline._InvalidResponse) as para_ctx:
            pipeline._letter_from_slots(short_two_paragraphs, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        # Motivation plus one directly relevant example is a valid shape; only its length (< 180 words) is wrong.
        self.assertNotIn('letter_paragraph_count', para_ctx.exception.codes)
        self.assertIn('letter_word_count', para_ctx.exception.codes)
        only_motivation = deepcopy(short_two_paragraphs)
        only_motivation['examples'] = {slot: None for slot in only_motivation['examples']}
        with self.assertRaises(pipeline._InvalidResponse) as empty_ctx:
            pipeline._letter_from_slots(only_motivation, letter_response, groups, evidence_two, inp_two, base_two, base_two)
        self.assertIn('letter_missing_examples', empty_ctx.exception.codes)

        base_one = CvDocument.model_validate(inputs().base_cv)
        evidence_one = pipeline.build_evidence(base_one, inputs().profile)
        groups_one, resp_one = pipeline._letter_contract(base_one, evidence_one)
        sparse_letter = {
            **short_one_example,
            'examples': {next(iter(groups_one)): short_one_example['examples'][first_slot]},
        }
        sparse_result = pipeline._letter_from_slots(sparse_letter, resp_one, groups_one, evidence_one, inputs(), base_one, base_one)
        self.assertEqual(len(sparse_result.paragraphs), 4)

    def test_review_shorten_patch_cannot_shrink_cover_letter_below_minimum_word_floor(self):
        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        reply = letter_reply()
        reply['paragraphs'][0]['text'] = (
            'I am drawn to Wren Museum because your tactile exhibits invite visitors to build things themselves. '
            'I focus on designing hands-on gallery activities where families, local schools, and curious newcomers '
            'explore unfamiliar materials independently, ask open questions, and leave with lasting practical confidence '
            'that encourages them to keep experimenting back home.'
        )
        reply['paragraphs'][1]['text'] = (
            'At Sedge Workshop I worked with librarians to design a public workshop for local visitors. '
            'Together we observed where families hesitated at the workbench, simplified the opening prompts, '
            'and tested clear visual station guides so visitors could participate right away at their own pace. '
            'We adjusted the tool trays between sessions, gathered quick feedback from returning parents and school groups, '
            'and shared practical setup notes with the floor staff. '
            'That hands-on experience taught me how small layout decisions help people join in calmly without waiting '
            'for repeated explanations from nearby facilitators during busy weekend hours.'
        )
        reply['paragraphs'][2]['text'] = (
            'I communicate fluently in English and bring practical exhibition testing habits, calm visitor guidance, '
            'and reliable day-to-day collaboration with floor staff, educators, and volunteer hosts across busy weekend '
            'gallery schedules, seasonal community workshops, and evolving tactile exhibits.'
        )
        letter = pipeline._letter_draft(reply, inp, base)
        docs = {'cv': base, 'letter': letter}
        target_unit = letter.paragraphs[1]
        shortened = pipeline.apply_patch(letter, target_unit.id, 'At Sedge Workshop I designed a workshop.', 'ai')
        self.assertLess(sum(len(p.text.split()) for p in shortened.paragraphs if p.role != 'close'), pipeline._MIN_LETTER_BODY_WORDS)
        self.assertFalse(
            pipeline._valid_review_edit(
                shortened, docs, target_unit, base, evidence,
                inp.job['description'], inp.job['company_name'],
            )
        )
        preserved = pipeline.apply_patch(
            letter,
            target_unit.id,
            'At Sedge Workshop I partnered with librarians to create a public workshop for local visitors. '
            'That collaboration shaped how I prepare exhibit teams so visitors feel welcome to participate '
            'with clear visual prompts and approachable workbench layouts. '
            'We observed where newcomers paused, refined the opening stations, adjusted tool trays between sessions, '
            'gathered practical feedback from returning families and school groups, reviewed setup notes with floor staff, '
            'and made thoughtful choices about table materials so guests could join in at their own pace without '
            'waiting for repeated explanations from nearby facilitators during busy weekend sessions.',
            'ai',
        )
        self.assertTrue(
            pipeline._valid_review_edit(
                preserved, docs, target_unit, base, evidence,
                inp.job['description'], inp.job['company_name'],
            )
        )

    def test_email_body_allows_personal_first_sentence_when_paragraph_one_links_to_role(self):
        inp = replace(inputs(), language='de', job={**inputs().job, 'title': 'Projektmanagerin (m/w/d)'})
        base = CvDocument.model_validate(inp.base_cv)

        personal_first = letter_reply()
        personal_first['email_body'] = {
            'paragraphs': [
                'ich bin Eli, komme ursprünglich aus Mexiko und lebe in Heidelberg. '
                'Ich bringe Projekterfahrung mit und möchte die Stelle als Projektmanagerin in Ihrem Team unterstützen.',
                'Lebenslauf und Anschreiben finden Sie im Anhang.',
            ],
            'sources': ['job'],
        }
        letter = pipeline._letter_draft(personal_first, inp, base)
        self.assertTrue(letter.email_body.startswith('ich bin Eli,'))

        no_role_anchor = deepcopy(personal_first)
        no_role_anchor['email_body']['paragraphs'][0] = (
            'ich bin Eli, komme ursprünglich aus Mexiko und lebe in Heidelberg. '
            'Ich arbeite gern mit Menschen und mag kreative Teams.'
        )
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._letter_draft(no_role_anchor, inp, base)
        self.assertIn('letter_email_opening', ctx.exception.codes)

        cliche_first = deepcopy(personal_first)
        cliche_first['email_body']['paragraphs'][0] = (
            'Hiermit bewerbe ich mich um die Stelle als Projektmanagerin.'
        )
        with self.assertRaises(pipeline._InvalidResponse) as cliche_ctx:
            pipeline._letter_draft(cliche_first, inp, base)
        self.assertIn('letter_email_opening', cliche_ctx.exception.codes)

    def test_review_rejects_automatic_patches_that_drop_or_alter_sensitive_letter_facts(self):
        profile = {
            **inputs().profile,
            'language_levels': {'German': 'B2', 'English': 'C2', 'Spanish': 'native'},
            'application_details': {
                'additional_information': 'Ich habe eine deutsche Chancenkarte. Derzeit besuche ich einen C1-Kurs.',
                'preferences': {'available_from': '2027-01-15', 'willing_to_relocate': True},
            },
        }
        inp = replace(inputs(), language='de', profile=profile)
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, profile)
        reply = letter_reply()
        reply['paragraphs'][2] = {
            'role': 'bring',
            'sources': ['profile:additional_information', 'profile:language_levels', 'profile:available_from', 'job'],
            'text': (
                'Ich habe eine deutsche Chancenkarte und bin bereit, für die Stelle nach Stuttgart zu ziehen. '
                'Mein Deutsch liegt auf B2-Niveau, ein C1-Kurs läuft derzeit, und Englisch spreche ich auf C2-Niveau. '
                'Ab dem 15. Januar 2027 kann ich starten.'
            ),
        }
        letter = pipeline._letter_draft(reply, inp, base)
        docs = {'cv': base, 'letter': letter}
        fit_unit = letter.paragraphs[2]

        for bad_text in (
            'Ich bin bereit, für die Stelle nach Stuttgart zu ziehen. Mein Deutsch liegt auf B2-Niveau, ein C1-Kurs läuft derzeit, und Englisch spreche ich auf C2-Niveau. Ab dem 15. Januar 2027 kann ich starten.',
            'Ich habe eine deutsche Chancenkarte und bin bereit, für die Stelle nach Stuttgart zu ziehen. Ich spreche fließend Englisch und Spanisch. Ab dem 15. Januar 2027 kann ich starten.',
            'Ich habe eine deutsche Chancenkarte und bin bereit, für die Stelle nach Stuttgart zu ziehen. Mein Deutsch liegt auf B2-Niveau, ein C1-Kurs läuft derzeit, und Englisch spreche ich auf C2-Niveau. Ab dem 15. Februar 2027 kann ich starten.',
            'Ich habe eine deutsche Chancenkarte und bin bereit, für die Stelle nach Stuttgart zu ziehen. Mein Deutsch liegt auf B2-Niveau, ein C1-Kurs läuft derzeit, und Englisch spreche ich auf C2-Niveau.',
        ):
            with self.subTest(bad_text=bad_text):
                reviewed, _, applied, _ = pipeline._review(
                    {'findings': [], 'patches': [{'document': 'letter', 'unit_id': fit_unit.id, 'kind': 'rephrase', 'text': bad_text}]},
                    docs,
                    lambda d: pipeline._ground(d, evidence, inp, base),
                    base, evidence, inp.job['description'], inp.job['company_name'],
                )
                self.assertEqual(applied, [])
                self.assertEqual(reviewed['letter'].paragraphs[2].text, fit_unit.text)

        safe_text = (
            'Mein Deutsch liegt auf B2-Niveau mit laufendem C1-Kurs, und Englisch spreche ich auf C2-Niveau. '
            'Ich habe eine deutsche Chancenkarte, bin umzugsbereit für Stuttgart und kann ab dem 15. Januar 2027 starten.'
        )
        reviewed_ok, _, applied_ok, _ = pipeline._review(
            {'findings': [], 'patches': [{'document': 'letter', 'unit_id': fit_unit.id, 'kind': 'rephrase', 'text': safe_text}]},
            docs,
            lambda d: pipeline._ground(d, evidence, inp, base),
            base, evidence, inp.job['description'], inp.job['company_name'],
        )
        self.assertEqual(applied_ok, [{'document': 'letter', 'unit_id': fit_unit.id, 'kind': 'rephrase'}])
        self.assertEqual(reviewed_ok['letter'].paragraphs[2].text, safe_text)

    def test_review_can_trim_filler_sentence_from_concise_letter_above_word_floor(self):
        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        reply = letter_reply()
        filler = ' For public workshops, good preparation and partner contact always matter for everyone involved in each session.'
        reply['paragraphs'][1]['text'] = (
            'At Sedge Workshop I worked with librarians to design a public workshop with clear visual prompts and '
            'approachable table layouts so families could explore materials independently without waiting for repeated '
            'explanations from nearby facilitators.' + filler
        )
        letter = pipeline._letter_draft(reply, inp, base)
        body_words = sum(len(p.text.split()) for p in letter.paragraphs if p.role != 'close')
        self.assertGreaterEqual(body_words, 200)
        docs = {'cv': base, 'letter': letter}

        trimmed_ok = pipeline.apply_patch(
            letter,
            letter.paragraphs[1].id,
            reply['paragraphs'][1]['text'].removesuffix(filler),
            'ai',
        )
        trimmed_words = sum(len(p.text.split()) for p in trimmed_ok.paragraphs if p.role != 'close')
        self.assertGreaterEqual(trimmed_words, 180)
        self.assertLess(trimmed_words, 220)
        self.assertTrue(pipeline._valid_review_edit(
            trimmed_ok, docs, letter.paragraphs[1], base, evidence,
            inp.job['description'], inp.job['company_name'],
        ))

        too_short = pipeline.apply_patch(
            trimmed_ok,
            letter.paragraphs[0].id,
            'I am drawn to your exhibits.',
            'ai',
        )
        too_short = pipeline.apply_patch(
            too_short,
            letter.paragraphs[2].id,
            'I enjoy working with floor staff.',
            'ai',
        )
        self.assertLess(sum(len(p.text.split()) for p in too_short.paragraphs if p.role != 'close'), pipeline._MIN_LETTER_BODY_WORDS)
        self.assertFalse(pipeline._valid_review_edit(
            too_short, {'cv': base, 'letter': trimmed_ok}, trimmed_ok.paragraphs[0], base, evidence,
            inp.job['description'], inp.job['company_name'],
        ))

    def test_letter_draft_schema_orders_closing_after_body_and_allows_multi_source_examples(self):
        inp = inputs()
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        _, response = pipeline._letter_contract(base, evidence)
        field_order = list(response.model_fields)
        self.assertLess(field_order.index('evidence_plan'), field_order.index('motivation'))
        self.assertLess(field_order.index('motivation'), field_order.index('examples'))
        self.assertLess(field_order.index('examples'), field_order.index('fit'))
        self.assertLess(field_order.index('fit'), field_order.index('closing'))
        self.assertLess(field_order.index('closing'), field_order.index('email_body'))

    def test_letter_allows_story_continued_in_paragraph_two_and_blocks_bloated_opening(self):
        inp = replace(inputs(), language='de', profile={
            **inputs().profile,
            'application_personalization': {
                'personal_story': 'Vorname/Rufname: Eli. Ursprünglich aus Mexiko.',
            },
        }, job={
            **inputs().job,
            'title': 'Projektmanager Digital (m/w/d)',
            'company_name': 'XPOSE360',
        })
        base = CvDocument.model_validate(inp.base_cv)

        warm = letter_reply()
        warm['paragraphs'][0]['text'] = (
            'ich bin Eli, arbeite gern mit Menschen zusammen und möchte Projekte voranbringen, die im Alltag etwas bewirken. '
            'Bei XPOSE360 reizt mich die enge Abstimmung zwischen Kundenanfragen und Ihren Fachteams.'
        )
        warm['email_body'] = {
            'paragraphs': [
                'ich bin Eli und bewerbe mich bei XPOSE360 als Projektmanagerin Digital. '
                'Bei Sedge Workshop habe ich einen öffentlichen Workshop gemeinsam mit Fachkräften aufgebaut.',
                'Lebenslauf und Anschreiben finden Sie im Anhang. Über ein Gespräch freue ich mich.',
            ],
            'sources': ['cv:work-1:b1', 'job'],
        }
        letter = pipeline._letter_draft(warm, inp, base)
        self.assertEqual(letter.salutation.text, 'Liebes XPOSE360-Team,')
        self.assertTrue(letter.paragraphs[0].text.startswith('ich bin Eli,'))
        self.assertTrue(letter.email_body.startswith('ich bin Eli und bewerbe mich bei XPOSE360'))

        # Bloated Paragraph 1 (> 95 words) is blocked so the opening stays crisp.
        bloated = deepcopy(warm)
        bloated['paragraphs'][0]['text'] = ' '.join(['Wort'] * 105) + '.'
        with self.assertRaises(pipeline._InvalidResponse) as bloat_ctx:
            pipeline._letter_draft(bloated, inp, base)
        self.assertIn('letter_motivation_too_long', bloat_ctx.exception.codes)

        story = deepcopy(warm)
        story['paragraphs'][0]['text'] = (
            'bei Sedge Workshop sollte ich eine fertige Station betreuen, doch die Gäste nutzten sie anders als geplant. '
            'Bei XPOSE360 möchte ich digitale Kundenprojekte begleiten.'
        )
        opened = pipeline._letter_draft(story, inp, base)
        self.assertTrue(opened.paragraphs[0].text.startswith('bei Sedge Workshop'))
        self.assertIn('Sedge Workshop', opened.paragraphs[1].text)

    def test_email_body_flags_merged_logistics_and_letter_p1_duplication_while_allowing_closing_invitation(self):
        inp = replace(inputs(), language='de', job={
            **inputs().job,
            'title': 'Projektmanager Digital (m/w/d)',
            'company_name': 'OnlineDialog GmbH',
        })
        base = CvDocument.model_validate(inp.base_cv)

        base_reply = letter_reply()
        base_reply['paragraphs'][0]['text'] = (
            'ich bin Eli und arbeite gern mit Menschen an digitalen Projekten, die im Alltag wirklich helfen. '
            'Bei OnlineDialog gefällt mir die enge Abstimmung zwischen Kundenanfragen und Ihren Fachteams.'
        )
        # Company name anchor alone passes without generic words like "Stelle"/"Rolle",
        # the standard German closing "stehe ich Ihnen für ein Gespräch zur Verfügung" is NOT flagged as logistics,
        # and a friendly interest opening without past employers has zero issues.
        base_reply['email_body'] = {
            'paragraphs': [
                'ich bin Eli und möchte OnlineDialog bei digitalen Kundenprojekten unterstützen. '
                'Euer Fokus auf digitale Kampagnen und enge Zusammenarbeit im Team hat mich direkt neugierig gemacht.',
                'Lebenslauf und Anschreiben finden Sie im Anhang, und ich stehe Ihnen gerne für ein Gespräch zur Verfügung.',
            ],
            'sources': ['job'],
        }
        accepted = pipeline._letter_draft(base_reply, inp, base)
        self.assertIn('OnlineDialog', accepted.email_body)
        accepted_codes = {i.code for i in pipeline._letter_email_issues(accepted, base, inp.job['title'], 'OnlineDialog GmbH')}
        self.assertNotIn('letter_email_merged_logistics', accepted_codes)
        self.assertNotIn('letter_email_mentions_past_employer', accepted_codes)

        # Mentioning a previous employer from the CV in email_body surfaces an advisory document-level finding.
        past_job = deepcopy(base_reply)
        past_job['email_body']['paragraphs'][0] = (
            'ich bin Eli und bewerbe mich bei OnlineDialog als Projektmanagerin Digital. '
            'Bei Sedge Workshop habe ich öffentliche Workshops geplant.'
        )
        past_job_letter = pipeline._letter_draft(past_job, inp, base)
        past_job_issues = pipeline._letter_email_issues(past_job_letter, base, inp.job['title'], 'OnlineDialog GmbH')
        self.assertIn('letter_email_mentions_past_employer', {i.code for i in past_job_issues})
        self.assertTrue(all(i.unit_id is None for i in past_job_issues))

        # Merged attachment + salary/start date surfaces as an advisory document-level (unit_id=None) finding.
        merged_logistics = deepcopy(base_reply)
        merged_logistics['email_body']['paragraphs'][1] = (
            'Lebenslauf und Anschreiben habe ich angehängt, dazu nenne ich meinen Eintrittstermin '
            'am 15. Januar 2027 und meine Gehaltsvorstellung von 60.000 EUR pro Jahr.'
        )
        merged_letter = pipeline._letter_draft(merged_logistics, inp, base)
        merged_issues = pipeline._letter_email_issues(merged_letter, base, inp.job['title'], 'OnlineDialog GmbH')
        self.assertIn('letter_email_merged_logistics', {i.code for i in merged_issues})
        self.assertTrue(all(i.unit_id is None for i in merged_issues))

        # Duplicating Letter P1 surfaces as an advisory document-level finding.
        duplicated = deepcopy(base_reply)
        duplicated['email_body']['paragraphs'][0] = (
            'ich bin Eli und arbeite gern mit Menschen an digitalen Projekten, die im Alltag wirklich helfen. '
            'Bei OnlineDialog möchte ich diese Arbeit einbringen.'
        )
        dup_letter = pipeline._letter_draft(duplicated, inp, base)
        dup_issues = pipeline._letter_email_issues(dup_letter, base, inp.job['title'], 'OnlineDialog GmbH')
        self.assertIn('letter_email_duplicates_letter', {i.code for i in dup_issues})
        self.assertTrue(all(i.unit_id is None for i in dup_issues))

    def test_letter_from_slots_rejects_more_than_two_selected_examples(self):
        inp_three = inputs()
        for idx, co in ((2, 'Second Co'), (3, 'Third Co')):
            inp_three.base_cv['sections'][1]['entries'].append({
                'id': f'work-{idx}',
                'kind': 'work',
                'locked': {
                    'company': co, 'title': 'Lead', 'location': 'Port Alder',
                    'start': f'201{idx}', 'end': f'201{idx + 1}', 'current': False,
                },
                'units': [{'id': f'u-w{idx}', 'text': f'Built prototype {idx} at {co}.'}],
            })
        base_three = CvDocument.model_validate(inp_three.base_cv)
        ev_three = pipeline.build_evidence(base_three, inp_three.profile)
        groups, response = pipeline._letter_contract(base_three, ev_three)
        payload = slot_letter_reply(response.model_json_schema(), letter_reply())
        payload['fit'] = None
        payload['examples']['work-2'] = {
            'anchor': 'cv:work-2:b1', 'priority': 2, 'duty': 'Prototyping',
            'text': 'At Second Co I built prototype 2 for early testing with local stakeholders.',
            'sources': ['cv:work-2:b1', 'job'],
        }
        payload['examples']['work-3'] = {
            'anchor': 'cv:work-3:b1', 'priority': 3, 'duty': 'Iteration',
            'text': 'At Third Co I built prototype 3 and gathered structured user feedback.',
            'sources': ['cv:work-3:b1', 'job'],
        }
        with self.assertRaises(pipeline._InvalidResponse) as ctx:
            pipeline._letter_from_slots(payload, response, groups, ev_three, inp_three, base_three, base_three)
        self.assertIn('letter_too_many_examples', ctx.exception.codes)

    def test_review_receives_email_salutation_context_and_patches_email_body_safely(self):
        inp = replace(inputs(), language='de', profile={
            **inputs().profile,
            'application_details': {
                'preferences': {
                    'salary_amount': '60000',
                    'salary_currency': 'EUR',
                    'salary_period': 'year',
                },
            },
        }, job={
            **inputs().job,
            'title': 'Projektleiter IT (m/w/d)',
            'company_name': 'Infodas',
            'description': 'IT-Projekte steuern. Bitte nennen Sie Eintrittstermin und Gehaltsvorstellung.',
        })
        base = CvDocument.model_validate(inp.base_cv)
        evidence = pipeline.build_evidence(base, inp.profile)
        # Add >32 extra evidence entries (including one with "5") to verify email_sources stay bounded and strict.
        for n in range(35):
            evidence[f'evidence:{n + 10}'] = f'Unrelated note {n} mentioning 5 seminars.'
        reply = letter_reply()
        reply['paragraphs'][0]['sources'] = ['job']
        reply['paragraphs'][0]['text'] = (
            'ich bin Eli und arbeite gern mit Menschen zusammen, um komplexe Aufgaben klar zu strukturieren '
            'und im Alltag greifbare Ergebnisse zu schaffen. '
            'Bei Infodas spricht mich die Arbeit an verlässlichen IT-Projekten und die enge Zusammenarbeit im Team besonders an.'
        )
        reply['email_body'] = {
            'paragraphs': [
                'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT. '
                'Die Aufgabe passt zu meiner Erfahrung aus der Projektarbeit.',
                'Lebenslauf und Anschreiben finden Sie im Anhang. '
                'Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr. Über ein Gespräch freue ich mich.',
            ],
            'sources': ['cv:work-1:b1', 'profile:salary', 'job'],
        }
        letter = pipeline._letter_draft(reply, inp, base)
        docs = {'cv': base, 'letter': letter}
        ground = lambda doc: pipeline._ground(doc, evidence, inp, base)
        email_sources = ['cv:work-1:b1', 'profile:salary', 'job']

        # High-severity finding targeting u-letter-email on a two-paragraph email is NOT dropped as malformed,
        # and is emitted with unit_id=None so the UI displays it as a document-level note.
        _, high_findings, _, malformed_high = pipeline._review(
            {
                'findings': [{
                    'document': 'letter', 'unit_id': 'u-letter-email', 'category': 'grounding',
                    'severity': 'high', 'message': 'Unsupported claim in email.',
                    'suggestion': 'Tighten wording.', 'claim': 'Projektarbeit', 'replacement': '',
                }],
                'patches': [],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
            title=inp.job['title'], email_sources=email_sources,
        )
        self.assertEqual(malformed_high, 0)
        self.assertEqual(len(high_findings), 1)
        self.assertIsNone(high_findings[0].unit_id)
        self.assertEqual(high_findings[0].severity, 'high')
        self.assertEqual(high_findings[0].claim, 'Projektarbeit')

        # Valid rephrase patch preserves salary, normalizes lowercase opening, applies cleanly;
        # a second patch on the same email becomes a manual document-level finding.
        reviewed, extra_findings, applied, malformed_ok = pipeline._review(
            {
                'findings': [],
                'patches': [
                    {
                        'document': 'letter', 'unit_id': 'u-letter-email', 'kind': 'rephrase',
                        'text': (
                            'Ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT. '
                            'Eure Arbeit an verlässlichen Sicherheitsprojekten hat mich sofort neugierig gemacht.\n\n'
                            'Lebenslauf und Anschreiben finden Sie im Anhang. '
                            'Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr. Über ein Gespräch freue ich mich.'
                        ),
                    },
                    {
                        'document': 'letter', 'unit_id': 'u-letter-email', 'kind': 'rephrase',
                        'text': (
                            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT.\n\n'
                            'Lebenslauf und Anschreiben finden Sie im Anhang. '
                            'Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr.'
                        ),
                    },
                ],
            },
            docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
            title=inp.job['title'], email_sources=email_sources,
        )
        self.assertEqual(malformed_ok, 0)
        self.assertEqual(applied, [{'document': 'letter', 'unit_id': 'u-letter-email', 'kind': 'rephrase'}])
        self.assertTrue(reviewed['letter'].email_body.startswith('ich bin Eli und bewerbe mich bei Infodas'))
        self.assertIn('Sicherheitsprojekten', reviewed['letter'].email_body)
        self.assertEqual(len(extra_findings), 1)
        self.assertIsNone(extra_findings[0].unit_id)

        # Reject patches that (a) drop salary, (b) cite an uncited number "5" from unrelated evidence,
        # (c) introduce forbidden punctuation, (d) merge attachments + logistics, or (e) introduce a past employer.
        for bad_email in (
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT.\n\n'
            'Lebenslauf und Anschreiben finden Sie im Anhang. Über ein Gespräch freue ich mich.',
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT nach 5 Seminaren.\n\n'
            'Lebenslauf und Anschreiben finden Sie im Anhang. Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr.',
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT; alles passt.\n\n'
            'Lebenslauf und Anschreiben finden Sie im Anhang. Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr.',
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT.\n\n'
            'Lebenslauf und Anschreiben habe ich angehängt, meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr.',
            'ich bin Eli und bewerbe mich bei Infodas als Projektleiterin IT. '
            'Bei Sedge Workshop habe ich Workshops geplant.\n\n'
            'Lebenslauf und Anschreiben finden Sie im Anhang. Meine Gehaltsvorstellung liegt bei 60.000 EUR pro Jahr.',
        ):
            with self.subTest(bad_email=bad_email[:60]):
                reviewed_bad, bad_findings, applied_bad, _ = pipeline._review(
                    {
                        'findings': [],
                        'patches': [{
                            'document': 'letter', 'unit_id': 'u-letter-email',
                            'kind': 'rephrase', 'text': bad_email,
                        }],
                    },
                    docs, ground, base, evidence, inp.job['description'], inp.job['company_name'],
                    title=inp.job['title'], email_sources=email_sources,
                )
                self.assertEqual(applied_bad, [])
                self.assertEqual(reviewed_bad['letter'].email_body, letter.email_body)
                self.assertTrue(any(f.unit_id is None for f in bad_findings))

        # Full pipeline review prompt includes salutation + signoff context for EMAIL BODY.
        seen_review: list[str] = []

        def fake_generate(prompt, schema):
            if 'Tailor the CV' in prompt:
                return cv_reply()
            if 'LetterExamples' in schema.get('$defs', {}):
                return slot_letter_reply(schema, reply, duty='IT-Projekte steuern')
            seen_review.append(prompt)
            return {'findings': [], 'patches': []}

        hooks = pipeline.StageHooks(lambda _: None, lambda *_: None, lambda *_: None, lambda: False)
        pipeline.prepare_documents(inp, fake_generate, hooks)
        self.assertEqual(len(seen_review), 1)
        self.assertIn('prepended_salutation', seen_review[0])
        self.assertIn('appended_signoff', seen_review[0])
        self.assertIn('u-letter-email', seen_review[0])

    def test_company_research_keeps_homepage_when_secondary_fetch_fails_and_finds_nonprofit_programs(self):
        from hiring_scraper.app import company_research

        home_html = (
            b'<html><head><title>Krebsverband Baden-Wuerttemberg</title></head>'
            b'<body><h1>Praevention und Beratung in Baden-Wuerttemberg</h1>'
            b'<p>Der Verband foerdert Aufklaerung, Selbsthilfe und Gesundheitsprojekte fuer junge Menschen.</p>'
            b'<a href="/projekte">Projekte</a><a href="/ueber-uns">Ueber uns</a></body></html>'
        )
        brief, links = company_research._page_brief(home_html, 'https://krebsverband.example/', max_chars=800)
        self.assertIn('Praevention und Beratung', brief)
        self.assertEqual(links['products'], 'https://krebsverband.example/projekte')
        self.assertEqual(links['about'], 'https://krebsverband.example/ueber-uns')

        class _FlakyClient:
            def get(self, url: str):
                if url == 'https://krebsverband.example/':
                    return {'state': 'ok', 'content_type': 'text/html', 'final_url': url}, home_html
                raise RuntimeError('transient timeout on secondary page')

        company_research._CACHE.clear()
        result = company_research.research_company_brief(
            'https://krebsverband.example/',
            company_name='Krebsverband',
            client_factory=_FlakyClient,
        )
        self.assertIn('Homepage (https://krebsverband.example/)', result)
        self.assertIn('Gesundheitsprojekte fuer junge Menschen', result)
