import { useEffect, useRef, useState } from 'react'
import { profileForLanguage } from './profile-language.js'
import SiteHeader from './SiteHeader'
import BaseCvStudio from './BaseCvStudio'
import JobDirections from './JobDirections'
import LetterTopics from './LetterTopics'
import './profile-onboarding.css'
import { readCVPhoto } from './cvPhoto'
import { ProfileCardsSkeleton, ProfileEditorSkeleton } from './Skeleton'
import { navigateTo } from './router'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
import type { AttachmentCategory, DutyEvidence, SearchArea, Profile, ProfileAttachment, ProfileSetupStep, StyleExemplar } from './profile'
import { formatProfileSkills, parseProfileSkills, profileBoardLink, profileDraftFingerprint, profileSetupSections, savedJobDirections, savedLetterTopics, selectedBoostedLanguages, selectedLanguageLevels, skillEvidenceKey, updateProfileLanguage } from './profile'
const empty = (): Profile => ({ duty_evidence: [], job_directions: [], letter_topics: [], localized_content: {}, application_personalization: {}, application_details: { preferences: {} }, cv: null, photo: null, attachments: [], name: '', summary: '', custom_instructions: '', skills: [], desired_roles: [], secondary_roles: [], work_styles: [], employment_types: [],
  seniority_levels: [], experience_years: null, languages: [], language_levels: {}, excluded_terms: [], skill_evidence: {}, search_area: null,
  education: [], certifications: [], matching_defaults: { min_match_score: 0, include_unknown: true, low_afd_vote_share_weight: 0 } })
const terms = (value: string) => value.split(',').map(term => term.trim()).filter(Boolean)
function withProfileDefaults(profile: Profile): Profile {
  const defaults = empty()
  return { ...defaults, ...Object.fromEntries(Object.keys(defaults).filter(key => key in profile).map(key => [key, profile[key as keyof Profile]])),
    matching_defaults: { ...defaults.matching_defaults, ...profile.matching_defaults }, id: profile.id }
}

const stepOrder = ['goals', 'experience', 'details', 'documents', 'review'] as const
const contactLabels = {
  first_name: 'First name', last_name: 'Last name', email: 'Email', phone: 'Phone',
  street: 'Street', house_number: 'House number / Hausnummer', postal_code: 'Postal code', city: 'City', country: 'Country',
  linkedin: 'LinkedIn URL', website: 'Website URL', portfolio: 'Portfolio URL', github: 'GitHub URL',
  salutation: 'Salutation / Anrede', birth_name: 'Birth name / Geburtsname', birth_date: 'Date of birth / Geburtsdatum',
  birth_place: 'Place of birth / Geburtsort', nationality: 'Nationality / Staatsangehörigkeit', driving_licence: 'Driving licence / Führerschein',
}

function profileStepFromHash(): typeof stepOrder[number] {
  const hash = window.location.hash.slice(1)
  if (['profile-cv', 'profile-personalization', 'profile-custom-instructions'].includes(hash)) return 'documents'
  const requested = hash.replace('profile-', '')
  return stepOrder.includes(requested as typeof stepOrder[number]) ? requested as typeof stepOrder[number] : 'goals'
}

export default function ProfilesPage() {
  const path = window.location.pathname
  const editorRoute = path.match(/^\/profile\/(new|\d+\/edit)\/?$/)
  const editRoute = path.match(/^\/profile\/(\d+)\/edit\/?$/)
  if (editorRoute) return <ProfileEditorPage profileId={editRoute ? Number(editRoute[1]) : undefined} />
  return <ProfileEntryPage />
}

