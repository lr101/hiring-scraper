"""PostgreSQL tests for bounded background cleanup and its protection invariants."""
from __future__ import annotations

from datetime import timedelta
import os
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    application_documents_v2 as documents,
    application_preparation_queue as prep_queue,
    cleanup,
    profile_match_worker,
    worker as feed_worker,
)
from hiring_scraper.app.application_pdf import RenderResult
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationDocumentRender,
    ApplicationMomentumEvent,
    ApplicationPreparationTask,
    ApplicationRenderTask,
    AutoApplyNotifiedJob,
    AutoApplySendReceipt,
    Company,
    DiscoveryJob,
    DiscoveryJobCompany,
    DiscoveryRun,
    Job,
    JobAnalysis,
    JobAnalysisQueue,
    JobApplication,
    JobApplicationDeduplicationArchive,
    JobFeed,
    JobLocation,
    JobLocationScopeDirty,
    JobSearchResult,
    JobSearchSnapshot,
    JobSearchState,
    JobVacancyGroup,
    JobVacancyIdentity,
    MatchDirtyJob,
    MatchEvidence,
    MatchEvidenceQueue,
    ProfileJobMatch,
    ScanRun,
    SemanticSearchDocument,
    SemanticSearchRefresh,
    UserProfile,
    utcnow,
)
from hiring_scraper.semantic_matching import MODEL_KEY
from tests import pg


def _sample_cv_body() -> dict:
    return {
        'schema_version': 1,
        'language': 'en',
        'template': 'classic-serif-v1',
        'page_format': 'a4',
        'header': {
            'name': 'Jane Applicant',
            'headline': {'id': 'u-headline', 'text': 'Software Engineer', 'origin': 'source'},
            'contacts': ['jane@example.test'],
        },
        'sections': [],
    }


