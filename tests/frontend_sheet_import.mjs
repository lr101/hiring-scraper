import assert from 'node:assert/strict'
import { sheetImportMessage } from '../frontend/src/sheetImport.ts'

assert.equal(sheetImportMessage({ imported: 54, matched: 4 }),
  'Imported 54 rows (4 matched to Radius jobs).')
for (const result of [
  { imported: 0, matched: 0, coalesced: true },
  { imported: 0, matched: 0, discarded: true },
]) {
  assert.doesNotMatch(sheetImportMessage(result), /Imported 0 rows/,
    'An import that did not publish must not claim it imported an empty sheet')
}
assert.match(sheetImportMessage({ imported: 0, matched: 0, coalesced: true }), /already running/i)
assert.match(sheetImportMessage({ imported: 0, matched: 0, discarded: true }), /newer import/i)
console.log('Sheet import outcome checks passed')
