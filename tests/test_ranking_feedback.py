"""Journey feedback ranking, provider-consistent reuse, fair profile scheduling and SIGTERM drain."""
import math
import os
import signal
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from hiring_scraper.app import analysis_gate as gate
from hiring_scraper.app import job_analysis_worker as worker
from hiring_scraper.app import profile_match_worker
from hiring_scraper.app.models import JobAnalysis, MatchEvidence, ProfileEvidenceUnits, Job
from hiring_scraper.matching_v3 import match_job_v3
from hiring_scraper.matching_v3.score import FEEDBACK_MAX_POINTS, FEEDBACK_SIGNAL, clamp_feedback_points

from test_matching_v3 import ANALYSIS, JOB, PROFILE, evidence


def axis(index: int, size: int = 4, scale: float = 1.0) -> list[float]:
    return [scale if position == index else 0.0 for position in range(size)]


class FeedbackCentroidTests(unittest.TestCase):
    def test_single_example_is_noise_and_two_make_a_normalised_centroid(self):
        one = gate.feedback_centroids([('open', axis(0))])
        self.assertFalse(one.active)
        self.assertEqual((one.positive_count, one.negative_count), (1, 0))

        two = gate.feedback_centroids([('open', axis(0, scale=3.0)), ('interview', axis(1))])
        self.assertTrue(two.active)
        self.assertIsNone(two.negative)
        self.assertAlmostEqual(math.sqrt(sum(x * x for x in two.positive)), 1.0)
        # Interview counts double: the centroid leans towards it.
        self.assertGreater(two.positive[1], two.positive[0])
        self.assertAlmostEqual(two.positive[1] / two.positive[0], 2.0)

    def test_employer_or_closure_outcomes_and_new_rows_are_not_taste(self):
        centroids = gate.feedback_centroids([
            ('rejected', axis(0)), ('closed', axis(0)), ('new', axis(0)), ('new', axis(1)),
            ('not_interested', axis(2)),
        ])
        self.assertFalse(centroids.active)
        self.assertEqual((centroids.positive_count, centroids.negative_count), (0, 1))
        both = gate.feedback_centroids([('not_interested', axis(2)), ('not_interested', axis(2)),
                                        ('open', [0.0, 0.0, 0.0, 0.0]), ('open', None)])
        self.assertIsNone(both.positive)  # Empty vectors do not count as samples.
        self.assertEqual(both.negative, tuple(axis(2)))

    def test_vectors_of_another_dimension_are_never_mixed(self):
        centroids = gate.feedback_centroids([('open', axis(0)), ('open', [1.0, 0.0]), ('open', axis(1))])
        self.assertEqual(centroids.positive_count, 2)
        self.assertEqual(len(centroids.positive), 4)

    def test_adjustment_is_bounded_and_neutral_below_the_threshold(self):
        liked = gate.feedback_centroids([('open', axis(0)), ('accepted', axis(0))])
        disliked = gate.feedback_centroids([('not_interested', axis(1)), ('not_interested', axis(1))])
        mixed = gate.feedback_centroids([('open', axis(0)), ('open', axis(0)),
                                         ('not_interested', axis(1)), ('not_interested', axis(1))])
        self.assertEqual(gate.feedback_adjustment(axis(0), liked), gate.FEEDBACK_MAX_PRERANK)
        self.assertEqual(gate.feedback_adjustment(axis(1), disliked), -gate.FEEDBACK_MAX_PRERANK)
        self.assertEqual(gate.feedback_adjustment(axis(2), mixed), 0.0)  # Unrelated posting: no nudge.
        self.assertEqual(gate.feedback_adjustment(axis(1), liked), 0.0)
        self.assertEqual(gate.feedback_adjustment(axis(0), gate.FeedbackCentroids()), 0.0)
        self.assertEqual(gate.feedback_adjustment(None, liked), 0.0)
        self.assertEqual(gate.feedback_adjustment(axis(0), None), 0.0)
        # Just above neutral: a small, proportional nudge.
        near = [0.9, math.sqrt(1 - 0.81), 0.0, 0.0]
        self.assertAlmostEqual(gate.feedback_adjustment(near, liked),
                               gate.FEEDBACK_GAIN * (0.9 - gate.FEEDBACK_NEUTRAL_SIMILARITY))

    def test_prerank_score_default_is_unchanged_and_feedback_is_clamped(self):
        roles = [[('Product Owner', 1.0)]]
        base = gate.prerank_score(0.82, 'Product Owner', roles)
        self.assertAlmostEqual(base, 0.82 + gate.TITLE_BOOST)
        self.assertAlmostEqual(gate.prerank_score(0.82, 'Product Owner', roles, 0.02), base + 0.02)
        self.assertAlmostEqual(gate.prerank_score(0.82, 'Product Owner', roles, 1.0), base + gate.FEEDBACK_MAX_PRERANK)
        self.assertAlmostEqual(gate.prerank_score(0.82, 'Product Owner', roles, -1.0), base - gate.FEEDBACK_MAX_PRERANK)
        self.assertAlmostEqual(gate.prerank_score(0.82, 'Product Owner', roles, float('nan')), base)
        self.assertLess(gate.FEEDBACK_MAX_PRERANK, gate.TITLE_BOOST)

    def test_score_points_map_the_prerank_bound_to_the_score_bound(self):
        self.assertEqual(gate.feedback_score_points(gate.FEEDBACK_MAX_PRERANK), FEEDBACK_MAX_POINTS)
        self.assertEqual(gate.feedback_score_points(-1.0), -FEEDBACK_MAX_POINTS)
        self.assertEqual(gate.feedback_score_points(0.0), 0.0)