class CleanupTests(unittest.TestCase):
    def setUp(self):
        cleanup.reset_cursors()
        self.engine = pg.engine(self)
        self.factory = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)
        self._patches = [
            patch.object(cleanup, 'SessionLocal', self.factory),
            patch.object(prep_queue, 'SessionLocal', self.factory),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(self._stop_patches)
        self.now = utcnow()
        with self.factory.begin() as session:
            self.company = Company(
                source='test',
                source_id='comp-1',
                name='Acme GmbH',
                website_url='https://acme.example.test',
                domain='acme.example.test',
                crawl_paused=False,
            )
            self.profile = UserProfile(name='Applicant', preferences={'desired_roles': ['Engineer']})
            session.add_all([self.company, self.profile])
            session.flush()
            self.feed = JobFeed(
                company_id=self.company.id,
                provider='rss',
                feed_url='https://acme.example.test/feed.xml',
                status='parsed',
                enabled=True,
            )
            session.add(self.feed)
            session.flush()
            self.company_id = self.company.id
            self.profile_id = self.profile.id
            self.feed_id = self.feed.id

    def _stop_patches(self):
        for p in reversed(self._patches):
            p.stop()
        self.engine.dispose()

    def _make_job(
        self,
        session,
        external_id: str,
        *,
        is_active: bool = False,
        closed_days_ago: int | None = 45,
        with_location: bool = True,
    ) -> Job:
        closed_at = None if is_active or closed_days_ago is None else self.now - timedelta(days=closed_days_ago)
        job = Job(
            feed_id=self.feed_id,
            external_id=external_id,
            title=f'Role {external_id}',
            url=f'https://acme.example.test/jobs/{external_id}',
            description='Build reliable services in Python and PostgreSQL.',
            is_active=is_active,
            closed_at=closed_at,
            first_seen_at=self.now - timedelta(days=60),
            last_seen_at=closed_at or self.now,
        )
        session.add(job)
        session.flush()
        if with_location:
            session.add(JobLocation(job_id=job.id, label='Berlin', country_code='DE'))
            session.flush()
        return job

    def test_old_closed_untouched_job_deleted_with_derived_rows_and_recent_active_kept(self):
        with self.factory.begin() as session:
            old_job = self._make_job(session, 'old-untouched', is_active=False, closed_days_ago=45)
            recent_job = self._make_job(session, 'recent-closed', is_active=False, closed_days_ago=5)
            active_job = self._make_job(session, 'active', is_active=True)

            # Attach derived rows + untouched auto-created 'new' application + AI-only doc
            session.add_all([
                JobApplication(profile_id=self.profile_id, job_id=old_job.id, status='new', auto_created=True),
                JobAnalysis(
                    job_id=old_job.id, version='v1', source_hash='h', result_hash='r', status='ok', payload={},
                ),
                MatchEvidence(
                    profile_id=self.profile_id, job_id=old_job.id, version='v1',
                    analysis_hash='r', units_hash='u', payload={},
                ),
                ProfileJobMatch(
                    profile_id=self.profile_id, job_id=old_job.id, match_score=70,
                    match_tier='recommended', match_uncertain=False,
                ),
                JobAnalysisQueue(job_id=old_job.id, queued_at=self.now),
                MatchEvidenceQueue(profile_id=self.profile_id, job_id=old_job.id, queued_at=self.now),
                MatchDirtyJob(job_id=old_job.id, revision='rev1', queued_at=self.now),
                ApplicationDocument(
                    profile_id=self.profile_id, job_id=old_job.id, kind='cv', version=1,
                    language='en', body=_sample_cv_body(), origin='ai',
                    created_at=self.now - timedelta(days=40),
                ),
                SemanticSearchDocument(
                    entity_type='job', entity_id=old_job.id, content_hash='h',
                    model_revision=MODEL_KEY, embedding=[0.01] * 384, indexed_at=self.now,
                ),
            ])
            old_id, recent_id, active_id = old_job.id, recent_job.id, active_job.id
            session.execute(text('DELETE FROM job_location_scope_dirty'))
            gen_before = session.scalar(select(func.coalesce(func.max(JobSearchState.id), 0)))

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['jobs'], 1)

        with self.factory() as session:
            self.assertIsNone(session.get(Job, old_id))
            self.assertIsNotNone(session.get(Job, recent_id))
            self.assertIsNotNone(session.get(Job, active_id))
            self.assertEqual(session.scalar(select(func.count()).select_from(JobLocation).where(JobLocation.job_id == old_id)), 0)
            self.assertIsNone(session.get(JobAnalysis, old_id))
            self.assertIsNone(session.get(MatchEvidence, (self.profile_id, old_id)))
            self.assertIsNone(session.get(ProfileJobMatch, (self.profile_id, old_id)))
            self.assertIsNone(session.get(JobAnalysisQueue, old_id))
            self.assertIsNone(session.get(MatchEvidenceQueue, (self.profile_id, old_id)))
            self.assertIsNone(session.get(MatchDirtyJob, old_id))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(JobApplication).where(JobApplication.job_id == old_id)),
                0,
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(SemanticSearchDocument).where(
                    SemanticSearchDocument.entity_type == 'job',
                    SemanticSearchDocument.entity_id == old_id,
                )),
                0,
            )
            # Triggered job_location_scope_dirty mark must be cleaned in the same transaction.
            self.assertEqual(
                session.scalar(select(func.count()).select_from(JobLocationScopeDirty).where(
                    JobLocationScopeDirty.job_id == old_id,
                )),
                0,
            )
            gen_after = session.scalar(select(func.coalesce(func.max(JobSearchState.id), 0)))
            self.assertGreater(gen_after, gen_before)

    def test_all_protection_rules_keep_old_closed_jobs(self):
        with self.factory.begin() as session:
            # 1. User-set stage (auto_created=False, even if status='new')
            j_user_new = self._make_job(session, 'user-new')
            session.add(JobApplication(profile_id=self.profile_id, job_id=j_user_new.id, status='new', auto_created=False))

            # 2. Non-'new' stage (e.g. not_interested, rejected, closed, open)
            j_not_interested = self._make_job(session, 'not-interested')
            session.add(JobApplication(profile_id=self.profile_id, job_id=j_not_interested.id, status='not_interested', auto_created=False))
            j_auto_closed = self._make_job(session, 'auto-closed')
            session.add(JobApplication(profile_id=self.profile_id, job_id=j_auto_closed.id, status='closed', auto_created=True))

            # 3. Momentum event (even without a JobApplication row)
            j_momentum = self._make_job(session, 'momentum')
            session.add(ApplicationMomentumEvent(
                profile_id=self.profile_id, job_id=j_momentum.id, event_type='applied',
                occurred_at=self.now - timedelta(days=50),
            ))

            # 4. User-edited ApplicationDocument
            j_user_doc = self._make_job(session, 'user-doc')
            session.add(ApplicationDocument(
                profile_id=self.profile_id, job_id=j_user_doc.id, kind='cv', version=1,
                language='en', body=_sample_cv_body(), origin='user',
                created_at=self.now - timedelta(days=40),
            ))

            # 5. Running preparation task
            j_running_prep = self._make_job(session, 'running-prep')
            session.add(ApplicationPreparationTask(
                profile_id=self.profile_id, job_id=j_running_prep.id,
                record={'id': 't1', 'kind': 'prepare', 'state': 'running'},
                state='running', updated_at=self.now - timedelta(days=40),
            ))

            # 6. Held preparation task (finished state, non-empty held dict)
            j_held_prep = self._make_job(session, 'held-prep')
            session.add(ApplicationPreparationTask(
                profile_id=self.profile_id, job_id=j_held_prep.id,
                record={'id': 't2', 'kind': 'prepare', 'state': 'completed', 'held': {'cv': {'body': {}}}},
                state='completed', updated_at=self.now - timedelta(days=40),
            ))

            # 7. Queued render task
            j_render_task = self._make_job(session, 'render-task')
            session.add(ApplicationDocument(
                profile_id=self.profile_id, job_id=j_render_task.id, kind='cv', version=1,
                language='en', body=_sample_cv_body(), origin='ai',
                created_at=self.now - timedelta(days=40),
            ))
            session.flush()
            session.add(ApplicationRenderTask(
                profile_id=self.profile_id, job_id=j_render_task.id, kind='cv', version=1,
                template='classic-serif-v1', state='queued', available_at=self.now, updated_at=self.now,
            ))

            # 8. Vacancy anchor with surviving active sibling
            j_anchor = self._make_job(session, 'vacancy-anchor')
            j_sibling = self._make_job(session, 'vacancy-sibling', is_active=True)
            session.add_all([
                JobVacancyGroup(job_id=j_anchor.id, vacancy_group_id=j_anchor.id),
                JobVacancyGroup(job_id=j_sibling.id, vacancy_group_id=j_anchor.id),
                JobVacancyIdentity(key_hash='hash-shared-vacancy', vacancy_group_id=j_anchor.id),
            ])

            # 9. Control: old closed untouched job SHOULD be deleted
            j_deletable = self._make_job(session, 'deletable')
            # 10. Closing moved an untouched automatic New entry to Closed: still untouched.
            j_closed_from_new = self._make_job(session, 'closed-from-new')
            session.add(JobApplication(profile_id=self.profile_id, job_id=j_closed_from_new.id, status='closed',
                                       previous_status='new', auto_created=True))

            protected_ids = [
                j_user_new.id, j_not_interested.id, j_auto_closed.id, j_momentum.id,
                j_user_doc.id, j_running_prep.id, j_held_prep.id, j_render_task.id,
                j_anchor.id, j_sibling.id,
            ]
            deletable_id, closed_from_new_id = j_deletable.id, j_closed_from_new.id
            anchor_id, sibling_id = j_anchor.id, j_sibling.id

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['jobs'], 2)
        self.assertEqual(counts['application_preparation_tasks'], 0)  # held & running tasks kept

        with self.factory() as session:
            self.assertIsNone(session.get(Job, deletable_id))
            self.assertIsNone(session.get(Job, closed_from_new_id))
            for pid in protected_ids:
                self.assertIsNotNone(session.get(Job, pid), f'protected job {pid} was deleted')
            self.assertIsNotNone(session.get(JobVacancyGroup, sibling_id))
            self.assertIsNotNone(session.get(JobVacancyIdentity, 'hash-shared-vacancy'))

        # Once the surviving sibling is gone, the anchor itself becomes eligible on a later pass.
        with self.factory.begin() as session:
            sib = session.get(Job, sibling_id)
            sib.is_active = False
            sib.closed_at = self.now - timedelta(days=45)
        counts_pass1 = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts_pass1['jobs'], 1)  # sibling deleted first
        with self.factory() as session:
            self.assertIsNone(session.get(Job, sibling_id))
            self.assertIsNotNone(session.get(Job, anchor_id))
        counts_pass2 = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts_pass2['jobs'], 1)  # anchor now deleted cleanly
        with self.factory() as session:
            self.assertIsNone(session.get(Job, anchor_id))

    def test_locked_job_is_skipped_without_blocking(self):
        with self.factory.begin() as session:
            j_locked = self._make_job(session, 'locked-job')
            j_free = self._make_job(session, 'free-job')
            locked_id, free_id = j_locked.id, j_free.id

        locker = create_engine(pg.url())
        self.addCleanup(locker.dispose)
        with locker.begin() as conn:
            conn.execute(text('SELECT id FROM jobs WHERE id = :id FOR NO KEY UPDATE'), {'id': locked_id})
            counts = cleanup.cleanup_once(now=self.now)
            self.assertEqual(counts['jobs'], 1)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, locked_id))
            self.assertIsNone(session.get(Job, free_id))

    def test_job_with_archived_user_application_survives(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'archived-stage').id
            session.add(JobApplicationDeduplicationArchive(
                original_application_id=1, profile_id=self.profile_id, job_id=job_id,
                status='rejected', auto_created=False, created_at=self.now, updated_at=self.now,
            ))
        self.assertEqual(cleanup.cleanup_once(now=self.now)['jobs'], 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, job_id))

    def test_receipted_and_notified_jobs_and_vacancy_identities_survive_cleanup(self):
        with self.factory.begin() as session:
            # 1. Closed job referenced only by auto_apply_send_receipts (no auto_applications row).
            j_receipt = self._make_job(session, 'receipted-job')
            # 2. Closed vacancy anchor whose closed sibling holds a send receipt.
            j_anchor = self._make_job(session, 'receipted-anchor')
            j_sibling = self._make_job(session, 'receipted-sibling')
            # 3. Closed job referenced only by auto_apply_notified_jobs.
            j_notified = self._make_job(session, 'notified-job')
            # 4. Control: unreferenced closed job is still pruned.
            j_control = self._make_job(session, 'receipted-control')

            session.add_all([
                JobVacancyGroup(job_id=j_receipt.id, vacancy_group_id=j_receipt.id),
                JobVacancyIdentity(key_hash='hash-receipted-solo', vacancy_group_id=j_receipt.id),
                AutoApplySendReceipt(
                    job_id=j_receipt.id,
                    vacancy_key=f'vg:{j_receipt.id}',
                    company_key='acme',
                    channel='email',
                    first_attempt_at=self.now - timedelta(days=45),
                ),
                JobVacancyGroup(job_id=j_anchor.id, vacancy_group_id=j_anchor.id),
                JobVacancyGroup(job_id=j_sibling.id, vacancy_group_id=j_anchor.id),
                JobVacancyIdentity(key_hash='hash-receipted-group', vacancy_group_id=j_anchor.id),
                AutoApplySendReceipt(
                    job_id=j_sibling.id,
                    vacancy_key=f'vg:{j_anchor.id}',
                    company_key='acme',
                    channel='form',
                    first_attempt_at=self.now - timedelta(days=45),
                ),
                JobVacancyGroup(job_id=j_notified.id, vacancy_group_id=j_notified.id),
                JobVacancyIdentity(key_hash='hash-notified-solo', vacancy_group_id=j_notified.id),
                AutoApplyNotifiedJob(
                    job_id=j_notified.id,
                    claim_token='11111111-1111-1111-1111-111111111111',
                    state='notified',
                    reserved_at=self.now - timedelta(days=45),
                ),
            ])
            receipt_id, anchor_id, sibling_id = j_receipt.id, j_anchor.id, j_sibling.id
            notified_id, control_id = j_notified.id, j_control.id

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['jobs'], 1)
        with self.factory() as session:
            self.assertIsNone(session.get(Job, control_id))
            for surviving_id in (receipt_id, anchor_id, sibling_id, notified_id):
                self.assertIsNotNone(session.get(Job, surviving_id))
            self.assertIsNotNone(session.get(JobVacancyGroup, receipt_id))
            self.assertIsNotNone(session.get(JobVacancyIdentity, 'hash-receipted-solo'))
            self.assertIsNotNone(session.get(JobVacancyGroup, sibling_id))
            self.assertIsNotNone(session.get(JobVacancyIdentity, 'hash-receipted-group'))
            self.assertIsNotNone(session.get(JobVacancyGroup, notified_id))
            self.assertIsNotNone(session.get(JobVacancyIdentity, 'hash-notified-solo'))

    def test_job_with_legacy_preparation_record_survives(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'legacy-preparation').id
            session.execute(text("""
                INSERT INTO application_preparation_tasks (profile_id, job_id, state, record, updated_at)
                VALUES (:profile_id, :job_id, 'running', '{"state":"running"}', now())
            """), {'profile_id': self.profile_id, 'job_id': job_id})
        self.assertEqual(cleanup.cleanup_once(now=self.now)['jobs'], 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, job_id))

    def test_in_flight_render_request_protects_job_from_cleanup(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'render-request').id
            session.add(ApplicationDocument(
                profile_id=self.profile_id, job_id=job_id, kind='cv', version=1,
                language='en', body=_sample_cv_body(), origin='ai',
            ))
        with self.factory.begin() as session:
            key = (self.profile_id, job_id, 'cv', 1)
            session.get(ApplicationDocument, key, with_for_update={'read': True, 'key_share': True})
            prep_queue.enqueue_render(session, *key, 'classic-serif-v1')
            self.assertEqual(cleanup.cleanup_once(now=self.now)['jobs'], 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(ApplicationRenderTask, (*key, 'classic-serif-v1')))

    def test_locked_recheck_observes_new_feedback_before_deleting_job_or_vector(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'application-recheck').id
            session.add_all([
                JobApplication(profile_id=self.profile_id, job_id=job_id, status='new', auto_created=True),
                SemanticSearchDocument(
                    entity_type='job', entity_id=job_id, content_hash='h',
                    model_revision=MODEL_KEY, embedding=[0.01] * 384, indexed_at=self.now,
                ),
            ])

        updated = False

        def publish_feedback(_connection, _cursor, statement, *_args):
            nonlocal updated
            if updated or 'FOR UPDATE OF j SKIP LOCKED' not in statement:
                return
            updated = True
            # Updating existing child columns needs no FK key-share on jobs.
            with self.factory.begin() as writer:
                application = writer.scalar(select(JobApplication).where(JobApplication.job_id == job_id))
                application.auto_created = False
                application.status = 'not_interested'

        event.listen(self.engine, 'after_cursor_execute', publish_feedback)
        try:
            counts = cleanup.cleanup_once(now=self.now)
        finally:
            event.remove(self.engine, 'after_cursor_execute', publish_feedback)
        self.assertTrue(updated)
        self.assertEqual(counts['jobs'], 0)
        self.assertEqual(counts['closed_job_vectors'], 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, job_id))
            self.assertIsNotNone(session.get(SemanticSearchDocument, ('job', job_id)))

    def test_document_renders_pruned_and_regenerated_on_demand(self):
        checks = [{'code': code, 'status': 'passed'} for code in (
            'text_extractable', 'glyphs', 'special_characters', 'name_present', 'contacts_present',
        )]
        with self.factory.begin() as session:
            job = self._make_job(session, 'doc-renders', is_active=True)
            job_id = job.id
            body = _sample_cv_body()
            for version in (1, 2):
                session.add(ApplicationDocument(
                    profile_id=self.profile_id, job_id=job_id, kind='cv', version=version,
                    language='en', body=body, origin='user', created_at=self.now - timedelta(days=20),
                ))
            session.flush()
            template = documents.render_key(session, self.profile_id, 'cv', body)
            # v1 old render -> pruned
            session.add(ApplicationDocumentRender(
                profile_id=self.profile_id, job_id=job_id, kind='cv', version=1,
                template=template, pdf=b'%PDF-old-v1', pages=1,
                checks=checks,
                created_at=self.now - timedelta(days=10),
            ))
            # v2 older photo/template render -> pruned
            session.add(ApplicationDocumentRender(
                profile_id=self.profile_id, job_id=job_id, kind='cv', version=2,
                template='older-template-key', pdf=b'%PDF-old-tpl', pages=1, checks=[],
                created_at=self.now - timedelta(days=10),
            ))
            # v2 latest render (even though > 7 days old) -> MUST BE KEPT
            session.add(ApplicationDocumentRender(
                profile_id=self.profile_id, job_id=job_id, kind='cv', version=2,
                template=template, pdf=b'%PDF-latest-v2', pages=1, checks=[],
                created_at=self.now - timedelta(days=9),
            ))

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['application_document_renders'], 2)

        with self.factory() as session:
            self.assertIsNone(session.get(ApplicationDocumentRender, (self.profile_id, job_id, 'cv', 1, template)))
            self.assertIsNone(session.get(ApplicationDocumentRender, (self.profile_id, job_id, 'cv', 2, 'older-template-key')))
            self.assertIsNotNone(session.get(ApplicationDocumentRender, (self.profile_id, job_id, 'cv', 2, template)))
            # Requesting the pruned v1 PDF regenerates it on demand (202 + queued ApplicationRenderTask).
            resp = documents.document_pdf(self.profile_id, 'cv', job_id, version=1, revision=None, session=session)
            self.assertEqual(resp.status_code, 202)
            task = session.get(ApplicationRenderTask, (self.profile_id, job_id, 'cv', 1, template))
            self.assertIsNotNone(task)
            self.assertEqual(task.state, 'queued')

        regenerated_pdf = b'%PDF-regenerated-v1'
        self.assertTrue(prep_queue.process_render_once(
            lambda *_: RenderResult(regenerated_pdf, 1, 'Jane Applicant', checks, False),
        ))
        with self.factory() as session:
            response = documents.document_pdf(self.profile_id, 'cv', job_id, version=1, revision=None, session=session)
            self.assertEqual((response.status_code, response.body), (200, regenerated_pdf))

    def test_superseded_ai_document_versions_pruned_and_user_and_latest_kept(self):
        with self.factory.begin() as session:
            job = self._make_job(session, 'doc-versions', is_active=True)
            job_id = job.id
            body = _sample_cv_body()
            # Versions 1..6 (with CLEANUP_DOCUMENT_KEEP_VERSIONS=3 -> newest 3 are v4, v5, v6)
            # v1: old AI -> PRUNE
            # v2: old USER -> KEEP
            # v3: old AI referenced by a queued render task -> KEEP
            # v4: old AI (within newest 3) -> KEEP
            # v5: old AI (within newest 3) -> KEEP
            # v6: latest AI -> KEEP
            specs = [
                (1, 'ai', 20),
                (2, 'user', 20),
                (3, 'ai', 20),
                (4, 'ai', 20),
                (5, 'ai', 20),
                (6, 'ai', 20),
            ]
            for version, origin, age_days in specs:
                session.add(ApplicationDocument(
                    profile_id=self.profile_id, job_id=job_id, kind='cv', version=version,
                    language='en', body=body, origin=origin,
                    created_at=self.now - timedelta(days=age_days),
                ))
            session.flush()
            # Reference v3 from a recent render task so v3 is protected
            session.add(ApplicationRenderTask(
                profile_id=self.profile_id, job_id=job_id, kind='cv', version=3,
                template='classic-serif-v1', state='queued', available_at=self.now, updated_at=self.now,
            ))

            # Separate letter stream: v1 old AI, v2 recent AI (5d old) -> with keep=1, v1 pruned, v2 kept
            for version, age_days in ((1, 20), (2, 5)):
                session.add(ApplicationDocument(
                    profile_id=self.profile_id, job_id=job_id, kind='letter', version=version,
                    language='en', body={'schema_version': 1, 'language': 'en', 'template': 'classic-serif-v1',
                                         'page_format': 'a4', 'sender': {'name': 'Jane', 'contacts': []},
                                         'recipient': {}, 'date': '2026-12-01',
                                         'subject': {'id': 'u-subj', 'text': 'Hi', 'origin': 'source'},
                                         'salutation': 'Hello,', 'paragraphs': [], 'closing': 'Best,', 'signature': 'Jane'},
                    origin='ai', created_at=self.now - timedelta(days=age_days),
                ))

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['application_documents'], 1)  # only cv v1 (default keep=3 keeps letter v1..v2 too)
        with self.factory() as session:
            remaining_cv = list(session.scalars(select(ApplicationDocument.version).where(
                ApplicationDocument.profile_id == self.profile_id,
                ApplicationDocument.job_id == job_id,
                ApplicationDocument.kind == 'cv',
            ).order_by(ApplicationDocument.version)))
            self.assertEqual(remaining_cv, [2, 3, 4, 5, 6])

        # With CLEANUP_DOCUMENT_KEEP_VERSIONS=1, letter v1 is pruned while latest (v2) is kept.
        with patch.dict(os.environ, {'CLEANUP_DOCUMENT_KEEP_VERSIONS': '1'}):
            counts2 = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts2['application_documents'], 3)  # cv v4, v5 + letter v1
        with self.factory() as session:
            remaining_cv = list(session.scalars(select(ApplicationDocument.version).where(
                ApplicationDocument.profile_id == self.profile_id,
                ApplicationDocument.job_id == job_id,
                ApplicationDocument.kind == 'cv',
            ).order_by(ApplicationDocument.version)))
            remaining_letter = list(session.scalars(select(ApplicationDocument.version).where(
                ApplicationDocument.profile_id == self.profile_id,
                ApplicationDocument.job_id == job_id,
                ApplicationDocument.kind == 'letter',
            ).order_by(ApplicationDocument.version)))
            self.assertEqual(remaining_cv, [2, 3, 6])
            self.assertEqual(remaining_letter, [2])

    def test_latest_available_render_survives_when_newer_version_has_no_pdf(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'latest-available-pdf', is_active=True).id
            for version in (1, 2):
                session.add(ApplicationDocument(
                    profile_id=self.profile_id, job_id=job_id, kind='cv', version=version,
                    language='en', body=_sample_cv_body(), origin='ai',
                    created_at=self.now - timedelta(days=20),
                ))
            session.flush()
            key = (self.profile_id, job_id, 'cv', 1, 'classic-serif-v1')
            session.add(ApplicationDocumentRender(
                profile_id=key[0], job_id=key[1], kind=key[2], version=key[3], template=key[4],
                pdf=b'%PDF-last-available', pages=1, checks=[], created_at=self.now - timedelta(days=20),
            ))
        with patch.dict(os.environ, {'CLEANUP_DOCUMENT_KEEP_VERSIONS': '1'}):
            counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['application_document_renders'], 0)
        self.assertEqual(counts['application_documents'], 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(ApplicationDocumentRender, key))

    def test_old_finished_preparation_without_held_field_expires(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'completed-task', is_active=True).id
            session.add(ApplicationPreparationTask(
                profile_id=self.profile_id, job_id=job_id, state='completed',
                record={'id': 'completed', 'state': 'completed'},
                updated_at=self.now - timedelta(days=8),
            ))
        self.assertEqual(cleanup.cleanup_once(now=self.now)['application_preparation_tasks'], 1)

    def test_scan_and_discovery_history_pruned_while_feed_is_gone_history_kept(self):
        with self.factory.begin() as session:
            # Enabled feed with 8 old 404 runs: newest (GONE_FEED_CONSECUTIVE_SCANS - 1) = 5 must survive!
            keep_n = feed_worker.GONE_FEED_CONSECUTIVE_SCANS - 1
            for i in range(keep_n + 3):
                ts = self.now - timedelta(days=30 - i)
                session.add(ScanRun(
                    feed_id=self.feed_id, started_at=ts, finished_at=ts + timedelta(minutes=1),
                    status='error', http_status=404,
                ))
            # Running scan (old started_at, finished_at=None) must survive
            running_scan = ScanRun(
                feed_id=self.feed_id, started_at=self.now - timedelta(days=20),
                finished_at=None, status='running',
            )
            session.add(running_scan)
            # Disabled feed with old 404 runs -> all pruned
            disabled_feed = JobFeed(
                company_id=self.company_id, provider='rss', feed_url='https://acme.example.test/disabled.xml',
                status='gone', enabled=False,
            )
            session.add(disabled_feed)
            session.flush()
            disabled_feed_id = disabled_feed.id
            for i in range(3):
                ts = self.now - timedelta(days=25 - i)
                session.add(ScanRun(
                    feed_id=disabled_feed_id, started_at=ts, finished_at=ts + timedelta(minutes=1),
                    status='gone', http_status=410,
                ))

            # Discovery history: old finished campaign + active campaign + resumable failed Germany map
            old_campaign = DiscoveryJob(
                label='Old Berlin', latitude=52.52, longitude=13.405, radius_km=15,
                status='completed', stage='career_page_discovery',
                created_at=self.now - timedelta(days=25), finished_at=self.now - timedelta(days=20),
            )
            active_campaign = DiscoveryJob(
                label='Active Munich', latitude=48.135, longitude=11.582, radius_km=15,
                status='running', stage='career_page_discovery',
                created_at=self.now - timedelta(days=25),
            )
            resumable_campaign = DiscoveryJob(
                label='Germany', latitude=51.0, longitude=10.4, radius_km=15,
                search_scope='country', stage='company_homepage_discovery', status='failed',
                created_at=self.now - timedelta(days=25), finished_at=self.now - timedelta(days=20),
            )
            session.add_all([old_campaign, active_campaign, resumable_campaign])
            session.flush()
            old_run = DiscoveryRun(
                company_id=self.company_id, started_at=self.now - timedelta(days=20),
                finished_at=self.now - timedelta(days=20), status='completed',
            )
            referenced_run = DiscoveryRun(
                company_id=self.company_id, started_at=self.now - timedelta(days=20),
                finished_at=self.now - timedelta(days=20), status='completed',
            )
            running_disc_run = DiscoveryRun(
                company_id=self.company_id, started_at=self.now - timedelta(days=20),
                finished_at=None, status='running',
            )
            session.add_all([old_run, referenced_run, running_disc_run])
            session.flush()
            resumable_task = DiscoveryJobCompany(
                discovery_job_id=resumable_campaign.id, company_id=self.company_id,
                status='completed', finished_at=self.now - timedelta(days=20),
            )
            session.add_all([
                DiscoveryJobCompany(
                    discovery_job_id=old_campaign.id, company_id=self.company_id,
                    discovery_run_id=old_run.id, status='completed',
                    finished_at=self.now - timedelta(days=20),
                ),
                DiscoveryJobCompany(
                    discovery_job_id=active_campaign.id, company_id=self.company_id,
                    discovery_run_id=referenced_run.id, status='running',
                ),
                resumable_task,
            ])
            session.flush()
            old_campaign_id = old_campaign.id
            active_campaign_id = active_campaign.id
            resumable_task_id = resumable_task.id
            running_scan_id = running_scan.id
            old_run_id, referenced_run_id, running_disc_run_id = old_run.id, referenced_run.id, running_disc_run.id

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['scan_runs'], 6)  # 3 from enabled feed + 3 from disabled feed
        self.assertEqual(counts['discovery_job_companies'], 1)
        self.assertEqual(counts['discovery_runs'], 1)

        with self.factory() as session:
            # Enabled feed kept exactly GONE_FEED_CONSECUTIVE_SCANS - 1 HTTP runs + 1 running run
            http_runs = session.scalars(select(ScanRun).where(
                ScanRun.feed_id == self.feed_id, ScanRun.http_status.is_not(None),
            )).all()
            self.assertEqual(len(http_runs), keep_n)
            self.assertIsNotNone(session.get(ScanRun, running_scan_id))
            # And _feed_is_gone still recognizes the feed as gone!
            feed = session.get(JobFeed, self.feed_id)
            probe_run = ScanRun(feed_id=self.feed_id, started_at=self.now, status='running')
            session.add(probe_run)
            session.flush()
            self.assertTrue(feed_worker._feed_is_gone(session, feed, probe_run, 404, self.now))
            session.rollback()

            # Disabled feed runs all pruned
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ScanRun).where(ScanRun.feed_id == disabled_feed_id)),
                0,
            )
            # Campaign summary rows are kept
            self.assertIsNotNone(session.get(DiscoveryJob, old_campaign_id))
            self.assertIsNotNone(session.get(DiscoveryJob, active_campaign_id))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(DiscoveryJobCompany).where(
                    DiscoveryJobCompany.discovery_job_id == old_campaign_id,
                )),
                0,
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(DiscoveryJobCompany).where(
                    DiscoveryJobCompany.discovery_job_id == active_campaign_id,
                )),
                1,
            )
            self.assertIsNone(session.get(DiscoveryRun, old_run_id))
            self.assertIsNotNone(session.get(DiscoveryRun, referenced_run_id))
            self.assertIsNotNone(session.get(DiscoveryRun, running_disc_run_id))
            self.assertIsNotNone(session.get(DiscoveryJobCompany, resumable_task_id))

    def test_closed_job_vectors_without_feedback_are_pruned(self):
        with self.factory.begin() as session:
            # Closed jobs for vector pruning (> 7 days, < 30 days so job itself is kept)
            j_closed_plain = self._make_job(session, 'closed-plain', is_active=False, closed_days_ago=10)
            j_closed_feedback = self._make_job(session, 'closed-feedback', is_active=False, closed_days_ago=10)
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=j_closed_feedback.id, status='not_interested', auto_created=False,
            ))
            j_closed_recent = self._make_job(session, 'closed-recent', is_active=False, closed_days_ago=2)
            j_active = self._make_job(session, 'active-vec', is_active=True)

            for j in (j_closed_plain, j_closed_feedback, j_closed_recent, j_active):
                session.add(SemanticSearchDocument(
                    entity_type='job', entity_id=j.id, content_hash='h',
                    model_revision=MODEL_KEY, embedding=[0.01] * 384, indexed_at=self.now,
                ))
            plain_id, fb_id, recent_id, active_id = j_closed_plain.id, j_closed_feedback.id, j_closed_recent.id, j_active.id

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['closed_job_vectors'], 1)

        with self.factory() as session:
            remaining_jobs = set(session.scalars(select(SemanticSearchDocument.entity_id).where(
                SemanticSearchDocument.entity_type == 'job',
            )))
            self.assertEqual(remaining_jobs, {fb_id, recent_id, active_id})
            self.assertNotIn(plain_id, remaining_jobs)

    def test_reopening_unchanged_job_queues_its_pruned_vector_again(self):
        with self.factory.begin() as session:
            job_id = self._make_job(session, 'reopen-vector', closed_days_ago=10).id
            session.add(SemanticSearchDocument(
                entity_type='job', entity_id=job_id, content_hash='h',
                model_revision=MODEL_KEY, embedding=[0.01] * 384, indexed_at=self.now,
            ))
            session.delete(session.get(SemanticSearchRefresh, ('job', job_id)))
        self.assertEqual(cleanup.cleanup_once(now=self.now)['closed_job_vectors'], 1)

        with self.factory.begin() as session:
            job = session.get(Job, job_id)
            job.is_active = True
            job.closed_at = None
        with self.factory() as session:
            self.assertIsNotNone(session.get(SemanticSearchRefresh, ('job', job_id)))

    def test_snapshots_and_orphan_queues_cleaned(self):
        with self.factory.begin() as session:
            active_job = self._make_job(session, 'snap-active', is_active=True)
            closed_clean = self._make_job(session, 'closed-clean', is_active=False, closed_days_ago=5)
            closed_with_match = self._make_job(session, 'closed-match', is_active=False, closed_days_ago=5)
            session.add(ProfileJobMatch(
                profile_id=self.profile_id, job_id=closed_with_match.id, match_score=80,
                match_tier='recommended', match_uncertain=False,
            ))

            # Snapshots
            old_prewarm = JobSearchSnapshot(
                key='old-prewarm', generation=1, payload={}, criteria_hash='h1',
                created_at=self.now - timedelta(hours=1), is_prewarmed=True,
            )
            old_interactive = JobSearchSnapshot(
                key='old-inter', generation=1, payload={}, criteria_hash='h2',
                created_at=self.now - timedelta(hours=30), is_prewarmed=False,
            )
            fresh_interactive = JobSearchSnapshot(
                key='fresh-inter', generation=1, payload={}, criteria_hash='h3',
                created_at=self.now - timedelta(hours=2), is_prewarmed=False,
            )
            session.add_all([old_prewarm, old_interactive, fresh_interactive])
            session.flush()
            session.add(JobSearchResult(
                snapshot_key='old-prewarm', job_id=active_job.id, scope={}, scope_uncertain=False,
                posted_rank=0.0, discovered_rank=0.0, title_sort='a', company_sort='a', remote_sort=False,
            ))

            # Orphans & inactive queue rows
            session.add_all([
                JobLocationScopeDirty(job_id=888888, change_xid='1'),
                JobLocationScopeDirty(job_id=active_job.id, change_xid='1'),
                MatchDirtyJob(job_id=closed_clean.id, revision='r1', queued_at=self.now),
                MatchDirtyJob(job_id=closed_with_match.id, revision='r2', queued_at=self.now),
                MatchDirtyJob(job_id=active_job.id, revision='r3', queued_at=self.now),
                MatchEvidenceQueue(profile_id=self.profile_id, job_id=closed_clean.id, queued_at=self.now),
                MatchEvidenceQueue(profile_id=self.profile_id, job_id=active_job.id, queued_at=self.now),
                JobAnalysisQueue(job_id=closed_clean.id, queued_at=self.now),
                JobAnalysisQueue(job_id=active_job.id, queued_at=self.now, priority=True),
            ])
            active_id, clean_id, with_match_id = active_job.id, closed_clean.id, closed_with_match.id

        counts = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts['job_search_snapshots'], 2)
        self.assertEqual(counts['job_location_scope_dirty'], 1)
        self.assertEqual(counts['match_dirty_jobs'], 1)
        self.assertEqual(counts['match_evidence_queue'], 1)
        self.assertEqual(counts['job_analysis_queue'], 1)

        with self.factory() as session:
            self.assertIsNone(session.get(JobSearchSnapshot, 'old-prewarm'))
            self.assertIsNone(session.get(JobSearchSnapshot, 'old-inter'))
            self.assertIsNotNone(session.get(JobSearchSnapshot, 'fresh-inter'))
            self.assertEqual(session.scalar(select(func.count()).select_from(JobSearchResult)), 0)
            self.assertIsNone(session.get(JobLocationScopeDirty, (888888, '1')))
            self.assertIsNotNone(session.get(JobLocationScopeDirty, (active_id, '1')))
            self.assertIsNone(session.get(MatchDirtyJob, clean_id))
            self.assertIsNotNone(session.get(MatchDirtyJob, with_match_id))
            self.assertIsNotNone(session.get(MatchDirtyJob, active_id))
            self.assertIsNone(session.get(MatchEvidenceQueue, (self.profile_id, clean_id)))
            self.assertIsNotNone(session.get(MatchEvidenceQueue, (self.profile_id, active_id)))
            self.assertIsNone(session.get(JobAnalysisQueue, clean_id))
            self.assertIsNotNone(session.get(JobAnalysisQueue, active_id))

    def test_batch_limits_are_respected(self):
        with self.factory.begin() as session:
            for i in range(5):
                self._make_job(session, f'batch-job-{i}', is_active=False, closed_days_ago=45, with_location=False)
            for i in range(5):
                ts = self.now - timedelta(days=30 - i)
                session.add(ScanRun(
                    feed_id=self.feed_id, started_at=ts, finished_at=ts + timedelta(minutes=1),
                    status='error', http_status=None,
                ))

        with patch.dict(os.environ, {'CLEANUP_JOB_BATCH_SIZE': '2', 'CLEANUP_BATCH_SIZE': '3'}):
            counts1 = cleanup.cleanup_once(now=self.now)
            self.assertEqual(counts1['jobs'], 2)
            self.assertEqual(counts1['scan_runs'], 3)
            self.assertTrue(cleanup.is_busy(counts1))

            counts2 = cleanup.cleanup_once(now=self.now)
            self.assertEqual(counts2['jobs'], 2)
            self.assertEqual(counts2['scan_runs'], 2)
            self.assertTrue(cleanup.is_busy(counts2))  # jobs still hit batch size 2

            counts3 = cleanup.cleanup_once(now=self.now)
            self.assertEqual(counts3['jobs'], 1)
            self.assertEqual(counts3['scan_runs'], 0)
            self.assertFalse(cleanup.is_busy(counts3))

    def test_unfinished_sweep_keeps_the_short_interval(self):
        self.assertFalse(cleanup.is_busy({}))
        with cleanup._CURSOR_LOCK:
            cleanup._CURSORS['match_dirty_jobs'] = (42,)
        self.addCleanup(cleanup.reset_cursors)
        self.assertTrue(cleanup.is_busy({}))

    def test_expired_snapshot_results_drain_in_batches(self):
        key = 'large-expired-snapshot'
        with self.factory.begin() as session:
            session.add(JobSearchSnapshot(
                key=key, generation=1, payload={'criteria': {'kind': 'area'}}, criteria_hash='old',
                created_at=self.now - timedelta(days=2),
            ))
            session.flush()
            for index in range(5):
                job_id = self._make_job(session, f'snapshot-row-{index}', is_active=True).id
                session.add(JobSearchResult(
                    snapshot_key=key, job_id=job_id, scope={}, scope_uncertain=False,
                    posted_rank=0, discovered_rank=0, title_sort='', company_sort='', remote_sort=False,
                ))

        with patch.dict(os.environ, {'CLEANUP_BATCH_SIZE': '2'}):
            first = cleanup.cleanup_once(now=self.now)
            self.assertEqual(first['job_search_snapshots'], 0)
            self.assertEqual(first['job_search_results'], 2)
            self.assertTrue(cleanup.is_busy(first))
            with self.factory() as session:
                # The API rejects an explicit snapshot ID when criteria are absent.
                self.assertEqual(session.get(JobSearchSnapshot, key).payload, {})
                self.assertEqual(session.scalar(select(func.count()).select_from(JobSearchResult)), 3)
            self.assertEqual(cleanup.cleanup_once(now=self.now)['job_search_results'], 2)
            last = cleanup.cleanup_once(now=self.now)
            self.assertEqual((last['job_search_snapshots'], last['job_search_results']), (1, 1))
        with self.factory() as session:
            self.assertIsNone(session.get(JobSearchSnapshot, key))

    def test_protected_prefix_does_not_starve_later_closed_jobs(self):
        with self.factory.begin() as session:
            protected = self._make_job(session, 'protected-oldest', closed_days_ago=50).id
            expired = self._make_job(session, 'deletable-next', closed_days_ago=45).id
            session.add(JobApplication(
                profile_id=self.profile_id, job_id=protected, status='not_interested', auto_created=False,
            ))
        with patch.dict(os.environ, {'CLEANUP_JOB_BATCH_SIZE': '1'}):
            self.assertEqual(cleanup.cleanup_once(now=self.now)['jobs'], 0)
            self.assertEqual(cleanup.cleanup_once(now=self.now)['jobs'], 1)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, protected))
            self.assertIsNone(session.get(Job, expired))

    def test_second_process_gets_nothing_while_advisory_lock_is_held(self):
        with self.factory.begin() as session:
            job = self._make_job(session, 'advisory-locked', is_active=False, closed_days_ago=45)
            job_id = job.id

        holder = create_engine(pg.url())
        self.addCleanup(holder.dispose)
        with holder.begin() as conn:
            conn.execute(text(
                f'SELECT pg_advisory_xact_lock({cleanup.CLEANUP_LOCK_NAMESPACE}, {cleanup.CLEANUP_LOCK_KEY})'
            ))
            counts = cleanup.cleanup_once(now=self.now)
            self.assertEqual(sum(counts.values()), 0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(Job, job_id))

        # After the lock is released, cleanup proceeds normally.
        counts_after = cleanup.cleanup_once(now=self.now)
        self.assertEqual(counts_after['jobs'], 1)