function ProfileEntryPage() {
  const [profiles, setProfiles] = useState<Profile[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  async function request(path: string, options?: RequestInit) {
    const response = await fetch(`${API}/api/v1/profiles${path}`, options)
    const data = await response.json()
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not load profiles.')
    return data
  }
  useEffect(() => {
    request('').then(data => setProfiles(data.items.map(withProfileDefaults)))
      .catch(reason => setError(String(reason.message)))
      .finally(() => setLoading(false))
  }, [])

  if (!loading && !error && profiles.length === 1 && profiles[0].id) {
    return <ProfileEditorPage profileId={profiles[0].id} initialProfile={profiles[0]} singleProfile />
  }

  return <div className="app-shell"><SiteHeader active="profiles" /><main id="main-content" className="content profile-overview-page">
    <section className="profile-overview-heading"><div>
      <span className="atelier-eyebrow">Profile workspace</span>
      <h1>Your job profile</h1>
      <p className="intro-copy">Your skills, your search, and your base CV — set up once, refine as you go.</p></div>
    </section>
    {error && <div className="error-banner" role="alert">{error}</div>}
    {loading ? <ProfileCardsSkeleton count={1} /> : error ? null : profiles.length === 0 ? <section className="profile-welcome">
      <div className="profile-welcome-copy"><h2>Start with where you want to go.</h2><p>A profile brings your job goals, base CV, and application details together. Add what you know now; refine the rest anytime.</p><a className="profile-create-button" href="/profile/new">Set up my profile</a><small>No CV needed to get started.</small></div>
      <ol><li><strong>Shape your search</strong><span>Roles, skills and a place to work.</span></li><li><strong>Edit &amp; confirm your base CV</strong><span>Unlock automatic CV &amp; cover letter drafting right from Profile.</span></li><li><strong>Save application details once</strong><span>Contact details and practical preferences reused across forms.</span></li></ol>
    </section> : <div className="profile-overview-grid">
      {profiles.map(profile => {
        const setup = profileSetupSections(profile)
        const germanContent = profileForLanguage(profile, 'de')
        const skills = profile.skills.length ? profile.skills : germanContent.skills ?? []
        const roles = profile.desired_roles.length ? profile.desired_roles : germanContent.desired_roles ?? []
        const next = setup.find(section => !section.ready)
        const formatStyle = (style: string) => style === 'onsite' || style === 'on_site' ? 'On-site' : style ? style[0].toUpperCase() + style.slice(1).replaceAll('_', ' ') : ''
        const tags = [...roles.slice(0, 2),
          ...(profile.search_area ? [`${profile.search_area.city || profile.search_area.label} · ${profile.search_area.radius_km} km`] : []),
          `${skills.length} skills`,
          ...profile.work_styles.slice(0, 2).map(formatStyle)].slice(0, 5)
        return <article className="saved-profile" key={profile.id}>
          <header className="saved-profile-header"><span className="saved-profile-avatar" aria-hidden="true">{profile.photo ? <img src={`${API}/api/v1/profiles/${profile.id}/photo?v=${encodeURIComponent(profile.photo.updated_at)}`} alt="" /> : profile.name.slice(0, 1).toUpperCase()}</span>
            <div><h2><a className="saved-profile-title-link" href={`/profile/${profile.id}/edit`}>{profile.name}</a></h2><small>{profile.summary || germanContent.summary || skills.slice(0, 3).join(' · ') || 'Add skills and roles to tune this profile.'}</small></div>
          </header>
          <div className="profile-overview-tags">{tags.map((tag, index) => <span key={`${tag}-${index}`}>{tag}</span>)}</div>
          {(profile.cv || !next) && <p className="saved-profile-cv">{profile.cv ? `CV attached · ${profile.cv.filename}` : 'No CV attached yet'}</p>}
          {next ? <>
            <div className="profile-setup-links" aria-label={`${profile.name} setup`}>{setup.map(section => <a key={section.id} href={`/profile/${profile.id}/edit#profile-${section.id}`}><span aria-hidden="true">{section.ready ? '✓' : '+'}</span>{section.title}<small>{section.ready ? 'Added' : 'Add details'}</small></a>)}</div>
            <p className="profile-next-hint">Next: <a href={`/profile/${profile.id}/edit#profile-${next.id}`}>{next.hint}</a></p>
          </> : <details className="profile-complete-summary">
            <summary><span aria-hidden="true">✓</span> All setup steps complete</summary>
            <div className="profile-setup-links" aria-label={`${profile.name} setup`}>{setup.map(section => <a key={section.id} href={`/profile/${profile.id}/edit#profile-${section.id}`}><span aria-hidden="true">✓</span>{section.title}<small>Edit</small></a>)}</div>
          </details>}
          <footer className="saved-profile-actions">
            <a className="profile-edit-link" href={`/profile/${profile.id}/edit`}>Edit profile</a>
            <a className="page-link" href={`/?profile_ids=${profile.id}`}>Journey <span aria-hidden="true">→</span></a>
            <a className="page-link" href={profileBoardLink(profile)}>Jobs <span aria-hidden="true">→</span></a>
          </footer>
        </article>
      })}
    </div>}
  </main></div>
}

function ProfileEditorPage({ profileId, initialProfile, singleProfile = false }: { profileId?: number; initialProfile?: Profile; singleProfile?: boolean }) {
  const [step, setStep] = useState(profileStepFromHash)
  useEffect(() => {
    const followHash = () => setStep(profileStepFromHash())
    window.addEventListener('hashchange', followHash)
    return () => window.removeEventListener('hashchange', followHash)
  }, [])
  useEffect(() => {
    if (profileId && step === 'review') setStep('goals')
  }, [profileId, step])
  const [loadFailed, setLoadFailed] = useState(false)
  const [baseline, setBaseline] = useState('')
  const allowLeave = useRef(false)
  const [storedForm, setStoredForm] = useState<Profile>(empty())
  const [contentLanguage, setContentLanguage] = useState<'en' | 'de'>('en')
  const german = contentLanguage === 'de'
  const text = (english: string, deutsch: string) => german ? deutsch : english
  const localized = profileForLanguage(storedForm, contentLanguage)
  const form: Profile = { ...storedForm, ...Object.fromEntries(Object.entries(localized).filter(([, value]) => value !== undefined)) }
  for (const key of ['summary', 'custom_instructions', 'application_personalization', 'skills', 'desired_roles', 'secondary_roles', 'skill_evidence', 'education', 'certifications'] as const) {
    if (localized[key] === undefined) Object.assign(form, { [key]: empty()[key] })
  }
  function setForm(value: Profile | ((previous: Profile) => Profile)) {
    const next = typeof value === 'function' ? value(form) : value
    setStoredForm(previous => updateProfileLanguage(previous, next, contentLanguage))
  }
  const voice = storedForm.application_personalization
  const exemplars = voice?.style_exemplars ?? []
  function updateVoice(change: { voice_notes?: string; style_exemplars?: StyleExemplar[] }) {
    setStoredForm(previous => {
      const english = previous.localized_content?.en
      return {
        ...previous,
        application_personalization: { ...previous.application_personalization, ...change },
        localized_content: english ? {
          ...previous.localized_content,
          en: { ...english, application_personalization: { ...english.application_personalization, ...change } },
        } : previous.localized_content,
      }
    })
  }
  function updateExemplar(index: number, change: Partial<StyleExemplar>) {
    updateVoice({ style_exemplars: exemplars.map((sample, position) => position === index ? { ...sample, ...change } : sample) })
  }
  const [skillsText, setSkillsText] = useState('')
  const [rolesText, setRolesText] = useState('')
  const [secondaryText, setSecondaryText] = useState('')
  const [languageText, setLanguageText] = useState('')
  const [certificationsText, setCertificationsText] = useState('')
  const [excludedText, setExcludedText] = useState('')
  const [areaQuery, setAreaQuery] = useState('')
  const [areaChoices, setAreaChoices] = useState<SearchArea[]>([])
  const [cv, setCV] = useState('')
  const [pendingCVs, setPendingCVs] = useState<Partial<Record<'en' | 'de', File>>>({})
  const [pendingPhoto, setPendingPhoto] = useState<{ file: File; preview: string } | null>(null)
  const [removePhoto, setRemovePhoto] = useState(false)
  const [attachmentCategory, setAttachmentCategory] = useState<AttachmentCategory>('work_reference')
  const [attachmentLabel, setAttachmentLabel] = useState('')
  const [attachmentBusy, setAttachmentBusy] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [existingProfileId, setExistingProfileId] = useState<number | null>(null)
  const [notice, setNotice] = useState('')
  const [loading, setLoading] = useState(Boolean(profileId) && !initialProfile)
  const feedback = useRef<HTMLDivElement>(null)
  useEffect(() => { if (error || notice) feedback.current?.scrollIntoView({ block: 'nearest' }) }, [error, notice])
  const requestedReturn = new URLSearchParams(window.location.search).get('return_to') ?? ''
  const returnTo = /^\/jobs\/\d+\/apply(?:\?profile_id=\d+)?$/.test(requestedReturn) ? requestedReturn : ''

  const currentProfile = updateProfileLanguage(storedForm, { ...form, skills: parseProfileSkills(skillsText), desired_roles: terms(rolesText), secondary_roles: terms(secondaryText), certifications: terms(certificationsText), languages: terms(languageText), language_levels: selectedLanguageLevels(terms(languageText), form.language_levels), boosted_languages: selectedBoostedLanguages(terms(languageText), form.boosted_languages), excluded_terms: terms(excludedText) }, contentLanguage)
  const snapshot = profileDraftFingerprint(currentProfile)
  const dirty = Boolean(baseline && snapshot !== baseline) || Object.keys(pendingCVs).length > 0 || Boolean(pendingPhoto) || removePhoto || Boolean(cv.trim())
  useEffect(() => { if (!baseline && !loading) setBaseline(snapshot) }, [baseline, loading, snapshot])
  useEffect(() => {
    const guard = (event: BeforeUnloadEvent) => { if (dirty && !allowLeave.current) { event.preventDefault(); event.returnValue = '' } }
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [dirty])

  async function request(path: string, options?: RequestInit) {
    const response = await fetch(`${API}/api/v1/profiles${path}`, options)
    const data = await response.json()
    if (response.status === 409 && typeof data.detail?.profile_id === 'number') {
      setExistingProfileId(data.detail.profile_id)
      throw new Error(String(data.detail.message ?? 'Radius keeps one profile.'))
    }
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Check the profile fields and try again.')
    return data
  }
  function edit(profile: Profile) {
    setBaseline('')
    const normalized = withProfileDefaults(profile)
    const localized = profileForLanguage(normalized, contentLanguage)
    setStoredForm(normalized)
    setSecondaryText((localized.secondary_roles ?? []).join(', ')); setLanguageText(normalized.languages.join(', ')); setCertificationsText((localized.certifications ?? []).join(', ')); setSkillsText(formatProfileSkills(localized.skills ?? [])); setRolesText((localized.desired_roles ?? []).join(', ')); setExcludedText(normalized.excluded_terms.join(', ')); setAreaChoices([]); setAreaQuery(''); setNotice(''); setError('')
  }
  function switchContentLanguage(language: 'en' | 'de') {
    if (busy) return
    const updated = updateProfileLanguage(storedForm, { ...form, skills: parseProfileSkills(skillsText), desired_roles: terms(rolesText), secondary_roles: terms(secondaryText), certifications: terms(certificationsText) }, contentLanguage)
    setStoredForm(updated)
    const selected = profileForLanguage(updated, language)
    setSkillsText(formatProfileSkills(selected.skills ?? [])); setRolesText((selected.desired_roles ?? []).join(', '))
    setSecondaryText((selected.secondary_roles ?? []).join(', ')); setCertificationsText((selected.certifications ?? []).join(', '))
    setContentLanguage(language)
  }
  function toggle(key: 'work_styles' | 'employment_types' | 'seniority_levels' | 'languages', value: string) {
    setForm(previous => ({ ...previous, [key]: previous[key].includes(value) ? previous[key].filter(item => item !== value) : [...previous[key], value] }))
  }
  function updateDutyEvidence(index: number, change: Partial<DutyEvidence>) {
    setForm(previous => ({
      ...previous,
      duty_evidence: previous.duty_evidence?.map((row, position) => position === index ? { ...row, ...change } : row),
    }))
  }
  async function save(event: React.FormEvent) {
    event.preventDefault(); if (!validate()) return; setBusy(true); setError(''); setNotice('')
    try {
      const edited = { ...form, skills: parseProfileSkills(skillsText), desired_roles: terms(rolesText), excluded_terms: terms(excludedText), secondary_roles: terms(secondaryText), languages: terms(languageText), language_levels: selectedLanguageLevels(terms(languageText), form.language_levels), boosted_languages: selectedBoostedLanguages(terms(languageText), form.boosted_languages), certifications: terms(certificationsText) }
      const payload = updateProfileLanguage(storedForm, edited, contentLanguage)
      payload.job_directions = savedJobDirections(payload.job_directions)
      payload.letter_topics = savedLetterTopics(payload.letter_topics)
      if (payload.duty_evidence) payload.duty_evidence = payload.duty_evidence.filter(row => row.quote.trim())
      const id = payload.id
      delete payload.id
      delete payload.cv
      delete payload.photo
      delete payload.attachments
      const saved = await request(id ? `/${id}` : '', { method: id ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) })
      setStoredForm(current => ({ ...current, id: saved.id, cv: saved.cv, photo: saved.photo, attachments: saved.attachments ?? [] }))
      if (!id && saved.id) window.history.replaceState({}, '', `/profile/${saved.id}/edit${returnTo ? `?return_to=${encodeURIComponent(returnTo)}` : ''}#profile-${step}`)
      if (pendingPhoto) {
        saved.photo = await request(`/${saved.id}/photo?filename=${encodeURIComponent(pendingPhoto.file.name)}`, {
          method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: pendingPhoto.file,
        })
        setStoredForm(current => ({ ...current, photo: saved.photo }))
        setPendingPhoto(null); setRemovePhoto(false)
      } else if (removePhoto) {
        const response = await fetch(`${API}/api/v1/profiles/${saved.id}/photo`, { method: 'DELETE' })
        if (!response.ok) throw new Error('Could not remove the photo. Try again.')
        saved.photo = null
        setStoredForm(current => ({ ...current, photo: null })); setRemovePhoto(false)
      }
      for (const [language, pendingCV] of Object.entries(pendingCVs)) {
        const uploaded = await fetch(`${API}/api/v1/profiles/${saved.id}/cv?filename=${encodeURIComponent(pendingCV.name)}&language=${language}`,
          { method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: pendingCV })
        const metadata = await uploaded.json()
        if (!uploaded.ok) throw new Error(typeof metadata.detail === 'string' ? metadata.detail : 'Could not attach this CV.')
        saved.cv = metadata
        setStoredForm(current => ({ ...current, cv: metadata }))
        setPendingCVs(current => { const remaining = { ...current }; delete remaining[language as 'en' | 'de']; return remaining })
      }
      edit(saved); setNotice(returnTo && !saved.cv ? 'Profile saved. Add a CV in CVs & writing to continue your application.' : 'Profile saved. You can keep editing or explore jobs.')
      if (returnTo && saved.cv) {
        if (cv.trim()) {
          setNotice('Profile saved. Suggest skills from your pasted CV text, or discard it, before continuing to your application.')
          navigateStep('experience')
          return
        }
        const destination = new URL(returnTo, window.location.origin)
        destination.searchParams.set('profile_id', String(saved.id))
        allowLeave.current = true
        window.location.href = destination.pathname + destination.search
      }
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not save your profile.') }
    finally { setBusy(false) }
  }
  async function removeCV() {
    if (!form.id || !window.confirm('Remove all base CVs from this profile? This cannot be undone.')) return
    setBusy(true); setError('')
    try {
      const response = await fetch(`${API}/api/v1/profiles/${form.id}/cv`, { method: 'DELETE' })
      if (!response.ok) throw new Error('Could not remove the CV. Try again.')
      setForm(current => ({ ...current, cv: null })); setPendingCVs({}); setNotice('CV removed from this profile.')
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not remove the CV.') }
    finally { setBusy(false) }
  }
  async function uploadAttachment(file: File) {
    if (!form.id) return
    if (!file.name.toLowerCase().endsWith('.pdf')) {
      setError(text('Additional documents must be PDF files (.pdf).', 'Weitere Unterlagen müssen PDF-Dateien (.pdf) sein.'))
      return
    }
    setAttachmentBusy(true); setError(''); setNotice('')
    try {
      const params = new URLSearchParams({
        filename: file.name,
        category: attachmentCategory,
        label: attachmentLabel.trim(),
        include_by_default: 'true',
      })
      const created: ProfileAttachment = await request(`/${form.id}/attachments?${params}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/pdf' },
        body: file,
      })
      setStoredForm(current => ({ ...current, attachments: [...(current.attachments ?? []), created] }))
      setAttachmentLabel('')
      setNotice(text(`Attached "${created.label}".`, `„${created.label}“ wurde hinzugefügt.`))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text('Could not upload this PDF.', 'PDF konnte nicht hochgeladen werden.'))
    } finally {
      setAttachmentBusy(false)
    }
  }
  async function updateAttachment(att: ProfileAttachment, patch: Partial<Pick<ProfileAttachment, 'include_by_default' | 'category' | 'label'>>) {
    if (!form.id) return
    setAttachmentBusy(true); setError(''); setNotice('')
    try {
      const updated: ProfileAttachment = await request(`/${form.id}/attachments/${att.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      setStoredForm(current => ({
        ...current,
        attachments: (current.attachments ?? []).map(item => item.id === att.id ? updated : item),
      }))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text('Could not update document.', 'Dokument konnte nicht aktualisiert werden.'))
    } finally {
      setAttachmentBusy(false)
    }
  }
  async function removeAttachment(att: ProfileAttachment) {
    if (!form.id) return
    setAttachmentBusy(true); setError(''); setNotice('')
    try {
      const response = await fetch(`${API}/api/v1/profiles/${form.id}/attachments/${att.id}`, { method: 'DELETE' })
      if (!response.ok) throw new Error(text('Could not remove document.', 'Dokument konnte nicht entfernt werden.'))
      setStoredForm(current => ({
        ...current,
        attachments: (current.attachments ?? []).filter(item => item.id !== att.id),
      }))
      setNotice(text(`Removed "${att.label}".`, `„${att.label}“ wurde entfernt.`))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : text('Could not remove document.', 'Dokument konnte nicht entfernt werden.'))
    } finally {
      setAttachmentBusy(false)
    }
  }
  async function removeProfile() {
    if (!form.id || busy || !window.confirm(`Delete “${form.name}”? This cannot be undone.`)) return
    setBusy(true); setError(''); setNotice('')
    try {
      await request(`/${form.id}`, { method: 'DELETE' })
      allowLeave.current = true
      navigateTo('/profile', { replace: true })
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not delete this profile.') }
    finally { setBusy(false) }
  }
  async function findArea() {
    setBusy(true); setError('')
    try {
      const response = await fetch(`${API}/api/v1/locations/resolve`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query: areaQuery.trim() }) })
      const payload = await response.json()
      if (!response.ok) throw new Error('Could not find that area. Try a German city or postcode.')
      setAreaChoices(payload.results.map((item: SearchArea) => ({ label: item.label, city: item.city, latitude: item.latitude, longitude: item.longitude,
        country_code: 'DE', city_election_result: item.city_election_result, radius_km: form.search_area?.radius_km ?? 35 })))
      if (!payload.results.length) setError('No matching area found. Try a German city or postcode.')
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not find that area.') }
    finally { setBusy(false) }
  }
  async function suggestSkills() {
    setBusy(true); setError(''); setNotice('')
    try {
      const data = await request('/preview', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: cv }) })
      setSkillsText(formatProfileSkills([...new Set([...parseProfileSkills(skillsText), ...data.skills])])); setCV('')
      setNotice(`${data.skills.length} skill suggestions added. Review them before saving. The pasted text was discarded.`)
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not read this CV.') }
    finally { setBusy(false) }
  }
  useEffect(() => {
    if (initialProfile) {
      edit(initialProfile)
      setLoading(false)
      return
    }
    if (!profileId) {
      request('').then(data => {
        const existing = (data.items as Profile[])[0]
        if (existing?.id) window.location.replace(`/profile/${existing.id}/edit${window.location.search}${window.location.hash}`)
      }).catch(reason => setError(`Could not check for your saved profile: ${String(reason.message)}`))
        .finally(() => setLoading(false))
      return
    }
    request('').then(data => {
      const profile = (data.items as Profile[]).find(item => item.id === profileId)
      if (!profile) throw new Error('That profile could not be found.')
      edit(profile)
    }).catch(reason => { setError(String(reason.message)); setLoadFailed(true) }).finally(() => setLoading(false))
  }, [profileId, initialProfile])
  const choices = (key: 'work_styles' | 'employment_types' | 'seniority_levels' | 'languages', label: string, values: [string,string][]) =>
    <fieldset className="profile-choices"><legend>{label} <small>{key === 'languages' ? 'Optional; omitted languages stay unknown' : 'Leave empty for any'}</small></legend>{values.map(([value,text]) =>
      <label key={value}><input type="checkbox" checked={form[key].includes(value)} onChange={() => toggle(key,value)} />{text}</label>)}</fieldset>

  const setup = profileSetupSections(currentProfile).map(section => section.id === 'documents' && Object.keys(pendingCVs).length ? { ...section, ready: true } : section)
  const navigateStep = (next: ProfileSetupStep | 'review') => {
    setStep(next)
    window.history.replaceState({}, '', `${window.location.pathname}${window.location.search}#profile-${next}`)
    requestAnimationFrame(() => document.getElementById(`heading-${next}`)?.focus())
  }
  function validate(section?: string) {
    const inputs = document.querySelectorAll<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>('#profile-editor-form input, #profile-editor-form textarea, #profile-editor-form select')
    for (const input of inputs) {
      if (section && input.closest('[data-profile-step]')?.getAttribute('data-profile-step') !== section) continue
      if (input.id === 'profile-name') input.setCustomValidity(input.value.trim() ? '' : 'Give your profile a name.')
      if (!input.validity.valid) {
        const target = input.closest<HTMLElement>('[data-profile-step]')?.dataset.profileStep as ProfileSetupStep
        navigateStep(target)
        requestAnimationFrame(() => { for (const ancestor of input.closest('.profile-step')?.querySelectorAll('details') ?? []) { if (ancestor.contains(input)) ancestor.open = true }; input.focus(); input.reportValidity() })
        return false
      }
    }
    return true
  }
  function applicationField(key: keyof typeof contactLabels) {
    const label = contactLabels[key]
    return (<label key={key}>{label}<input maxLength={300} type={key === 'birth_date' ? 'date' : key === 'email' ? 'email' : key === 'phone' ? 'tel' : ['linkedin', 'website', 'portfolio', 'github'].includes(key) ? 'url' : 'text'} value={form.application_details?.[key] ?? ''}
              onChange={event => setForm({ ...form, application_details: { ...form.application_details, [key]: event.target.value } })} /></label>)
  }

  const isEditing = Boolean(profileId || form.id)
  const enCv = form.cv?.languages?.en
  const deCv = form.cv?.languages?.de
  const unconfirmedLangs = (['en', 'de'] as const).filter(lang => form.cv?.languages?.[lang] && !form.cv.languages[lang]?.structured)
  const photoUrl = form.id && form.photo && !removePhoto
    ? `${API}/api/v1/profiles/${form.id}/photo?v=${encodeURIComponent(form.photo.updated_at)}`
    : pendingPhoto?.preview
  const openBaseCvLanguage = (lang: 'en' | 'de') => {
    switchContentLanguage(lang)
    navigateStep('documents')
  }

  return <div className="app-shell"><SiteHeader active="profiles" /><main id="main-content" className="content profile-editor-page">
    {!singleProfile && !isEditing && <a className="back-link profile-back-link" href="/profile">← Back to Profile</a>}
    <section className="profile-setup-hero">
      <div className="profile-hero-copy">
        <span className="atelier-eyebrow">{isEditing ? 'Direct 1-Click Profile Workspace' : 'Profile Setup'}</span>
        <h1>{isEditing ? (form.name || 'Your job profile') : 'Set up your job profile'}</h1>
        <p>{isEditing ? 'Manage your search goals, edit & confirm your base CV for auto-preparation, and save form details once.' : 'Start with your goals. Add your skills, base CV, and application details at your own pace.'}</p>
      </div>
      {isEditing && <div className="profile-hero-readiness" aria-label="Auto-preparation base CV status">
        {(['en', 'de'] as const).map(lang => {
          const entry = lang === 'en' ? enCv : deCv
          const tone = !entry ? 'empty' : entry.structured ? 'ready' : 'pending'
          return <button key={lang} type="button" className={`profile-cv-pill tone-${tone}`} onClick={() => openBaseCvLanguage(lang)}>
            <span>{lang === 'en' ? 'English CV' : 'Deutsch CV'}</span>
            <strong>{tone === 'ready' ? 'Auto-prep ✓' : tone === 'pending' ? 'Confirm CV →' : 'Add .tex'}</strong>
          </button>
        })}
      </div>}
    </section>
    {isEditing && unconfirmedLangs.length > 0 && step !== 'documents' && <div className="profile-autoprep-callout" role="status">
      <div>
        <strong>Unlock background auto-preparation in Base CV Studio</strong>
        <p>Your {unconfirmedLangs.map(lang => lang === 'en' ? 'English' : 'German').join(' and ')} base CV {unconfirmedLangs.length > 1 ? 'are' : 'is'} uploaded but not yet confirmed. Confirm once in Profile so Radius drafts tailored applications automatically.</p>
      </div>
      <button type="button" className="primary-small-button" onClick={() => openBaseCvLanguage(unconfirmedLangs[0])}>Review &amp; confirm CV →</button>
    </div>}
    <div ref={feedback}>{error && <div className="error-banner" role="alert">{error}{existingProfileId !== null && <> <a href={`/profile/${existingProfileId}/edit`}>Open your profile</a></>}</div>}
    {notice && <div className="profile-save-notice" role="status"><strong>{notice}</strong>{form.id && !returnTo && <a className="page-link" href={profileBoardLink(form)}>Explore jobs with this profile</a>}</div>}</div>
    {loading ? <ProfileEditorSkeleton /> : loadFailed ? <div className="detail-panel"><p>This profile could not be loaded. Your saved details have not been changed.</p><a href="/profile" className="page-link">Reload profile</a></div> : <div className="profile-workspace">
      <aside className="profile-setup-sidebar"><nav aria-label="Profile setup"><ol>{[...setup, ...(!isEditing ? [{ id: 'review' as const, title: 'Review', ready: false, hint: '' }] : [])].map((section, index) => <li key={section.id}>
        <button type="button" disabled={busy} aria-current={step === section.id ? 'step' : undefined} onClick={() => navigateStep(section.id)}>
          <span className="profile-step-number" aria-hidden="true">{section.ready ? '✓' : index + 1}</span><span>{section.id === 'documents' ? 'Base CV & writing' : section.title}<small>{section.id === 'review' ? 'Check & save' : section.id === 'documents' && unconfirmedLangs.length > 0 ? 'Confirm CV' : section.ready ? 'Ready' : 'Add details'}</small></span>
        </button></li>)}</ol></nav>
        {!isEditing && <p>Only a profile name is required. You can save now and keep building later.</p>}
      </aside>
      <div className="profile-editor-column">
      <form id="profile-editor-form" className="detail-panel profile-form profile-guided-form" noValidate onChangeCapture={() => setNotice('')} onSubmit={save}>
        <fieldset disabled={busy} className="profile-editor-fields">
        <div className="profile-content-toolbar"><div><strong>Application content</strong><small>English and German wording are saved separately. Contact details and search settings are shared.</small></div>
          <div className="profile-toolbar-controls">
            <div role="tablist" aria-label="Profile content language" className="profile-language-tabs">{(['en', 'de'] as const).map(language => <button type="button" disabled={busy} key={language} role="tab" id={`profile-tab-${language}`} aria-controls="profile-language-panel" aria-selected={contentLanguage === language} tabIndex={contentLanguage === language ? 0 : -1} onKeyDown={event => {
              if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
              event.preventDefault(); const next = event.key === 'Home' ? 'en' : event.key === 'End' ? 'de' : contentLanguage === 'en' ? 'de' : 'en'
              switchContentLanguage(next); document.getElementById(`profile-tab-${next}`)?.focus()
            }} onClick={() => switchContentLanguage(language)}>{language === 'de' ? 'Deutsch' : 'English'}</button>)}</div>
            <button type="submit" className="secondary-small-button profile-toolbar-save" disabled={busy || !dirty}>{busy ? 'Saving…' : dirty ? 'Save' : 'Saved'}</button>
          </div>
        </div>
          <div role="tabpanel" id="profile-language-panel" aria-labelledby={`profile-tab-${contentLanguage}`}>

        <section className="profile-step" data-profile-step="goals" hidden={step !== 'goals'} aria-labelledby="heading-goals">
          <header className="profile-step-heading">{!isEditing && <p>Step 1 of 5</p>}<h2 id="heading-goals" tabIndex={-1}>Job goals &amp; search area</h2><p>Name your search, list your target roles, and choose where you’d like to work.</p></header>
        <label>Profile name<input id="profile-name" required maxLength={120} value={form.name} onChange={event => setForm({ ...form, name: event.target.value })} placeholder="e.g. Product roles in Berlin" /></label>
        <label>{text('Roles you’re interested in', 'Gewünschte Positionen')} <small>{text('Separate with commas', 'Mit Kommas trennen')}</small><input value={rolesText} onChange={event => setRolesText(event.target.value)} placeholder="e.g. Product Manager, Product Owner" /></label>
        <details className="profile-advanced"><summary>Add a short profile summary</summary>
        <label>{text('Profile summary', 'Profilzusammenfassung')}<textarea aria-label={text('Profile summary', 'Profilzusammenfassung')} maxLength={5000} value={form.summary} onChange={event => setForm({ ...form, summary: event.target.value })} /></label>
        </details>
        {choices('work_styles','Preferred work styles',[['remote','Remote'],['hybrid','Hybrid'],['onsite','On-site']])}
        <fieldset className="profile-section"><legend>Search area</legend>
          <p className="muted">Local roles within your radius appear by default. Choose Remote in the Discover location filter to see remote roles with country eligibility checked.</p>
          <div className="profile-inline-row">
            <label>City or postcode<input value={areaQuery} onChange={event => setAreaQuery(event.target.value)} placeholder="e.g. Mannheim or 76133" /></label>
            <button type="button" className="secondary-button profile-inline-action" disabled={busy || areaQuery.trim().length < 2} onClick={() => void findArea()}>Find area</button>
          </div>
          {areaChoices.length > 0 && <div className="profile-area-choices">{areaChoices.map((area,index) => <button type="button" className="secondary-button" key={index} onClick={() => { setForm({ ...form, search_area: area }); setAreaChoices([]) }}>{area.label}</button>)}</div>}
          {form.search_area?.city_election_result && <p className="evidence-note city-election-note"><strong>{form.search_area.city_election_result.election}:</strong> AfD received {form.search_area.city_election_result.vote_share_percent}% of valid second votes in {form.search_area.city_election_result.municipality}. This is an aggregate election result, not a current poll. {form.search_area.city_election_result.postal_ballots_included ? 'Assigned postal ballots are included.' : 'This figure includes polling-place votes only; postal ballots were counted for a shared local authority.'} <a href={form.search_area.city_election_result.source_url} target="_blank" rel="noreferrer">Source</a></p>}
          {form.search_area ? <><div className="profile-area-grid">
            <label>Selected city<input readOnly value={form.search_area.city || form.search_area.label} /></label>
            <label>Radius (km)<input type="number" min={1} max={200} value={form.search_area.radius_km} onChange={event => setForm({ ...form, search_area: { ...form.search_area!, radius_km: Number(event.target.value) } })} /></label>
            <label>Country code<input maxLength={2} value={form.search_area.country_code ?? ''} placeholder="DE" onChange={event => setForm({ ...form, search_area: { ...form.search_area!, country_code: event.target.value.toUpperCase() || null } })} /></label>
          </div><div className="profile-section-toolbar"><details><summary>Map coordinates</summary><div className="profile-area-grid">{(['latitude','longitude'] as const).map(key => <label key={key}>{key}<input type="number" step="any" min={key === 'latitude' ? -90 : -180} max={key === 'latitude' ? 90 : 180} value={form.search_area![key] ?? ''} onChange={event => setForm({ ...form, search_area: { ...form.search_area!, [key]: event.target.value === '' ? null : Number(event.target.value) } })} /></label>)}</div></details><button type="button" className="text-button" onClick={() => setForm({ ...form, search_area: null })}>Use board area instead</button></div></> : <p className="muted">No profile search area set — search for a German city or postcode above, or leave blank to use your active area on Discover.</p>}
        </fieldset>
        <JobDirections directions={form.job_directions ?? []} onChange={job_directions => setForm(previous => ({ ...previous, job_directions }))} />
<details className="profile-advanced"><summary>More search preferences</summary>
        <label>{text('Adjacent roles', 'Weitere Positionen')} <small>{text('Other roles you would consider; separate with commas', 'Weitere mögliche Positionen; mit Kommas trennen')}</small><input value={secondaryText} onChange={event => setSecondaryText(event.target.value)} /></label>
        {choices('employment_types','Employment types',[['full_time','Full time'],['part_time','Part time'],['contract','Contract'],['internship','Internship'],['working_student','Student job'],['apprenticeship','Apprenticeship'],['dual_study','Dual study']])}
        <fieldset className="profile-section"><legend>Match preferences</legend>
          <label>Minimum overlap score<input type="number" min={0} max={100} value={form.matching_defaults.min_match_score} onChange={event => setForm({ ...form, matching_defaults: { ...form.matching_defaults, min_match_score: Number(event.target.value) } })} /></label>
          <label className="unknown-filter"><input type="checkbox" checked={form.matching_defaults.include_unknown} onChange={event => setForm({ ...form, matching_defaults: { ...form.matching_defaults, include_unknown: event.target.checked } })} />Include possible leads with missing information</label>
          <label>Prefer cities with lower AfD vote shares <small>Adjust scores by up to this many points; set to 0 to turn it off. Shares below 25% raise a score and shares above 25% lower it. Only unambiguous municipality results with assigned postal ballots affect scores; fully remote jobs stay unchanged.</small><input type="number" min={0} max={20} value={form.matching_defaults.low_afd_vote_share_weight ?? 0} onChange={event => setForm({ ...form, matching_defaults: { ...form.matching_defaults, low_afd_vote_share_weight: Number(event.target.value) } })} /></label>
        </fieldset>
        <label>Hide job titles containing <small>Separate with commas. Related forms count too: Praktikant also hides Praktikum and Internship, Masterarbeit also hides Thesis.</small><input value={excludedText} onChange={event => setExcludedText(event.target.value)} placeholder="Internship, Praktikum" /></label>
</details>
        </section>
        <section className="profile-step" data-profile-step="experience" hidden={step !== 'experience'} aria-labelledby="heading-experience">
          <header className="profile-step-heading">{!isEditing && <p>Step 2 of 5</p>}<h2 id="heading-experience" tabIndex={-1}>Experience, skills &amp; evidence</h2><p>Paid work, study and personal projects all count. Add only experience you can stand behind.</p></header>
          <details className="cv-import profile-advanced"><summary>Suggest skills from my CV text</summary><p className="muted">Paste CV text to suggest skills, then review the list below. The text is processed on this app’s server and is not saved or sent to an external AI service.</p>
          <label>CV text<textarea aria-label="CV text" maxLength={100000} value={cv} onChange={event => setCV(event.target.value)} placeholder="Paste the relevant experience and skills sections…" /></label>
          <p className="muted">Pasted text is temporary and isn’t included in Save profile. Suggest skills before leaving, or discard it when you’re finished.</p>
          <div className="profile-editor-actions"><button type="button" disabled={busy || !cv.trim()} onClick={() => void suggestSkills()}>Suggest skills from this text</button>{cv && <button type="button" disabled={busy} onClick={() => setCV('')}>Discard pasted text</button>}</div>
        </details>
        <label>{text('Skills', 'Fähigkeiten')} <small>{text('Separate skills with commas. Put quotes around a skill that contains a comma.', 'Mit Kommas trennen. Fähigkeiten mit Kommas in Anführungszeichen setzen.')}</small><textarea aria-label={text('Skills', 'Fähigkeiten')} maxLength={8000} value={skillsText} onChange={event => setSkillsText(event.target.value)} placeholder="e.g. User research, Scrum, project management" /></label>
        <label>Years of relevant experience <small>Optional; used only when a job states a minimum</small><input type="number" min={0} max={60} step={0.5} value={form.experience_years ?? ''} onChange={event => setForm({ ...form, experience_years: event.target.value === '' ? null : Number(event.target.value) })} /></label>
        {choices('seniority_levels','Experience levels',[['student','Student / trainee'],['junior','Junior'],['senior','Senior'],['lead','Lead']])}
        <fieldset className="profile-section"><legend>{text('Evidence behind your skills', 'Belege für deine Fähigkeiten')}</legend><p className="muted">{text('Distinguish employment from academic or research experience. Leave unknown experience unstated.', 'Unterscheide Beschäftigung von Studien- und Forschungserfahrung. Lasse unbekannte Erfahrung offen.')}</p>
          {parseProfileSkills(skillsText).map(skill => { const evidenceKey = skillEvidenceKey(skill, form.skill_evidence); return <details className="profile-evidence-row" key={skill}><summary>{skill} <small>{form.skill_evidence[evidenceKey]?.context || 'Context not recorded'}</small></summary>
            <label>{text('Experience context', 'Erfahrungskontext')}<select value={form.skill_evidence[evidenceKey]?.context ?? ''} onChange={event => setForm({ ...form, skill_evidence: { ...form.skill_evidence, [evidenceKey]: { note: form.skill_evidence[evidenceKey]?.note ?? '', context: event.target.value } } })}><option value="">Unknown</option>{['professional','academic','research'].map(context => <option key={context} value={context}>{context}</option>)}{form.skill_evidence[evidenceKey]?.context && !['professional','academic','research'].includes(form.skill_evidence[evidenceKey].context) && <option value={form.skill_evidence[evidenceKey].context}>{form.skill_evidence[evidenceKey].context}</option>}</select></label>
            <label>{text('Supporting experience', 'Belegende Erfahrung')}<textarea maxLength={2000} value={form.skill_evidence[evidenceKey]?.note ?? ''} onChange={event => setForm({ ...form, skill_evidence: { ...form.skill_evidence, [evidenceKey]: { context: form.skill_evidence[evidenceKey]?.context ?? '', note: event.target.value } } })} /></label>
          </details> })}
        </fieldset>
        <fieldset className="profile-section">
          <legend>{text('Documented work', 'Belegte Tätigkeiten')}</legend>
          {(form.duty_evidence ?? []).map((row, index) => <div className="profile-education-row" key={index}>
            <label>{text('Work performed and deliverable', 'Tätigkeit und Ergebnis')}
              <textarea value={row.quote} maxLength={1000} onChange={event => updateDutyEvidence(index, { quote: event.target.value })} />
            </label>
            <label>{text('Experience context', 'Erfahrungskontext')}
              <select value={row.context} onChange={event => updateDutyEvidence(index, { context: event.target.value as DutyEvidence['context'] })}>
                <option value="unspecified">{text('Unspecified', 'Nicht angegeben')}</option>
                <option value="professional">{text('Professional', 'Beruflich')}</option>
                <option value="academic">{text('Academic', 'Studium')}</option>
                <option value="research">{text('Research', 'Forschung')}</option>
                <option value="training">{text('Training', 'Weiterbildung')}</option>
              </select>
            </label>
            <label>{text('Responsibility', 'Verantwortung')}
              <select value={row.responsibility} onChange={event => updateDutyEvidence(index, { responsibility: event.target.value as DutyEvidence['responsibility'] })}>
                <option value="unspecified">{text('Unspecified', 'Nicht angegeben')}</option>
                <option value="assisted">{text('Assisted', 'Unterstützt')}</option>
                <option value="coordinated">{text('Coordinated', 'Koordiniert')}</option>
                <option value="shared">{text('Shared responsibility', 'Geteilte Verantwortung')}</option>
                <option value="owned">{text('Owned decisions', 'Entscheidungsverantwortung')}</option>
              </select>
            </label>
            <label>{text('Source reference', 'Quellenangabe')}
              <input value={row.reference} maxLength={200} onChange={event => updateDutyEvidence(index, { reference: event.target.value })} />
            </label>
            <div className="profile-row-actions"><button type="button" className="text-button text-danger" onClick={() => setForm(previous => ({ ...previous, duty_evidence: previous.duty_evidence?.filter((_, position) => position !== index) }))}>{text('Remove work evidence', 'Tätigkeitsbeleg entfernen')}</button></div>
          </div>)}
          {(form.duty_evidence?.length ?? 0) < 20 && <button type="button" className="secondary-button profile-add-button" onClick={() => setForm(previous => ({
            ...previous,
            duty_evidence: [...(previous.duty_evidence ?? []), { quote: '', context: 'unspecified', responsibility: 'unspecified', reference: '' }],
          }))}>{text('+ Add work evidence', '+ Tätigkeitsbeleg hinzufügen')}</button>}
        </fieldset>
        <fieldset className="profile-section"><legend>{text('Education and certifications', 'Ausbildung und Zertifikate')}</legend>
          {form.education.map((row,index) => <div className="profile-education-row" key={index}>
            <label>{text('Qualification', 'Abschluss')}<select value={row.level} onChange={event => setForm({ ...form, education: form.education.map((item,i) => i === index ? { ...item, level: event.target.value as typeof row.level } : item) })}>{[['vocational','Vocational'],['bachelor','Bachelor’s degree'],['master','Master’s degree'],['doctorate','Doctorate']].map(([value,label]) => <option value={value} key={value}>{label}</option>)}</select></label>
            <label>{text('Field of study', 'Studienfach')}<input value={row.field} maxLength={200} onChange={event => setForm({ ...form, education: form.education.map((item,i) => i === index ? { ...item, field: event.target.value } : item) })} /></label>
            <label>{text('Details and recognition notes', 'Einzelheiten und Anerkennung')}<textarea value={row.note} maxLength={2000} onChange={event => setForm({ ...form, education: form.education.map((item,i) => i === index ? { ...item, note: event.target.value } : item) })} /></label>
            <div className="profile-row-actions"><button type="button" className="text-button text-danger" onClick={() => setForm({ ...form, education: form.education.filter((_,i) => i !== index) })}>{text('Remove qualification', 'Abschluss entfernen')}</button></div>
          </div>)}
          <button type="button" className="secondary-button profile-add-button" onClick={() => setForm({ ...form, education: [...form.education, { level: 'bachelor', field: '', note: '' }] })}>{text('+ Add qualification', '+ Abschluss hinzufügen')}</button>
          <label>{text('Certifications', 'Zertifikate')} <small>{text('Separate with commas', 'Mit Kommas trennen')}</small><input value={certificationsText} onChange={event => setCertificationsText(event.target.value)} /></label>
        </fieldset>
        <fieldset className="profile-section"><legend>Languages and proficiency</legend>
          <label>Languages <small>Separate with commas; leave a level blank if unknown</small><input value={languageText} onChange={event => setLanguageText(event.target.value)} placeholder="Spanish, English, German, French" /></label>
          <div className="profile-language-grid">{terms(languageText).map(language => <div key={language} className="profile-language-entry"><label>{language}<select aria-label={`${language} proficiency`} value={selectedLanguageLevels(terms(languageText), form.language_levels)[language] ?? ''} onChange={event => { const next = selectedLanguageLevels(terms(languageText), form.language_levels); if (event.target.value) next[language] = event.target.value; else delete next[language]; setForm({ ...form, language_levels: next }) }}>
            <option value="">Unknown</option>{['A1','A2','B1','B2','C1','C2','native'].map(level => <option key={level} value={level}>{level === 'native' ? 'Native' : level}</option>)}
          </select></label>
            <label className="unknown-filter"><input type="checkbox" aria-label={`Boost jobs asking for ${language}`} aria-describedby="language-boost-help" checked={selectedBoostedLanguages([language], form.boosted_languages).length > 0} onChange={event => {
              const others = selectedBoostedLanguages(terms(languageText), form.boosted_languages).filter(name => name.toLocaleLowerCase() !== language.toLocaleLowerCase())
              setForm({ ...form, boosted_languages: event.target.checked ? [...others, language] : others })
            }} />Boost jobs asking for it</label>
          </div>)}</div>
          <p className="muted" id="language-boost-help">A boosted language lifts every analysed job that requires or welcomes it to a score of 80 or more. Better fits still rank higher. Works best for a language few postings mention.</p>
        </fieldset>
        </section>
        <section className="profile-step" data-profile-step="details" hidden={step !== 'details'} aria-labelledby="heading-details">
          <header className="profile-step-heading">{!isEditing && <p>Step 3 of 5</p>}<h2 id="heading-details" tabIndex={-1}>Application details &amp; form defaults</h2><p>Save your contact details and practical preferences once. Leave any answer you’re unsure about blank.</p></header>
        <fieldset className="profile-section"><legend>Contact details</legend>
          <p className="muted">Saved with this profile for application preparation and form filling. Enter confirmed facts only; leave unknown answers blank. Your profile name above is a label, not your applicant name.</p>
          <div className="profile-contact-grid">{(['first_name', 'last_name', 'email', 'phone', 'city', 'country'] as const).map(key => applicationField(key))}</div>
          <details className="profile-advanced"><summary>Address, links and additional personal details</summary><p className="muted">Only add details you want to reuse in application forms.</p>
          <div className="profile-contact-grid">{(['street', 'house_number', 'postal_code', 'linkedin', 'website', 'portfolio', 'github', 'salutation', 'birth_name', 'birth_date', 'birth_place', 'nationality', 'driving_licence'] as const).map(key => applicationField(key))}</div>
          </details>
          <label>Additional information / Weitere Informationen<textarea maxLength={10000} value={form.application_details?.additional_information ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, additional_information: event.target.value } })} /></label>
        </fieldset>
        <fieldset className="profile-section"><legend>Availability, salary and work eligibility</legend>
          <p className="muted">These answers help fill application forms. Leave work authorization and sponsorship unknown unless you have confirmed your situation.</p>
          <div className="profile-contact-grid">
          <label>Available from<input aria-label="Available from" type="date" value={form.application_details?.preferences?.available_from ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, available_from: event.target.value } } })} /></label>
          <label>Weekly hours<input aria-label="Weekly hours" maxLength={300} placeholder="e.g. 40" value={form.application_details?.preferences?.weekly_hours ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, weekly_hours: event.target.value } } })} /></label>
          <label>Expected salary<input aria-label="Expected salary" maxLength={300} placeholder="e.g. 72000" value={form.application_details?.preferences?.salary_amount ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, salary_amount: event.target.value } } })} /></label>
          <label>Salary currency (e.g. EUR)<input aria-label="Salary currency (e.g. EUR)" maxLength={300} placeholder="EUR" value={form.application_details?.preferences?.salary_currency ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, salary_currency: event.target.value } } })} /></label>
          <label>Salary period (e.g. year)<input aria-label="Salary period (e.g. year)" maxLength={300} placeholder="year" value={form.application_details?.preferences?.salary_period ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, salary_period: event.target.value } } })} /></label>
          <label>Work authorization country<input aria-label="Work authorization country" maxLength={300} placeholder="e.g. Germany" value={form.application_details?.preferences?.authorization_country ?? ''}
            onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, authorization_country: event.target.value } } })} /></label>
          {([['authorized_to_work', 'Authorized to work'], ['sponsorship_required', 'Requires sponsorship'], ['willing_to_relocate', 'Willing to relocate'], ['willing_to_work_onsite', 'Willing to work on site']] as const).map(([key, label]) =>
            <label key={key}>{label}<select aria-label={label} value={form.application_details?.preferences?.[key] == null ? '' : String(form.application_details.preferences[key])}
              onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, [key]: event.target.value === '' ? null : event.target.value === 'true' } } })}>
              <option value="">Unknown</option><option value="true">Yes</option><option value="false">No</option></select></label>)}
          </div>
        </fieldset>
        <fieldset className="profile-section"><legend>{text('Application wording', 'Formulierungen für Bewerbungen')}</legend>
          {([['notice_period', text('Notice period', 'Kündigungsfrist')], ['employment_type', text('Employment type', 'Beschäftigungsart')]] as const).map(([key, label]) => <label key={key}>{label}<input aria-label={label} maxLength={300} value={form.application_details?.preferences?.[key] ?? ''} onChange={event => setForm({ ...form, application_details: { ...form.application_details, preferences: { ...form.application_details?.preferences, [key]: event.target.value } } })} /></label>)}
        </fieldset>
        </section>
        <section className="profile-step" data-profile-step="documents" hidden={step !== 'documents'} aria-labelledby="heading-documents">
          <header className="profile-step-heading">{!isEditing && <p>Step 4 of 5</p>}<h2 id="heading-documents" tabIndex={-1}>Base CV &amp; writing voice</h2><p>Edit and confirm your structured base CV directly here, add an optional photo, and shape your writing style.</p></header>
        <BaseCvStudio
          profileId={form.id}
          cv={form.cv}
          photoUrl={photoUrl}
          language={contentLanguage}
          pendingCVs={pendingCVs}
          busy={busy}
          onSwitchLanguage={switchContentLanguage}
          onSelectPending={(lang, file) => setPendingCVs(current => ({ ...current, [lang]: file }))}
          onCancelPending={lang => setPendingCVs(current => { const remaining = { ...current }; delete remaining[lang]; return remaining })}
          onCvReplaced={nextCv => setStoredForm(current => ({ ...current, cv: nextCv }))}
          onStructuredSaved={lang => setStoredForm(current => {
            if (!current.cv) return current
            const existing = current.cv.languages?.[lang]
            return {
              ...current,
              cv: {
                ...current.cv,
                languages: {
                  ...current.cv.languages,
                  [lang]: { filename: existing?.filename ?? `cv-${lang}.tex`, structured: true },
                },
              },
            }
          })}
          onRemoveAll={() => void removeCV()}
        />
        <fieldset className="profile-section" id="profile-photo"><legend>{text('CV photo (optional)', 'Bewerbungsfoto (optional)')}</legend>
          <p>{text('Use a saved photo in CV previews and PDF exports in either language. Radius uses the photo locally.', 'Nutze ein gespeichertes Foto für Lebenslauf-Vorschauen und PDF-Exporte in beiden Sprachen. Radius verwendet das Foto lokal.')}</p>
          <label>{text('Profile photo', 'Profilfoto')}<input type="file" accept="image/png,.png" disabled={busy} onChange={event => {
            const file = event.target.files?.[0]
            event.target.value = ''
            if (!file) return
            setBusy(true); setError(''); setNotice('')
            void readCVPhoto(file).then(preview => { setPendingPhoto({ file, preview }); setRemovePhoto(false) })
              .catch(reason => setError(reason.message)).finally(() => setBusy(false))
          }} /></label>
          <small>{text('PNG up to 2 MiB and 4096 pixels per side. Changes take effect when you save the profile.', 'PNG bis 2 MiB und 4096 Pixel pro Seite. Änderungen werden mit dem Profil gespeichert.')}</small>
          {(pendingPhoto || (form.photo && !removePhoto)) && <div className="profile-pending-cv">
            <img src={pendingPhoto?.preview ?? `${API}/api/v1/profiles/${form.id}/photo?v=${encodeURIComponent(form.photo!.updated_at)}`} alt={text('Profile photo preview', 'Profilfoto-Vorschau')} width={96} style={{ maxHeight: 128, objectFit: 'contain' }} />
            <p>{pendingPhoto ? `${pendingPhoto.file.name} · ${text('ready to save', 'bereit zum Speichern')}` : form.photo!.filename}</p>
            <button type="button" className="text-button text-danger" disabled={busy} onClick={() => { setPendingPhoto(null); setRemovePhoto(Boolean(form.photo)) }}>{text('Remove photo', 'Foto entfernen')}</button>
            {pendingPhoto && <button type="button" className="text-button" disabled={busy} onClick={() => setPendingPhoto(null)}>{text('Cancel upload', 'Upload abbrechen')}</button>}
          </div>}
          {removePhoto && form.photo && <p>{text('Photo will be removed when you save.', 'Das Foto wird beim Speichern entfernt.')} <button type="button" className="text-button" disabled={busy} onClick={() => setRemovePhoto(false)}>{text('Undo', 'Rückgängig')}</button></p>}
        </fieldset>
        <fieldset className="profile-section" id="profile-attachments">
          <legend>{text('Additional documents — Arbeitszeugnisse, certificates & more', 'Weitere Unterlagen — Arbeitszeugnisse, Zeugnisse & Zertifikate')}</legend>
          <p>{text(
            'Attach PDFs such as German work references (Arbeitszeugnisse), degree/ZAB evaluations, certificates or portfolios. Included PDFs are offered automatically in application forms and email applications.',
            'Füge PDFs wie Arbeitszeugnisse, Abschlusszeugnisse, ZAB-Bewertungen, Zertifikate oder Arbeitsproben hinzu. Aktivierte Dokumente werden automatisch bei Online-Formularen und E-Mail-Bewerbungen angeboten.'
          )}</p>
          {!form.id ? (
            <p className="muted">{text('Save this profile once before uploading additional PDF documents.', 'Speichere das Profil einmal, bevor du weitere PDF-Unterlagen hochlädst.')}</p>
          ) : <>
            <div className="profile-area-grid">
              <label>{text('Category', 'Kategorie')}
                <select value={attachmentCategory} disabled={busy || attachmentBusy} onChange={event => setAttachmentCategory(event.target.value as AttachmentCategory)}>
                  <option value="work_reference">{text('Work reference (Arbeitszeugnis)', 'Arbeitszeugnis')}</option>
                  <option value="certificate">{text('Certificate / degree', 'Zertifikat / Abschlusszeugnis')}</option>
                  <option value="portfolio">{text('Portfolio / work sample', 'Arbeitsprobe / Portfolio')}</option>
                  <option value="other">{text('Other document (Weitere Unterlagen)', 'Weitere Unterlagen')}</option>
                </select>
              </label>
              <label>{text('Document label (optional)', 'Bezeichnung (optional)')}
                <input maxLength={120} value={attachmentLabel} disabled={busy || attachmentBusy}
                  placeholder={text('e.g. Arbeitszeugnis Acme GmbH, CSWA Certificate', 'z. B. Arbeitszeugnis Muster GmbH, ZAB-Bewertung')}
                  onChange={event => setAttachmentLabel(event.target.value)} />
              </label>
              <label>{text('Upload PDF', 'PDF hochladen')}
                <input type="file" accept="application/pdf,.pdf" disabled={busy || attachmentBusy} onChange={event => {
                  const file = event.target.files?.[0]
                  event.target.value = ''
                  if (file) void uploadAttachment(file)
                }} />
              </label>
            </div>
            <small>{text('PDF up to 10 MiB each (max 15 files / 25 MiB total per profile). Uploaded immediately.', 'PDF bis 10 MiB je Datei (max. 15 Dateien / 25 MiB gesamt). Wird direkt gespeichert.')}</small>
            {(storedForm.attachments ?? []).length > 0 && (
              <div style={{ marginTop: 12 }}>
                {(storedForm.attachments ?? []).map(att => {
                  const categoryName = att.category === 'work_reference' ? text('Arbeitszeugnis', 'Arbeitszeugnis')
                    : att.category === 'certificate' ? text('Certificate / degree', 'Zertifikat / Zeugnis')
                    : att.category === 'portfolio' ? text('Portfolio', 'Arbeitsprobe')
                    : text('Weitere Unterlagen', 'Weitere Unterlagen')
                  const sizeLabel = att.size_bytes >= 1024 * 1024
                    ? `${(att.size_bytes / (1024 * 1024)).toFixed(1)} MB`
                    : `${Math.max(1, Math.round(att.size_bytes / 1024))} KB`
                  return <div key={att.id} className="profile-pending-cv">
                    <p><strong>{att.label}</strong> · {categoryName} · {att.filename} ({sizeLabel})</p>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
                      <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12, margin: 0 }}>
                        <input type="checkbox" checked={att.include_by_default} disabled={busy || attachmentBusy}
                          onChange={event => void updateAttachment(att, { include_by_default: event.target.checked })} />
                        {text('Include in applications', 'Bei Bewerbungen beifügen')}
                      </label>
                      <a className="settings-inline-link" href={`${API}/api/v1/profiles/${form.id}/attachments/${att.id}`} target="_blank" rel="noopener noreferrer">
                        {text('Open PDF ↗', 'Öffnen ↗')}
                      </a>
                      <button type="button" className="text-button text-danger" disabled={busy || attachmentBusy} onClick={() => void removeAttachment(att)}>
                        {text('Remove', 'Entfernen')}
                      </button>
                    </div>
                  </div>
                })}
              </div>
            )}
          </>}
        </fieldset>
        <fieldset className="profile-section" id="profile-personalization"><legend>{text('About me for applications', 'Über mich für Bewerbungen')}</legend>
          <p className="muted">{text('Save verified examples and preferences for application preparation.', 'Speichere geprüfte Beispiele und Wünsche für die Bewerbungsvorbereitung.')}</p>
          {([
            ['personal_story', text('Personal story, values & interests', 'Persönliche Geschichte, Werte & Interessen'), 5000, text('Introduce who you are as a person: your background (e.g. moving from Mexico to Germany), what you stand for, what kind of teamwork energizes you, and genuine interests outside work (e.g. animals, community, hobbies). Used to make cover letters warm and human — never placed into your CV.', 'Stell dich kurz als Mensch vor: dein Hintergrund (z. B. Umzug nach Deutschland), wofür du stehst, welche Art von Zusammenarbeit dir Energie gibt und echte Interessen außerhalb der Arbeit (z. B. Tiere, Ehrenamt, Hobbys). Macht Anschreiben persönlicher — bleibt außerhalb des Lebenslaufs.')],
            ['career_evidence', text('Career evidence bank', 'Berufliche Beispiele und Belege'), 12000, text('For each role or project: the problem, your own actions, tools or methods used, and the verified outcome. Add scope, dates, links and measured results only when known. Distinguish academic projects from paid work; concrete examples help more than job titles or skill lists.', 'Je Position oder Projekt: Problem, dein eigener Beitrag, verwendete Werkzeuge oder Methoden und belegtes Ergebnis. Umfang, Daten, Links und Messwerte nur nennen, wenn bekannt. Trenne Studienprojekte von bezahlter Arbeit; konkrete Beispiele helfen mehr als Titel oder Kompetenzlisten.')],
            ['writing_samples', text('Writing samples', 'Eigene Textbeispiele'), 12000, text('Saved samples from earlier preparations. Add new samples under Voice notes and style examples.', 'Gespeicherte Beispiele aus früheren Vorbereitungen. Neue Beispiele kannst du unter Stilhinweise und Schreibbeispiele hinzufügen.')],
            ['cover_letter_example', text('Example cover letter (English)', 'Beispielanschreiben (Deutsch)'), 16000, text('Saved English example from earlier preparations. Add new examples under Voice notes and style examples.', 'Gespeichertes deutsches Beispiel aus früheren Vorbereitungen. Neue Beispiele kannst du unter Stilhinweise und Schreibbeispiele hinzufügen.')],
            ['wording_to_avoid', text('Wording to avoid', 'Zu vermeidende Formulierungen'), 3000, text('Words or phrases that don’t sound like you.', 'Wörter oder Formulierungen, die nicht nach dir klingen.')],
            ['career_goals', text('Career goals', 'Berufliche Ziele'), 5000, text('What you want to do next, skills you want to develop, and roles you would consider.', 'Deine nächsten beruflichen Ziele, gewünschte Fähigkeiten und mögliche Positionen.')],
            ['work_preferences', text('Working preferences and dealbreakers', 'Arbeitswünsche und Ausschlusskriterien'), 5000, text('What energizes or drains you, team environment, management style, travel limits and practical needs. These guide fit and transferable career paths; private dealbreakers stay out of application prose.', 'Was dir Energie gibt oder nimmt, Teamumfeld, Führungsstil, Reisegrenzen und praktische Bedürfnisse. Das hilft bei Passung und möglichen Berufswegen; private Ausschlusskriterien bleiben außerhalb der Bewerbungstexte.')],
          ] as const).map(([key, label, limit, hint]) => <details className="profile-writing-detail" key={key} open={key === 'personal_story' || key === 'career_evidence' || key === 'career_goals'}><summary>{label}</summary><label>
            <textarea aria-label={label} rows={key === 'cover_letter_example' ? 10 : key === 'career_evidence' || key === 'writing_samples' ? 5 : 3} maxLength={limit}
              value={form.application_personalization?.[key] ?? ''} placeholder={hint}
              onChange={event => setForm({ ...form, application_personalization: { ...form.application_personalization, [key]: event.target.value } })} />
            <small>{hint}</small></label></details>)}
          <details className="profile-writing-detail">
            <summary>{text('Voice notes and style examples', 'Stilhinweise und Schreibbeispiele')}</summary>
            <label>{text('Voice notes', 'Stilhinweise')}
              <textarea rows={3} maxLength={1500} value={voice?.voice_notes ?? ''}
                onChange={event => updateVoice({ voice_notes: event.target.value })} />
            </label>
            <small>{text('Used for writing style. Keep verified facts in the career evidence bank.', 'Diese Angaben prägen den Schreibstil. Hinterlege geprüfte Fakten bei den beruflichen Belegen.')}</small>
            {exemplars.map((sample, index) => <fieldset className="profile-writing-detail" key={index}>
              <legend>{sample.language === 'en' ? 'English' : 'Deutsch'}</legend>
              <label>{text('Example type', 'Art des Beispiels')}
                <select value={sample.kind} onChange={event => updateExemplar(index, { kind: event.target.value as StyleExemplar['kind'] })}>
                  <option value="cover_letter">{text('Cover letter', 'Anschreiben')}</option>
                  <option value="cv_summary">{text('CV summary', 'Kurzprofil im Lebenslauf')}</option>
                </select>
              </label>
              <label>{text('Example text', 'Beispieltext')}
                <textarea rows={5} maxLength={16000} value={sample.text} onChange={event => updateExemplar(index, { text: event.target.value })} />
              </label>
              <button type="button" className="text-button text-danger" onClick={() => updateVoice({ style_exemplars: exemplars.filter((_, position) => position !== index) })}>
                {text('Remove example', 'Beispiel entfernen')}
              </button>
            </fieldset>)}
            <div className="preparation-actions">
              {(['en', 'de'] as const).map(language => <button key={language} type="button" className="secondary-button"
                disabled={exemplars.filter(sample => sample.language === language).length >= 3}
                onClick={() => updateVoice({ style_exemplars: [...exemplars, { language, kind: 'cover_letter', text: '' }] })}>
                {language === 'en' ? text('Add English example', 'Englisches Beispiel hinzufügen')
                  : text('Add German example', 'Deutsches Beispiel hinzufügen')}
              </button>)}
            </div>
          </details>
        </fieldset>
        <LetterTopics topics={form.letter_topics ?? []} onChange={letter_topics => setForm(previous => ({ ...previous, letter_topics }))} />
        <fieldset className="profile-section"><legend>{text('Application writing preferences', 'Schreibstil für Bewerbungen')}</legend>
          <label htmlFor="profile-custom-instructions">{text('Custom application instructions', 'Eigene Bewerbungsanweisungen')}</label>
          <textarea id="profile-custom-instructions" aria-describedby="profile-instructions-help" rows={5} maxLength={5000} value={form.custom_instructions} onChange={event => setForm({ ...form, custom_instructions: event.target.value })}
            placeholder="For example: Write in German. Keep my cover letter under 250 words, use a warm, direct voice, and focus on research coordination." />
          <small id="profile-instructions-help">{text('Saved for every application using this profile. Add your preferred voice, language or points to emphasize. Documents match the job posting by default. You can override these preferences for an individual application.', 'Gilt für jede Bewerbung mit diesem Profil. Beschreibe deinen bevorzugten Stil und Schwerpunkte. Die Dokumentensprache richtet sich nach der Bewerbung; einzelne Bewerbungen können eigene Vorgaben erhalten.')}</small>
        </fieldset>
        </section>
        <section className="profile-step" data-profile-step="review" hidden={step !== 'review'} aria-labelledby="heading-review">
          <header className="profile-step-heading"><p>Step 5 of 5</p><h2 id="heading-review" tabIndex={-1}>Review your profile</h2><p>Everything here can be edited later. Missing optional details won’t stop you from saving.</p></header>
          <div className="profile-review-intro"><span className="saved-profile-avatar" aria-hidden="true">{form.name.slice(0, 1).toUpperCase() || '?'}</span><div><h3>{form.name || 'Your new profile'}</h3><p>{form.summary || 'Your job search and application details, together.'}</p></div></div>
          <dl className="profile-review-list">{setup.map(section => <div key={section.id}><dt>{section.title}<small>{section.ready ? 'Details added' : 'Optional · add later'}</small></dt><dd>{section.id === 'goals' ? [rolesText || 'No roles added in this language', form.search_area ? `${form.search_area.city || form.search_area.label}, ${form.search_area.radius_km} km` : 'Use your active area on Discover'].join(' · ') : section.id === 'experience' ? [skillsText || 'No skills added in this language', languageText].filter(Boolean).join(' · ') : section.id === 'details' ? [[form.application_details?.first_name, form.application_details?.last_name].filter(Boolean).join(' '), form.application_details?.email].filter(Boolean).join(' · ') || section.hint : (['en', 'de'] as const).map(language => pendingCVs[language]?.name || form.cv?.languages?.[language]?.filename).filter(Boolean).join(' · ') || section.hint}</dd><button type="button" className="secondary-button" aria-label={`Edit ${section.title}`} onClick={() => navigateStep(section.id)}>Edit</button></div>)}</dl>
          <p className="muted">Your search area is used on Discover. Your CV, examples and preferences help prepare applications; review each application before using it.</p>
        </section>
          </div>
        </fieldset>
        <footer className="profile-flow-footer"><span className="profile-save-state">{busy ? 'Working…' : dirty ? 'Unsaved changes' : form.id ? 'All changes saved' : 'Not saved yet'}</span><div>
          {!isEditing && step !== 'goals' && <button type="button" className="secondary-button" disabled={busy} onClick={() => navigateStep(stepOrder[stepOrder.indexOf(step) - 1])}>Back</button>}
          <button className={isEditing || step === 'review' ? 'primary-button' : 'secondary-button'} disabled={busy} type="submit">{busy ? 'Saving…' : returnTo ? 'Save & continue' : !form.id && step !== 'review' ? 'Save progress' : 'Save profile'}</button>
          {!isEditing && step !== 'review' && <button className="primary-button" disabled={busy} type="button" onClick={() => { if (validate(step)) navigateStep(stepOrder[stepOrder.indexOf(step) + 1]) }}>Continue</button>}
        </div></footer>
      </form>
      {form.id && <details className="detail-panel profile-delete-section"><summary>Manage profile</summary><p>Delete this profile and its saved application context.</p><button type="button" className="profile-delete-button" disabled={busy} onClick={() => void removeProfile()}>Delete profile</button></details>}
      </div></div>}
  </main></div>
}
