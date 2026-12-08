"""Cheap pre-rank signals and prompt trimming that decide what the LLM reads (no database)."""
import unittest

from hiring_scraper.app.analysis_gate import TITLE_BOOST, prerank_score, title_role_fit, title_roles
from hiring_scraper.app.models import UserProfile
from hiring_scraper.job_analysis import prompt_lines, prompt_messages

PROFILE = {
    'desired_roles': ['Product Owner', 'Projektleiter Produktion'],
    'secondary_roles': ['Business Analyst'],
    'excluded_terms': ['Head'],
    'cv_career_facts': {'experiences': [{'title': 'Data Analyst'}, {'title': 'Head of Operations'}]},
    'localized_content': {'en': {'desired_roles': ['Production Project Manager']}},
}


class TitleRoleFitTests(unittest.TestCase):
    def setUp(self):
        self.roles = title_roles(PROFILE)

    def fit(self, title):
        return title_role_fit(title, self.roles)

    def test_desired_secondary_and_past_titles_lift_by_source(self):
        self.assertEqual(self.fit('Senior Product Owner (m/w/d)'), 1.0)
        self.assertEqual(self.fit('Production Project Manager'), 1.0)  # localized desired role
        self.assertEqual(self.fit('Business Analyst Payments'), 0.85)
        self.assertEqual(self.fit('Data Analyst'), 0.7)
        self.assertGreater(self.fit('Senior Product Owner'), self.fit('Business Analyst'))

    def test_german_compounds_and_inflections_match(self):
        self.assertEqual(self.fit('Projektleiterin Produktionsanlauf'), 1.0)

    def test_one_generic_word_counts_little_and_unrelated_titles_nothing(self):
        self.assertEqual(self.fit('Product Designer'), 0.25)
        self.assertEqual(self.fit('CNC-Fräser (m/w/d)'), 0.0)
        self.assertEqual(self.fit('Lagerhelfer'), 0.0)

    def test_roles_find_titles_in_the_other_language(self):
        roles = [(role, 1.0) for role in ('Produktmanager', 'Requirements Manager', 'Technischer Projektmanager')]
        self.assertEqual(title_role_fit('Product Manager (m/w/d)', roles), 1.0)
        self.assertEqual(title_role_fit('Anforderungsmanagerin', roles), 1.0)
        self.assertEqual(title_role_fit('Technical Project Manager – Packaging', roles), 1.0)
        self.assertEqual(title_role_fit('Produktionsmitarbeiter', roles), 0.0)  # "produktion" is not "produkt"
        self.assertEqual(title_role_fit('Technischer Produktdesigner', roles), 0.25)  # one of two words

    def test_german_tab_roles_reach_matching_but_other_translations_do_not(self):
        profile = UserProfile(preferences={
            'desired_roles': ['Product Manager'],
            'localized_content': {'de': {'desired_roles': ['Anforderungsmanager'], 'summary': 'Deutsch'},
                                  'en': {'summary': 'English only'}}})
        preferences = profile.matching_preferences
        self.assertEqual(preferences['localized_content'], {'de': {'desired_roles': ['Anforderungsmanager']}})
        self.assertEqual(title_role_fit('Anforderungsmanager (m/w/d)', title_roles(preferences)), 1.0)

    def test_past_titles_with_excluded_terms_never_lift(self):
        self.assertEqual(self.fit('Head of Operations'), 0.0)

    def test_score_adds_the_best_profile_boost(self):
        self.assertAlmostEqual(prerank_score(0.83, 'Product Owner', [[], self.roles]), 0.83 + TITLE_BOOST)
        self.assertEqual(prerank_score(0.83, 'Product Owner', []), 0.83)


class PromptTrimTests(unittest.TestCase):
    def test_benefit_lines_are_left_out_but_numbering_is_kept(self):
        lines = ['Job title: Analyst', 'You analyse data.', 'We offer 30 days of vacation.', 'You know SQL.']
        scopes = ['title', 'duties', 'benefits', 'requirements']
        self.assertEqual(prompt_lines(lines, scopes), [lines[0], lines[1], '', lines[3]])
        user = prompt_messages(prompt_lines(lines, scopes))[1]['content']
        self.assertEqual(user, '[0] Job title: Analyst\n[1] You analyse data.\n[3] You know SQL.')
        self.assertEqual(prompt_lines(lines, None), lines)


