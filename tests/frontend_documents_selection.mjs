import assert from 'node:assert/strict'
import {
  MAX_SELECTED_UNITS,
  applyUnitUpdates,
  describeSelectionChips,
  describeUnitLabel,
  getEntryUnitIds,
  getSectionUnitIds,
  groupSelectionState,
  pruneSelection,
  removeUnitIds,
  toggleUnitIds,
} from '../frontend/src/documents/selection.ts'
import { CV_FORMAT, LETTER_FORMAT } from '../frontend/src/documents/types.ts'

const unit = (id, text, extra = {}) => ({
  id,
  text,
  lead_in: '',
  origin: 'source',
  hidden: false,
  role: '',
  sources: [],
  original_text: null,
  ai_edited: false,
  reviewed_text: null,
  ...extra,
})

const cv = {
  format: CV_FORMAT,
  template: 'classic-serif-v1',
  language: 'en',
  page: 'a4',
  header: { name: 'Alex Example', contacts: [] },
  headline: unit('u-headline', 'Platform Engineer'),
  sections: [
    {
      id: 's-exp',
      kind: 'experience',
      title: 'Experience',
      group: '',
      layout: 'bullets',
      units: [],
      entries: [
        {
          id: 'e-acme',
          kind: 'work',
          label: '',
          locked: { company: 'Acme Corp', title: 'Engineer', location: 'Berlin', start: '2022-01', end: '', current: true },
          intro: [unit('u-acme-i1', 'Led backend services.')],
          units: [
            unit('u-acme-b1', 'Built reliable APIs.'),
            unit('u-acme-b2', 'Hidden old bullet.', { hidden: true }),
          ],
        },
      ],
    },
    {
      id: 's-skills',
      kind: 'skills',
      title: 'Skills',
      group: '',
      layout: 'inline',
      units: [
        unit('u-sk-1', 'Python'),
        unit('u-sk-2', 'PostgreSQL'),
      ],
      entries: [],
    },
  ],
  review_sources: {},
}

const letter = {
  format: LETTER_FORMAT,
  template: 'classic-serif-v1',
  language: 'en',
  page: 'a4',
  sender: { name: 'Alex Example', lines: [] },
  place_date: 'Berlin, 17.12.2026',
  subject: unit('u-subject', 'Application as Engineer'),
  salutation: unit('u-salutation', 'Dear team,'),
  paragraphs: [
    unit('u-p1', 'First paragraph.'),
    unit('u-p2', 'Second paragraph.'),
  ],
  closing: unit('u-closing', 'Kind regards,'),
  signature: 'Alex Example',
  review_sources: {},
}

// Section & entry ID collection respects showHidden
assert.deepEqual(getSectionUnitIds(cv, 's-exp', false), ['u-acme-i1', 'u-acme-b1'])
assert.deepEqual(getSectionUnitIds(cv, 's-exp', true), ['u-acme-i1', 'u-acme-b1', 'u-acme-b2'])
assert.deepEqual(getEntryUnitIds(cv, 'e-acme', false), ['u-acme-i1', 'u-acme-b1'])

// Multi-section selection toggles cleanly and respects MAX_SELECTED_UNITS
let selected = toggleUnitIds([], ['u-acme-i1', 'u-acme-b1'])
assert.deepEqual(selected, ['u-acme-i1', 'u-acme-b1'])
selected = toggleUnitIds(selected, ['u-sk-1', 'u-sk-2'])
assert.deepEqual(selected, ['u-acme-i1', 'u-acme-b1', 'u-sk-1', 'u-sk-2'])
// Re-toggling a fully selected group removes only that group
selected = toggleUnitIds(selected, ['u-sk-1', 'u-sk-2'])
assert.deepEqual(selected, ['u-acme-i1', 'u-acme-b1'])

// Boundary test at limit and beyond limit
const many = Array.from({ length: MAX_SELECTED_UNITS + 5 }, (_, i) => `u-${i}`)
const bounded = toggleUnitIds([], many)
assert.equal(bounded.length, MAX_SELECTED_UNITS)
assert.equal(bounded[MAX_SELECTED_UNITS - 1], `u-${MAX_SELECTED_UNITS - 1}`)

// Chips collapse whole sections and whole entries cleanly
const fullSections = describeSelectionChips(cv, ['u-headline', 'u-acme-i1', 'u-acme-b1', 'u-sk-1', 'u-sk-2'], false)
assert.deepEqual(
  fullSections.map(c => ({ key: c.key, label: c.label, kind: c.kind })),
  [
    { key: 'u-headline', label: 'Headline', kind: 'unit' },
    { key: 'section:s-exp', label: 'Experience (2)', kind: 'section' },
    { key: 'section:s-skills', label: 'Skills (2)', kind: 'section' },
  ],
)

// Partial CV selection shows individual chip
const partial = describeSelectionChips(cv, ['u-sk-1'], false)
assert.deepEqual(partial.map(c => c.label), ['Python'])

// Cover letter selection chips and labels
const letterChips = describeSelectionChips(letter, ['u-subject', 'u-p1', 'u-p2'], false)
assert.deepEqual(letterChips.map(c => c.label), ['Subject', 'Paragraph 1', 'Paragraph 2'])
assert.equal(describeUnitLabel(letter, 'u-p2'), 'Paragraph 2')
assert.equal(describeUnitLabel(cv, 'u-headline'), 'Headline')

// Group selection state
assert.equal(groupSelectionState(new Set(['u-sk-1', 'u-sk-2']), ['u-sk-1', 'u-sk-2']), 'all')
assert.equal(groupSelectionState(new Set(['u-sk-1']), ['u-sk-1', 'u-sk-2']), 'some')
assert.equal(groupSelectionState(new Set(), ['u-sk-1', 'u-sk-2']), 'none')

// Prune and remove
assert.deepEqual(pruneSelection(cv, ['u-acme-b1', 'u-acme-b2', 'u-missing'], false), ['u-acme-b1'])
assert.deepEqual(removeUnitIds(['u-p1', 'u-p2', 'u-closing'], ['u-p2']), ['u-p1', 'u-closing'])

// Atomic multi-unit update
const updated = applyUnitUpdates(letter, [
  { unitId: 'u-p1', text: 'Sharper first paragraph.' },
  { unitId: 'u-p2', text: 'Sharper second paragraph.' },
])
assert.equal(updated.paragraphs[0].text, 'Sharper first paragraph.')
assert.equal(updated.paragraphs[1].text, 'Sharper second paragraph.')
assert.equal(letter.paragraphs[0].text, 'First paragraph.', 'original document must not be mutated')

console.log('Document multi-section selection checks passed')
