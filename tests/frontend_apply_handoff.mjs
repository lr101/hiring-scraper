import assert from 'node:assert/strict'
import {
  applyDiscoveredSalutation,
  handoffDocumentTitle,
  hasCaptchaBlocker,
  isLongAnswer,
  remainingProfileFields,
  resolveEmailAttachments,
  safeExternalUrl,
} from '../frontend/src/applyHandoff.ts'

// CAPTCHA / anti-bot detection
assert.equal(hasCaptchaBlocker(['Cloudflare Turnstile verification required']), true)
assert.equal(hasCaptchaBlocker(['Please complete the reCAPTCHA to continue.']), true)
assert.equal(hasCaptchaBlocker(['Ich bin kein Roboter check blocks submission']), true)
assert.equal(hasCaptchaBlocker(['Consent checkbox needs your review', 'Filled 8 fields.']), false)
assert.equal(hasCaptchaBlocker([null, undefined, '']), false)

// Safe external URLs
assert.equal(safeExternalUrl('https://jobs.example.com/apply?id=42'), 'https://jobs.example.com/apply?id=42')
assert.equal(safeExternalUrl('http://careers.example.de/form'), 'http://careers.example.de/form')
assert.equal(safeExternalUrl('javascript:alert(1)'), null)
assert.equal(safeExternalUrl('data:text/html,hi'), null)
assert.equal(safeExternalUrl('not-a-url'), null)

// Document labels
assert.equal(handoffDocumentTitle('cv'), 'CV')
assert.equal(handoffDocumentTitle('cover_letter'), 'Cover letter')
assert.equal(
  handoffDocumentTitle('attachment_4', {
    attachment_4: 'Zeugnisse / Certificates: Arbeitszeugnis 2025 (zeugnis.pdf)',
  }),
  'Arbeitszeugnis 2025',
)

// Long answer detection
assert.equal(isLongAnswer('Berlin'), false)
assert.equal(isLongAnswer('Line one\nLine two'), true)
assert.equal(isLongAnswer('a'.repeat(80)), true)

// Deduplicating profile fields already filled by AI
const profile = [
  { key: 'profile:first_name', label: 'First name', value: 'Ada' },
  { key: 'profile:email', label: 'Email', value: 'ada@example.com' },
  { key: 'profile:phone', label: 'Phone', value: '+49 170 5550199' },
  { key: 'profile:cover_letter', label: 'Cover letter', value: 'Dear team,\n\nI would love to join.' },
]
const filled = [
  { key: 'f0e1', label: 'Vorname', value: '  ada ' },
  { key: 'f0e2', label: 'E-Mail', value: 'ADA@EXAMPLE.COM' },
  { key: 'f0e3', label: 'Motivation', value: 'Great fit for this role.' },
]
assert.deepEqual(
  remainingProfileFields(profile, filled).map(item => item.key),
  ['profile:phone', 'profile:cover_letter'],
)
assert.deepEqual(
  remainingProfileFields(profile, []).map(item => item.key),
  profile.map(item => item.key),
)

// Email attachment resolution: defaults always selected even when arriving later
const initialEmpty = resolveEmailAttachments([], [], {})
assert.deepEqual(initialEmpty, { allDocuments: [], selected: [], customized: false })

const afterGenerate = resolveEmailAttachments(['cv', 'cover_letter', 'attachment_1'], ['attachment_2'], {})
assert.deepEqual(afterGenerate.allDocuments, ['cv', 'cover_letter', 'attachment_1', 'attachment_2'])
assert.deepEqual(afterGenerate.selected, ['cv', 'cover_letter', 'attachment_1'])
assert.equal(afterGenerate.customized, false)

const withOptionalChecked = resolveEmailAttachments(
  ['cv', 'cover_letter', 'attachment_1'],
  ['attachment_2'],
  { attachment_2: true },
)
assert.deepEqual(withOptionalChecked.selected, ['cv', 'cover_letter', 'attachment_1', 'attachment_2'])
assert.equal(withOptionalChecked.customized, true)

// Discovered salutation replaces only generic team greetings
assert.equal(
  applyDiscoveredSalutation('Liebes Orbit-Team,\n\ngerne schicke ich Ihnen meine Bewerbung.', 'Liebe Frau Müller,'),
  'Liebe Frau Müller,\n\ngerne schicke ich Ihnen meine Bewerbung.',
)
assert.equal(
  applyDiscoveredSalutation('Liebes Team von Orbit Werke,\n\ngerne bewerbe ich mich.', 'Guten Tag Robin Hale,'),
  'Guten Tag Robin Hale,\n\ngerne bewerbe ich mich.',
)
assert.equal(
  applyDiscoveredSalutation('Dear Orbit Hiring Team,\n\nI am happy to apply.', 'Dear Sarah Jenkins,'),
  'Dear Sarah Jenkins,\n\nI am happy to apply.',
)
// Existing personal salutation must never be overwritten
assert.equal(
  applyDiscoveredSalutation('Liebe Frau Schmidt,\n\ngerne schicke ich Ihnen meine Bewerbung.', 'Guten Tag Anna Müller,'),
  'Liebe Frau Schmidt,\n\ngerne schicke ich Ihnen meine Bewerbung.',
)

console.log('frontend_apply_handoff passed')
