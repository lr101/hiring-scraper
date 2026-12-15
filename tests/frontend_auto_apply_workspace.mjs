import assert from 'node:assert/strict'
import {
  buildAutoApplyEditDocsHref,
  buildAutoApplyJobHref,
  buildAutoApplyReturnHref,
  buildJobApplyHref,
  buildWorkspaceHash,
  formatRelativeTime,
  getItemIssue,
  groupNeedsYouItems,
  parseAutoApplyOrigin,
  parseWorkspaceHash,
  pickNextSelection,
  resolveSelectedId,
  shouldPushInspectorHistory,
  totalPdfIssues,
} from '../frontend/src/autoApply/workspaceModel.ts'
import { canGoBackToHref, normalizeLocalUrl } from '../frontend/src/navigation.ts'

assert.deepEqual(parseWorkspaceHash(''), { tab: 'queue', lane: 'needs_you', selectedId: null })
assert.deepEqual(parseWorkspaceHash('#queue'), { tab: 'queue', lane: 'needs_you', selectedId: null })
assert.deepEqual(parseWorkspaceHash('#queue/needs-you/171'), { tab: 'queue', lane: 'needs_you', selectedId: 171 })
assert.deepEqual(parseWorkspaceHash('#queue/dry-run/42'), { tab: 'queue', lane: 'dry_run', selectedId: 42 })
assert.deepEqual(parseWorkspaceHash('#inbox'), { tab: 'inbox', lane: 'needs_you', selectedId: null })
assert.deepEqual(parseWorkspaceHash('#settings'), { tab: 'settings', lane: 'needs_you', selectedId: null })
assert.equal(buildWorkspaceHash('queue', 'needs_you', 171), '#queue/needs-you/171')
assert.equal(buildWorkspaceHash('queue', 'sent', null), '#queue/sent')
assert.equal(buildWorkspaceHash('settings', 'needs_you', 171), '#settings')

const baseItem = {
  job_id: 1,
  job_title: 'Role',
  company_name: 'Co',
  channel: 'form',
  target: 'https://example.com/apply',
  mode: 'live',
  send_attempted: false,
  reason: null,
  attempts: 0,
  next_attempt_at: null,
  created_at: '2026-12-14T10:00:00Z',
  updated_at: '2026-12-14T10:00:00Z',
  sent_at: null,
  notified_at: null,
  notification_status: null,
}

const sampleItems = [
  { ...baseItem, id: 10, state: 'uncertain', send_attempted: true, reason: 'Check receipt' },
  { ...baseItem, id: 20, state: 'awaiting_approval' },
  { ...baseItem, id: 30, state: 'needs_manual', reason: 'ambiguous_channel' },
]

const groups = groupNeedsYouItems(sampleItems)
assert.deepEqual(groups.map(g => g.key), ['uncertain', 'awaiting_approval', 'needs_manual'])
assert.equal(pickNextSelection(sampleItems, 10), 20)
assert.equal(pickNextSelection(sampleItems, 30), 20)
assert.equal(pickNextSelection([sampleItems[0]], 10), null)
assert.equal(resolveSelectedId(sampleItems, 999), 10)
assert.equal(resolveSelectedId(sampleItems, 20), 20)

assert.equal(
  getItemIssue({ ...baseItem, id: 40, state: 'skipped', reason: 'match_ineligible' }).title,
  'Does not meet must-haves',
)
assert.equal(
  getItemIssue({ ...baseItem, id: 41, state: 'skipped', reason: 'posting_unavailable' }).title,
  'Posting closed on portal',
)
assert.equal(
  getItemIssue({ ...baseItem, id: 43, state: 'awaiting_approval', stale_inputs: true }).title,
  'Profile changed — regenerate before approving',
)
assert.equal(
  getItemIssue({ ...baseItem, id: 44, state: 'awaiting_approval', stale_inputs: true, has_user_edits: true }).title,
  'Profile changed — update hand-edited documents',
)
assert.equal(
  totalPdfIssues({
    ...baseItem,
    id: 42,
    state: 'awaiting_approval',
    documents_summary: {
      cv: { filename: 'cv.pdf', pages: 2, pdf_available: true, pdf_verified: true, pdf_issues: 0, pdf_url: '/cv', download_url: '/cv?download=true' },
      letter: { filename: 'letter.pdf', pages: 1, pdf_available: true, pdf_verified: true, pdf_issues: 2, pdf_url: '/letter', download_url: '/letter?download=true' },
    },
  }),
  2,
)
assert.equal(formatRelativeTime('2026-12-14T10:00:00Z', Date.parse('2026-12-14T10:05:00Z')), '5m ago')