class ScoreFeedbackTests(unittest.TestCase):
    def test_default_leaves_the_score_and_ledger_untouched(self):
        plain = match_job_v3(JOB, PROFILE, analysis=ANALYSIS, evidence=evidence(0.6, 0.3, 0.5, 0.4))
        explicit = match_job_v3(JOB, PROFILE, analysis=ANALYSIS, evidence=evidence(0.6, 0.3, 0.5, 0.4),
                                feedback_adjustment=0.0)
        self.assertEqual(plain, explicit)
        self.assertNotIn(FEEDBACK_SIGNAL, [entry['signal'] for entry in plain['explanation']])

    def test_feedback_is_added_after_calibration_and_clamped(self):
        args = (JOB, PROFILE)
        kwargs = {'analysis': ANALYSIS, 'evidence': evidence(0.6, 0.3, 0.5, 0.4)}
        plain = match_job_v3(*args, **kwargs)
        boosted = match_job_v3(*args, **kwargs, feedback_adjustment=4.0)
        capped = match_job_v3(*args, **kwargs, feedback_adjustment=50.0)
        lowered = match_job_v3(*args, **kwargs, feedback_adjustment=-50.0)
        self.assertEqual(boosted['score'], min(100, plain['score'] + 4))
        self.assertEqual(capped['score'], min(100, plain['score'] + int(FEEDBACK_MAX_POINTS)))
        self.assertEqual(lowered['score'], max(0, plain['score'] - int(FEEDBACK_MAX_POINTS)))
        # The raw (pre-calibration) ledger total is unchanged: calibration never amplifies feedback.
        self.assertEqual(boosted['calibration']['raw'], plain['calibration']['raw'])
        entry = next(entry for entry in boosted['explanation'] if entry['signal'] == FEEDBACK_SIGNAL)
        self.assertEqual(entry['contribution'], 4.0)
        self.assertEqual(clamp_feedback_points('bad'), 0.0)
        self.assertEqual(clamp_feedback_points(float('inf')), 0.0)


