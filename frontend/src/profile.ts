export type CityElectionResult = {
  municipality_code: string; municipality: string; state: string; party: string; leading_party: string
  leading_party_vote_share_percent: number; vote_share_percent: number; party_votes: number
  valid_second_votes: number; postal_ballots_included: boolean
  election: string; vote_type: string; source: string; source_url: string
}
export type SearchArea = {
  label: string; city?: string | null; latitude: number | null; longitude: number | null
  radius_km: number; country_code?: string | null; city_election_result?: CityElectionResult | null
}
export type ApplicationExperience = {
  id: string; company: string; title: string; location: string; description: string
  start: string; end: string | null; current: boolean; cv_bullet_ids?: number[]
}
export type ApplicationDetails = {
  salutation?: string; birth_name?: string; birth_date?: string; birth_place?: string
  nationality?: string; driving_licence?: string; additional_information?: string
  first_name?: string; last_name?: string; email?: string; phone?: string; linkedin?: string
  city?: string; country?: string; street?: string; house_number?: string; postal_code?: string
  website?: string; portfolio?: string; github?: string
  experiences?: ApplicationExperience[]
  preferences?: {
    available_from?: string; notice_period?: string; salary_amount?: string
    salary_currency?: string; salary_period?: string; authorization_country?: string
    employment_type?: string; weekly_hours?: string
    authorized_to_work?: boolean | null; sponsorship_required?: boolean | null; willing_to_relocate?: boolean | null; willing_to_work_onsite?: boolean | null
  }
}
export type LocalizedProfileContent = Pick<Profile, 'summary' | 'custom_instructions' | 'application_personalization' | 'skills' | 'desired_roles' | 'secondary_roles' | 'skill_evidence' | 'education' | 'certifications'> & {
  application_preferences?: Pick<NonNullable<ApplicationDetails['preferences']>, 'notice_period' | 'employment_type'>
}
export type DutyEvidence = {
  quote: string
  context: 'professional' | 'academic' | 'research' | 'training' | 'unspecified'
  responsibility: 'assisted' | 'coordinated' | 'shared' | 'owned' | 'unspecified'
  reference: string
}

export type StyleExemplar = { language: 'en' | 'de'; kind: 'cover_letter' | 'cv_summary'; text: string }
export type AttachmentCategory = 'work_reference' | 'certificate' | 'portfolio' | 'other'
export type ProfileAttachment = {
  id: number
  category: AttachmentCategory
  label: string
  filename: string
  content_type: string
  size_bytes: number
  include_by_default: boolean
  updated_at: string
}

export type JobDirection = {
  id: string; name: string; titles: string[]; excluded_titles: string[]
  motivation: string; letter_instructions: string
}

export type LetterTopic = { id: string; name: string; keywords: string[]; facts: string; instructions: string }

export type Profile = {
  letter_topics?: LetterTopic[]
  job_directions?: JobDirection[]
  duty_evidence?: DutyEvidence[]
  updated_at?: string
  localized_content?: Partial<Record<'en' | 'de', Partial<LocalizedProfileContent>>>

  application_personalization?: {
    personal_story?: string
    career_evidence?: string; writing_samples?: string; cover_letter_example?: string; wording_to_avoid?: string
    career_goals?: string; work_preferences?: string
    voice_notes?: string; style_exemplars?: StyleExemplar[]
  }
  application_details?: ApplicationDetails
  photo?: { filename: string; content_type: string; size_bytes: number; updated_at: string } | null
  attachments?: ProfileAttachment[]
  cv?: {
    languages?: Partial<Record<'en' | 'de', { filename: string; structured?: boolean }>>
    filename: string
    content_type: string
    size_bytes: number
    updated_at: string
  } | null
  id?: number; name: string; summary: string; custom_instructions: string; skills: string[]; desired_roles: string[]; secondary_roles: string[]
  work_styles: string[]; employment_types: string[]; seniority_levels: string[]; experience_years: number | null
  languages: string[]; language_levels: Record<string, string>; boosted_languages?: string[]; excluded_terms: string[]
  skill_evidence: Record<string, { context: string; note: string }>; search_area: SearchArea | null
  education: { level: 'vocational' | 'bachelor' | 'master' | 'doctorate'; field: string; note: string }[]
  certifications: string[]; matching_defaults: {
    min_match_score: number; include_unknown: boolean; low_afd_vote_share_weight: number
  }
}
export function profileBoardDefaults(profile: Pick<Profile, 'search_area'>, params = new URLSearchParams()) {
  const area = profile.search_area
  return {
    location: !params.has('country') && !params.has('state') && !params.has('lat') && !params.has('lon') && area?.latitude != null && area.longitude != null
      ? { ...area, latitude: area.latitude, longitude: area.longitude, precision: 'profile_search_area' } : null,
    radius: Number(params.get('radius_km') ?? area?.radius_km ?? 15),
  }
}
export function profileBoardLink(profile: Pick<Profile, 'id'>) {
  const params = new URLSearchParams({ view: 'jobs', profile_id: String(profile.id) })
  return `/discover?${params}`
}

