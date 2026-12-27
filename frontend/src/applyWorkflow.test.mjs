import assert from 'node:assert/strict'
import { after, before, describe, it } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import {
  buildEmailSendPayload,
  extractAddressedTo,
  extractCompletenessWarnings,
  extractEmailAttachments,
  extractFilledFields,
  extractUploadedDocuments,
  hasEmployerContactEmail,
  hasReadyDocuments,
  recommendedSubmissionTab,
  resolveFinishStage,
  resolvePreparationNextAction,
  shouldDefaultHandoffOpen,
  withApplyTab,
} from './applyHandoff.ts'
import { missingFormFields } from './profile.ts'
import { flushDraftCoordinator } from './useApplicationDraft.ts'

const NOT_YET_APPLIED = new Set(['new', 'open', 'in_gots_hand'])

describe('Goal 4: next-action bar and channel-aware deep links', () => {
  it('routes through generate -> channel submission -> mark applied without auto-applying', () => {
    const generate = resolvePreparationNextAction({
      closed: false,
      applied: false,
      documentsLoaded: true,
      hasDocuments: false,
      preparing: false,
      canPrepare: true,
      baseNeedsReview: false,
      emailReady: false,
      hasPostingUrl: true,
      handedOff: false,
      activeTab: 'cv',
    })
    assert.deepEqual(generate, {
      kind: 'generate',
      label: 'Generate documents',
      summary: 'Create a tailored CV and cover letter for this role.',
      targetTab: undefined,
    })

    assert.equal(
      resolvePreparationNextAction({
        closed: false,
        applied: false,
        documentsLoaded: true,
        hasDocuments: false,
        preparing: false,
        canPrepare: true,
        baseNeedsReview: false,
        emailReady: false,
        hasPostingUrl: true,
        handedOff: false,
        activeTab: 'setup',
      }),
      null,
    )

    const reviewBase = resolvePreparationNextAction({
      closed: false,
      applied: false,
      documentsLoaded: true,
      hasDocuments: false,
      preparing: false,
      canPrepare: false,
      baseNeedsReview: true,
      emailReady: false,
      hasPostingUrl: true,
      handedOff: false,
      activeTab: 'cv',
    })
    assert.equal(reviewBase?.kind, 'review_base')
    assert.equal(reviewBase?.targetTab, 'setup')

    const toEmail = resolvePreparationNextAction({
      closed: false,
      applied: false,
      documentsLoaded: true,
      hasDocuments: true,
      preparing: false,
      canPrepare: true,
      baseNeedsReview: false,
      emailReady: true,
      recipient: 'jobs@acme.de',
      hasPostingUrl: true,
      handedOff: false,
      activeTab: 'cv',
    })
    assert.deepEqual(toEmail, {
      kind: 'email',
      label: 'Review & send email',
      summary: 'Ready to send to jobs@acme.de.',
      targetTab: 'email',
    })

    const toForm = resolvePreparationNextAction({
      closed: false,
      applied: false,
      documentsLoaded: true,
      hasDocuments: true,
      preparing: false,
      canPrepare: true,
      baseNeedsReview: false,
      emailReady: false,
      hasPostingUrl: true,
      handedOff: false,
      activeTab: 'letter',
    })
    assert.equal(toForm?.kind, 'form')
    assert.equal(toForm?.targetTab, 'apply')

    const markApplied = resolvePreparationNextAction({
      closed: false,
      applied: false,
      documentsLoaded: true,
      hasDocuments: true,
      preparing: false,
      canPrepare: true,
      baseNeedsReview: false,
      emailReady: false,
      hasPostingUrl: true,
      handedOff: true,
      activeTab: 'apply',
    })
    assert.equal(markApplied?.kind, 'mark_applied')
    assert.equal(markApplied?.label, 'Mark as applied')

    assert.equal(
      resolvePreparationNextAction({
        closed: false,
        applied: true,
        documentsLoaded: true,
        hasDocuments: true,
        preparing: false,
        canPrepare: true,
        baseNeedsReview: false,
        emailReady: true,
        hasPostingUrl: true,
        handedOff: true,
        activeTab: 'cv',
      }),
      null,
    )
  })

  it('deep-links ready documents to email or apply while respecting confirmed negative email evidence', () => {
    assert.equal(hasReadyDocuments({ state: 'ready' }), true)
    assert.equal(hasReadyDocuments({ state: 'none' }), false)
    assert.equal(hasReadyDocuments({ state: 'outdated' }), false)

    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'ready' },
        autoApplicationChannel: 'email',
        hasPostingUrl: true,
      }),
      'email',
    )
    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'ready' },
        rawMetadata: { application_email: 'karriere@orbit.de' },
        hasPostingUrl: true,
      }),
      'email',
    )
    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'ready' },
        description: 'Send your CV to recruiting@orbit.de.',
        hasPostingUrl: true,
      }),
      'email',
    )
    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'ready' },
        description: 'Bitte keine Bewerbungen per E-Mail senden. Kontakt: info@orbit.de',
        rawMetadata: { application_email: 'info@orbit.de' },
        hasPostingUrl: true,
      }),
      'apply',
    )
    assert.equal(
      hasEmployerContactEmail({
        description: 'Privacy questions: datenschutz@orbit.de or noreply@orbit.de',
      }),
      false,
    )
    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'ready' },
        description: 'Apply via our online portal.',
        hasPostingUrl: true,
      }),
      'apply',
    )
    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'ready' },
        description: 'Apply directly.',
        hasPostingUrl: false,
      }),
      'email',
    )
    assert.equal(
      recommendedSubmissionTab({
        documents: { state: 'none' },
        autoApplicationChannel: 'email',
        hasPostingUrl: true,
      }),
      null,
    )

    assert.equal(
      withApplyTab('/jobs/42/apply?profile_id=7&from=applications', 'email'),
      '/jobs/42/apply?profile_id=7&from=applications&tab=email',
    )
    assert.equal(
      withApplyTab('/jobs/42/apply?profile_id=7', 'apply'),
      '/jobs/42/apply?profile_id=7&tab=apply',
    )
    assert.equal(
      withApplyTab('/jobs/42/apply?profile_id=7', null),
      '/jobs/42/apply?profile_id=7',
    )
  })
})

