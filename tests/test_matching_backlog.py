import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from hiring_scraper.app import job_analysis_worker as worker
from hiring_scraper.app import matching_budget as budget
from hiring_scraper.matching_v3.evidence import units_hash


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'RADIUS_LUNA_USAGE_LIMIT_PERCENT': '97',
                                                 'RADIUS_LUNA_PRIORITY_PERCENT': '85'}))

    def test_either_window_can_protect_application_capacity(self):
        for short, long, level in [(84, 84, 'normal'), (85, 5, 'priority'), (4, 96, 'priority'),
                                   (97, 30, 'paused'), (0, 100, 'paused')]:
            value = budget.classify(dict(available=True, allowed=max(short, long) < 100,
                                         used_percent=short, long_used_percent=long))
            self.assertEqual(value.mode, level)
        self.assertEqual(budget.classify({'available': False}).mode, 'paused')

    def test_refresh_after_cached_pause_and_local_does_not_read_quota(self):
        monitor = budget.Monitor()
        with patch.object(budget.codex_runtime, 'subscription_usage', side_effect=[
                dict(available=True, allowed=True, used_percent=98, long_used_percent=20),
                dict(available=True, allowed=True, used_percent=1, long_used_percent=20)]) as usage:
            self.assertEqual(monitor.check(False, 0).mode, 'normal')
            usage.assert_not_called()
            self.assertEqual(monitor.check(True, 0).mode, 'paused')
            self.assertEqual(monitor.check(True, 5).mode, 'paused')
            self.assertEqual(monitor.check(True, 61).mode, 'normal')
            self.assertEqual(usage.call_count, 2)

    def test_worker_health_interruption_and_recovery(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'RADIUS_CODEX_STATE_DIR': directory}))
        now = datetime.now(timezone.utc)
        self.assertIsNone(budget.health(now))
        budget.publish(budget.Budget('paused', 'quota'), [], now)
        self.assertEqual(budget.health(now)['reason'], 'quota')
        self.assertTrue(budget.health(now + timedelta(minutes=15))['stale'])
        budget.publish(budget.Budget(), ['evidence'], now)
        self.assertEqual(budget.health(now)['backoff'], ['evidence'])

    def test_paused_worker_still_refreshes_local_inputs(self):
        with patch.object(worker, 'refresh_profile_units_once', return_value=True) as local, \
                patch.object(worker, 'refresh_prerank_scores_once', return_value=0), \
                patch.object(worker, 'refresh_evidence_once') as evidence, \
                patch.object(worker, 'analyse_next_jobs') as analysis:
            self.assertTrue(worker.run_cycle(budget=budget.Budget('paused', 'quota')))
        local.assert_called_once()
        evidence.assert_not_called()
        analysis.assert_not_called()


class QueueTests(unittest.TestCase):
    def test_priority_uses_intent_role_similarity_and_age_and_keeps_unknowns(self):
        now = datetime.now(timezone.utc)
        roles = [('Product Manager', 1.0)]
        def row(i, title, days=0, sim=None, intent=False):
            return SimpleNamespace(id=i, title=title, first_seen_at=now-timedelta(days=days),
                                   date_posted=None, intent=intent, similarity=sim, queued_at=now)
        rows = [row(6,'Unrelated'), row(5,'Unrelated',sim=.83), row(4,'Product Manager',30,.84),
                row(3,'Produktmanager',sim=.84), row(2,'Unknown',intent=True)]
        ranked = worker.rank_evidence(rows, roles, now, priority_only=False)
        self.assertEqual(ranked[0].id,2)
        self.assertLess(ranked.index(rows[3]), ranked.index(rows[2]))
        self.assertLess(ranked.index(rows[1]), ranked.index(rows[0]))
        self.assertEqual(len(ranked),5)
        priority = worker.rank_evidence(rows, roles, now, priority_only=True)
        self.assertIn(rows[3],priority)
        self.assertNotIn(rows[0],priority)

    def test_role_change_reuses_duties_only_for_same_source_and_analysis(self):
        old = {'units':[{'text':'Verified task','source':'summary'}], 'roles':['Analyst']}
        source = worker.with_role_history({**old, 'roles':['Analyst','Engineer']},
                                          SimpleNamespace(payload=old, source_hash=units_hash(old),
                                                          version=worker.UNITS_VERSION))
        evidence = SimpleNamespace(analysis_hash='same', units_hash=units_hash(old),
                                   version=worker.EVIDENCE_VERSION,
                                   payload={'provider':'luna','items':[{'ref':'d1'}],
                                            'role':{'role':'Analyst','support':.88}})
        result = worker.reusable_duties(evidence,'same',source,'luna')
        self.assertEqual(result['items'], evidence.payload['items'])
        self.assertIsNone(worker.reusable_duties(evidence,'changed',source,'luna'))
        self.assertIsNone(worker.reusable_duties(evidence,'same',source,'local'))
        changed = worker.with_role_history({'units':[], 'roles':['Analyst']},
                                           SimpleNamespace(payload=old,source_hash=units_hash(old),
                                                           version=worker.UNITS_VERSION))
        self.assertIsNone(worker.reusable_duties(evidence,'same',changed,'luna'))
        with patch.object(worker,'_evidence') as model:
            self.assertEqual(worker.refresh_role(result, {}, 'Analyst', source, worker.embed, worker.rerank), result)
            model.assert_not_called()
            model.return_value={'role':{'role':'Engineer','support':.91}}
            updated=worker.refresh_role(result, {}, 'Engineer', source, worker.embed, worker.rerank)
            self.assertEqual(model.call_args.args[2]['units'],[])
            self.assertEqual(updated['role']['role'],'Engineer')
            self.assertEqual(updated['items'],result['items'])