class QueuePriorityAndLifecycleTests(unittest.TestCase):
    def _sqlite_session_factory(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from hiring_scraper.app.models import JobApplication
        engine = create_engine('sqlite:///:memory:')
        JobApplication.__table__.create(engine)
        self.addCleanup(engine.dispose)
        return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def test_user_intent_job_exists_excludes_dismissed_and_terminal_statuses(self):
        from sqlalchemy import literal, select
        from hiring_scraper.app.analysis_gate import (
            DISMISSED_APPLICATION_STATUSES,
            user_intent_job_exists,
        )
        from hiring_scraper.app.models import JobApplication

        factory = self._sqlite_session_factory()
        with factory.begin() as session:
            # Active intent statuses should match.
            session.add(JobApplication(profile_id=1, job_id=101, status='open', auto_created=False))
            session.add(JobApplication(profile_id=1, job_id=102, status='waiting_for_reply', auto_created=False))
            # Auto-created 'new' should NOT count as user intent.
            session.add(JobApplication(profile_id=1, job_id=103, status='new', auto_created=True))
            # Dismissed / terminal statuses must NOT count as user intent.
            for offset, status in enumerate(DISMISSED_APPLICATION_STATUSES, start=104):
                session.add(JobApplication(profile_id=1, job_id=offset, status=status, auto_created=False))

        with factory() as session:
            self.assertTrue(session.scalar(select(user_intent_job_exists(literal(101)))))
            self.assertTrue(session.scalar(select(user_intent_job_exists(literal(102)))))
            self.assertFalse(session.scalar(select(user_intent_job_exists(literal(103)))))
            for job_id in range(104, 104 + len(DISMISSED_APPLICATION_STATUSES)):
                self.assertFalse(session.scalar(select(user_intent_job_exists(literal(job_id)))), job_id)

    def test_reopen_job_applications_restores_only_auto_closed_rows(self):
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import select
        from hiring_scraper.app.applications import (
            MISSING_COMPLETE_SCANS_TO_CLOSE,
            close_job_applications,
            reopen_job_applications,
        )
        from hiring_scraper.app.models import JobApplication

        self.assertEqual(MISSING_COMPLETE_SCANS_TO_CLOSE, 2)
        t0 = datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc)
        t_close = t0 + timedelta(hours=6)
        t_manual = t0 + timedelta(hours=8)
        t_reopen = t0 + timedelta(hours=12)

        factory = self._sqlite_session_factory()
        with factory.begin() as session:
            session.add_all([
                JobApplication(profile_id=1, job_id=50, status='open', created_at=t0, updated_at=t0),
                JobApplication(profile_id=2, job_id=50, status='waiting_for_reply', created_at=t0, updated_at=t0),
                JobApplication(profile_id=3, job_id=50, status='accepted', created_at=t0, updated_at=t0),
                JobApplication(profile_id=4, job_id=50, status='rejected', previous_status='open',
                               created_at=t0, updated_at=t0),
                JobApplication(profile_id=5, job_id=50, status='open', created_at=t0, updated_at=t0),
            ])
        with factory.begin() as session:
            close_job_applications(session, [50], t_close)
        # User manually changes profile 5 after closure; reopen must respect the manual edit.
        with factory.begin() as session:
            manual = session.scalar(select(JobApplication).where(JobApplication.profile_id == 5))
            manual.status = 'not_interested'
            manual.updated_at = t_manual
        with factory.begin() as session:
            reopen_job_applications(session, {50: t_close}, t_reopen)
        with factory() as session:
            by_profile = {row.profile_id: row for row in session.scalars(select(JobApplication)).all()}
            self.assertEqual((by_profile[1].status, by_profile[1].previous_status), ('open', None))
            self.assertEqual((by_profile[2].status, by_profile[2].previous_status), ('waiting_for_reply', None))
            self.assertEqual(by_profile[3].status, 'accepted')
            # Pre-existing manual rejection had updated_at == t0 != t_close so it stays rejected.
            self.assertEqual(by_profile[4].status, 'rejected')
            # User manual override after closure stays not_interested.
            self.assertEqual(by_profile[5].status, 'not_interested')

    def test_foreign_country_pattern_includes_german_country_names(self):
        from hiring_scraper.app.analysis_gate import RULE_OUT_VERSION, _FOREIGN_COUNTRY
        self.assertEqual(RULE_OUT_VERSION, 'rule-out-2')
        for token in ('österreich', 'schweiz', 'frankreich', 'polen', 'niederlande', 'tschechien', 'spanien'):
            self.assertIn(token, _FOREIGN_COUNTRY)