describe('Goal 4: debounced draft flush before submission', () => {
  it('cancels pending debounce timer and saves dirty draft immediately', async () => {
    let timerCancelled = false
    let dirty = true
    let saved = { version: 1, revision: 'r1' }
    let saveCalls = 0

    const result = await flushDraftCoordinator({
      cancelPendingTimer: () => { timerCancelled = true },
      awaitInFlight: async () => {},
      getSnapshot: () => ({ saved, dirty, blocked: false }),
      saveNow: async () => {
        saveCalls += 1
        saved = { version: 2, revision: 'r2' }
        dirty = false
        return 2
      },
    })

    assert.equal(timerCancelled, true)
    assert.equal(saveCalls, 1)
    assert.deepEqual(result, { ok: true, saved: { version: 2, revision: 'r2' } })
  })

  it('waits for an in-flight save and flushes follow-up edits before resolving', async () => {
    let inFlightResolved = false
    let dirty = true
    let saved = { version: 1, revision: 'r1' }
    let saveCalls = 0

    const result = await flushDraftCoordinator({
      cancelPendingTimer: () => {},
      awaitInFlight: async () => {
        if (!inFlightResolved) {
          inFlightResolved = true
          saved = { version: 2, revision: 'r2' }
        }
      },
      getSnapshot: () => ({ saved, dirty, blocked: false }),
      saveNow: async () => {
        saveCalls += 1
        saved = { version: 3, revision: 'r3' }
        dirty = false
        return 3
      },
    })

    assert.equal(inFlightResolved, true)
    assert.equal(saveCalls, 1)
    assert.deepEqual(result, { ok: true, saved: { version: 3, revision: 'r3' } })
  })

  it('refuses to proceed when a draft has a conflict or save error', async () => {
    const conflicted = await flushDraftCoordinator({
      cancelPendingTimer: () => {},
      awaitInFlight: async () => {},
      getSnapshot: () => ({ saved: { version: 1, revision: 'r1' }, dirty: true, blocked: true }),
      saveNow: async () => { throw new Error('must not save when blocked') },
    })
    assert.equal(conflicted.ok, false)

    const failed = await flushDraftCoordinator({
      cancelPendingTimer: () => {},
      awaitInFlight: async () => {},
      getSnapshot: () => ({ saved: { version: 1, revision: 'r1' }, dirty: true, blocked: false }),
      saveNow: async () => undefined,
    })
    assert.equal(failed.ok, false)

    let cleanSaveCalls = 0
    const clean = await flushDraftCoordinator({
      cancelPendingTimer: () => {},
      awaitInFlight: async () => {},
      getSnapshot: () => ({ saved: { version: 4, revision: 'r4' }, dirty: false, blocked: false }),
      saveNow: async () => { cleanSaveCalls += 1; return 4 },
    })
    assert.equal(cleanSaveCalls, 0)
    assert.deepEqual(clean, { ok: true, saved: { version: 4, revision: 'r4' } })
  })
})