// Mobile inspector history transitions:
// Opening an item from the queue pushes a history entry so phone back returns to the queue
// rather than leaving /auto-apply for Journey or Explore.
assert.equal(shouldPushInspectorHistory(null, 171), true)
// Stepping between items while inspecting replaces in place so a single back still returns to the queue.
assert.equal(shouldPushInspectorHistory(171, 172), false)
// Explicit replace (e.g. reconciliation or auto-advance) never pushes extra entries.
assert.equal(shouldPushInspectorHistory(null, 171, true), false)
assert.equal(shouldPushInspectorHistory(171, null), false)

// Job and document-editor links launched from Auto-apply preserve the return workspace route.
const jobFromInspector = buildAutoApplyJobHref(55, '#queue/needs-you/171', 9)
assert.equal(jobFromInspector, '/jobs/55?profile_id=9&from=auto-apply&return=%23queue%2Fneeds-you%2F171')
const jobOrigin = parseAutoApplyOrigin(new URL(jobFromInspector, 'http://localhost').search)
assert.deepEqual(jobOrigin, {
  fromAutoApply: true,
  viaJob: false,
  returnHref: '/auto-apply#queue/needs-you/171',
  returnHash: '#queue/needs-you/171',
})

const jobFromInbox = buildAutoApplyJobHref(55, '#inbox')
assert.equal(jobFromInbox, '/jobs/55?from=auto-apply&return=%23inbox')
assert.equal(parseAutoApplyOrigin(new URL(jobFromInbox, 'http://localhost').search).returnHref, '/auto-apply#inbox')

const editFromInspector = buildAutoApplyEditDocsHref(55, '#queue/sent/42', 9)
assert.equal(editFromInspector, '/jobs/55/apply?profile_id=9&from=auto-apply&return=%23queue%2Fsent%2F42')
const editOrigin = parseAutoApplyOrigin(new URL(editFromInspector, 'http://localhost').search)
assert.equal(editOrigin.fromAutoApply, true)
assert.equal(editOrigin.viaJob, false)
assert.equal(editOrigin.returnHref, '/auto-apply#queue/sent/42')

// Navigating from an Auto-apply-opened Job page to the preparation studio marks via=job
// so "Back to job" stays on the job page while keeping Auto-apply origin intact.
const applyViaJob = buildJobApplyHref(55, 9, new URL(jobFromInspector, 'http://localhost').search)
assert.equal(applyViaJob, '/jobs/55/apply?profile_id=9&from=auto-apply&return=%23queue%2Fneeds-you%2F171&via=job')
const viaJobOrigin = parseAutoApplyOrigin(new URL(applyViaJob, 'http://localhost').search)
assert.equal(viaJobOrigin.fromAutoApply, true)
assert.equal(viaJobOrigin.viaJob, true)
assert.equal(viaJobOrigin.returnHref, '/auto-apply#queue/needs-you/171')

// Nearby non-auto-apply origins continue working as before.
assert.equal(parseAutoApplyOrigin('?from=applications&profile_id=9').fromAutoApply, false)
assert.equal(parseAutoApplyOrigin('?view=jobs').fromAutoApply, false)
assert.equal(
  buildJobApplyHref(55, 9, '?from=applications&status=open&profile_ids=9'),
  '/jobs/55/apply?profile_id=9&from=applications&profile_ids=9&status=open',
)
assert.equal(buildJobApplyHref(55, 9, '?view=jobs'), '/jobs/55/apply?profile_id=9')

// Untrusted return parameters are canonicalized inside /auto-apply and cannot redirect elsewhere.
assert.equal(buildAutoApplyReturnHref('https://evil.example/phish'), '/auto-apply#queue')
assert.equal(buildAutoApplyReturnHref('//evil.example/phish'), '/auto-apply#queue')
assert.equal(buildAutoApplyReturnHref(''), '/auto-apply')

// History back helper matches regardless of query parameter order and refuses to back out on direct deep links.
assert.equal(
  normalizeLocalUrl('/jobs/55?return=%23queue%2Fneeds-you%2F171&from=auto-apply&profile_id=9'),
  normalizeLocalUrl('/jobs/55?profile_id=9&from=auto-apply&return=%23queue%2Fneeds-you%2F171'),
)
assert.equal(
  canGoBackToHref({ previousUrl: '/auto-apply#queue/needs-you/171' }, 3, '/auto-apply#queue/needs-you/171'),
  true,
)
assert.equal(
  canGoBackToHref({ previousUrl: '/discover?view=jobs' }, 3, '/auto-apply#queue/needs-you/171'),
  false,
)
assert.equal(
  canGoBackToHref({ previousUrl: '/auto-apply#queue/needs-you/171' }, 1, '/auto-apply#queue/needs-you/171'),
  false,
)

console.log('Auto-apply workspace model assertions passed')
