import unittest
from unittest import mock

from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import analysis_gate, job_search, match_compute, models, remote_matching, source_changes
from hiring_scraper.app.analysis_gate import JourneyFeedback, PairFeedback, feedback_centroids
from hiring_scraper.job_analysis import profile_units, result_hash
from hiring_scraper.matching_v3 import match_job_v3
from hiring_scraper.matching_v3 import weights as W
from hiring_scraper.matching_v3.evidence import (
    CANDIDATES_PER_ITEM, MAX_SCORED_ITEMS, compute_evidence, embed_units, scored_items, units_hash, units_source,
)
from hiring_scraper.matching_v3.profile_text import EXPERIENCE_YEARS_SOURCE, profile_sources
from hiring_scraper.matching_v3.score import FEEDBACK_MAX_POINTS, FEEDBACK_SIGNAL, MUST_GAP_SIGNAL, seniority_penalty
from hiring_scraper.semantic_matching import MODEL_KEY
from tests import pg

PROFILE = {'desired_roles': ['Product Manager'], 'seniority_levels': ['junior']}
JOB = {'title': 'Product Manager', 'description': 'Own the roadmap.', 'location_text': 'Berlin'}
PROVIDERS = (None, 'luna', 'static')


def posting(must, *, nice=0, extra=()):
    return {
        'occupation': 'product management', 'industry': 'software',
        'duties': [{'text': f'Generic duty {index}'} for index in range(3)],
        'requirements': [{'text': f'Must skill {index}', 'need': 'must', 'kind': 'skill'} for index in range(must)]
        + [{'text': f'Nice skill {index}', 'need': 'nice', 'kind': 'skill'} for index in range(nice)] + list(extra),
    }


def evidence_for(analysis, supported, *, support=0.999, provider=None, domain_source='cv.experiences[0]'):
    items = []
    for item in scored_items(analysis):
        shown = item['type'] == 'duty' or int(item['ref'][1:]) < supported
        items.append({'ref': item['ref'], 'support': support if shown else 0.001, 'quote': 'CV line',
                      'source': 'cv.experiences[0]'})
    return {'items': items, 'role': {'support': 0.999, 'role': 'Product Manager'},
            'domain': {'support': 0.999, 'quote': 'CV line', 'source': domain_source, 'field': 'software'},
            **({'provider': provider} if provider else {})}


def signals(result):
    return {entry['signal']: entry for entry in result['explanation']}


def score(must, supported, *, provider=None, profile=PROFILE, **kwargs):
    analysis = posting(must, **kwargs)
    return match_job_v3(JOB, profile, analysis=analysis, evidence=evidence_for(analysis, supported, provider=provider))