class PrerankFeedbackWiringTests(unittest.TestCase):
    def setUp(self):
        worker._PROFILE_CACHE.clear()
        worker._FEEDBACK_CACHE.update(loaded_at=None, centroids={})
        self.addCleanup(worker._PROFILE_CACHE.clear)
        self.addCleanup(worker._FEEDBACK_CACHE.update, loaded_at=None, centroids={})

    def test_feedback_lifts_and_lowers_queued_postings_and_is_cached(self):
        profile = SimpleNamespace(id=3, source_version=1, created_at=1, updated_at=1, preferences={},
                                  matching_preferences={'desired_roles': ['Gardener']})
        jobs = [SimpleNamespace(id=job_id, title='Clerk', locations=[]) for job_id in (1, 2, 3)]
        session = mock.Mock()
        session.scalars.return_value.all.return_value = jobs
        centroids = {3: gate.feedback_centroids([('open', axis(0)), ('interview', axis(0)),
                                                 ('not_interested', axis(1)), ('not_interested', axis(1))]),
                     99: gate.feedback_centroids([('open', axis(2)), ('open', axis(2))])}  # Deleted profile.
        vectors = {1: axis(0), 2: axis(1), 3: axis(2)}
        with mock.patch.object(worker, '_profiles', return_value=[profile]), \
                mock.patch.object(worker, 'analysis_rule_out', return_value=None), \
                mock.patch.object(worker, 'load_feedback_centroids', return_value=centroids) as loaded, \
                mock.patch.object(worker, '_job_embeddings', return_value=vectors):
            first = worker._prerank_scores(session, {1: 0.82, 2: 0.82, 3: 0.82})
            second = worker._prerank_scores(session, {1: 0.82, 2: 0.82, 3: 0.82})
        self.assertEqual(first, second)
        self.assertEqual(loaded.call_count, 1)  # Cached within the TTL.
        self.assertAlmostEqual(first[1], 0.82 + gate.FEEDBACK_MAX_PRERANK)
        self.assertAlmostEqual(first[2], 0.82 - gate.FEEDBACK_MAX_PRERANK)
        self.assertAlmostEqual(first[3], 0.82)  # Only current profiles' feedback applies.

    def test_no_feedback_skips_the_embedding_query_and_a_failure_degrades_to_none(self):
        profile = SimpleNamespace(id=3, source_version=1, created_at=1, updated_at=1, preferences={},
                                  matching_preferences={})
        session = mock.Mock()
        session.scalars.return_value.all.return_value = [SimpleNamespace(id=1, title='Clerk', locations=[])]
        with mock.patch.object(worker, '_profiles', return_value=[profile]), \
                mock.patch.object(worker, 'analysis_rule_out', return_value=None), \
                mock.patch.object(worker, 'load_feedback_centroids', side_effect=RuntimeError('db')), \
                mock.patch.object(worker, 'log_worker_failure'), \
                mock.patch.object(worker, '_job_embeddings') as embeddings:
            self.assertEqual(worker._prerank_scores(session, {1: 0.82}), {1: 0.82})
        embeddings.assert_not_called()
        session.rollback.assert_called_once()