class PrerankRecallAndThroughputTests(unittest.TestCase):
    def test_profile_embedding_text_reaches_later_work_history_within_the_e5_window(self):
        from hiring_scraper.app.analysis_gate import PROFILE_EMBEDDING_CHARS, profile_embedding_text
        experiences = [{'title': f'Role {index}', 'description': f'Worked on field {index}. ' * 40}
                       for index in range(5)]
        text = profile_embedding_text({**PROFILE, 'skills': ['SQL', 'Jira'], 'summary': 'Product person. ' * 60,
                                       'cv_career_facts': {'experiences': experiences}})
        self.assertLessEqual(len(text), PROFILE_EMBEDDING_CHARS)
        self.assertGreater(len(text), 900)
        self.assertTrue(text.startswith('Target roles: Product Owner'))
        for index in range(4):  # Each past role is represented, not only the first one.
            self.assertIn(f'Worked on field {index}', text)
        self.assertNotIn('..', text)

    def test_prerank_reuses_cached_profile_inputs_and_writes_one_statement(self):
        from types import SimpleNamespace
        from unittest import mock
        from hiring_scraper.app import job_analysis_worker as worker

        profile = SimpleNamespace(id=7, source_version=1, created_at=1, updated_at=1, preferences={},
                                  matching_preferences=PROFILE)
        jobs = [SimpleNamespace(id=index, title='Product Owner', locations=[]) for index in range(1, 4)]
        session = mock.Mock()
        session.scalars.return_value.all.return_value = jobs
        worker._PROFILE_CACHE.clear()
        self.addCleanup(worker._PROFILE_CACHE.clear)
        with mock.patch.object(worker, '_profiles', return_value=[profile]), \
                mock.patch.object(worker, 'analysis_rule_out', return_value=None), \
                mock.patch.object(worker, '_feedback_centroids', return_value={}), \
                mock.patch.object(worker, 'units_source', wraps=worker.units_source) as parsed:
            first = worker._prerank_scores(session, {1: 0.9, 2: 0.85, 3: 0.5})
            second = worker._prerank_scores(session, {1: 0.9, 2: 0.85, 3: 0.5})
        self.assertEqual(first, second)
        self.assertEqual(parsed.call_count, 1)  # The profile is parsed once, not per batch or job.

        rows = [SimpleNamespace(job_id=job_id, queued_at=f't{job_id}', max_sim=sim,
                                vector_indexed_at=f'indexed{job_id}', vector_hash=f'vector{job_id}')
                for job_id, sim in ((1, 0.9), (2, 0.85), (3, 0.5))]
        writer = mock.Mock()
        worker._store_prerank_scores(writer, rows, first, 'hash')
        self.assertEqual(writer.execute.call_count, 1)
        statement, params = writer.execute.call_args.args
        self.assertIn('UPDATE job_analysis_queue', str(statement))
        self.assertIn('q.queued_at = v.queued_at', str(statement))
        self.assertEqual((params['j2'], params['q2'], params['s2'], params['r2']), (3, 't3', first[3], 0.5))
        worker._store_prerank_scores(writer, [], {}, 'hash')
        self.assertEqual(writer.execute.call_count, 1)


if __name__ == '__main__':
    unittest.main()
