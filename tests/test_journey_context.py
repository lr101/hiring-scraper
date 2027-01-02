import unittest
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from hiring_scraper.app import api, journey_context, models, profiles, source_changes
from hiring_scraper.app.models import (
    ApplicationDocument, ApplicationEmail, ApplicationPreparationTask, AutoApplication, utcnow,
)
from tests import pg


def _body():
    return {'schema_version': 1, 'language': 'en', 'template': 'classic-serif-v1', 'page_format': 'a4',
            'header': {'name': 'Jane Applicant', 'contacts': []}, 'sections': []}


class JourneyContextTests(unittest.TestCase):
    def setUp(self):
        self.engine = pg.engine(self)
        pg.create_isolated_schema(self.engine)
        self.session = Session(self.engine)
        self.profile = profiles.create_profile(profiles.ProfileRequest(name='Developer'), self.session)
        self.pid = self.profile['id']
        employer = models.Company(source='test', source_id='employer', name='Lumen Werke')
        other = models.Company(source='test', source_id='other', name='Other GmbH')
        feed = models.JobFeed(company=employer, provider='html_jobs', feed_url='https://lumen.test/jobs',
                              status='parsed')
        other_feed = models.JobFeed(company=other, provider='html_jobs', feed_url='https://other.test/jobs',
                                    status='parsed')
        self.jobs = [models.Job(feed=feed, external_id=str(index), title=f'Role {index}',
                                url=f'https://lumen.test/jobs/{index}', description='Build services.')
                     for index in range(3)]
        self.elsewhere = models.Job(feed=other_feed, external_id='x', title='Elsewhere role',
                                    url='https://other.test/jobs/x', description='Build services.')
        self.session.add_all([employer, other, self.elsewhere])
        self.session.flush()
        source_changes.jobs_changed(self.session, [job.id for job in [*self.jobs, self.elsewhere]])
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def save(self, job, status):
        return api.set_job_application(self.pid, job.id, api.ApplicationRequest(status=status), self.session)

    def journey(self, **kwargs):
        kwargs = {'statuses': 'all', 'q': None, 'sort': 'match', 'offset': 0, 'limit': 40, **kwargs}
        return api.list_applications(profile_ids=str(self.pid), session=self.session, **kwargs)

    def add_doc(self, job, kind, *, stale=False, origin='ai', at=None):
        self.session.add(ApplicationDocument(profile_id=self.pid, job_id=job.id, kind=kind, version=1,
                                             language='en', body=_body(), origin=origin, stale_inputs=stale,
                                             created_at=at or utcnow()))

    def add_task(self, job, state, *, at=None):
        self.session.add(ApplicationPreparationTask(
            profile_id=self.pid, job_id=job.id, state=state, updated_at=at or utcnow(),
            record={'id': f't{job.id}', 'kind': 'prepare', 'state': state, 'stage': 'letter', 'error': 'boom'}))

    def test_pending_reposts_keep_saved_role_across_stages_and_sorts(self):
        saved, board, translated = self.jobs
        saved.title = 'Backend Engineer'
        board.title = self.elsewhere.title = 'Backend Engineer (m/w/d)'
        translated.title = 'Backend Entwickler'
        board.raw_metadata = {'apply_url': 'https://lumen.test/apply/42?utm_source=board'}
        translated.raw_metadata = {'apply_url': 'https://lumen.test/apply/42'}
        source_changes.jobs_changed(self.session, [job.id for job in [*self.jobs, self.elsewhere]])
        self.save(saved, 'open')
        for job in (board, translated, self.elsewhere):
            self.save(job, 'new')

        page = self.journey(statuses='new', limit=1)
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['id'], self.elsewhere.id)
        self.assertEqual(page['counts']['open'], 1)
        self.assertEqual({item['id'] for item in self.journey(sort='posted')['items']},
                         {saved.id, self.elsewhere.id})
        self.assertEqual(self.journey(statuses='new', offset=1)['items'], [])
        self.save(saved, 'waiting_for_reply')
        self.assertEqual([item['id'] for item in self.journey(statuses='new')['items']], [self.elsewhere.id])

    def test_pending_reposts_ignore_generic_apply_links_and_keep_unresolved_send(self):
        first, second, other = self.jobs
        first.title = second.title = 'Backend Engineer'
        first.raw_metadata = other.raw_metadata = {'apply_url': 'https://lumen.test/apply'}
        source_changes.jobs_changed(self.session, [job.id for job in self.jobs])
        for job in self.jobs:
            self.save(job, 'new')
        self.assertEqual(self.journey()['counts']['new'], 2)
        self.save(second, 'open')
        self.session.add(AutoApplication(profile_id=self.pid, job_id=first.id, vacancy_key='pending',
                                         channel='form', target=first.url, mode='live', state='uncertain',
                                         send_attempted=True))
        self.session.commit()
        self.assertEqual({item['id'] for item in self.journey()['items']}, {first.id, other.id})

    def test_dismissing_a_role_does_not_resurface_a_new_copy_or_hide_a_saved_one(self):
        dismissed, repost, saved = self.jobs
        for job in self.jobs:
            job.title = 'Backend Engineer'
        source_changes.jobs_changed(self.session, [job.id for job in self.jobs])
        self.save(dismissed, 'not_interested')
        self.save(repost, 'new')
        self.assertEqual(self.journey(statuses='new')['total'], 0)
        self.save(saved, 'open')
        self.assertEqual({item['id'] for item in self.journey()['items']}, {dismissed.id, saved.id})

    def test_journey_excludes_applied_reposts_before_counting_and_paging(self):
        from hiring_scraper.app import auto_apply

        applied, repost, different = self.jobs
        applied.title = 'Backend Engineer (m/w/d)'
        repost.title = self.elsewhere.title = 'Backend Engineer'
        applied.raw_metadata = different.raw_metadata = {'apply_url': 'https://lumen.test/apply'}
        source_changes.jobs_changed(self.session, [job.id for job in [*self.jobs, self.elsewhere]])
        self.save(applied, 'waiting_for_reply')
        self.save(repost, 'new')
        self.save(different, 'new')
        self.save(self.elsewhere, 'open')
        self.assertTrue(auto_apply.company_application_limit(self.session, self.pid, repost)['same_job'])
        page = self.journey(statuses='new', limit=1)
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['counts']['new'], 1)
        self.assertEqual(page['items'][0]['id'], different.id)
        self.assertEqual({item['id'] for item in self.journey()['items']},
                         {applied.id, different.id, self.elsewhere.id})

    def test_journey_recognizes_shared_application_link_and_external_history(self):
        from hiring_scraper.auto_apply_sheet import company_keys, normalize_title

        sent, repost, imported = self.jobs
        sent.raw_metadata = {'apply_url': 'https://lumen.test/apply/42?utm_source=board'}
        repost.raw_metadata = {'apply_url': 'https://lumen.test/apply/42'}
        source_changes.jobs_changed(self.session, [sent.id, repost.id])
        self.save(repost, 'open')
        self.save(imported, 'new')
        self.save(self.elsewhere, 'new')
        self.session.add(models.AutoApplySendReceipt(job_id=sent.id))
        self.session.add(models.ExternalApplication(
            row_key='sheet', company='Lumen Werke', company_keys=company_keys('Lumen Werke'),
            title=imported.title, title_key=normalize_title(imported.title), status='interview'))
        self.session.commit()
        self.assertEqual([item['id'] for item in self.journey()['items']], [self.elsewhere.id])

    def test_unresolved_send_stays_visible_until_confirmed(self):
        job = self.jobs[0]
        self.save(job, 'open')
        attempt = AutoApplication(profile_id=self.pid, job_id=job.id, vacancy_key='pending', channel='form',
                                  target=job.url, mode='live', state='uncertain', send_attempted=True)
        self.session.add(attempt)
        self.session.flush()
        self.session.add(models.AutoApplySendReceipt(job_id=job.id, auto_application_id=attempt.id))
        self.session.commit()
        self.assertTrue(self.journey()['items'][0]['auto_application']['needs_you'])
        attempt.state = 'sent'
        self.session.commit()
        self.assertEqual(self.journey()['total'], 0)

    def test_stage_reason_names_who_moved_each_job_from_stored_evidence(self):
        from hiring_scraper.app import applications, auto_apply, auto_apply_inbox, job_search
        from hiring_scraper.app.models import JobApplication
        matched, closed, emailed, mine, sent = [*self.jobs, self.elsewhere, models.Job(
            feed=self.jobs[0].feed, external_id='s', title='Sent role', url='https://lumen.test/jobs/s',
            description='Build services.')]
        self.session.add(sent)
        self.session.flush()
        now = utcnow()
        # Radius adds a matching job; the crawler closes a posting you had applied to.
        job_search.upsert_new_match_states(self.session, [{'profile_id': self.pid, 'job_id': matched.id, 'status': 'new',
                                                          'previous_status': None, 'created_at': now, 'updated_at': now}])
        self.session.commit()
        self.save(closed, 'waiting_for_reply')
        closed.is_active, closed.closed_at = False, now
        applications.close_job_applications(self.session, [closed.id], now)
        # An interview email moves an application on; the person moves another one by hand.
        self.save(emailed, 'waiting_for_reply')
        email = ApplicationEmail(account_id='a', folder='INBOX', uidvalidity=1, uid=9, from_address='jobs@other.test',
                                 subject='Invitation to talk', received_at=now, snippet='…', kind='interview',
                                 state='suggested', job_id=emailed.id)
        self.session.add(email)
        self.session.flush()
        self.assertTrue(auto_apply_inbox.apply_effect(self.session, email, automatic=True))
        self.save(mine, 'open')
        self.save(mine, 'interview')
        # Auto-apply sent one live.
        self.session.add(AutoApplication(profile_id=self.pid, job_id=sent.id, vacancy_key='s', channel='email',
                                         target='jobs@lumen.test', mode='live', state='sent', send_attempted=True,
                                         sent_at=now))
        auto_apply.mark_job_applied_on_sent(self.session, self.pid, sent.id, now)
        self.session.commit()

        items = {item['id']: item for item in self.journey()['items']}
        reason = {job_id: item['stage_reason'] for job_id, item in items.items()}
        self.assertEqual(reason[matched.id]['by'], 'match')
        self.assertEqual((items[closed.id]['application']['status'], reason[closed.id]['by']), ('rejected', 'posting_closed'))
        self.assertEqual(reason[emailed.id]['by'], 'email')
        self.assertEqual(reason[emailed.id]['subject'], 'Invitation to talk')
        self.assertFalse(reason[emailed.id]['confirmed'])
        self.assertEqual((reason[mine.id]['by'], reason[mine.id]['from']), ('you', 'open'))
        self.assertEqual(reason[sent.id]['by'], 'auto_apply')

        # Nearby cases that must stay "you": moving an emailed job on by hand afterwards, and
        # rejecting a job yourself after its posting closed at some other time.
        self.save(emailed, 'accepted')
        later = utcnow() + timedelta(minutes=5)
        row = self.session.scalar(select(JobApplication).where(JobApplication.job_id == closed.id))
        row.status, row.updated_at = 'not_interested', later
        self.session.commit()
        items = {item['id']: item for item in self.journey()['items']}
        self.assertEqual(items[emailed.id]['stage_reason']['by'], 'you')
        self.assertEqual(items[closed.id]['stage_reason']['by'], 'you')
        detail = api.get_job(mine.id, profile_id=self.pid, session=self.session, latitude=None, longitude=None,
                             radius_km=None, place=None, country_code=None, include_analysis=False)
        self.assertEqual(detail['stage_reason']['by'], 'you')

    def test_employer_history_shows_the_last_application_to_the_same_employer_only(self):
        self.save(self.jobs[0], 'waiting_for_reply')
        self.save(self.jobs[1], 'open')
        self.save(self.elsewhere, 'open')

        items = {item['id']: item for item in self.journey()['items']}

        history = items[self.jobs[1].id]['employer_history']
        self.assertEqual(history['job_id'], self.jobs[0].id)
        self.assertEqual(history['title'], 'Role 0')
        self.assertEqual(history['applied_count'], 1)
        self.assertIsNotNone(history['last_applied_at'])
        self.assertIsNone(items[self.jobs[0].id]['employer_history'],
                          'a job must not report its own application as an earlier one')
        self.assertIsNone(items[self.elsewhere.id]['employer_history'],
                          'an application to another employer must not leak across')

    def test_employer_history_reports_the_most_recent_of_several_applications(self):
        self.save(self.jobs[0], 'waiting_for_reply')
        self.save(self.jobs[1], 'waiting_for_reply')
        event = self.session.query(models.ApplicationMomentumEvent).filter_by(job_id=self.jobs[0].id).one()
        event.occurred_at = utcnow() - timedelta(days=30)
        self.session.commit()

        history = journey_context.employer_history(self.session, [self.pid], [self.jobs[2]])[self.jobs[2].id]

        self.assertEqual(history['job_id'], self.jobs[1].id)
        self.assertEqual(history['applied_count'], 2)

    def test_document_status_distinguishes_every_preparation_state(self):
        roles = [models.Job(feed=self.jobs[0].feed, external_id=f'd{index}', title=f'Doc {index}',
                            url=f'https://lumen.test/docs/{index}') for index in range(7)]
        self.session.add_all(roles)
        self.session.flush()
        none, ready, partial, outdated, generating, failed, recovered = roles
        for job in (ready, outdated, recovered):
            self.add_doc(job, 'cv', stale=job is outdated)
            self.add_doc(job, 'letter')
        self.add_doc(partial, 'cv', origin='user')
        self.add_doc(failed, 'cv', at=utcnow() - timedelta(hours=1))
        self.add_task(generating, 'running')
        self.add_task(failed, 'partial')
        self.add_task(recovered, 'failed', at=utcnow() - timedelta(hours=2))
        self.session.commit()

        status = journey_context.document_status(self.session, [(self.pid, job.id) for job in roles])

        states = {job.title: status[(self.pid, job.id)]['state'] for job in roles}
        self.assertEqual(states, {'Doc 0': 'none', 'Doc 1': 'ready', 'Doc 2': 'partial', 'Doc 3': 'outdated',
                                  'Doc 4': 'generating', 'Doc 5': 'failed', 'Doc 6': 'ready'})
        self.assertTrue(status[(self.pid, partial.id)]['hand_edited'])
        self.assertEqual(status[(self.pid, failed.id)]['error'], 'boom')
        self.assertEqual(status[(self.pid, generating.id)]['stage'], 'letter')
        self.assertEqual(status[(self.pid, ready.id)]['versions'], {'cv': 1, 'letter': 1})
        self.assertEqual(status[(self.pid, ready.id)]['language'], 'en')
        self.assertEqual(status[(self.pid, none.id)]['versions'], {})
        self.assertIsNone(status[(self.pid, none.id)]['language'], 'without the job there is no language to guess')
        guessed = journey_context.document_status(self.session, [(self.pid, none.id)], jobs={none.id: none})
        self.assertIn(guessed[(self.pid, none.id)]['language'], ('en', 'de'))

    def test_matched_emails_appear_on_the_row_and_the_job_page(self):
        self.save(self.jobs[0], 'waiting_for_reply')
        self.save(self.jobs[1], 'open')
        now = utcnow()
        for uid, (subject, kind, at) in enumerate((('Thanks for applying', 'acknowledgement', now - timedelta(days=2)),
                                                   ('Interview invitation', 'interview', now)), start=1):
            self.session.add(ApplicationEmail(account_id='a', folder='INBOX', uidvalidity=1, uid=uid,
                                              from_address='jobs@lumen.test', subject=subject, received_at=at,
                                              snippet='…', kind=kind, state='info', job_id=self.jobs[0].id))
        self.session.commit()

        items = {item['id']: item for item in self.journey()['items']}
        detail = api.get_job(self.jobs[0].id, session=self.session, profile_id=self.pid, latitude=None, longitude=None,
                             radius_km=None, place=None, country_code=None, include_analysis=False)

        self.assertEqual(items[self.jobs[0].id]['emails']['count'], 2)
        self.assertEqual(items[self.jobs[0].id]['emails']['latest']['subject'], 'Interview invitation')
        self.assertFalse(items[self.jobs[0].id]['emails']['has_suggestion'])
        self.assertIsNone(items[self.jobs[1].id]['emails'])
        self.assertEqual([email['subject'] for email in detail['emails']],
                         ['Interview invitation', 'Thanks for applying'])
        self.assertIn('applied_by', detail['emails'][0])
        self.assertIn('documents', detail)
        self.assertIn('employer_history', detail)

        # A suggested rejection email flags has_suggestion on the Journey row summary.
        self.session.add(ApplicationEmail(account_id='a', folder='INBOX', uidvalidity=1, uid=3,
                                          from_address='jobs@lumen.test', subject='Absage',
                                          received_at=now + timedelta(minutes=1), snippet='Leider…',
                                          kind='rejection', state='suggested', job_id=self.jobs[0].id))
        self.session.commit()
        updated = {item['id']: item for item in self.journey()['items']}
        self.assertEqual(updated[self.jobs[0].id]['emails']['count'], 3)
        self.assertTrue(updated[self.jobs[0].id]['emails']['has_suggestion'])

    def test_auto_apply_summary_prefers_the_live_record_and_flags_work_that_needs_you(self):
        self.save(self.jobs[0], 'automated_application')
        self.save(self.jobs[1], 'new')
        self.session.add_all([
            AutoApplication(profile_id=self.pid, job_id=self.jobs[0].id, vacancy_key='a', channel='email',
                            target='jobs@lumen.test', mode='dry_run', state='dry_run_done'),
            AutoApplication(profile_id=self.pid, job_id=self.jobs[0].id, vacancy_key='b', channel='email',
                            target='jobs@lumen.test', mode='live', state='sent', send_attempted=True,
                            sent_at=utcnow()),
            AutoApplication(profile_id=self.pid, job_id=self.jobs[1].id, vacancy_key='c', channel='form',
                            target='https://lumen.test/apply', mode='live', state='needs_manual'),
        ])
        self.session.commit()

        items = {item['id']: item for item in self.journey()['items']}

        self.assertEqual(items[self.jobs[0].id]['auto_application']['state'], 'sent')
        self.assertFalse(items[self.jobs[0].id]['auto_application']['needs_you'])
        self.assertTrue(items[self.jobs[1].id]['auto_application']['needs_you'])
        self.assertEqual(items[self.jobs[1].id]['stage_reason']['by'], 'auto_apply')
        self.assertEqual(items[self.jobs[1].id]['stage_reason']['auto_state'], 'needs_manual')

    def test_needs_you_filter_lists_only_pending_jobs_auto_apply_waits_on(self):
        waiting, in_progress, applied = self.jobs
        self.save(waiting, 'new')
        self.save(in_progress, 'new')
        self.save(applied, 'waiting_for_reply')
        self.save(self.elsewhere, 'open')
        self.session.add_all([
            AutoApplication(profile_id=self.pid, job_id=job.id, vacancy_key=str(job.id), channel='form',
                            target=job.url, mode='live', state=state)
            for job, state in ((waiting, 'needs_manual'), (in_progress, 'preparing'), (applied, 'failed'),
                               (self.elsewhere, 'uncertain'))])
        self.session.commit()

        everything = self.journey()
        self.assertEqual((everything['total'], everything['needs_you_count']), (4, 2))
        filtered = self.journey(needs_you=True, statuses='new,open,in_gots_hand')
        self.assertEqual({item['id'] for item in filtered['items']}, {waiting.id, self.elsewhere.id})
        self.assertEqual((filtered['total'], filtered['needs_you_count']), (2, 2))
        self.assertEqual(filtered['counts'], everything['counts'])

        self.save(waiting, 'not_interested')
        self.assertEqual(self.journey(needs_you=True)['needs_you_count'], 1)

    def test_needs_you_filter_pages_past_the_context_row_limit(self):
        total = journey_context.MAX_PAGE_ROWS + 1
        jobs = [models.Job(feed=self.jobs[0].feed, external_id=f'many-{index}', title=f'Many {index}',
                           url=f'https://lumen.test/many/{index}', description='Build services.')
                for index in range(total)]
        self.session.add_all(jobs)
        self.session.flush()
        for job in jobs:
            self.session.add(models.JobApplication(profile_id=self.pid, job_id=job.id, status='new'))
            self.session.add(AutoApplication(profile_id=self.pid, job_id=job.id, vacancy_key=str(job.id),
                                             channel='form', target=job.url, mode='live', state='needs_manual'))
        self.session.commit()
        page = self.journey(needs_you=True, offset=40)
        self.assertEqual((page['total'], page['needs_you_count'], len(page['items'])), (total, total, 40))

    def test_list_rows_drop_raw_metadata_and_context_calls_are_bounded(self):
        self.save(self.jobs[0], 'open')
        item = self.journey()['items'][0]
        self.assertNotIn('raw_metadata', item)
        self.assertEqual(item['documents']['state'], 'none')

        at_limit = [(self.pid, job_id) for job_id in range(1, journey_context.MAX_PAGE_ROWS + 1)]
        self.assertEqual(len(journey_context.document_status(self.session, at_limit)), journey_context.MAX_PAGE_ROWS)
        with self.assertRaises(ValueError):
            journey_context.document_status(self.session, [*at_limit, (self.pid, 10_000)])


if __name__ == '__main__':
    unittest.main()
