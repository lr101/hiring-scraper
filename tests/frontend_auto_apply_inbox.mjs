import assert from 'node:assert/strict'
import { LatestRequest, clampInboxOffset, lastPageOffset, loadClampedPage } from '../frontend/src/inboxPaging.ts'

// H1: offsets clamp to the last page that still has items.
assert.equal(lastPageOffset(0, 20), 0)
assert.equal(lastPageOffset(20, 20), 0)
assert.equal(lastPageOffset(21, 20), 20)
assert.equal(clampInboxOffset(40, 41, 20), 40)
assert.equal(clampInboxOffset(40, 40, 20), 20, 'The last item of page 3 moved out: show page 2')
assert.equal(clampInboxOffset(20, 0, 20), 0)
assert.equal(clampInboxOffset(-5, 10, 20), 0)

// H1: after a mutation emptied the current page, the pager re-fetches the clamped last page.
const requested = []
const rows = Array.from({ length: 40 }, (_, i) => ({ id: i + 1 }))
const fetchPage = async offset => {
  requested.push(offset)
  return { items: rows.slice(offset, offset + 20), total: rows.length }
}
const before = await loadClampedPage(fetchPage, 20, 20)
assert.equal(before.offset, 20)
assert.equal(before.items.length, 20)
rows.splice(20, 20) // the mutation resolved every mail on page 2
requested.length = 0
const after = await loadClampedPage(fetchPage, 20, 20)
assert.deepEqual(requested, [20, 0])
assert.equal(after.offset, 0)
assert.equal(after.items.length, 20)
assert.equal(after.total, 20)
rows.length = 0
const empty = await loadClampedPage(fetchPage, 0, 20)
assert.equal(empty.offset, 0)
assert.equal(empty.items.length, 0)

// H2: a new request aborts the previous one; only the latest response may be applied.
const latest = new LatestRequest()
const first = latest.start()
const second = latest.start()
assert.equal(first.signal.aborted, true)
assert.equal(first.isCurrent(), false)
assert.equal(second.isCurrent(), true)
latest.abort()
assert.equal(second.signal.aborted, true)
assert.equal(second.isCurrent(), false)
console.log('Inbox pager clamping and latest-request handling passed.')

// Round 5 (5.8): a finished mutation reloads the tab and page shown now.
const { InboxViewTracker, disagreeingKindChoices } = await import('../frontend/src/inboxReview.ts')
const tracker = new InboxViewTracker('needs_review')
tracker.request('needs_review', 0)
// The applicant switches tab and page while a mutation is in flight.
tracker.request('all', 20)
tracker.settle('needs_review', 0) // a stale response for the old tab does not move the view back
assert.deepEqual(tracker.current, { filter: 'all', offset: 20 })
tracker.settle('all', 0) // the page was clamped after the list shrank
assert.deepEqual(tracker.current, { filter: 'all', offset: 0 })

// Round 5 (5.8): rules and model disagreeing -> both kinds offered, the chosen one is sent.
assert.deepEqual(
  disagreeingKindChoices({ kind: 'acknowledgement', model_kind: 'rejection', model_status: 'disagreed' }),
  [{ kind: 'acknowledgement', source: 'rules' }, { kind: 'rejection', source: 'model' }],
)
assert.deepEqual(disagreeingKindChoices({ kind: 'rejection', model_kind: 'rejection', model_status: 'disagreed' }), [])
assert.deepEqual(disagreeingKindChoices({ kind: 'interview', model_kind: 'rejection', model_status: 'confirmed' }), [])
assert.deepEqual(disagreeingKindChoices({ kind: 'bounce', model_kind: 'rejection', model_status: 'disagreed' }), [])
assert.deepEqual(disagreeingKindChoices({ kind: 'other', model_kind: null, model_status: null }), [])
console.log('Inbox view tracking and rule/model choices passed.')
