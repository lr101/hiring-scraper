import assert from 'node:assert/strict'
import {
  applyStageToPage, bucketCount, bucketHelp, bucketOfStatus, jobNegativeStageAction, journeyBuckets, journeyListUrl, mailBadgeMeta, readBucket,
  relativeDate, stageHelp, stageReasonText, statusesOfListUrl,
} from '../frontend/src/journeyModel.ts'
import {
  fetchCached, invalidateCache, readCache, updateCache, writeCache,
} from '../frontend/src/apiCache.ts'
import {
  MAX_SEEN, changeLabel, emptySeen, markSeen, untrackedOldRows,
} from '../frontend/src/journeySeen.ts'
import {
  initialJourneySearch, isJourneyPath, loadJourneyView, restorableView, saveJourneyView,
} from '../frontend/src/journeyView.ts'

// Buckets: the URL keeps old links working and defaults to the review inbox.
assert.equal(readBucket(new URLSearchParams('view=applied')), 'applied')
assert.equal(readBucket(new URLSearchParams('statuses=waiting_for_reply,interview')), 'applied')
assert.equal(readBucket(new URLSearchParams('status=in_gots_hand')), 'to-apply')
assert.equal(readBucket(new URLSearchParams('view=shortlist')), 'to-apply', 'old links keep working')
assert.equal(readBucket(new URLSearchParams('statuses=all')), 'all')
assert.equal(readBucket(new URLSearchParams('view=nonsense&statuses=bogus')), 'review')
assert.equal(readBucket(new URLSearchParams('')), 'review')

const counts = { new: 4, open: 2, in_gots_hand: 1, waiting_for_reply: 3, automated_application: 2, interview: 1,
  accepted: 0, not_interested: 5, rejected: 1, closed: 1 }
assert.equal(bucketCount('to-apply', counts), 3)
assert.equal(bucketCount('applied', counts), 5)
assert.equal(bucketCount('archive', counts), 7)
assert.equal(bucketCount('all', counts), 20)
assert.equal(bucketCount('applied', undefined), null, 'unknown counts must stay unknown, not zero')

assert.equal(readBucket(new URLSearchParams('view=needs-you')), 'needs-you')
assert.equal(bucketOfStatus('open'), 'to-apply', 'a stage belongs to its own tab, not to the overlapping filter')
assert.equal(bucketCount('needs-you', counts, 3), 3)
assert.equal(bucketCount('needs-you', counts), null)
const listQuery = bucket => new URL(journeyListUrl('', '1', bucket, 'match', 0, '', 50), 'http://localhost').searchParams
assert.equal(listQuery('needs-you').get('needs_you'), 'true')
assert.equal(listQuery('needs-you').get('statuses'), 'new,open,in_gots_hand')
assert.equal(listQuery('review').get('needs_you'), null)

// A saved stage moves the row out of a bucket it no longer belongs to and keeps counts consistent.
const row = (id, status, profile_id = 1) => ({ id, profile_id, title: `Role ${id}`, application: { profile_id, job_id: id, status } })
const page = { items: [row(1, 'new'), row(2, 'new'), row(1, 'new', 2)], total: 3, counts: { ...counts } }
const moved = applyStageToPage(page, ['new'], { profile_id: 1, job_id: 1, status: 'open' })
assert.deepEqual(moved.items.map(item => `${item.profile_id}:${item.id}`), ['1:2', '2:1'],
  'only the saved profile’s row leaves the list')
assert.equal(moved.total, 2)
assert.equal(moved.counts.new, 3)
assert.equal(moved.counts.open, 3)
const kept = applyStageToPage(page, [], { profile_id: 1, job_id: 2, status: 'interview' })
assert.equal(kept.items.length, 3, 'the All view keeps the row')
assert.equal(kept.items[1].application.status, 'interview')
assert.equal(kept.total, 3)
assert.equal(applyStageToPage(page, ['new'], { profile_id: 1, job_id: 99, status: 'open' }), page,
  'a row that is not on the page leaves the page untouched')
