import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from hiring_scraper.app import (
    application_documents_v2 as documents,
    application_preparation_queue as queue,
    auto_apply,
    auto_apply_api,
    auto_apply_reasons,
    codex_runtime,
    journey,
    profiles,
    source_changes,
)
from hiring_scraper.app.models import (
    ApplicationDocument,
    ApplicationPreparationTask,
    AutoApplication,
    AutoApplySendReceipt,
    AutoApplySettings,
    Company,
    Job,
    JobApplication,
    JobFeed,
    ProfileCV,
    UserProfile,
    utcnow,
)
from tests import pg
from tests.test_application_documents_v2_unit import letter

FIXTURE = Path(__file__).parent / 'fixtures' / 'documents' / 'flowing_en_cv.tex'


def _attach_confirmed_en_cv(session, profile_id: int) -> None:
    source = FIXTURE.read_text()
    from hiring_scraper.documents.import_tex import import_marked_tex

    structured = import_marked_tex(source, language='en').model_dump(mode='json')
    session.add(ProfileCV(
        profile_id=profile_id,
        filename='cv.tex',
        content_type='application/x-tex',
        size_bytes=len(source.encode()),
        data=source.encode(),
        extracted_text=source,
        variants={'en': {'filename': 'cv.tex', 'text': source, 'document': structured}},
    ))
    source_changes.profile_changed(session, profile_id)


def _save_pair(session, profile_id: int, job_id: int, *, origin: str = 'ai', stale: bool = False) -> dict[str, int]:
    cv_doc, _, _ = documents.base_cv_document(session.get(ProfileCV, profile_id), 'en')
    assert cv_doc is not None
    cv_ver = documents.save_version(
        session, profile_id, job_id, 'cv', cv_doc,
        expected_version=0, origin=origin, stale_inputs=stale, input_digest='digest-v1',
    )
    letter_ver = documents.save_version(
        session, profile_id, job_id, 'letter', letter(),
        expected_version=0, origin=origin, stale_inputs=stale, input_digest='digest-v1',
    )
    return {'cv': cv_ver, 'letter': letter_ver}


