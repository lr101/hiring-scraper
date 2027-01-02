import assert from 'node:assert/strict'
import { profileBoardDefaults, profileBoardLink } from '../frontend/src/profile.ts'
const profile = { id: 9, search_area: { city: 'Heidelberg', label: 'Heidelberg, Germany', latitude: 49.40936, longitude: 8.69472, radius_km: 35, country_code: 'DE' }, matching_defaults: { min_match_score: 30, include_unknown: true } }
const defaults = profileBoardDefaults(profile, new URLSearchParams())
assert.equal(defaults.radius, 35)
assert.deepEqual(defaults.location, { ...profile.search_area, precision: 'profile_search_area' })
const explicit = profileBoardDefaults(profile, new URLSearchParams('lat=50&lon=9&radius_km=10&min_match_score=0&include_unknown=false'))
assert.equal(explicit.location, null)
assert.equal(explicit.radius, 10)
assert.equal('minimumScore' in defaults, false)
assert.equal('includeUnknown' in defaults, false)
const link = new URL(profileBoardLink(profile), 'https://example.test')
assert.equal(link.searchParams.get('profile_id'), '9')
assert.equal(link.searchParams.has('min_match_score'), false)
assert.equal(link.searchParams.has('include_unknown'), false)
console.log('Profile board location defaults and profileless browse links passed')

const helpers = await import('../frontend/src/profile.ts')
assert.equal(typeof helpers.selectedLanguageLevels, 'function', 'Language edits must prune removed proficiency')
const levels = { Spanish: 'native', English: 'C1', German: 'B2', French: 'A2' }
assert.deepEqual(helpers.selectedLanguageLevels(['Spanish', 'English', 'French'], levels), { Spanish: 'native', English: 'C1', French: 'A2' })
assert.deepEqual(helpers.selectedLanguageLevels([' german ', 'ENGLISH'], levels), { german: 'B2', ENGLISH: 'C1' })
assert.deepEqual(helpers.selectedLanguageLevels(['German'], { German: 'B2', german: 'C1' }), { German: 'B2' })
assert.equal(typeof helpers.skillEvidenceKey, 'function', 'Canonical skill controls must expose alias evidence')
const notes = { 'Stakeholder management': { context: 'professional', note: 'Coordinated partners and executive stakeholders.' } }
assert.equal(helpers.skillEvidenceKey('Stakeholder coordination', notes), 'Stakeholder management')
assert.equal(notes[helpers.skillEvidenceKey('Stakeholder coordination', notes)].note, 'Coordinated partners and executive stakeholders.')
console.log('Language removal/case edits and canonical evidence access passed')

const { spawnSync } = await import('node:child_process')
const languages = ['Spanish', 'English', 'French']
const saved = { languages, language_levels: helpers.selectedLanguageLevels(languages, levels) }
const result = spawnSync('.venv/bin/python', ['-c', `
import json, sys
from hiring_scraper.matching_v3 import match_job_v3 as match_job
profiles = json.loads(sys.stdin.read())
job = {'title': 'Project coordinator', 'description': 'German B2 required. Project management and coordination. ' * 12}
print(json.dumps([{'gate': match_job(job, profile)['gates']['language'],
                   'review': match_job(job, profile)['language_review']} for profile in profiles]))
`], { input: JSON.stringify([{ languages: Object.keys(levels), language_levels: levels }, saved]), encoding: 'utf8' })
assert.equal(result.status, 0, result.stderr)
const [before, after] = JSON.parse(result.stdout)
assert.equal(before.gate.status, 'pass')
assert.equal(after.gate.status, 'unknown')
assert.equal(after.review, true)
assert.match(after.gate.reason, /German/)
console.log('Removed proficiency no longer satisfies real matcher language evidence')

assert.equal(typeof helpers.boardLocationParams, 'function', 'Board requests must carry the same effective country as detail links')
const area = { latitude: 49.40936, longitude: 8.69472, city: 'Heidelberg', country_code: 'de' }
const explicitCountry = helpers.boardLocationParams(area, 35, 'us', 'DE')
assert.equal(explicitCountry.get('country_code'), 'US')
assert.equal(explicitCountry.get('latitude'), '49.40936')
assert.equal(explicitCountry.get('radius_km'), '35')
assert.equal(helpers.boardLocationParams({ ...area, country_code: 'fr' }, 35, null, 'DE').get('country_code'), 'FR')
assert.equal(helpers.boardLocationParams({ ...area, country_code: null }, 35, null, 'de').get('country_code'), 'DE')
assert.equal(helpers.boardLocationParams({ ...area, country_code: null }, 35).has('country_code'), false)
console.log('Explicit, selected-location and profile country scope parameters passed')

const stateLocation = { latitude: 0, longitude: 0, search_scope: 'state', state: 'Baden-Württemberg', country_code: 'de' }
const stateParams = helpers.boardLocationParams(stateLocation, 15)
assert.equal(stateParams.get('state'), 'Baden-Württemberg')
assert.equal(stateParams.has('latitude'), false, 'State browsing must not use a circle around a placeholder point')
assert.equal(stateParams.has('radius_km'), false)
console.log('Whole-state board requests use state membership instead of radius')

const germanyLocation = { search_scope: 'country', label: 'Germany', latitude: 0, longitude: 0, country_code: 'de' }
assert.equal(helpers.boardLocationParams(germanyLocation, 15, 'US').toString(), 'country=DE&country_code=US')
assert.equal(helpers.profileBoardDefaults(
  { search_area: { latitude: 49, longitude: 8, radius_km: 15 }, matching_defaults: {} },
  new URLSearchParams('country=DE'),
).location, null)

assert.deepEqual(helpers.selectedBoostedLanguages(['German', ' spanish '], ['Spanish', 'French']), ['spanish'])
assert.deepEqual(helpers.selectedBoostedLanguages(['German'], undefined), [])
console.log('Boosted languages follow the saved language list')

const blank = helpers.newJobDirection()
assert.match(blank.id, /^[a-z0-9-]{1,40}$/)
assert.deepEqual(helpers.savedJobDirections([blank]), [])
assert.equal(helpers.savedJobDirections([{ ...blank, titles: ['ISMS'] }])[0].name, 'ISMS')
assert.equal(helpers.savedJobDirections([{ ...blank, name: ' Cyber security ' }])[0].name, 'Cyber security')
console.log('Blank job directions are dropped and unnamed ones get a name')

const topic = helpers.newLetterTopic()
assert.deepEqual(helpers.savedLetterTopics([topic]), [])
assert.equal(helpers.savedLetterTopics([{ ...topic, keywords: ['KI'] }])[0].name, 'KI')
console.log('Blank letter topics are dropped')
