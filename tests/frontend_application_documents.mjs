import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  applicationPostingURL, attachmentFilename, incomingDocument, pollDocumentPdf, preparationStages, taskErrorMessage,
} from '../frontend/src/applicationDocuments.ts'

test('an incoming version preserves unsaved text and ignores older poll responses', () => {
  const current = { version: 3, revision: 'current', created_at: '2026-05-04T10:00:00+00:00' }
  const earlier = { version: 2, revision: 'earlier', created_at: '2026-05-04T09:00:00+00:00' }
  const later = { version: 4, revision: 'later', created_at: '2026-05-04T11:00:00+00:00' }
  const recreated = { version: 1, revision: 'recreated', created_at: '2026-05-05T10:00:00+00:00' }
  assert.equal(incomingDocument(current, later, true), 'conflict')
  assert.equal(incomingDocument(current, later, false), 'replace')
  assert.equal(incomingDocument(current, earlier, false), 'ignore')
  assert.equal(incomingDocument(current, current, true), 'metadata')
  assert.equal(incomingDocument(current, recreated, true), 'conflict')
  assert.equal(incomingDocument(current, { ...recreated, version: 3 }, true), 'conflict')
})

test('default preparation stages include review while Fast skips it', () => {
  assert.deepEqual(preparationStages(), ['cv', 'letter', 'review'])
  assert.deepEqual(preparationStages('fast'), ['cv', 'letter'])
})

test('PDF export waits for a queued render and sends the retry flag only once', async () => {
  const requests = []
  const request = async url => {
    requests.push(url)
    return requests.length === 1 ? new Response(null, { status: 202 })
      : new Response('%PDF-1.7', { headers: {
        'Content-Type': 'application/pdf',
        'Content-Disposition': `attachment; filename="Anschreiben_Kestrel_M_bel_Eli.pdf"; filename*=UTF-8''Anschreiben_Kestrel_M%C3%B6bel_Eli.pdf`,
      } })
  }
  const pdf = await pollDocumentPdf('/letter/pdf?job_id=2&version=3',
    new AbortController().signal, true, { request, interval: 0 })
  assert.equal(await pdf.text(), '%PDF-1.7')
  assert.equal(pdf.name, 'Anschreiben_Kestrel_Möbel_Eli.pdf')
  assert.deepEqual(requests, ['/letter/pdf?job_id=2&version=3&retry=true', '/letter/pdf?job_id=2&version=3'])
})

test('download filenames prefer the UTF-8 name and fall back to the plain one', () => {
  assert.equal(attachmentFilename(`attachment; filename="CV_Kestrel_Eli.pdf"`), 'CV_Kestrel_Eli.pdf')
  assert.equal(attachmentFilename(`attachment; filename="Lebenslauf_M_ller_Eli.pdf"; filename*=UTF-8''Lebenslauf_M%C3%BCller_Eli.pdf`),
    'Lebenslauf_Müller_Eli.pdf')
  assert.equal(attachmentFilename(`attachment; filename="CV_Eli.pdf"; filename*=UTF-8''%E0%A4%A`), 'CV_Eli.pdf')
  assert.equal(attachmentFilename(null), '')
})

test('the original posting link only accepts a web URL without credentials', () => {
  assert.equal(applicationPostingURL('https://jobs.example/role'), 'https://jobs.example/role')
  assert.equal(applicationPostingURL('javascript:alert(1)'), null)
  assert.equal(applicationPostingURL('https://user@jobs.example/role'), null)
})

test('connection and quota errors describe actions even without a server message', () => {
  assert.match(taskErrorMessage({ error_code: 'not_connected' }), /Reconnect your AI provider/)
  assert.match(taskErrorMessage({ error_code: 'usage_limit' }), /limit resets/)
})