const waitingPage = { items: [{ ...row(1, 'new'), auto_application: { needs_you: true } }, row(2, 'new')], total: 2,
  counts: { ...counts }, needs_you_count: 1 }
const pendingStages = ['new', 'open', 'in_gots_hand']
assert.equal(applyStageToPage(waitingPage, pendingStages, { profile_id: 1, job_id: 1, status: 'waiting_for_reply' }).needs_you_count, 0)
assert.equal(applyStageToPage(waitingPage, pendingStages, { profile_id: 1, job_id: 2, status: 'not_interested' }).needs_you_count, 1)
assert.deepEqual(statusesOfListUrl('/api/v1/applications?profile_ids=1&statuses=open%2Cin_gots_hand'), ['open', 'in_gots_hand'])
assert.deepEqual(statusesOfListUrl('/api/v1/applications?profile_ids=1&statuses=all'), [])

const now = Date.parse('2026-12-17T12:00:00Z')
assert.equal(relativeDate('2026-12-17T08:00:00Z', now), 'Today')
assert.equal(relativeDate('2026-12-16T08:00:00Z', now), 'Yesterday')
assert.equal(relativeDate('2026-12-13T08:00:00Z', now), '4d ago')
assert.equal(relativeDate('not a date', now), '')
assert.equal(relativeDate(null, now), '')

// Cache: concurrent reads share one request.
let loads = 0
const slow = () => new Promise(resolve => setTimeout(() => resolve({ value: ++loads }), 10))
const [first, second] = await Promise.all([fetchCached('k:dedupe', slow), fetchCached('k:dedupe', slow)])
assert.equal(loads, 1)
assert.equal(first, second)

// A failed refresh keeps the last good data on screen.
await assert.rejects(fetchCached('k:dedupe', () => Promise.reject(new Error('offline'))))
assert.deepEqual(readCache('k:dedupe').data, { value: 1 })
assert.equal(readCache('k:dedupe').error.message, 'offline')

// Invalidation marks data stale without dropping it; updates change matching keys only.
writeCache('k:a', { n: 1 })
writeCache('k:b', { n: 1 })
invalidateCache(key => key === 'k:a')
assert.equal(readCache('k:a').stale, true)
assert.deepEqual(readCache('k:a').data, { n: 1 })
assert.equal(readCache('k:b').stale, false)
updateCache(key => key === 'k:b', data => ({ n: data.n + 1 }))
assert.deepEqual(readCache('k:b').data, { n: 2 })
assert.deepEqual(readCache('k:a').data, { n: 1 })

// The cache is bounded: at the limit everything stays, past it the oldest entry goes.
for (let index = 0; index < 120; index++) writeCache(`k:bound:${index}`, index)
assert.equal(readCache('k:bound:0').data, 0)
writeCache('k:bound:120', 120)
assert.equal(readCache('k:bound:0'), undefined)
assert.equal(readCache('k:bound:1').data, 1)
assert.equal(readCache('k:bound:120').data, 120)

// Changed since last visit: each kind of change is named; opening the row clears it.
const since = Date.parse('2026-12-01T00:00:00Z')
const seenRow = (overrides = {}) => ({
  profile_id: 1, id: 7, first_seen_at: '2026-11-01T00:00:00Z', is_active: true, expired: false,
  application: { status: 'open', created_at: '2026-11-02T00:00:00Z' },
  documents: { state: 'generating' }, emails: null, auto_application: null, ...overrides,
})
let store = emptySeen(since)
assert.equal(changeLabel(store, seenRow()), null, 'rows older than tracking are not flagged as new')
assert.deepEqual(untrackedOldRows(store, [seenRow()]).map(row => row.id), [7])
const freshRow = seenRow({ id: 8, application: { status: 'new', created_at: '2026-12-05T00:00:00Z' } })
assert.equal(changeLabel(store, freshRow), 'New')
assert.deepEqual(untrackedOldRows(store, [freshRow]), [], 'new rows stay unread until opened')
store = markSeen(store, [seenRow(), freshRow], since + 1)
assert.equal(changeLabel(store, seenRow()), null)
assert.equal(changeLabel(store, freshRow), null)
assert.equal(markSeen(store, [seenRow()]), store, 'seeing an unchanged row does not rewrite storage')
assert.equal(changeLabel(store, seenRow({ documents: { state: 'ready' } })), 'Documents ready')
assert.equal(changeLabel(store, seenRow({ documents: { state: 'failed' } })), 'Documents failed')
assert.equal(changeLabel(store, seenRow({ emails: { count: 1, latest: {} } })), 'New email')
assert.equal(changeLabel(store, seenRow({ application: { status: 'interview', created_at: '2026-11-02T00:00:00Z' } })), 'Moved to Interview')
assert.equal(changeLabel(store, seenRow({ is_active: false })), 'Posting closed')
assert.equal(changeLabel(store, seenRow({ auto_application: { state: 'sent' } })), 'Auto-apply update')
store = markSeen(store, [seenRow({ emails: { count: 1, latest: {} } })])
assert.equal(changeLabel(store, seenRow({ emails: { count: 1, latest: {} } })), null)

