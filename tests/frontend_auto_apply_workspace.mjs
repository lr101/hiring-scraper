import assert from 'node:assert/strict'
import {
  buildWorkspaceHash,
  formatRelativeTime,
  getItemIssue,
  groupNeedsYouItems,
  parseWorkspaceHash,
  pickNextSelection,
  resolveSelectedId,
  totalPdfIssues,
} from '../frontend/src/autoApply/workspaceModel.ts'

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
console.log('Auto-apply workspace model assertions passed')
