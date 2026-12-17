import os
import tempfile
import unittest
from unittest import mock

from sqlalchemy import select

from hiring_scraper.app import analysis_gate, models, remote_matching
from hiring_scraper.app import job_analysis_worker as worker
from hiring_scraper.app.application_generation import MatchingModeSetting
from hiring_scraper.matching_v3 import match_job_v3
from hiring_scraper.matching_v3 import weights as W
from hiring_scraper.matching_v3.evidence import compute_evidence, embed_units, similarity_support, units_source
from hiring_scraper.matching_v3.static_analysis import static_analysis

LINES = ['Job title: Product Owner', 'Wir sind ein Softwarehaus in Karlsruhe.', 'Ihre Aufgaben',
         'Product Backlog pflegen und priorisieren', 'Stakeholder-Workshops moderieren und auswerten',
         'Ihr Profil', 'Erfahrung als Product Owner in agilen Teams', 'Sehr gute Deutschkenntnisse (C1)',
         'Kenntnisse in SQL sind von Vorteil und erwünscht', 'Was wir bieten', '30 Tage Urlaub und Jobrad für alle']
SCOPES = ['title', 'neutral', 'duties', 'duties', 'duties', 'requirements', 'requirements', 'requirements',
          'requirements', 'benefits', 'benefits']


def embed(texts, kind):
    words = ('backlog', 'workshop', 'product owner', 'sql', 'urlaub')
    return [[1.0] + [float(word in text.casefold()) for word in words] + [0.0] * 378 for text in texts]


class StaticAnalysisTests(unittest.TestCase):
    def test_posting_sections_become_duties_and_requirements_without_benefits(self):
        payload = static_analysis(LINES, SCOPES)
        self.assertEqual(payload['provider'], 'static')
        self.assertEqual([d['text'] for d in payload['duties']],
                         ['Product Backlog pflegen und priorisieren', 'Stakeholder-Workshops moderieren und auswerten'])
        requirements = {r['text']: (r['need'], r['kind']) for r in payload['requirements']}
        self.assertEqual(requirements['Erfahrung als Product Owner in agilen Teams'], ('must', 'other'))
        self.assertEqual(requirements['Sehr gute Deutschkenntnisse (C1)'], ('must', 'language'))
        self.assertEqual(requirements['Kenntnisse in SQL sind von Vorteil und erwünscht'], ('nice', 'other'))
        self.assertNotIn('30 Tage Urlaub und Jobrad für alle', str(payload['duties'] + payload['requirements']))
        self.assertNotIn('Ihr Profil', [d['text'] for d in payload['duties']])

    def test_posting_without_headings_scores_its_substantive_lines(self):
        lines = ['Job title: PO', 'Build Python services for payments.', 'Kontakt:', 'Ja']
        payload = static_analysis(lines, ['title', 'neutral', 'neutral', 'neutral'])
        self.assertEqual([d['text'] for d in payload['duties']], ['Build Python services for payments.'])
        self.assertEqual(payload['requirements'], [])


class StaticEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.profile = {'desired_roles': ['Product Owner'], 'skills': ['SQL'],
                        'summary': 'Product Owner who keeps the backlog ordered and runs workshops.'}
        self.source = units_source(self.profile)
        self.vectors = embed_units(self.source, embed)

    def test_similarity_replaces_the_reranker(self):
        evidence = compute_evidence(static_analysis(LINES, SCOPES), 'Product Owner', self.source, self.vectors,
                                    embed=embed, rerank=None)
        supports = [item['support'] for item in evidence['items']]
        self.assertTrue(all(0.0 <= value <= 1.0 for value in supports))
        self.assertTrue(any(value > 0 for value in supports))
        self.assertIsNotNone(evidence['role'])
        self.assertEqual(similarity_support(0.5), 0.0)
        self.assertEqual(similarity_support(0.99), 1.0)

    def test_a_given_reranker_is_still_used(self):
        reranked = compute_evidence(static_analysis(LINES, SCOPES), 'Product Owner', self.source, self.vectors,
                                    embed=embed, rerank=lambda query, docs: [0.5] * len(docs))
        self.assertEqual({item['support'] for item in reranked['items']}, {0.5})

    def test_static_evidence_uses_its_own_calibration(self):
        analysis = static_analysis(LINES, SCOPES)
        evidence = compute_evidence(analysis, 'Product Owner', self.source, self.vectors, embed=embed, rerank=None)
        job = {'title': 'Product Owner', 'description': '\n'.join(LINES[1:])}
        static = match_job_v3(job, self.profile, analysis=analysis, evidence={**evidence, 'provider': 'static'})
        local = match_job_v3(job, self.profile, analysis=analysis, evidence=evidence)
        self.assertEqual(static['calibration']['raw'], local['calibration']['raw'])
        self.assertNotEqual(W.STATIC_CALIBRATION_KNOTS, W.CALIBRATION_KNOTS)


class StaticModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {'RADIUS_CODEX_STATE_DIR': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_static_mode_is_always_ready_and_selectable_through_the_api(self):
        remote_matching.set_mode('static')
        self.assertEqual(remote_matching.status(), {'mode': 'static', 'ready': True, 'reason': ''})
        self.assertFalse(remote_matching.use_luna())
        self.assertEqual(MatchingModeSetting(mode='static').mode, 'static')

