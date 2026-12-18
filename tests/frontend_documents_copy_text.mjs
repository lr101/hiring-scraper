import assert from 'node:assert/strict'
import { extractCopyableText, extractCvCopyText, extractLetterCopyText } from '../frontend/src/documents/copyText.ts'
import { CV_FORMAT, LETTER_FORMAT } from '../frontend/src/documents/types.ts'

const unit = (id, text, extra = {}) => ({
  id,
  text,
  lead_in: '',
  origin: 'source',
  hidden: false,
  role: '',
  sources: [],
  ...extra,
})

const germanLetter = {
  format: LETTER_FORMAT,
  template: 'classic-serif-v1',
  language: 'de',
  page: 'a4',
  sender: { name: 'Max Mustermann', lines: ['Musterstraße 1', '10115 Berlin', 'max@example.de'] },
  recipient_lines: ['Acme GmbH', 'Personalabteilung'],
  place_date: 'Berlin, 18.12.2026',
  subject: unit('u-sub', 'Bewerbung als Platform Engineer'),
  salutation: unit('u-sal', 'Sehr geehrte Damen und Herren,'),
  paragraphs: [
    unit('u-p1', 'mit großem Interesse bewerbe ich mich auf die Stelle als Platform Engineer.'),
    unit('u-p2', 'Dieser Absatz ist ausgeblendet.', { hidden: true }),
    unit('u-p3', 'Über die Einladung zu einem Gespräch freue ich mich sehr.'),
  ],
  closing: unit('u-close', 'Mit freundlichen Grüßen'),
  signature: 'Max Mustermann',
}

const copiedLetter = extractCopyableText(germanLetter)
assert.ok(copiedLetter.startsWith('Sehr geehrte Damen und Herren,'), 'Cover letter copy text must start at salutation')
assert.equal(
  copiedLetter,
  [
    'Sehr geehrte Damen und Herren,',
    'mit großem Interesse bewerbe ich mich auf die Stelle als Platform Engineer.',
    'Über die Einladung zu einem Gespräch freue ich mich sehr.',
    'Mit freundlichen Grüßen\nMax Mustermann',
  ].join('\n\n'),
)
assert.ok(!copiedLetter.includes('Musterstraße 1'), 'Must omit sender address')
assert.ok(!copiedLetter.includes('Berlin, 18.12.2026'), 'Must omit place/date')
assert.ok(!copiedLetter.includes('Bewerbung als Platform Engineer'), 'Must omit subject line')
assert.ok(!copiedLetter.includes('ausgeblendet'), 'Must omit hidden paragraphs')

// Hidden salutation falls back cleanly to first visible paragraph
const letterHiddenSalutation = {
  ...germanLetter,
  salutation: { ...germanLetter.salutation, hidden: true },
}
assert.ok(extractLetterCopyText(letterHiddenSalutation).startsWith('mit großem Interesse'))

const cv = {
  format: CV_FORMAT,
  template: 'classic-serif-v1',
  language: 'en',
  page: 'a4',
  photo: false,
  header: {
    name: 'Alex Example',
    contacts: [
      { kind: 'email', text: 'alex@example.com', href: 'mailto:alex@example.com' },
      { kind: 'location', text: 'Berlin', href: '' },
    ],
  },
  headline: unit('u-head', 'Platform Engineer'),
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
          id: 'e-1',
          kind: 'work',
          label: '',
          locked: { company: 'Acme Corp', title: 'Senior Engineer', location: 'Berlin', start: '2022-01', end: null, current: true },
          intro: [unit('u-i1', 'Owned backend platform.')],
          units: [
            unit('u-b1', 'Reduced p99 latency by 40%.'),
            unit('u-b2', 'Hidden old bullet.', { hidden: true }),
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
        unit('u-s1', 'Python'),
        unit('u-s2', 'PostgreSQL'),
      ],
      entries: [],
    },
  ],
}

const copiedCv = extractCvCopyText(cv)
assert.equal(
  copiedCv,
  [
    'Alex Example\nPlatform Engineer\nalex@example.com | Berlin',
    'Experience\nAcme Corp — Berlin\nSenior Engineer (2022-01–present)\nOwned backend platform.\n- Reduced p99 latency by 40%.',
    'Skills\nPython • PostgreSQL',
  ].join('\n\n'),
)
assert.equal(extractCopyableText(cv), copiedCv)
assert.ok(!copiedCv.includes('Hidden old bullet'))

console.log('Document copy-text checks passed')