export type ProfileSetupStep = 'goals' | 'experience' | 'details' | 'documents'
export function profileDraftFingerprint(profile: Partial<Profile>): string {
  function normalize(value: unknown): unknown {
    if (value == null || value === '') return undefined
    if (Array.isArray(value)) {
      const items = value.map(normalize).filter(item => item !== undefined)
      return items.length ? items : undefined
    }
    if (typeof value === 'object') {
      const entries = Object.entries(value).sort(([a], [b]) => a.localeCompare(b))
        .map(([key, item]) => [key, normalize(item)]).filter(([, item]) => item !== undefined)
      return entries.length ? Object.fromEntries(entries) : undefined
    }
    return value
  }
  return JSON.stringify(normalize(profile)) ?? '{}'
}
export function profileSetupSections(profile: Partial<Profile>) {
  const content = [profile, ...Object.values(profile.localized_content ?? {})]
  const present = (value?: string) => Boolean(value?.trim())
  return [
    { id: 'goals' as const, title: 'Job goals', ready: content.some(item => item.desired_roles?.some(present)), hint: 'Add the roles you want to explore.' },
    { id: 'experience' as const, title: 'Experience & skills', ready: content.some(item => item.skills?.some(present) || item.education?.some(row => present(row.field))) || profile.experience_years != null, hint: 'Add skills, study or experience to build on.' },
    { id: 'details' as const, title: 'Application details', ready: ['first_name', 'last_name', 'email'].every(key => present(profile.application_details?.[key as 'email'])), hint: 'Add your name and email for application forms.' },
    { id: 'documents' as const, title: 'CVs & writing', ready: Object.values(profile.cv?.languages ?? {}).some(cv => present(cv?.filename)), hint: 'Attach a base LaTeX CV when you’re ready to apply.' },
  ]
}

export type WebFormField = 'postal_code' | 'house_number' | 'birth_date' | 'notice_period'
export function missingFormFields(profile: Partial<Profile>): WebFormField[] {
  const details = profile.application_details
  const saved: Record<WebFormField, (string | undefined)[]> = {
    postal_code: [details?.postal_code],
    house_number: [details?.house_number],
    birth_date: [details?.birth_date],
    notice_period: [
      details?.preferences?.notice_period,
      ...Object.values(profile.localized_content ?? {}).map(content => content?.application_preferences?.notice_period),
    ],
  }
  return (Object.keys(saved) as WebFormField[]).filter(field => !saved[field].some(value => value?.trim()))
}

export function selectedLanguageLevels(languages: string[], levels: Record<string, string>) {
  const selected: Record<string, string> = {}
  const seen = new Set<string>()
  for (const text of languages) {
    const language = text.trim()
    const identity = language.toLocaleLowerCase()
    if (!language || seen.has(identity)) continue
    seen.add(identity)
    const key = Object.hasOwn(levels, language) ? language : Object.keys(levels).find(name => name.trim().toLocaleLowerCase() === identity)
    if (key) selected[language] = levels[key]
  }
  return selected
}

export function selectedBoostedLanguages(languages: string[], boosted: string[] = []) {
  const wanted = new Set(boosted.map(name => name.trim().toLocaleLowerCase()))
  const selected = new Map<string, string>()
  for (const text of languages) {
    const language = text.trim()
    const identity = language.toLocaleLowerCase()
    if (wanted.has(identity) && !selected.has(identity)) selected.set(identity, language)
  }
  return [...selected.values()]
}