describe('Goal 4: mobile handoff, explicit email attachments, and Applied sync', () => {
  it('defaults handoff open on narrow viewports only when no live AI session is active', () => {
    assert.equal(shouldDefaultHandoffOpen(true, false), true)
    assert.equal(shouldDefaultHandoffOpen(true, true), false)
    assert.equal(shouldDefaultHandoffOpen(false, false), false)
    assert.equal(shouldDefaultHandoffOpen(false, true), false)
  })

  it('always sends explicit attachments array including empty array when all attachments are unchecked', () => {
    const allUnchecked = buildEmailSendPayload({
      to: ' hr@acme.de ',
      subject: ' Application ',
      body: ' Hello ',
      defaultDocuments: ['cv', 'cover_letter', 'attachment_1'],
      optionalDocuments: ['attachment_2'],
      overrides: { cv: false, cover_letter: false, attachment_1: false },
    })
    assert.equal(Object.hasOwn(allUnchecked, 'attachments'), true)
    assert.deepEqual(allUnchecked, {
      to: 'hr@acme.de',
      subject: 'Application',
      body: 'Hello',
      attachments: [],
    })

    const defaultsKept = buildEmailSendPayload({
      to: 'hr@acme.de',
      subject: 'Application',
      body: 'Hello',
      defaultDocuments: ['cv', 'cover_letter'],
      optionalDocuments: ['attachment_2'],
      overrides: {},
    })
    assert.deepEqual(defaultsKept.attachments, ['cv', 'cover_letter'])

    const customized = buildEmailSendPayload({
      to: 'hr@acme.de',
      subject: 'Application',
      body: 'Hello',
      defaultDocuments: ['cv', 'cover_letter'],
      optionalDocuments: ['attachment_2'],
      overrides: { cover_letter: false, attachment_2: true },
    })
    assert.deepEqual(customized.attachments, ['cv', 'attachment_2'])
  })

  it('syncs FinishApplication immediately to Applied when emailSent flips true without downgrading later stages', () => {
    assert.equal(resolveFinishStage('open', true, NOT_YET_APPLIED), 'waiting_for_reply')
    assert.equal(resolveFinishStage('new', true, NOT_YET_APPLIED), 'waiting_for_reply')
    assert.equal(resolveFinishStage(null, true, NOT_YET_APPLIED), 'waiting_for_reply')
    assert.equal(resolveFinishStage(undefined, true, NOT_YET_APPLIED), 'waiting_for_reply')
    assert.equal(resolveFinishStage('interview', true, NOT_YET_APPLIED), 'interview')
    assert.equal(resolveFinishStage('open', false, NOT_YET_APPLIED), 'open')
  })
})