class MustHaveCoverageTests(unittest.TestCase):
    def test_strong_duties_and_title_cannot_hide_missing_must_haves(self):
        for provider in PROVIDERS:
            for must, supported in ((5, 0), (5, 1), (5, 2), (3, 1), (9, 4)):
                with self.subTest(provider=provider, must=must, supported=supported):
                    result = score(must, supported, provider=provider)
                    self.assertLess(result['score'], W.TIER_RECOMMENDED_MIN)
                    self.assertEqual(result['fit_tier'], 'possible')
                    self.assertTrue(result['eligible'])
                    self.assertEqual(result['conflicts'], [])
                    self.assertTrue(result['uncertain'])
                    entry = signals(result)[MUST_GAP_SIGNAL]
                    self.assertLess(entry['contribution'], 0)
                    self.assertGreaterEqual(entry['contribution'], -W.MUST_GAP_MAX_PENALTY)
                    self.assertAlmostEqual(sum(row['contribution'] for row in result['explanation']),
                                           result['calibration']['raw'], places=2)

    def test_four_of_five_must_haves_stay_recommended(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                result = score(5, 4, provider=provider)
                self.assertEqual(result['fit_tier'], 'recommended')
                self.assertNotIn(MUST_GAP_SIGNAL, signals(result))
                self.assertEqual(result['must_coverage']['summary'], '4 of 5 must-haves shown')

    def test_exactly_half_and_short_must_lists_are_not_penalised(self):
        for must, supported in ((4, 2), (0, 0), (1, 0), (2, 0)):
            with self.subTest(must=must, supported=supported):
                result = score(must, supported, nice=4)
                self.assertNotIn(MUST_GAP_SIGNAL, signals(result))
                self.assertFalse(result['must_coverage']['substantial_gaps'])

    def test_score_never_drops_when_another_must_have_is_shown(self):
        for provider in PROVIDERS:
            scores = [score(9, supported, provider=provider)['score'] for supported in range(10)]
            self.assertEqual(scores, sorted(scores), provider)

    def test_partial_support_counts_as_shown_and_is_reported_separately(self):
        analysis = posting(4)
        evidence = evidence_for(analysis, 1)
        next(item for item in evidence['items'] if item['ref'] == 'r1')['support'] = 0.5
        result = match_job_v3(JOB, PROFILE, analysis=analysis, evidence=evidence)
        coverage = result['must_coverage']
        self.assertEqual((coverage['direct'], coverage['partial'], coverage['unsupported']), (1, 1, 2))
        self.assertNotIn(MUST_GAP_SIGNAL, signals(result))

    def test_summary_and_top_gap_survive_in_the_stored_explanation(self):
        result = score(5, 2)
        stored = match_compute.build_explanation(result)
        self.assertEqual(stored['must_coverage'], {
            'direct': 2, 'partial': 0, 'unsupported': 3, 'unchecked': 0, 'total': 5,
            'summary': '2 of 5 must-haves shown', 'top_gap': 'Must skill 2', 'substantial_gaps': True})
        self.assertIn(MUST_GAP_SIGNAL, [entry['signal'] for entry in stored['explanation']])
        self.assertTrue(stored['eligible'])

    def test_requirements_beyond_the_item_limit_are_unchecked_not_missing(self):
        def without_duties(must, supported):
            analysis = {**posting(must), 'duties': []}
            return match_job_v3(JOB, PROFILE, analysis=analysis, evidence=evidence_for(analysis, supported))

        at_limit = without_duties(MAX_SCORED_ITEMS, 14)
        beyond = without_duties(MAX_SCORED_ITEMS + 1, 14)
        self.assertEqual((at_limit['must_coverage']['unchecked'], at_limit['must_coverage']['total']), (0, 28))
        self.assertEqual((beyond['must_coverage']['unchecked'], beyond['must_coverage']['total']), (1, 29))
        self.assertEqual(beyond['must_coverage']['summary'], '14 of 28 must-haves shown; 1 not checked')
        self.assertNotIn(MUST_GAP_SIGNAL, signals(at_limit))
        self.assertNotIn(MUST_GAP_SIGNAL, signals(beyond))
        self.assertIn(MUST_GAP_SIGNAL, signals(without_duties(MAX_SCORED_ITEMS + 1, 13)))

    def test_gated_and_soft_requirements_do_not_count_as_must_have_gaps(self):
        extra = [{'text': 'Fluent German', 'need': 'must', 'kind': 'language'},
                 {'text': 'Excellent communication skills', 'need': 'must', 'kind': 'skill'}]
        self.assertEqual(score(2, 0, extra=extra)['must_coverage']['total'], 2)


class WorkDomainAndTenureTests(unittest.TestCase):
    ANALYSIS = {'occupation': 'biology', 'industry': 'research', 'duties': [],
                'requirements': [{'text': '5+ years of experience in biology', 'need': 'must', 'kind': 'experience'}]}
    EDUCATION = {'source': 'cv.education[0]', 'text': 'MSc Biology: thesis on cells'}
    WORK = {'source': 'cv.experiences[0]', 'text': 'Barista: served coffee'}
    GERMAN_WORK = {'source': 'cv.de.experiences[0]', 'text': 'Biologe: Laborleitung'}

    @staticmethod
    def embed(texts, kind):
        return [[1.0, float('biolog' in text.casefold())] + [0.0] * 382 for text in texts]

    @staticmethod
    def rerank(query, documents):
        return [0.9 if 'biolog' in text.casefold() else 0.05 for text in documents]

    def domain(self, units):
        source = {'units': units, 'roles': []}
        local = compute_evidence(self.ANALYSIS, 'Biologist', source, embed_units(source, self.embed),
                                 embed=self.embed, rerank=self.rerank)['domain']
        reply = {'items': [], 'role': {}, 'domain': {'line': 0, 'support': 0.9}}
        remote = remote_matching.evidence_from_reply(reply, self.ANALYSIS, 'Biologist', source, provider='luna')['domain']
        return local, remote

    def test_a_degree_is_not_professional_background(self):
        for source_name in ('cv.education[0]', 'cv.de.education[0]'):
            local, remote = self.domain([{**self.EDUCATION, 'source': source_name}, self.WORK])
            self.assertEqual((local['source'], local['support']), ('cv.experiences[0]', 0.05))
            self.assertEqual(remote['support'], 0.0)
        self.assertEqual(self.domain([self.EDUCATION]), (None, None))

    def test_work_in_either_cv_language_still_counts(self):
        for unit in (self.GERMAN_WORK, {'source': 'cv.experiences[0]', 'text': 'Biologist: ran the lab'},
                     {'source': 'summary', 'text': 'Biologist in research'}):
            local, remote = self.domain([unit, self.EDUCATION])
            self.assertEqual((local['source'], local['support']), (unit['source'], 0.9))
            self.assertEqual((remote['source'], remote['support']), (unit['source'], 0.9))

    def test_remote_prompt_names_only_work_lines_for_the_domain(self):
        prompt = remote_matching.evidence_prompt(
            self.ANALYSIS, 'Biologist', {'units': [self.EDUCATION, self.WORK, self.GERMAN_WORK], 'roles': []})
        self.assertIn('only lines 1, 2;', prompt)

    def test_stored_evidence_citing_a_degree_earns_no_field_points(self):
        analysis = posting(5)
        def result(source):
            return match_job_v3(JOB, PROFILE, analysis=analysis, evidence=evidence_for(analysis, 5, domain_source=source))
        self.assertNotIn('domain', signals(result('cv.education[0]')))
        self.assertGreater(signals(result('cv.experiences[0]'))['domain']['contribution'], 0)

    def test_declared_tenure_is_one_cv_line(self):
        self.assertEqual(profile_sources({'experience_years': 2.0}),
                         ((EXPERIENCE_YEARS_SOURCE, 'Years of relevant professional experience: 2'),))
        self.assertEqual([unit['source'] for unit in profile_units({'experience_years': 0})], [EXPERIENCE_YEARS_SOURCE])
        for value in (None, '', True, -1, float('nan')):
            self.assertEqual(profile_sources({'experience_years': value}), ())
        self.assertNotEqual(units_hash(units_source({'experience_years': 2})), units_hash(units_source({'experience_years': 8})))
        self.assertEqual(analysis_gate.profile_embedding_text({'experience_years': 2, 'summary': 'x'}),
                         analysis_gate.profile_embedding_text({'summary': 'x'}))

    def test_reranker_sees_tenure_for_years_requirements_only(self):
        tenure = {'source': EXPERIENCE_YEARS_SOURCE, 'text': 'Years of relevant professional experience: 2'}
        units = [{'source': 'skills', 'text': f'biology skill {index}'} for index in range(12)] + [tenure]
        source = {'units': units, 'roles': []}
        analysis = {'duties': [], 'requirements': [*self.ANALYSIS['requirements'],
                                                   {'text': 'Knowledge of biology', 'need': 'must', 'kind': 'skill'}]}
        seen = []

        def rerank(query, documents):
            seen.append(documents)
            return [0.1] * len(documents)

        compute_evidence(analysis, '', source, embed_units(source, self.embed), embed=self.embed, rerank=rerank)
        self.assertIn(tenure['text'], seen[0])
        self.assertNotIn(tenure['text'], seen[1])
        self.assertTrue(all(len(documents) == CANDIDATES_PER_ITEM for documents in seen))

    def test_similarity_matching_cannot_use_tenure_as_proof_of_a_minimum(self):
        source = {'units': [{'source': EXPERIENCE_YEARS_SOURCE, 'text': 'biology: 1'}, self.WORK], 'roles': []}
        result = compute_evidence(self.ANALYSIS, '', source, embed_units(source, self.embed), embed=self.embed, rerank=None)
        self.assertEqual(result['items'][0]['source'], 'cv.experiences[0]')


class SeniorityJumpTests(unittest.TestCase):
    def test_junior_to_senior_costs_visible_points_and_matching_levels_cost_none(self):
        analysis = posting(5)
        def result(title):
            return match_job_v3({**JOB, 'title': title}, PROFILE, analysis=analysis, evidence=evidence_for(analysis, 5))
        senior = result('Senior Product Manager')
        self.assertTrue(-8.0 <= signals(senior)['penalty:seniority']['contribution'] <= -6.0)
        self.assertTrue(senior['eligible'])
        for title in ('Junior Product Manager', 'Product Manager'):
            self.assertNotIn('penalty:seniority', signals(result(title)))
        self.assertEqual(seniority_penalty({'title': 'Lead Product Manager'}, {'seniority_levels': ['senior']})['amount'], 4.0)


def axis(index):
    return [float(position == index) for position in range(384)]


class PairFeedbackTests(unittest.TestCase):
    def test_pairs_without_two_examples_or_similarity_get_no_feedback(self):
        one = JourneyFeedback({1: feedback_centroids([('not_interested', axis(0))])}, {5: axis(0)})
        two = JourneyFeedback({1: feedback_centroids([('not_interested', axis(0))] * 2)}, {5: axis(0), 6: axis(1)})
        self.assertEqual(one.for_pair(1, 5), PairFeedback())
        self.assertEqual(two.for_pair(1, 5).points, -FEEDBACK_MAX_POINTS)
        self.assertEqual(two.for_pair(1, 6), PairFeedback())
        self.assertEqual(two.for_pair(2, 5), PairFeedback())
        self.assertEqual(two.for_pair(1, 7), PairFeedback())

    def test_fingerprint_follows_the_centroid(self):
        first, same, other = (feedback_centroids(rows) for rows in (
            [('open', axis(0)), ('open', axis(1))], [('open', axis(1)), ('open', axis(0))], [('open', axis(0))] * 2))
        self.assertEqual(first.fingerprint, same.fingerprint)
        self.assertNotEqual(first.fingerprint, other.fingerprint)
        self.assertIsNone(feedback_centroids([('open', axis(0))]).fingerprint)


class JourneyFeedbackDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        self.addCleanup(self.engine.dispose)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        self.enterContext(mock.patch.object(job_search, 'SessionLocal', self.factory))
        self.enterContext(mock.patch.object(job_search, 'FEEDBACK_CHECK_SECONDS', 0.0))
        self.enterContext(mock.patch.dict(job_search._FEEDBACK_CLOCK, {'next_check': 0.0}))
        analysis = {**posting(5), 'lines': []}
        digest = result_hash('test', analysis)
        with self.factory.begin() as session:
            profile = models.UserProfile(name='Applicant', preferences={'desired_roles': ['Product Manager']})
            feed = models.JobFeed(company=models.Company(source='test', source_id='one', name='Employer'),
                                  provider='rss', status='parsed', feed_url='https://example.test/jobs')
            jobs = [models.Job(feed=feed, external_id=str(index), title='Product Manager', is_remote=True,
                               url=f'https://example.test/jobs/{index}') for index in range(6)]
            session.add_all([profile, *jobs])
            session.flush()
            self.profile_id, self.job_ids = profile.id, [job.id for job in jobs]
            for index, job_id in enumerate(self.job_ids):
                session.add(models.JobAnalysis(job_id=job_id, version='test', source_hash='source', result_hash=digest,
                                               status='ok', payload=analysis))
                session.add(models.MatchEvidence(
                    profile_id=self.profile_id, job_id=job_id, version='test', analysis_hash=digest, units_hash='units',
                    payload=evidence_for(analysis, 3, support=0.8)))
                session.add(models.SemanticSearchDocument(
                    entity_type='job', entity_id=job_id, content_hash='hash', model_revision=MODEL_KEY,
                    embedding=axis(0 if index < 4 else 1)))
            source_changes.jobs_changed(session, self.job_ids)
        self.settle()

    def settle(self):
        for _ in range(40):
            if not (job_search.refresh_profile_match_indexes_once() or job_search.refresh_dirty_job_matches_once()):
                return
        self.fail('Matching never became idle')

    def react(self, status, *indexes):
        with self.factory.begin() as session:
            for index in indexes:
                row = session.scalar(select(models.JobApplication).where(
                    models.JobApplication.profile_id == self.profile_id,
                    models.JobApplication.job_id == self.job_ids[index]))
                if row is None:
                    row = models.JobApplication(profile_id=self.profile_id, job_id=self.job_ids[index])
                    session.add(row)
                row.status, row.auto_created = status, False

    def rows(self):
        with self.factory() as session:
            return [session.get(models.ProfileJobMatch, (self.profile_id, job_id)) for job_id in self.job_ids]

    def scores(self):
        return [row.match_score for row in self.rows()]

    def feedback_entry(self, row):
        return next((entry for entry in row.explanation['explanation'] if entry['signal'] == FEEDBACK_SIGNAL), None)

    def writes(self, action):
        statements = []

        def record(_connection, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
                statements.append(statement)

        event.listen(self.engine, 'before_cursor_execute', record)
        try:
            action()
        finally:
            event.remove(self.engine, 'before_cursor_execute', record)
        return statements

    def test_two_dismissals_lower_similar_stored_matches_and_undo_restores_them(self):
        before = self.scores()
        self.react('not_interested', 0)
        self.assertEqual(self.writes(self.settle), [])
        self.react('not_interested', 1)
        self.settle()
        after = self.rows()
        for index in range(4):
            self.assertEqual(after[index].match_score, before[index] - int(FEEDBACK_MAX_POINTS))
            self.assertEqual(self.feedback_entry(after[index])['contribution'], -FEEDBACK_MAX_POINTS)
            self.assertTrue(after[index].explanation['eligible'])
        for index in (4, 5):
            self.assertEqual(after[index].match_score, before[index])
            self.assertIsNone(self.feedback_entry(after[index]))
        self.assertEqual(self.writes(self.settle), [])
        self.react('new', 0, 1)
        self.settle()
        self.assertEqual(self.scores(), before)

    def test_progressed_applications_raise_similar_matches(self):
        before = self.scores()
        self.react('interview', 0, 1)
        self.settle()
        self.assertEqual(self.scores()[2:4], [score + int(FEEDBACK_MAX_POINTS) for score in before[2:4]])

    def test_interrupted_sweep_resumes_from_its_committed_page(self):
        before = self.scores()
        self.react('not_interested', 0, 1)
        with mock.patch.object(job_search, '_MATCH_WORK_PAGE_SIZE', 2):
            self.assertTrue(job_search.refresh_profile_match_indexes_once())
            with mock.patch.object(job_search, 'utcnow', side_effect=[models.utcnow(), RuntimeError('stopped')]):
                with self.assertRaises(RuntimeError):
                    job_search.refresh_profile_match_indexes_once()
            changed = [now != old for now, old in zip(self.scores(), before)]
            self.assertEqual(changed, [True, True, False, False, False, False])
            with self.factory() as session:
                self.assertEqual(session.get(models.ProfileMatchProgress, self.profile_id).cursor, self.job_ids[1])
            with mock.patch.object(job_search, 'compute_match', wraps=job_search.compute_match) as computed:
                self.settle()
            self.assertEqual([call.args[0].id for call in computed.call_args_list], self.job_ids[2:4])
        self.assertEqual([now != old for now, old in zip(self.scores(), before)], [True] * 4 + [False] * 2)

    def test_feedback_is_loaded_once_per_batch_and_checks_are_throttled(self):
        self.react('not_interested', 0, 1)
        statements = []

        def record(_connection, _cursor, statement, *_args):
            if 'semantic_search_documents' in statement:
                statements.append(statement)

        with self.factory() as session:
            event.listen(self.engine, 'before_cursor_execute', record)
            try:
                job_search._refresh_application_matches_for_jobs(session, self.job_ids, verify_sources=True)
            finally:
                event.remove(self.engine, 'before_cursor_execute', record)
        self.assertEqual(len(statements), 2)
        with mock.patch.dict(job_search._FEEDBACK_CLOCK, {'next_check': float('inf')}), \
                mock.patch.object(job_search, 'load_feedback_centroids', side_effect=AssertionError):
            self.assertFalse(job_search.refresh_profile_match_indexes_once())

    def test_page_fallback_scores_match_the_stored_scores(self):
        self.react('not_interested', 0, 1)
        self.settle()
        with self.factory() as session:
            job, profile = session.get(models.Job, self.job_ids[2]), session.get(models.UserProfile, self.profile_id)
            computed = match_compute.compute_match(job, profile)
        self.assertEqual(computed['score'], self.scores()[2])


if __name__ == '__main__':
    unittest.main()