class ProviderConsistencyTests(unittest.TestCase):
    def test_payload_provider_defaults_to_local(self):
        self.assertEqual(worker.payload_provider({'provider': 'luna'}), 'luna')
        self.assertEqual(worker.payload_provider({}), 'local')
        self.assertEqual(worker.payload_provider(None), 'local')
        with mock.patch.object(worker, '_luna_selected', side_effect=lambda injected: not injected):
            self.assertEqual(worker.active_provider(), 'luna')
            self.assertEqual(worker.active_provider(injected=True), 'local')

    def _session_with(self, stored_rows):
        session = mock.Mock()
        session.execute.side_effect = lambda _statement: iter(stored_rows)
        return session

    def test_identical_text_reuses_only_the_active_providers_analysis(self):
        lines = ['Title', 'Duty line', 'Requirement line']
        local_payload = {'lines': ['Other title', *lines[1:]], 'duties': [{'line': 1, 'text': 'Duty line'}],
                         'requirements': []}
        luna_payload = {**local_payload, 'provider': 'luna'}
        job = SimpleNamespace(id=10, feed_id=None, description='x')

        session = self._session_with([(1, local_payload)])
        self.assertIsNone(worker._reusable_payload(session, job, lines, ['t', 'd', 'r'], 'h', 'luna'))
        reused = worker._reusable_payload(session, job, lines, ['t', 'd', 'r'], 'h', 'local')
        self.assertEqual(reused['reused_from'], 1)
        self.assertNotIn('provider', reused)

        session = self._session_with([(2, luna_payload)])
        self.assertIsNone(worker._reusable_payload(session, job, lines, ['t', 'd', 'r'], 'h'))  # Default local.
        reused = worker._reusable_payload(session, job, lines, ['t', 'd', 'r'], 'h', 'luna')
        self.assertEqual((reused['reused_from'], reused['provider']), (2, 'luna'))

    def _evidence_session(self, evidence_payload):
        analysis = SimpleNamespace(status='ok', result_hash='a', payload={'duties': []})
        units = SimpleNamespace(source_hash='u', payload={}, vectors=b'')
        job = SimpleNamespace(is_active=True, title='Clerk')
        existing = SimpleNamespace(version=worker.EVIDENCE_VERSION, analysis_hash='a', units_hash='u',
                                   payload=evidence_payload)
        objects = {JobAnalysis: analysis, ProfileEvidenceUnits: units, Job: job, MatchEvidence: existing}
        session = mock.MagicMock()
        session.get.side_effect = lambda model, _key: objects[model]
        context = mock.MagicMock()
        context.__enter__.return_value = session
        return context, session

    def test_evidence_by_the_other_provider_is_recomputed_when_queued(self):
        def run(stored_payload, luna_active):
            context, session = self._evidence_session(stored_payload)
            computed = mock.Mock(return_value={'items': []})
            with mock.patch.object(worker, 'SessionLocal', return_value=context), \
                    mock.patch.object(worker, '_luna_selected', return_value=luna_active), \
                    mock.patch.object(worker, '_locked_request', return_value=None), \
                    mock.patch.object(worker, '_evidence', computed):
                worker._evidence_pair(1, 2, 't', embed_fn=None, rerank_fn=worker.rerank)
            return computed.call_count

        self.assertEqual(run({'items': []}, luna_active=False), 0)  # Current local evidence: dropped.
        self.assertEqual(run({'items': [], 'provider': 'luna'}, luna_active=True), 0)
        self.assertEqual(run({'items': []}, luna_active=True), 1)  # Local evidence while Luna runs.
        self.assertEqual(run({'items': [], 'provider': 'luna'}, luna_active=False), 1)

    def test_version_strings_stay_provider_free(self):
        # The API and source tracking compare these exactly; the provider lives in the payload.
        self.assertNotIn(':luna', worker.ANALYSIS_VERSION)
        self.assertNotIn(':luna', worker.EVIDENCE_VERSION)


class FairProfileSchedulingTests(unittest.TestCase):
    def test_interleave_takes_turns(self):
        self.assertEqual(worker.interleave([[1, 2, 3, 4], ['a'], ['x', 'y']], 5), [1, 'a', 'x', 2, 'y'])
        self.assertEqual(worker.interleave([[1, 2], []], 10), [1, 2])
        self.assertEqual(worker.interleave([], 3), [])

    def test_queued_pairs_round_robin_across_profiles(self):
        profiles = [SimpleNamespace(id=pid) for pid in (1, 2, 3)]
        inputs = {pid: {'digest': f'd{pid}', 'preferences': {}} for pid in (1, 2, 3)}
        backlog = {
            1: [(SimpleNamespace(id=job_id), f'q{job_id}') for job_id in range(100, 110)],
            2: [(SimpleNamespace(id=200), 'q200'), (SimpleNamespace(id=201), 'q201')],
            3: [(SimpleNamespace(id=300), 'q300')],
        }
        calls = iter([backlog[1], backlog[2], backlog[3]])
        session = mock.Mock()
        units_result = mock.Mock()
        units_result.all.return_value = [(1, 'd1'), (2, 'd2'), (3, 'd3')]
        session.execute.side_effect = [units_result, *(iter(rows) for rows in calls)]
        with mock.patch.object(worker, '_profiles', return_value=profiles), \
                mock.patch.object(worker, '_profile_inputs', side_effect=lambda p: inputs[p.id]):
            pairs = worker._queued_pairs(session, 6)
        self.assertEqual([(pid, job_id) for pid, job_id, _ in pairs],
                         [(1, 100), (2, 200), (3, 300), (1, 101), (2, 201), (1, 102)])
        self.assertEqual(pairs[1][2], 'q200')