describe('Goal 4: Auto-Apply audit preview extraction', () => {
  it('extracts all email snapshot attachments beyond CV and cover letter', () => {
    assert.deepEqual(
      extractEmailAttachments({
        email_snapshot: {
          attachments: {
            cv: 'Ada_Lovelace_CV.pdf',
            letter: 'Ada_Lovelace_Cover_Letter.pdf',
            empty_slot: '',
            attachment_7: 'Arbeitszeugnis_2025.pdf',
            duplicate: 'Ada_Lovelace_CV.pdf',
          },
        },
      }),
      [
        { key: 'cv', filename: 'Ada_Lovelace_CV.pdf' },
        { key: 'letter', filename: 'Ada_Lovelace_Cover_Letter.pdf' },
        { key: 'attachment_7', filename: 'Arbeitszeugnis_2025.pdf' },
      ],
    )

    assert.deepEqual(
      extractEmailAttachments({
        email: { attachments: ['CV.pdf', 'Letter.pdf', 'Diploma.pdf'] },
      }),
      [
        { key: 'attachment_0', filename: 'CV.pdf' },
        { key: 'attachment_1', filename: 'Letter.pdf' },
        { key: 'attachment_2', filename: 'Diploma.pdf' },
      ],
    )
  })

  it('extracts optional filled_fields, uploaded_documents, completeness_warnings, missing_asks, and addressee', () => {
    assert.deepEqual(
      extractFilledFields({
        form_audit: {
          filled_fields: [
            { label: 'Full name', value: 'Ada Lovelace' },
            { field: 'Notice period', answer: '4 weeks' },
          ],
        },
        filled_fields: {
          'Full name': 'Ada Lovelace',
          'Salary expectation': '75,000 EUR',
        },
      }),
      [
        { label: 'Full name', value: 'Ada Lovelace' },
        { label: 'Notice period', value: '4 weeks' },
        { label: 'Salary expectation', value: '75,000 EUR' },
      ],
    )

    assert.deepEqual(
      extractUploadedDocuments({
        form_audit: { uploaded_documents: ['Ada_CV.pdf', 'Ada_Letter.pdf'] },
        uploaded_documents: ['Ada_Letter.pdf', 'Zeugnis.pdf'],
      }),
      ['Ada_CV.pdf', 'Ada_Letter.pdf', 'Zeugnis.pdf'],
    )

    assert.deepEqual(
      extractCompletenessWarnings({
        completeness_warnings: ['Salary expectation requested in posting'],
        missing_asks: [{ ask: 'Earliest start date not specified' }],
        email: { missing_asks: ['Salary expectation requested in posting'] },
      }),
      [
        'Salary expectation requested in posting',
        'Earliest start date not specified',
      ],
    )

    assert.deepEqual(
      extractEmailAttachments({
        attachments: [
          { key: 'cv', filename: 'Ada_CV.pdf' },
          { key: 'attachment_7', filename: 'Zeugnis.pdf' },
        ],
      }),
      [
        { key: 'cv', filename: 'Ada_CV.pdf' },
        { key: 'attachment_7', filename: 'Zeugnis.pdf' },
      ],
    )

    assert.deepEqual(
      extractCompletenessWarnings({ skipped_attachments: ['Huge_Portfolio.pdf'] }),
      ['Attachment exceeds email size limit: Huge_Portfolio.pdf'],
    )

    assert.equal(
      extractAddressedTo({ email_snapshot: { contact_name: 'Anna Müller', salutation: 'Liebe Frau Müller,' } }),
      'Anna Müller',
    )
    assert.equal(
      extractAddressedTo({ email: { salutation: 'Dear Sarah Jenkins,' } }),
      'Dear Sarah Jenkins,',
    )
    assert.equal(extractAddressedTo({}), null)
  })
})

describe('Auto-apply readiness: profile fields that unlock more web forms', () => {
  const complete = {
    id: 7,
    application_details: {
      postal_code: '22301',
      house_number: '12a',
      birth_date: '1992-02-29',
      preferences: { notice_period: '3 months' },
    },
  }
  let server
  let WebFormReadiness

  before(async () => {
    server = await createServer({
      root: new URL('..', import.meta.url).pathname,
      server: { middlewareMode: true },
      appType: 'custom',
      logLevel: 'error',
    });
    ({ WebFormReadiness } = await server.ssrLoadModule('/src/autoApply/AutoApplyConfigPanel.tsx'))
  })
  after(() => server?.close())

  const render = profile => renderToStaticMarkup(createElement(WebFormReadiness, { profile }))

  it('reports every empty field, including a house number that only appears in the street', () => {
    assert.deepEqual(missingFormFields({}), ['postal_code', 'house_number', 'birth_date', 'notice_period'])
    assert.deepEqual(
      missingFormFields({
        application_details: { ...complete.application_details, street: 'Lindenallee 12a', house_number: ' ' },
      }),
      ['house_number'],
    )
    assert.deepEqual(missingFormFields(complete), [])
  })

  it('accepts a notice period saved in German only', () => {
    const { preferences: _, ...details } = complete.application_details
    assert.deepEqual(missingFormFields({ application_details: details }), ['notice_period'])
    assert.deepEqual(
      missingFormFields({
        application_details: details,
        localized_content: { de: { application_preferences: { notice_period: 'Drei Monate' } } },
      }),
      [],
    )
  })

  it('lists missing fields with a profile link and hides once complete or while the profile is unavailable', () => {
    const markup = render({
      ...complete,
      application_details: { ...complete.application_details, house_number: '', birth_date: '' },
    })
    assert.match(markup, /Unlock more web forms/)
    assert.match(markup, /House number/)
    assert.match(markup, /Date of birth/)
    assert.doesNotMatch(markup, /Postal code|Notice period/)
    assert.match(markup, /href="\/profile\/7\/edit#profile-details"/)
    assert.equal(render(complete), '')
    assert.equal(render(null), '')
  })
})