class JourneyStaleRegenerationTests(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        with self.sessions.begin() as session:
            session.add(UserProfile(id=1, name='Journey User', preferences={'summary': 'Initial summary'}))
            _attach_confirmed_en_cv(session, 1)
            feed = JobFeed(
                company=Company(source='test', source_id='j-stale', name='Employer'),
                provider='rss',
                feed_url='https://example.test/jobs.xml',
                status='parsed',
            )
            session.add(feed)
            session.flush()
            for job_id, is_active in (
                (10, True),   # new
                (11, True),   # open
                (12, True),   # in_gots_hand
                (13, True),   # waiting_for_reply (already applied)
                (14, True),   # rejected
                (15, False),  # closed / inactive
                (16, True),   # open, hand-edited
                (17, True),   # extra job for interactive capacity check
            ):
                session.add(Job(
                    id=job_id,
                    feed_id=feed.id,
                    external_id=str(job_id),
                    title=f'Engineer {job_id}',
                    description='We are looking for an engineer with Python experience.',
                    url=f'https://example.test/jobs/{job_id}',
                    is_active=is_active,
                    closed_at=None if is_active else utcnow(),
                ))
            session.flush()
            now = utcnow()
            for job_id, status in (
                (10, 'new'),
                (11, 'open'),
                (12, 'in_gots_hand'),
                (13, 'waiting_for_reply'),
                (14, 'rejected'),
                (15, 'open'),
                (16, 'open'),
            ):
                session.add(JobApplication(
                    profile_id=1, job_id=job_id, status=status, auto_created=False, created_at=now, updated_at=now,
                ))
            for job_id in (10, 11, 12, 13, 14, 15):
                _save_pair(session, 1, job_id, origin='ai', stale=False)
            _save_pair(session, 1, 16, origin='user', stale=False)

        for module in (queue, documents):
            patcher = patch.object(module, 'SessionLocal', self.sessions)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _edit_profile_summary(self, text: str = 'Updated summary') -> None:
        with self.sessions() as session:
            profiles.update_profile(1, profiles.ProfileRequest(name='Journey User', summary=text), session)

    def test_profile_edit_marks_journey_documents_stale_and_filters_by_stage(self):
        with self.sessions() as session:
            before = journey.list_applications(profile_ids='1', statuses='all', session=session)
        self.assertEqual(before['stale_documents'], {'stale_count': 0, 'in_progress_count': 0, 'hand_edited_count': 0})

        self._edit_profile_summary('Updated summary for regeneration')

        with self.sessions() as session:
            after = journey.list_applications(profile_ids='1', statuses='all', session=session)
            summary_resp = json.loads(documents.get_stale_summary(1, session).body)
        expected = {'stale_count': 3, 'in_progress_count': 0, 'hand_edited_count': 1}
        self.assertEqual(after['stale_documents'], expected)
        self.assertEqual(summary_resp, expected)

    def test_regenerate_stale_queues_batch_is_idempotent_and_preserves_interactive_priority(self):
        self._edit_profile_summary('Updated profile')

        with patch.object(codex_runtime, 'status', return_value={'enabled': True, 'label': 'ChatGPT'}), \
                patch.object(codex_runtime, 'selected_model', return_value='gpt-5'), \
                patch.object(codex_runtime, 'selected_provider', return_value='codex'):
            with self.sessions() as session:
                resp = json.loads(documents.regenerate_stale_documents(1, None, session).body)
            self.assertEqual(resp['queued'], 3)
            self.assertEqual(resp['already_running'], 0)
            self.assertEqual(resp['skipped_hand_edited'], 1)
            self.assertEqual(resp['remaining'], 0)
            self.assertEqual(resp['stale_count'], 0)
            self.assertEqual(resp['in_progress_count'], 3)

            # Replaying the request has one effect and does not duplicate tasks.
            with self.sessions() as session:
                replay = json.loads(documents.regenerate_stale_documents(1, None, session).body)
            self.assertEqual(replay['queued'], 0)
            self.assertEqual(replay['already_running'], 3)
            self.assertEqual(replay['stale_count'], 0)
            self.assertEqual(replay['in_progress_count'], 3)

            # Interactive single-job preparation still succeeds and is claimed before batch tasks.
            interactive = queue.enqueue_task(1, 17, 'prepare', {'job_id': 17, 'language': 'en', 'mode': 'full'})
            self.assertFalse(interactive.get('batch'))
            claimed = queue._claim()
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed[0], (1, 17))

        # Queued batch tasks survive in a fresh session and can be processed by the worker.
        processed: list[int] = []

        def fake_run(profile_id, payload, _progress):
            processed.append(payload['job_id'])
            return {'ok': True}

        while queue.process_once(fake_run):
            pass
        self.assertCountEqual(processed, [10, 11, 12])

        # Hand-edited job 16 and already-applied job 13 were never queued.
        with self.sessions() as session:
            self.assertIsNone(session.get(ApplicationPreparationTask, (1, 16)))
            self.assertIsNone(session.get(ApplicationPreparationTask, (1, 13)))

    def test_regenerate_stale_bounds_limit_and_requires_ai_provider(self):
        self._edit_profile_summary('Updated profile')

        with patch.object(codex_runtime, 'status', return_value={'enabled': False, 'label': 'ChatGPT'}):
            with self.sessions() as session, self.assertRaises(HTTPException) as ctx:
                documents.regenerate_stale_documents(1, None, session)
            self.assertEqual(ctx.exception.status_code, 503)

        with patch.object(codex_runtime, 'status', return_value={'enabled': True, 'label': 'ChatGPT'}), \
                patch.object(codex_runtime, 'selected_model', return_value='gpt-5'), \
                patch.object(codex_runtime, 'selected_provider', return_value='codex'):
            with self.sessions() as session:
                resp = json.loads(documents.regenerate_stale_documents(
                    1, documents.RegenerateStaleRequest(mode='full', limit=2), session,
                ).body)
            self.assertEqual(resp['queued'], 2)
            self.assertEqual(resp['remaining'], 1)
            self.assertEqual(resp['stale_count'], 1)
            self.assertEqual(resp['in_progress_count'], 2)