class StopDrainTests(unittest.TestCase):
    def setUp(self):
        worker.STOP.clear()
        profile_match_worker.STOP.clear()
        self.addCleanup(worker.STOP.clear)
        self.addCleanup(profile_match_worker.STOP.clear)

    def test_sigterm_sets_the_stop_flag_and_a_second_signal_exits(self):
        previous = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in previous.items()])
        stop = threading.Event()
        self.assertTrue(worker.install_stop_handlers(stop))
        os.kill(os.getpid(), signal.SIGTERM)
        self.assertTrue(stop.wait(2))
        with self.assertRaises(SystemExit) as raised:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)

        match_stop = threading.Event()
        self.assertTrue(profile_match_worker.install_stop_handlers(match_stop))
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        self.assertTrue(match_stop.is_set())

    def test_handlers_are_only_installed_from_the_main_thread(self):
        results = []
        thread = threading.Thread(target=lambda: results.append(
            (worker.install_stop_handlers(threading.Event()),
             profile_match_worker.install_stop_handlers(threading.Event()))))
        thread.start()
        thread.join()
        self.assertEqual(results, [(False, False)])

    def test_analysis_loop_finishes_the_cycle_in_flight_then_exits(self):
        finished = []

        def cycle(**_kwargs):
            worker.STOP.set()  # SIGTERM arrives mid-cycle ...
            finished.append(True)  # ... and the cycle still completes.
            return True

        with mock.patch.object(worker, 'run_cycle', side_effect=cycle) as run, \
                mock.patch.object(worker, 'laptop_serving', return_value=False), \
                mock.patch.object(worker, 'prune_expired_queue_rows') as prune:
            worker.run_forever(prune_interval=0.0)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(finished, [True])
        prune.assert_not_called()  # No new maintenance once draining.

    def test_draining_run_cycle_starts_no_new_analysis_batch(self):
        worker.STOP.set()
        with mock.patch.object(worker, 'reset_backoff_on_route_change'), \
                mock.patch.object(worker, 'run_evidence_cycle', return_value=True), \
                mock.patch.object(worker, 'analyse_next_jobs') as analyse:
            self.assertTrue(worker.run_cycle())
        analyse.assert_not_called()

    def test_evidence_cycle_stops_between_stages(self):
        worker.STOP.set()
        with mock.patch.object(worker._STAGES['profile units'], 'run', return_value=False) as units, \
                mock.patch.object(worker, 'refresh_prerank_scores_once') as prerank:
            worker.run_evidence_cycle()
        units.assert_called_once()
        prerank.assert_not_called()

    def test_profile_match_loop_drains_and_exits(self):
        calls = []

        def index_stage():
            calls.append('index')
            profile_match_worker.STOP.set()
            return True

        with mock.patch.object(profile_match_worker, 'refresh_profile_match_indexes_once', side_effect=index_stage), \
                mock.patch.object(profile_match_worker, 'refresh_dirty_job_matches_once') as dirty, \
                mock.patch.object(profile_match_worker, 'prepare_once') as prepare:
            profile_match_worker.run_forever()
        self.assertEqual(calls, ['index'])
        dirty.assert_not_called()
        prepare.assert_not_called()

    def test_profile_match_cycle_pauses_only_when_idle_or_failing(self):
        with mock.patch.object(profile_match_worker, 'refresh_profile_match_indexes_once', return_value=1), \
                mock.patch.object(profile_match_worker, 'refresh_dirty_job_matches_once', return_value=0), \
                mock.patch.object(profile_match_worker, 'prepare_once'):
            self.assertFalse(profile_match_worker.run_cycle({}))
        with mock.patch.object(profile_match_worker, 'refresh_profile_match_indexes_once', return_value=0), \
                mock.patch.object(profile_match_worker, 'refresh_dirty_job_matches_once', return_value=0), \
                mock.patch.object(profile_match_worker, 'prepare_once'):
            self.assertTrue(profile_match_worker.run_cycle({}))


if __name__ == '__main__':
    unittest.main()