class ProfileMatchWorkerCleanupScheduleTests(unittest.TestCase):
    def setUp(self):
        profile_match_worker.STOP.clear()
        self.addCleanup(profile_match_worker.STOP.clear)

    def test_run_cycle_respects_cleanup_interval_and_busy_rate_limit(self):
        clock = [100.0]
        idle_counts = dict.fromkeys(cleanup.CATEGORIES, 0)
        busy_counts = {**idle_counts, 'jobs': 200}

        with patch.object(profile_match_worker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(profile_match_worker, 'refresh_profile_match_indexes_once', return_value=False), \
                patch.object(profile_match_worker, 'refresh_dirty_job_matches_once', return_value=False), \
                patch.object(profile_match_worker, 'prepare_once'), \
                patch.object(cleanup, 'cleanup_once', side_effect=[idle_counts, busy_counts, idle_counts]) as run_cleanup, \
                patch.dict(os.environ, {'CLEANUP_INTERVAL_SECONDS': '900', 'CLEANUP_BUSY_SECONDS': '30'}):
            state: dict = {}
            # First cycle runs cleanup immediately and schedules next run +900s.
            profile_match_worker.run_cycle(state)
            self.assertEqual(run_cleanup.call_count, 1)
            self.assertEqual(state['next_cleanup_attempt'], 1000.0)

            # Before 900s elapse, cleanup is not called.
            clock[0] = 999.0
            profile_match_worker.run_cycle(state)
            self.assertEqual(run_cleanup.call_count, 1)

            # At 1000s, cleanup runs and returns a full batch -> reschedules in 30s.
            clock[0] = 1000.0
            profile_match_worker.run_cycle(state)
            self.assertEqual(run_cleanup.call_count, 2)
            self.assertEqual(state['next_cleanup_attempt'], 1030.0)

            # At 1029s, still rate-limited; at 1030s, drains again.
            clock[0] = 1029.0
            profile_match_worker.run_cycle(state)
            self.assertEqual(run_cleanup.call_count, 2)
            clock[0] = 1030.0
            profile_match_worker.run_cycle(state)
            self.assertEqual(run_cleanup.call_count, 3)
            self.assertEqual(state['next_cleanup_attempt'], 1930.0)

    def test_run_cycle_survives_cleanup_exception_and_keeps_matching(self):
        clock = [50.0]
        with patch.object(profile_match_worker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(profile_match_worker, 'refresh_profile_match_indexes_once', return_value=True) as idx, \
                patch.object(profile_match_worker, 'refresh_dirty_job_matches_once', return_value=False) as dirty, \
                patch.object(profile_match_worker, 'prepare_once'), \
                patch.object(cleanup, 'cleanup_once', side_effect=RuntimeError('cleanup boom')) as run_cleanup, \
                patch.dict(os.environ, {'CLEANUP_INTERVAL_SECONDS': '900'}), \
                self.assertLogs(profile_match_worker.LOG, level='ERROR'):
            state: dict = {}
            should_pause = profile_match_worker.run_cycle(state)
            # Matching succeeded with index work, so worker does not stall on cleanup failure.
            self.assertFalse(should_pause)
            self.assertEqual(idx.call_count, 1)
            self.assertEqual(dirty.call_count, 1)
            self.assertEqual(run_cleanup.call_count, 1)
            self.assertEqual(state['next_cleanup_attempt'], 950.0)


if __name__ == '__main__':
    unittest.main()
