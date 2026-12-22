import assert from 'node:assert/strict'
import {
  buildJobApplyHref,
  canGoBackToHref,
  normalizeLocalUrl,
  readSafePreviousUrl,
  resolveApplyBackTarget,
  resolveDetailBackTarget,
} from '../frontend/src/navigation.ts'

// buildJobApplyHref preserves Journey and Explore origins without referencing removed auto-apply routes.
assert.equal(
  buildJobApplyHref(55, 9, '?from=applications&status=open&profile_ids=9'),
  '/jobs/55/apply?profile_id=9&from=applications&profile_ids=9&status=open',
)
assert.equal(buildJobApplyHref(55, 9, '?view=jobs'), '/jobs/55/apply?profile_id=9')
assert.equal(buildJobApplyHref(55, 9, '?view=jobs&from=discover'), '/jobs/55/apply?profile_id=9&from=discover')
assert.equal(buildJobApplyHref(55, 9, '?from=auto-apply'), '/jobs/55/apply?profile_id=9')

// History back helper matches regardless of query parameter order and refuses to back out on direct deep links.
assert.equal(
  normalizeLocalUrl('/jobs/55?from=applications&profile_id=9'),
  normalizeLocalUrl('/jobs/55?profile_id=9&from=applications'),
)
assert.equal(
  canGoBackToHref({ previousUrl: '/?view=applied' }, 3, '/?view=applied'),
  true,
)
assert.equal(
  canGoBackToHref({ previousUrl: '/discover?view=jobs' }, 3, '/?view=applied'),
  false,
)
assert.equal(
  canGoBackToHref({ previousUrl: '/?view=applied' }, 1, '/?view=applied'),
  false,
)

// Safe previousUrl validation blocks external or protocol-relative redirects.
assert.equal(readSafePreviousUrl({ previousUrl: '/?view=to-apply' }), '/?view=to-apply')
assert.equal(readSafePreviousUrl({ previousUrl: 'https://evil.example/phish' }), null)
assert.equal(readSafePreviousUrl({ previousUrl: '//evil.example/phish' }), null)
assert.equal(readSafePreviousUrl(null), null)

// Job detail back navigation returns to where you came from, or falls back to Journey (never Explore by default).
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9', profileId: '9',
    previousUrl: null, savedJourneyHref: '/?view=applied&q=data',
  }),
  { href: '/?view=applied&q=data', label: 'Back to Journey', activeNav: 'applications' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9', profileId: '9',
    previousUrl: null, savedJourneyHref: null,
  }),
  { href: '/applications?profile_id=9', label: 'Back to Journey', activeNav: 'applications' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9', profileId: '9',
    previousUrl: '/?view=to-apply', savedJourneyHref: '/?view=applied',
  }),
  { href: '/?view=to-apply', label: 'Back to Journey', activeNav: 'applications' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9', profileId: '9',
    previousUrl: '/companies/7?profile_id=9', savedJourneyHref: '/?view=applied',
  }),
  { href: '/companies/7?profile_id=9', label: 'Back to company', activeNav: 'directory' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9', profileId: '9',
    previousUrl: '/jobs/88?profile_id=9&from=applications', savedJourneyHref: null,
  }),
  { href: '/jobs/88?profile_id=9&from=applications', label: 'Back to previous job', activeNav: 'applications' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?view=jobs&place=Berlin&profile_id=9&from=discover', profileId: '9',
    previousUrl: '/discover?view=jobs&place=Berlin', savedJourneyHref: '/?view=applied',
  }),
  { href: '/discover?view=jobs&place=Berlin', label: 'Back to Explore', activeNav: 'directory' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?view=jobs&place=Berlin&profile_id=9&from=discover', profileId: '9',
    previousUrl: null, savedJourneyHref: '/?view=applied',
  }),
  { href: '/discover?view=jobs&place=Berlin&profile_id=9', label: 'Back to Explore', activeNav: 'directory' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9&from=auto-apply', profileId: '9',
    previousUrl: null, savedJourneyHref: '/?view=applied',
  }),
  { href: '/?view=applied', label: 'Back to Journey', activeNav: 'applications' },
)
// Anti-loop: coming back from the same job's /apply page must not bounce back to /apply.
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9', profileId: '9',
    previousUrl: '/jobs/55/apply?profile_id=9', savedJourneyHref: '/?view=to-apply',
  }),
  { href: '/?view=to-apply', label: 'Back to Journey', activeNav: 'applications' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'job', id: 55, search: '?profile_id=9&from=discover&place=Berlin', profileId: '9',
    previousUrl: '/jobs/55/apply?profile_id=9&from=discover', savedJourneyHref: '/?view=to-apply',
  }),
  { href: '/discover?profile_id=9&place=Berlin&view=jobs', label: 'Back to Explore', activeNav: 'directory' },
)
// Company detail also returns to the job you came from, while direct links still default to Explore.
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'company', id: 7, search: '?profile_id=9', profileId: '9',
    previousUrl: '/jobs/55?profile_id=9&from=applications', savedJourneyHref: null,
  }),
  { href: '/jobs/55?profile_id=9&from=applications', label: 'Back to job', activeNav: 'applications' },
)
assert.deepEqual(
  resolveDetailBackTarget({
    kind: 'company', id: 7, search: '?profile_id=9', profileId: '9',
    previousUrl: null, savedJourneyHref: '/?view=to-apply',
  }),
  { href: '/discover?profile_id=9', label: 'Back to Explore', activeNav: 'directory' },
)

// Application preparation back navigation returns to the exact origin page when navigated directly.
assert.deepEqual(
  resolveApplyBackTarget({
    jobId: 55, search: '?profile_id=9', profileId: '9', previousUrl: '/?view=to-apply',
  }),
  { href: '/?view=to-apply', label: 'Journey', activeNav: 'applications' },
)
assert.deepEqual(
  resolveApplyBackTarget({
    jobId: 55, search: '?profile_id=9', profileId: '9', previousUrl: '/jobs/55?view=jobs&place=Berlin&from=discover',
  }),
  { href: '/jobs/55?view=jobs&place=Berlin&from=discover', label: 'Job', activeNav: 'applications' },
)
assert.deepEqual(
  resolveApplyBackTarget({
    jobId: 55, search: '?profile_id=9', profileId: '9', previousUrl: '/discover?view=jobs&place=Berlin',
  }),
  { href: '/discover?view=jobs&place=Berlin', label: 'Explore', activeNav: 'directory' },
)
assert.deepEqual(
  resolveApplyBackTarget({
    jobId: 55, search: '?profile_id=9', profileId: '9', previousUrl: null,
  }),
  { href: '/jobs/55?profile_id=9', label: 'Job', activeNav: 'applications' },
)

console.log('Navigation assertions passed')