// The seen map is bounded: at the limit nothing goes, past it the oldest entries do.
let big = emptySeen(0)
big = markSeen(big, Array.from({ length: MAX_SEEN }, (_, id) => seenRow({ id })), 1)
assert.equal(Object.keys(big.rows).length, MAX_SEEN)
big = markSeen(big, [seenRow({ id: MAX_SEEN })], 2)
assert.equal(Object.keys(big.rows).length, MAX_SEEN)
assert.ok(big.rows[`1:${MAX_SEEN}`])

// Remember where I was: a bare Journey visit resumes the saved view; an explicit query wins,
// and page/row/scroll only come back for the same filters.
const memory = new Map()
const storage = { getItem: key => memory.get(key) ?? null, setItem: (key, value) => memory.set(key, value) }
assert.equal(loadJourneyView(storage), null)
saveJourneyView({ href: '/?view=applied&q=data', offset: 50, selected: '1:7', expanded: '1:7', scrollY: 640 }, storage)
const saved = loadJourneyView(storage)
assert.equal(initialJourneySearch('', saved), '?view=applied&q=data')
assert.equal(initialJourneySearch('?view=offer', saved), '?view=offer')
assert.equal(restorableView('?view=applied&q=data', saved)?.scrollY, 640)
assert.equal(restorableView('?view=offer', saved), null)
assert.equal(restorableView('', null), null)
assert.equal(saved.anchor, null, 'views saved before anchors existed still load')
saveJourneyView({ ...saved, anchor: { row: '1:7', top: 212 } }, storage)
assert.deepEqual(loadJourneyView(storage).anchor, { row: '1:7', top: 212 })
// Leaving for a job page scrolls to the top before the list unmounts; that must not be saved.
assert.equal(isJourneyPath('/'), true)
assert.equal(isJourneyPath('/applications'), true)
assert.equal(isJourneyPath('/jobs/7'), false)
assert.equal(isJourneyPath('/applications/7'), false)
memory.set('radius:journey-view:v1', JSON.stringify({ href: 'https://evil.example/', offset: -3 }))
assert.equal(loadJourneyView(storage), null, 'only same-site paths are restored')
memory.set('radius:journey-view:v1', JSON.stringify({ href: '//evil.example/x' }))
assert.equal(loadJourneyView(storage), null)
memory.set('radius:journey-view:v1', '{not json')
assert.equal(loadJourneyView(storage), null)

// Every tab and stage explains itself, and each row says who put it in its stage.
for (const bucket of journeyBuckets) assert.ok(bucketHelp[bucket.key], `tab ${bucket.key} needs a hint`)
for (const status of Object.keys(counts)) assert.ok(stageHelp[status], `stage ${status} needs a description`)
assert.equal(stageReasonText(null, 'new'), null)
assert.equal(stageReasonText({ by: 'match', at: null, from: null }, 'new'), 'Radius added it because it matches your profile')
assert.match(stageReasonText({ by: 'posting_closed', at: null, from: 'waiting_for_reply' }, 'rejected'), /after you applied/)
assert.match(stageReasonText({ by: 'posting_closed', at: null, from: 'new' }, 'closed'), /archived/)
assert.equal(stageReasonText({ by: 'email', at: null, from: 'waiting_for_reply', subject: 'Invitation', confirmed: false }, 'interview'),
  'Moved by the email “Invitation”')