const randomId = (prefix: string) => `${prefix}-${Math.random().toString(36).slice(2, 12)}`

export function newLetterTopic(): LetterTopic {
  return { id: randomId('topic'), name: '', keywords: [], facts: '', instructions: '' }
}

export function savedLetterTopics(topics: LetterTopic[] = []): LetterTopic[] {
  return topics.filter(({ name, keywords, facts, instructions }) => [name, ...keywords, facts, instructions].some(value => value.trim()))
    .map(topic => ({ ...topic, name: topic.name.trim() || topic.keywords[0] || 'New topic' }))
}

export function newJobDirection(): JobDirection {
  return { id: randomId('direction'), name: '', titles: [], excluded_titles: [], motivation: '', letter_instructions: '' }
}

export function savedJobDirections(directions: JobDirection[] = []): JobDirection[] {
  return directions.filter(({ name, titles, excluded_titles, motivation, letter_instructions }) =>
    [name, ...titles, ...excluded_titles, motivation, letter_instructions].some(value => value.trim()))
    .map(direction => ({ ...direction, name: direction.name.trim() || direction.titles[0] || 'New direction' }))
}

export function skillEvidenceKey(skill: string, evidence: Profile['skill_evidence']) {
  const identity = (name: string) => name.trim().toLocaleLowerCase().replace(/^stakeholder management$/, 'stakeholder coordination')
  return Object.hasOwn(evidence, skill) ? skill : Object.keys(evidence).find(name => identity(name) === identity(skill)) ?? skill
}

export function boardLocationParams(location: { latitude: number; longitude: number; city?: string | null; country_code?: string | null; search_scope?: 'radius' | 'state' | 'country'; state?: string | null }, radius: number, countryOverride?: string | null, profileCountry?: string | null) {
  const params = location.search_scope === 'country'
    ? new URLSearchParams({ country: 'DE' })
    : location.search_scope === 'state' && location.state
    ? new URLSearchParams({ state: location.state })
    : new URLSearchParams({ latitude: String(location.latitude), longitude: String(location.longitude), radius_km: String(radius), place: location.city ?? '' })
  const country = countryOverride ?? location.country_code ?? profileCountry
  if (country) params.set('country_code', country.trim().toUpperCase())
  return params
}

export function updateProfileLanguage(base: Profile, next: Profile, language: 'en' | 'de'): Profile {
  const keys = ['summary', 'custom_instructions', 'application_personalization', 'skills', 'desired_roles', 'secondary_roles', 'skill_evidence', 'education', 'certifications'] as const
  const content = Object.fromEntries(keys.map(key => [key, next[key]])) as LocalizedProfileContent
  content.application_preferences = Object.fromEntries(['notice_period', 'employment_type'].map(key => [key, next.application_details?.preferences?.[key as 'notice_period'] ?? '']))
  const shared = { ...next, application_details: { ...next.application_details, preferences: { ...next.application_details?.preferences } } }
  if (language === 'de') {
    for (const key of keys) Object.assign(shared, { [key]: base[key] })
    Object.assign(shared.application_details.preferences, Object.fromEntries(['notice_period', 'employment_type'].map(key => [key, base.application_details?.preferences?.[key as 'notice_period'] ?? ''])))
  }
  return { ...shared, localized_content: { ...base.localized_content, [language]: content } }
}

export function formatProfileSkills(skills: string[]): string {
  return skills.map(skill => /[",]/.test(skill) ? `"${skill.replaceAll('"', '""')}"` : skill).join(', ')
}

export function parseProfileSkills(value: string): string[] {
  const skills: string[] = []
  let current = ''
  let quoted = false
  for (let i = 0; i < value.length; i++) {
    const char = value[i]
    if (char === '"' && (quoted || !current.trim())) {
      if (quoted && value[i + 1] === '"') {
        current += '"'
        i++
      } else {
        quoted = !quoted
      }
    } else if (char === ',' && !quoted) {
      if (current.trim()) skills.push(current.trim())
      current = ''
    } else {
      current += char
    }
  }
  if (current.trim()) skills.push(current.trim())
  return skills
}