class AutoApplyStaleRegenerationTests(unittest.TestCase):
    def setUp(self):
        engine = pg.engine(self)
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        env = patch.dict(os.environ, {'RADIUS_AUTO_APPLY_LIVE': '1'})
        env.start()
        self.addCleanup(env.stop)

        with self.sessions.begin() as session:
            session.add(UserProfile(id=1, name='Auto User', preferences={'summary': 'Initial summary'}))
            _attach_confirmed_en_cv(session, 1)
            session.add(AutoApplySettings(
                id=1, enabled=True, mode='live', require_approval=True, form_automation=False,
                channels=['email', 'form'],
            ))
            feed = JobFeed(
                company=Company(source='test', source_id='aa-stale', name='Employer'),
                provider='rss',
                feed_url='https://example.test/jobs.xml',
                status='parsed',
            )
            session.add(feed)
            session.flush()
            for job_id, is_active in (
                (101, True),   # live awaiting_approval (AI)
                (102, True),   # live needs_manual form_ready (AI)
                (103, True),   # live needs_manual ambiguous_channel (no docs)
                (104, True),   # live needs_manual send_attempted=True
                (105, True),   # live sent
                (106, True),   # live uncertain
                (107, True),   # live awaiting_approval (hand-edited)
                (108, True),   # dry_run dry_run_done (AI)
                (109, False),  # live awaiting_approval (inactive job)
                (110, True),   # live awaiting_approval with receipt
            ):
                session.add(Job(
                    id=job_id,
                    feed_id=feed.id,
                    external_id=str(job_id),
                    title=f'Role {job_id}',
                    description='We are looking for a developer.',
                    url=f'https://example.test/apply/{job_id}',
                    is_active=is_active,
                    closed_at=None if is_active else utcnow(),
                ))
            session.flush()

            def add_ledger(job_id: int, *, mode: str = 'live', state: str = 'awaiting_approval',
                           reason: str | None = None, send_attempted: bool = False,
                           origin: str | None = 'ai', with_docs: bool = True) -> AutoApplication:
                docs_meta: dict = {}
                if with_docs and origin is not None:
                    versions = _save_pair(session, 1, job_id, origin=origin, stale=False)
                    docs_meta = {
                        'language': 'en',
                        'input_digest': 'digest-v1',
                        'cv': {'version': versions['cv'], 'template': 'classic-serif-v1'},
                        'letter': {'version': versions['letter'], 'template': 'classic-serif-v1'},
                    }
                row = AutoApplication(
                    profile_id=1,
                    job_id=job_id,
                    vacancy_key=f'job:{job_id}',
                    company_keys=['employer'],
                    channel='email',
                    target=f'jobs-{job_id}@example.test',
                    mode=mode,
                    state=state,
                    reason=reason,
                    send_attempted=send_attempted,
                    documents=docs_meta,
                    layout_repair_digest='digest-v1' if with_docs else None,
                    sent_at=utcnow() if state == 'sent' else None,
                )
                session.add(row)
                session.flush()
                return row

            self.rows = {
                'awaiting': add_ledger(101, state='awaiting_approval'),
                'form_ready': add_ledger(102, state='needs_manual', reason=auto_apply.FORM_READY),
                'no_docs': add_ledger(103, state='needs_manual', reason='ambiguous_channel', with_docs=False, origin=None),
                'attempted': add_ledger(104, state='needs_manual', reason='CAPTCHA blocked', send_attempted=True),
                'sent': add_ledger(105, state='sent', send_attempted=True),
                'uncertain': add_ledger(106, state='uncertain', send_attempted=True),
                'hand_edited': add_ledger(107, state='awaiting_approval', origin='user'),
                'dry_run': add_ledger(108, mode='dry_run', state='dry_run_done'),
                'inactive': add_ledger(109, state='awaiting_approval'),
                'receipted': add_ledger(110, state='awaiting_approval'),
            }
            session.add(AutoApplySendReceipt(
                job_id=110, auto_application_id=self.rows['receipted'].id, created_at=utcnow(),
            ))

    def _edit_profile(self, summary: str = 'New summary') -> None:
        with self.sessions() as session:
            profiles.update_profile(1, profiles.ProfileRequest(name='Auto User', summary=summary), session)

    def test_profile_change_flags_only_unattempted_prepared_rows(self):
        with self.sessions() as session:
            before = auto_apply.stale_summary(session, 1)
        self.assertEqual(before, {'live': {'count': 0, 'hand_edited': 0}, 'dry_run': {'count': 0, 'hand_edited': 0}})

        self._edit_profile('Profile changed')

        with self.sessions() as session:
            after = auto_apply.stale_summary(session, 1)
            needs_you = auto_apply_api.list_auto_applications(Response(), lane='needs_you', session=session)
            sent_list = auto_apply_api.list_auto_applications(Response(), lane='sent', session=session)
            dry_list = auto_apply_api.list_auto_applications(Response(), lane='dry_run', session=session)

        self.assertEqual(after['live'], {'count': 2, 'hand_edited': 1})
        self.assertEqual(after['dry_run'], {'count': 1, 'hand_edited': 0})
        self.assertEqual(needs_you['stale'], {'mode': 'live', 'count': 2, 'hand_edited': 1})
        self.assertEqual(dry_list['stale'], {'mode': 'dry_run', 'count': 1, 'hand_edited': 0})

        by_id = {item['id']: item for item in needs_you['items']}
        self.assertTrue(by_id[self.rows['awaiting'].id]['stale_inputs'])
        self.assertTrue(by_id[self.rows['awaiting'].id]['can_regenerate'])
        self.assertIn('regenerate', by_id[self.rows['awaiting'].id]['issue']['title'].lower())

        self.assertTrue(by_id[self.rows['form_ready'].id]['stale_inputs'])
        self.assertTrue(by_id[self.rows['form_ready'].id]['can_regenerate'])

        self.assertFalse(by_id[self.rows['no_docs'].id]['stale_inputs'])
        self.assertFalse(by_id[self.rows['no_docs'].id]['can_regenerate'])

        self.assertFalse(by_id[self.rows['attempted'].id]['stale_inputs'])
        self.assertFalse(by_id[self.rows['attempted'].id]['can_regenerate'])

        self.assertFalse(by_id[self.rows['uncertain'].id]['stale_inputs'])
        self.assertFalse(by_id[self.rows['uncertain'].id]['can_regenerate'])

        self.assertTrue(by_id[self.rows['hand_edited'].id]['stale_inputs'])
        self.assertTrue(by_id[self.rows['hand_edited'].id]['has_user_edits'])
        self.assertFalse(by_id[self.rows['hand_edited'].id]['can_regenerate'])

        self.assertFalse(by_id[self.rows['receipted'].id]['stale_inputs'])
        self.assertFalse(by_id[self.rows['receipted'].id]['can_regenerate'])

        self.assertFalse(sent_list['items'][0]['stale_inputs'])
        self.assertFalse(sent_list['items'][0]['can_regenerate'])

        dry_item = dry_list['items'][0]
        self.assertTrue(dry_item['stale_inputs'])
        self.assertTrue(dry_item['can_regenerate'])

    def test_regenerate_stale_bulk_idempotency_guards_and_dry_run(self):
        self._edit_profile('Profile changed')

        # Guard: disabled auto-apply rejects regeneration.
        with self.sessions.begin() as session:
            session.get(AutoApplySettings, 1).enabled = False
        with self.sessions() as session, self.assertRaises(HTTPException) as ctx:
            auto_apply_api.regenerate_stale(Response(), auto_apply_api.RegenerateStaleRequest(mode='live'), session)
        self.assertEqual(ctx.exception.status_code, 409)

        # Guard: circuit-breaker paused live mode rejects live regeneration.
        with self.sessions.begin() as session:
            settings = session.get(AutoApplySettings, 1)
            settings.enabled = True
            settings.paused_at = utcnow()
        with self.sessions() as session, self.assertRaises(HTTPException) as ctx:
            auto_apply_api.regenerate_stale(Response(), auto_apply_api.RegenerateStaleRequest(mode='live'), session)
        self.assertEqual(ctx.exception.status_code, 409)

        # Resume and regenerate live stale rows.
        with self.sessions.begin() as session:
            session.get(AutoApplySettings, 1).paused_at = None
        with self.sessions() as session:
            result = auto_apply_api.regenerate_stale(
                Response(), auto_apply_api.RegenerateStaleRequest(mode='live'), session,
            )
        self.assertEqual(result['queued'], 2)
        self.assertEqual(result['skipped_hand_edited'], 1)
        self.assertEqual(result['skipped_inactive'], 1)
        self.assertEqual(result['remaining'], 0)
        self.assertEqual(result['status']['counts']['stale_live'], 0)

        with self.sessions() as session:
            for key in ('awaiting', 'form_ready'):
                row = session.get(AutoApplication, self.rows[key].id)
                self.assertEqual(row.state, 'queued')
                self.assertEqual(row.documents, {})
                self.assertIsNone(row.reason)
                self.assertIsNone(row.layout_repair_digest)
            # Protected rows stay untouched.
            self.assertEqual(session.get(AutoApplication, self.rows['sent'].id).state, 'sent')
            self.assertEqual(session.get(AutoApplication, self.rows['uncertain'].id).state, 'uncertain')
            self.assertEqual(session.get(AutoApplication, self.rows['attempted'].id).state, 'needs_manual')
            self.assertEqual(session.get(AutoApplication, self.rows['hand_edited'].id).state, 'awaiting_approval')
            self.assertEqual(session.get(AutoApplication, self.rows['dry_run'].id).state, 'dry_run_done')

        # Replay has one effect.
        with self.sessions() as session:
            replay = auto_apply_api.regenerate_stale(
                Response(), auto_apply_api.RegenerateStaleRequest(mode='live'), session,
            )
        self.assertEqual(replay['queued'], 0)

        # Switch to dry_run mode and regenerate dry-run stale rows.
        with self.sessions.begin() as session:
            session.get(AutoApplySettings, 1).mode = 'dry_run'
        with self.sessions() as session:
            dry_result = auto_apply_api.regenerate_stale(
                Response(), auto_apply_api.RegenerateStaleRequest(mode='dry_run'), session,
            )
        self.assertEqual(dry_result['queued'], 1)
        with self.sessions() as session:
            self.assertEqual(session.get(AutoApplication, self.rows['dry_run'].id).state, 'queued')

    def test_regenerate_single_row_and_limit_bounds(self):
        self._edit_profile('Profile changed')

        # Limit bounds bulk regeneration cleanly.
        with self.sessions() as session:
            limited = auto_apply_api.regenerate_stale(
                Response(), auto_apply_api.RegenerateStaleRequest(mode='live', limit=1), session,
            )
        self.assertEqual(limited['queued'], 1)
        self.assertEqual(limited['remaining'], 1)

        # Single-row regeneration queues the remaining eligible stale row.
        with self.sessions() as session:
            single = auto_apply_api.regenerate_auto_application(self.rows['form_ready'].id, Response(), session)
        self.assertEqual(single['state'], 'queued')

        # Single-row regeneration refuses protected / invalid rows.
        for key in ('sent', 'uncertain', 'attempted', 'hand_edited', 'inactive', 'receipted'):
            with self.sessions() as session, self.assertRaises(HTTPException) as ctx:
                auto_apply_api.regenerate_auto_application(self.rows[key].id, Response(), session)
            self.assertEqual(ctx.exception.status_code, 409, key)

    def test_issue_summary_formats_stale_states_clearly(self):
        stale_approval = auto_apply_reasons.issue_summary(
            state='awaiting_approval', channel='email', reason=None, stale_inputs=True,
        )
        self.assertEqual(stale_approval['tone'], 'warn')
        self.assertIn('regenerate', stale_approval['title'].lower())

        stale_hand_edited = auto_apply_reasons.issue_summary(
            state='awaiting_approval', channel='email', reason=None, stale_inputs=True, has_user_edits=True,
        )
        self.assertIn('hand-edited', stale_hand_edited['title'].lower())

        stale_dry = auto_apply_reasons.issue_summary(
            state='dry_run_done', channel='email', reason=None, stale_inputs=True,
        )
        self.assertEqual(stale_dry['tone'], 'warn')
        self.assertIn('outdated', stale_dry['title'].lower())


if __name__ == '__main__':
    unittest.main()