assert.equal(stageReasonText({ by: 'email', at: null, from: 'open', subject: 'Leider', confirmed: true }, 'rejected'),
  'You confirmed the email “Leider”')
assert.equal(stageReasonText({ by: 'you', at: null, from: 'open' }, 'waiting_for_reply'), 'You moved it here from To apply')
assert.equal(stageReasonText({ by: 'you', at: null, from: 'open' }, 'in_gots_hand'), 'You set this stage',
  'moving between stages with the same name is not reported as a move')
assert.equal(stageReasonText({ by: 'auto_apply', at: null, from: null }, 'automated_application'),
  'Auto-apply sent the application')
assert.equal(stageReasonText({ by: 'auto_apply', at: null, from: null, auto_state: 'awaiting_approval' }, 'new'),
  'Auto-apply prepared this application and is waiting for your approval')
assert.equal(stageReasonText({ by: 'auto_apply', at: null, from: null, auto_state: 'uncertain' }, 'new'),
  'Auto-apply started sending; confirm whether it went out')
assert.equal(stageReasonText({ by: 'auto_apply', at: null, from: null, auto_state: 'needs_manual' }, 'new'),
  'Auto-apply needs manual intervention')
// After your own change the row says so, instead of keeping an older automatic reason.
const reasonPage = { items: [{ id: 3, profile_id: 1, application: { status: 'waiting_for_reply' },
  stage_reason: { by: 'auto_apply', at: null, from: null } }], total: 1, counts: { waiting_for_reply: 1 } }
const ownMove = applyStageToPage(reasonPage, [], { profile_id: 1, job_id: 3, status: 'interview', previous_status: 'waiting_for_reply',
  created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-02T00:00:00Z' })
assert.deepEqual(ownMove.items[0].stage_reason, { by: 'you', at: '2026-12-02T00:00:00Z', from: 'waiting_for_reply' })

// Mail badge metadata for the Journey icon + count next to the stage picker.
assert.equal(mailBadgeMeta(null), null)
assert.equal(mailBadgeMeta({ count: 0, latest: { kind: 'other', state: 'info', subject: '' } }), null)
const rejectionBadge = mailBadgeMeta({
  count: 2,
  has_suggestion: true,
  latest: { kind: 'rejection', state: 'suggested', subject: 'Ihre Bewerbung' },
})
assert.equal(rejectionBadge.count, 2)
assert.equal(rejectionBadge.kind, 'rejection')
assert.equal(rejectionBadge.hasSuggestion, true)
assert.match(rejectionBadge.title, /2 emails.*Rejection: Ihre Bewerbung.*needs confirmation/)
const interviewBadge = mailBadgeMeta({
  count: 1,
  has_suggestion: false,
  latest: { kind: 'interview', state: 'applied', subject: 'Interview invite' },
})
assert.equal(interviewBadge.count, 1)
assert.equal(interviewBadge.kind, 'interview')
assert.equal(interviewBadge.hasSuggestion, false)
assert.match(interviewBadge.ariaLabel, /1 email detected.*Interview: Interview invite/)

// Opened-job quick negative stage action: Not interested before applying, Rejected after, omitted once ended.
for (const status of ['new', 'open', 'in_gots_hand']) {
  assert.deepEqual(jobNegativeStageAction(status), { status: 'not_interested', label: 'Mark as not interested' })
}
for (const status of ['waiting_for_reply', 'automated_application', 'interview']) {
  assert.deepEqual(jobNegativeStageAction(status), { status: 'rejected', label: 'Mark as rejected' })
}
for (const status of ['not_interested', 'rejected', 'accepted', 'closed', null, undefined]) {
  assert.equal(jobNegativeStageAction(status), null)
}

console.log('frontend journey checks passed')