    def test_worker_routes_static_work_without_any_model(self):
        remote_matching.set_mode('static')
        self.assertEqual(worker.active_provider(), 'static')
        self.assertEqual(worker.analysis_parallel(), worker.STATIC_ANALYSIS_BATCH)
        self.assertEqual(worker._model_route(), ('static',))
        with mock.patch.object(worker.laptop_gpu, 'serving', return_value=True):
            self.assertFalse(worker.laptop_serving())
        with mock.patch.object(worker, 'analyse_lines', side_effect=AssertionError('no LLM in static mode')), \
                mock.patch.object(remote_matching, 'analyse_lines', side_effect=AssertionError('no Luna')):
            payload = worker._analyse(LINES, SCOPES, worker.analyse_lines)
        self.assertEqual(payload['provider'], 'static')

    def test_injected_test_models_keep_the_local_path(self):
        remote_matching.set_mode('static')
        self.assertEqual(worker.active_provider(injected=True), 'local')

    def test_leaving_static_mode_requeues_static_work_once(self):
        remote_matching.set_mode('static')
        with mock.patch.object(worker, '_ROUTE', None), mock.patch.object(worker, 'requeue_static_work') as requeue:
            worker.reset_backoff_on_route_change()
            remote_matching.set_mode('luna')
            self.assertTrue(worker.reset_backoff_on_route_change())
            requeue.assert_called_once_with()
            remote_matching.set_mode('local')
            worker.reset_backoff_on_route_change()
            requeue.assert_called_once_with()


class StaticEvaluationTests(unittest.TestCase):
    def test_static_mode_meets_its_quality_floor_on_the_public_set(self):
        from tests.eval import run
        with mock.patch.dict(os.environ, {'RADIUS_EVAL_PROVIDER': 'static'}):
            report = run.evaluate('v3', dataset='public', split='all')
        overall = report['overall']
        self.assertEqual(overall['count'], 71)
        self.assertGreaterEqual(overall['pairwise_auc'], 0.85)
        self.assertEqual(overall['hide_recall'], 1.0)
        self.assertEqual(overall['good_hidden_rate'], 0.0)
        self.assertLessEqual(overall['lang_visa_max_delta'], 5.0)
        self.assertGreaterEqual(overall['strong_reach_80'], 0.6)
        self.assertLessEqual(overall['max_value_share'], 0.1)


class StaticWorkerDatabaseTests(unittest.TestCase):
    def setUp(self):
        from tests.test_job_analysis_worker import JobAnalysisWorkerTests
        JobAnalysisWorkerTests.setUp(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {'RADIUS_CODEX_STATE_DIR': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def match(self, job_id):
        from tests.test_job_analysis_worker import JobAnalysisWorkerTests
        return JobAnalysisWorkerTests.match(self, job_id)

    def score_statically(self):
        from tests.test_job_analysis_worker import fake_embed
        remote_matching.set_mode('static')
        worker.refresh_profile_units_once(embed_fn=fake_embed)
        self.assertEqual(sorted(worker.analyse_next_jobs(worker.analysis_parallel())), sorted([self.near_id, self.far_id]))
        self.assertEqual(worker.refresh_evidence_once(embed_fn=fake_embed), 2)

    def test_static_mode_scores_queued_jobs_and_keeps_them_after_a_fresh_session(self):
        self.score_statically()
        with self.factory() as session:
            analysis = session.get(models.JobAnalysis, self.near_id)
            evidence = session.get(models.MatchEvidence, (self.profile_id, self.near_id))
            self.assertEqual((analysis.status, analysis.payload['provider']), ('ok', 'static'))
            self.assertEqual(evidence.payload['provider'], 'static')
            self.assertEqual(session.scalars(select(models.JobAnalysisQueue.job_id)).all(), [])
        result = self.match(self.near_id)
        self.assertFalse(result['pending'])
        self.assertIsInstance(result['score'], (int, float))

    def test_switching_back_to_a_model_requeues_static_work_but_not_model_work(self):
        from tests.test_job_analysis_worker import LLM_OUTPUT, fake_embed, fake_rerank
        self.score_statically()
        remote_matching.set_mode('local')
        with self.factory.begin() as session:
            session.add(models.JobAnalysisQueue(job_id=self.far_id, queued_at=models.utcnow()))
        self.assertEqual(worker.analyse_job(self.far_id, analyse=lambda lines: LLM_OUTPUT), self.far_id)
        worker.refresh_evidence_once(embed_fn=fake_embed, rerank_fn=fake_rerank)
        with self.factory.begin() as session:
            session.execute(models.MatchEvidenceQueue.__table__.delete())
        remote_matching.set_mode('static')
        worker.requeue_static_work()
        with self.factory() as session:
            self.assertEqual(session.scalars(select(models.JobAnalysisQueue.job_id)).all(), [])
        remote_matching.set_mode('luna')
        worker.requeue_static_work()
        with self.factory() as session:
            self.assertEqual(session.scalars(select(models.JobAnalysisQueue.job_id)).all(), [self.near_id])
            self.assertEqual(session.execute(select(models.MatchEvidenceQueue.profile_id,
                                                    models.MatchEvidenceQueue.job_id)).all(),
                             [(self.profile_id, self.near_id)])
            self.assertEqual(session.get(models.JobAnalysis, self.near_id).payload['provider'], 'static')
        self.assertFalse(self.match(self.near_id)['pending'])

    def test_opening_a_statically_scored_job_asks_the_selected_model_for_it(self):
        self.score_statically()
        with self.factory.begin() as session:
            self.assertFalse(analysis_gate.enqueue_priority_if_needed(session, self.near_id, is_active=True))
        remote_matching.set_mode('luna')
        with self.factory.begin() as session:
            self.assertTrue(analysis_gate.enqueue_priority_if_needed(session, self.near_id, is_active=True))
        with self.factory() as session:
            queued = session.get(models.JobAnalysisQueue, self.near_id)
            self.assertTrue(queued.priority)


if __name__ == '__main__':
    unittest.main()
