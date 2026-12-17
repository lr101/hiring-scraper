import { useEffect, useRef, useState } from 'react'
import SiteHeader from './SiteHeader'
import ChatGPTConnection from './ChatGPTConnection'
import { ApplyPrepSkeleton, SkeletonBlock, SkeletonLine } from './Skeleton'
import { selectCVLanguage } from './cv-language.js'
import { DocumentEditor } from './documents/DocumentEditor'
import type { CvDocument, Finding } from './documents/types'
import { findUnitById, updateUnitText } from './documents/editing'
import {
  ApplicationHttpError, applicationPostingURL, applicationRequest, applicationStartLink, isActive, jsonRequest, pollDocumentPdf,
  preparationStages, taskErrorMessage,
} from './applicationDocuments'
import type { DocumentKind, Documents, Language, Mode, Revision, Structure, Task, Version } from './applicationDocuments'
import { useApplicationDraft } from './useApplicationDraft'
import ApplySessionPanel from './ApplySessionPanel'
import type { Profile } from './profile'
import { parseAutoApplyOrigin } from './autoApply/workspaceModel'
import { goBackOrNavigate } from './router'
import './application-preparation.css'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const KINDS = ['cv', 'letter'] as const
const LABELS = { cv: 'CV', letter: 'Cover letter', review: 'Review' }
type Job = { id: number; title: string; company_name: string; url?: string; description?: string | null; expired?: boolean; is_active?: boolean }

function message(reason: unknown) {
  return reason instanceof Error ? reason.message : 'Radius could not complete this request. Try again.'
}

export default function ApplicationPreparationPage({ jobId }: { jobId: number }) {
  const [data, setData] = useState<{ job: Job; profiles: Profile[] }>()
  const [profileId, setProfileId] = useState(new URLSearchParams(location.search).get('profile_id') ?? '')
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    void Promise.all([
      applicationRequest<Job>(`${API}/api/v1/jobs/${jobId}`, { signal }),
      applicationRequest<{ items: Profile[] }>(`${API}/api/v1/profiles`, { signal }),
    ]).then(([job, profiles]) => {
      if (signal.aborted) return
      setData({ job, profiles: profiles.items })
      if (!new URLSearchParams(location.search).has('profile_id') && profiles.items.length === 1) {
        setProfileId(String(profiles.items[0].id))
      }
    }).catch(reason => { if (!signal.aborted) setError(message(reason)) })
    return () => controller.abort()
  }, [jobId])

  const profile = data?.profiles.find(item => String(item.id) === profileId)
  const returnTo = applicationStartLink(jobId, profile?.id)
  const editHref = profile ? `/profile/${profile.id}/edit?return_to=${encodeURIComponent(returnTo)}#profile-cv` : '/profile/new'

  const postingUrl = data?.job ? applicationPostingURL(data.job.url) : ''
  const autoApplyOrigin = parseAutoApplyOrigin(window.location.search)
  const startProfileId = data && profile && !autoApplyOrigin.fromAutoApply ? profile.id : undefined
  useEffect(() => {
    // Starting an application yourself moves the job to In progress, which takes it out of the auto-apply queue.
    if (startProfileId === undefined) return
    void fetch(`${API}/api/v1/profiles/${startProfileId}/applications/${jobId}/start`, { method: 'POST' }).catch(() => undefined)
  }, [jobId, startProfileId])
  const backToAutoApplyDirect = autoApplyOrigin.fromAutoApply && !autoApplyOrigin.viaJob
  const backToJobHref = (() => {
    const p = new URLSearchParams(window.location.search)
    p.delete('via')
    if (profileId) p.set('profile_id', profileId)
    return `/jobs/${jobId}${p.size ? `?${p}` : ''}`
  })()
  const backHref = backToAutoApplyDirect ? autoApplyOrigin.returnHref : backToJobHref
  const backLabel = backToAutoApplyDirect ? 'Back to Auto-apply' : 'Back to job'

  return <div className="app-shell application-workspace">
    <SiteHeader active={autoApplyOrigin.fromAutoApply ? 'auto-apply' : 'applications'} />
    <main id="main-content" className="content application-finish-page">
      <div className="detail-top-bar">
        <a
          className="back-link"
          href={backHref}
          onClick={event => {
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
            event.preventDefault()
            goBackOrNavigate(backHref)
          }}
        >
          ← {backLabel}
        </a>
        {postingUrl && <a className="settings-inline-link" href={postingUrl} target="_blank" rel="noopener noreferrer">Original post ↗</a>}
      </div>
      {error ? <p className="error-banner" role="alert">{error}</p> : !data ? <ApplyPrepSkeleton /> : <>
        <header className="application-finish-heading"><h1>{data.job.title}</h1><p>{data.job.company_name}</p></header>
        {!profile ? <section className="application-finish-card"><h2>{data.profiles.length ? 'Choose your profile' : 'Add a profile to get started'}</h2>
          {data.profiles.length ? <label>Application profile<select value={profileId} onChange={event => {
            const next = event.target.value
            setProfileId(next)
            const nextUrl = new URL(window.location.href)
            if (next) nextUrl.searchParams.set('profile_id', next)
            else nextUrl.searchParams.delete('profile_id')
            history.replaceState(history.state, '', `${nextUrl.pathname}${nextUrl.search}${nextUrl.hash}`)
          }}><option value="">Choose a profile</option>{data.profiles.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
            : <a className="primary-button" href={`/profile/new?return_to=${encodeURIComponent(returnTo)}`}>Create profile</a>}
        </section> : !profile.cv ? <section className="application-finish-card"><h2>Attach a base CV</h2>
          <p>Add your CV to {profile.name} to prepare an application.</p>
          <a className="primary-button" href={editHref}>Attach CV to profile</a>
        </section> : <Preparation key={`${data.job.id}:${profile.id}`} job={data.job} profile={profile} editHref={editHref} />}
      </>}
    </main>
  </div>
}

function Preparation({ job, profile, editHref }: { job: Job; profile: Profile; editHref: string }) {
  const root = `${API}/api/v1/profiles/${profile.id}`
  const documentsUrl = `${root}/application-documents`
  const query = `?job_id=${job.id}`
  const cv = useApplicationDraft(`${documentsUrl}/cv${query}`)
  const letter = useApplicationDraft(`${documentsUrl}/letter${query}`)
  const [language, setLanguage] = useState<Language>(() => selectCVLanguage('auto', `${job.title}\n${job.description ?? ''}`) === 'de' ? 'de' : 'en')
  const [mode, setMode] = useState<Mode>('full')
  const [base, setBase] = useState<Structure>()
  const [baseBody, setBaseBody] = useState<CvDocument | null>(null)
  const [baseError, setBaseError] = useState('')
  const [baseConflict, setBaseConflict] = useState(false)
  const [baseOpen, setBaseOpen] = useState(false)
  const [baseSaving, setBaseSaving] = useState(false)
  const [baseReload, setBaseReload] = useState(0)
  const [task, setTask] = useState<Task | null>(null)
  const [taskLoaded, setTaskLoaded] = useState(false)
  const [documentsLoaded, setDocumentsLoaded] = useState(false)
  const [pollError, setPollError] = useState('')
  const [actionError, setActionError] = useState('')
  const [busy, setBusy] = useState(false)
  const taskMutation = useRef(false)
  const pollEpoch = useRef(0)
  const taskSettingsLoaded = useRef(false)
  const [refresh, setRefresh] = useState(0)
  const motivationUrl = `${documentsUrl}/motivation${query}`
  const [motivation, setMotivation] = useState('')
  const [savedMotivation, setSavedMotivation] = useState<string>()
  const [motivationError, setMotivationError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    applicationRequest<{ text: string }>(motivationUrl, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]) })
      .then(result => { setMotivation(result.text); setSavedMotivation(result.text) })
      .catch(reason => { if (!controller.signal.aborted) setMotivationError(message(reason)) })
    return () => controller.abort()
  }, [motivationUrl])

  const [suggestions, setSuggestions] = useState<{ text: string }[]>()
  const [suggesting, setSuggesting] = useState(false)
  const motivationField = useRef<HTMLTextAreaElement>(null)
  async function suggestMotivation() {
    if (suggesting) return
    setSuggesting(true)
    setMotivationError('')
    try {
      const result = await applicationRequest<{ suggestions: { text: string }[] }>(`${documentsUrl}/motivation/suggestions`,
        jsonRequest('POST', { job_id: job.id, language }, AbortSignal.timeout(240000)))
      setSuggestions(result.suggestions)
    } catch (reason) { setMotivationError(message(reason)) }
    finally { setSuggesting(false) }
  }
  function applySuggestion(text: string) {
    setMotivation(text)
    setSuggestions(undefined)
    motivationField.current?.focus()
  }

  async function saveMotivation(): Promise<boolean> {
    if (savedMotivation === undefined || motivation === savedMotivation) return true
    setMotivationError('')
    try {
      const result = await applicationRequest<{ text: string }>(motivationUrl, jsonRequest('PUT', { text: motivation }, AbortSignal.timeout(15000)))
      setSavedMotivation(result.text)
      setRefresh(current => current + 1)
      return true
    } catch (reason) {
      setMotivationError(message(reason))
      return false
    }
  }
  const [selectedKind, setSelectedKind] = useState<DocumentKind>()
  const [versionsOpen, setVersionsOpen] = useState(false)
  const [dismissedOutput, setDismissedOutput] = useState<string[]>([])
  const [connected, setConnected] = useState(false)
  const closed = job.expired || job.is_active === false
  const postingUrl = applicationPostingURL(job.url)
  const baseDirty = baseBody !== (base?.document ?? null)
  const active = isActive(task)
  const selected = selectedKind ?? (cv.body ? 'cv' : 'letter')
  const currentDraft = selected === 'cv' ? cv : letter
  const structureUrl = `${root}/cv/structure?language=${language}`
  const photoUrl = profile.photo ? `${root}/photo?v=${encodeURIComponent(profile.photo.updated_at)}` : undefined

  useEffect(() => {
    const controller = new AbortController()
    setBaseConflict(false)
    setBase(undefined)
    setBaseBody(null)
    setBaseError('')
    void applicationRequest<Structure>(structureUrl, { signal: controller.signal }).then(data => {
      if (controller.signal.aborted) return
      setBase(data)
      setBaseBody(data.document)
      setBaseOpen(data.source !== 'stored')
    }).catch(reason => { if (!controller.signal.aborted) setBaseError(message(reason)) })
    return () => controller.abort()
  }, [structureUrl, baseReload])

  const receiveCV = cv.receive
  const receiveLetter = letter.receive
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      const epoch = pollEpoch.current
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)])
      const [status, latest] = await Promise.allSettled([
        applicationRequest<{ task: Task | null }>(`${documentsUrl}/task${query}`, { signal }),
        applicationRequest<Documents>(documentsUrl + query, { signal }),
      ])
      if (controller.signal.aborted) return
      if (latest.status === 'fulfilled') {
        receiveCV(latest.value.cv)
        receiveLetter(latest.value.letter)
        setDocumentsLoaded(true)
      }
      if (status.status === 'fulfilled' && epoch === pollEpoch.current && !taskMutation.current) {
        const next = status.value.task
        if (!taskSettingsLoaded.current && next?.preparation) {
          setLanguage(next.preparation.language)
          setMode(next.preparation.mode)
        }
        taskSettingsLoaded.current = true
        setTask(next)
        setTaskLoaded(true)
      }
      const failure = [status, latest].find(item => item.status === 'rejected')
      setPollError(failure ? 'Could not refresh preparation. Radius will try again.' : '')
      timer = setTimeout(() => void poll(), status.status === 'fulfilled' && !isActive(status.value.task) ? 5000 : 1500)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [documentsUrl, query, receiveCV, receiveLetter, refresh])

  const unsaved = baseDirty || cv.dirty || letter.dirty
  useEffect(() => {
    if (!unsaved) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [unsaved])

  async function taskAction(url: string, payload: unknown) {
    if (taskMutation.current) return
    taskMutation.current = true
    pollEpoch.current++
    setBusy(true)
    setActionError('')
    try {
      const result = await applicationRequest<{ task: Task }>(url, jsonRequest('POST', payload, AbortSignal.timeout(20000)))
      setTask(result.task)
      setTaskLoaded(true)
    } catch (reason) { setActionError(message(reason)) }
    finally {
      taskMutation.current = false
      setBusy(false)
      setRefresh(current => current + 1)
    }
  }

  async function saveBase() {
    if (!baseBody || !base?.revision || baseSaving) return
    setBaseSaving(true)
    setBaseError('')
    try {
      const saved = await applicationRequest<Structure>(structureUrl, jsonRequest('PUT', { document: baseBody, expected_revision: base.revision }, AbortSignal.timeout(20000)))
      setBase(saved)
      setBaseBody(saved.document)
      setBaseOpen(false)
      setRefresh(current => current + 1)
    } catch (reason) {
      setBaseConflict(reason instanceof ApplicationHttpError && reason.status === 409)
      setBaseError(message(reason))
    }
    finally { setBaseSaving(false) }
  }

  const canPrepare = !closed && !active && !busy && connected && taskLoaded
    && base?.source === 'stored' && !baseDirty && !baseSaving
  async function prepare() {
    if (!canPrepare || !await saveMotivation()) return
    void taskAction(`${documentsUrl}/prepare`, { job_id: job.id, language, mode })
  }

  const canRevise = connected && taskLoaded && !closed && !active && !busy
  function revise(kind: DocumentKind, unitId: string, instruction: string, version: Version) {
    void taskAction(`${documentsUrl}/${kind}/revise${query}`, {
      unit_id: unitId, instruction, expected_version: version.version, expected_revision: version.revision,
    })
  }

  const retryRevision = task?.kind === 'revise' ? task.revision : undefined
  const revisionDraft = retryRevision?.document === 'cv' ? cv : letter
  const retryVersion = revisionDraft.draft?.saved
  const retryUnit = retryRevision && revisionDraft.body && findUnitById(revisionDraft.body, retryRevision.unit_id)
  const canRetryRevision = canRevise && retryVersion !== undefined && retryUnit
    && !revisionDraft.dirty && !revisionDraft.saving && !revisionDraft.conflict
  const retryPrepare = task?.kind === 'prepare' && (task.state === 'failed' || task.state === 'partial' || task.state === 'cancelled')
  const retryMatchesControls = !task?.preparation || (task.preparation.language === language && task.preparation.mode === mode)

  const hasDocuments = Boolean(cv.body || letter.body)
  const baseNeedsAttention = Boolean(baseError) || (base !== undefined && (!baseBody || base.source !== 'stored'))
  const showPreparationOpen = !hasDocuments || active || Boolean(actionError) || baseNeedsAttention || task?.state === 'failed' || task?.state === 'partial'

  const preparationBody = <>
    <div className="preparation-settings">
      <label>Document language<select value={language} disabled={baseSaving || active || busy || !taskLoaded} onChange={event => {
        if (baseDirty && !window.confirm('Discard unsaved edits to this base CV?')) return
        setBaseConflict(false)
        setBase(undefined)
        setBaseBody(null)
        setLanguage(event.target.value as Language)
      }}><option value="en">English</option><option value="de">Deutsch</option></select></label>
      <label>Preparation mode<select value={mode} disabled={active || busy || !taskLoaded} onChange={event => setMode(event.target.value as Mode)}>
        <option value="full">Full (with review)</option><option value="fast">Fast (CV and cover letter)</option>
      </select></label>
    </div>
    <label className="preparation-motivation">Why this job?
      <textarea ref={motivationField} rows={3} maxLength={600} value={motivation} disabled={savedMotivation === undefined}
        placeholder="e.g. a personal link to their product or customers, something you learned about them, or why this step makes sense for you now."
        onChange={event => setMotivation(event.target.value)} onBlur={() => void saveMotivation()} />
      <small>Optional. One or two sentences in your own words about what draws you to this employer or role. The cover letter builds on it.</small>
    </label>
    <div className="preparation-motivation-suggest">
      <button type="button" disabled={suggesting || !connected || closed || savedMotivation === undefined} onClick={() => void suggestMotivation()}>
        {suggesting ? 'Looking for links between your profile and this job…' : 'Suggest reasons from my profile'}
      </button>
      {suggestions && (suggestions.length ? <ul aria-label="Suggested reasons">
        {suggestions.map(item => <li key={item.text}><p>{item.text}</p>
          <button type="button" className="text-button" onClick={() => applySuggestion(item.text)}>Use and edit</button></li>)}
      </ul> : <p>No honest link found in your profile. Add your own reason, or fill in your personal story and career goals.</p>)}
    </div>
    {motivationError && <p className="preparation-error" role="alert">{motivationError}</p>}
    {baseError && <p className="preparation-error" role="alert">{baseError}</p>}
    {!base ? <div className="skeleton-stack" aria-busy="true">
      {baseError ? <button type="button" onClick={() => setBaseReload(current => current + 1)}>Retry loading base CV</button> : <>
        <span className="visually-hidden">Loading base CV…</span>
        <SkeletonBlock height={40} radius={8} />
      </>}
    </div>
      : !baseBody ? <div><ul>{base.errors.map(error => <li key={error}>{error}</li>)}</ul><a href={editHref}>Manage base CVs in your profile</a></div>
      : <details className="base-cv-review" open={baseOpen} onToggle={event => setBaseOpen(event.currentTarget.open)}>
        <summary>{base.source === 'imported' ? 'Review imported base CV' : 'Review or edit base CV'}</summary>
        <p>Radius uses this CV as the source for future applications in this language. You can also edit and confirm your base CV anytime in <a href="/profile#profile-cv">Profile → Base CV Studio</a>.</p>
        <DocumentEditor value={baseBody} onChange={setBaseBody} photoUrl={photoUrl} readOnly={baseSaving} saving={baseSaving} />
        <button type="button" disabled={baseSaving || baseConflict || (!baseDirty && base.source === 'stored')} onClick={() => void saveBase()}>
          {baseSaving ? 'Saving base CV…' : base.source === 'imported' ? 'Confirm and save base CV' : 'Save base CV changes'}
        </button>
        {baseConflict && <button type="button" onClick={() => setBaseReload(current => current + 1)}>
          Discard local edits and reload base CV
        </button>}
      </details>}
    <div className="preparation-actions">
      <button type="button" className="primary-button" disabled={!canPrepare} onClick={prepare}>
        {busy && !active ? 'Starting…' : retryPrepare && retryMatchesControls ? (task?.failed_stage === 'review' ? 'Retry review' : 'Retry preparation') : hasDocuments ? 'Regenerate documents' : 'Prepare documents'}
      </button>
      {retryPrepare && !retryMatchesControls && <button type="button" disabled={!task?.preparation || baseDirty || baseSaving}
        onClick={() => { if (task?.preparation) { setLanguage(task.preparation.language); setMode(task.preparation.mode) } }}>
        Restore previous preparation settings
      </button>}
    </div>
    {task && (active || task.state === 'failed' || task.state === 'partial' || task.state === 'cancelled') && <PreparationStatus task={task}>
      {task.state === 'running' && <button type="button" disabled={busy} onClick={() => void taskAction(
        `${documentsUrl}/task/cancel${query}&task_id=${encodeURIComponent(task.id)}`, {},
      )}>Cancel {task.kind === 'revise' ? 'revision' : 'preparation'}</button>}
      {retryRevision && (task.state === 'failed' || task.state === 'cancelled') && <button type="button" disabled={!canRetryRevision}
        onClick={() => { if (retryVersion !== undefined) revise(retryRevision.document, retryRevision.unit_id, retryRevision.instruction, retryVersion) }}>
        Retry revision
      </button>}
    </PreparationStatus>}
    {actionError && <p className="preparation-error" role="alert">{actionError}</p>}
  </>

  return <div className="application-preparation-v2">
    {closed && <p className="preparation-warning">This posting is closed or expired. Check the original posting before applying.</p>}
    {pollError && <p className="preparation-warning" role="status">{pollError}</p>}
    {!documentsLoaded && !hasDocuments && !active && !actionError ? <section className="application-finish-card preparation-summary-card skeleton-card" aria-busy="true">
      <span className="visually-hidden">Checking prepared documents…</span>
      <div className="skeleton-row skeleton-row-between">
        <div className="skeleton-row">
          <SkeletonBlock width={160} height={18} radius={6} />
          <SkeletonBlock width={110} height={22} radius={999} />
        </div>
        <SkeletonBlock width={130} height={16} radius={6} />
      </div>
    </section> : hasDocuments && !showPreparationOpen ? <section className="application-finish-card preparation-summary-card" aria-labelledby="prepare-documents-heading">
      <details className="preparation-options-disclosure">
        <summary>
          <div className="preparation-summary-meta">
            <h2 id="prepare-documents-heading">Documents prepared</h2>
            <span className="preparation-summary-pill">{language === 'de' ? 'Deutsch' : 'English'} · {mode === 'fast' ? 'Fast' : 'Full review'}</span>
            <ChatGPTConnection onChange={setConnected} preparing={active || busy} compact />
          </div>
          <span className="preparation-summary-toggle">Options & regenerate</span>
        </summary>
        <div className="preparation-options-body">{preparationBody}</div>
      </details>
    </section> : <section className="application-finish-card" aria-labelledby="prepare-documents-heading">
      <div className="preparation-card-head">
        <h2 id="prepare-documents-heading">Prepare your application</h2>
        <ChatGPTConnection onChange={setConnected} preparing={active || busy} compact />
      </div>
      {preparationBody}
    </section>}

    {!documentsLoaded && <section className="application-finish-card skeleton-card" aria-busy="true">
      <span className="visually-hidden">Loading saved documents…</span>
      <div className="skeleton-row skeleton-row-between">
        <div className="skeleton-row">
          <SkeletonBlock width={64} height={36} radius={8} />
          <SkeletonBlock width={108} height={36} radius={8} />
        </div>
        <SkeletonBlock width={120} height={36} radius={8} />
      </div>
      <SkeletonLine width="60%" height={14} />
      <SkeletonBlock height={320} radius={10} />
    </section>}
    {hasDocuments && <section className="application-finish-card" aria-label="Application documents">
      <div className="preparation-doc-header">
        <div className="preparation-doc-tabs" role="tablist" aria-label="Document tabs">
          {KINDS.map(kind => <button type="button" key={kind} role="tab" id={`application-tab-${kind}`}
            aria-selected={selected === kind} aria-controls="application-document-panel"
            tabIndex={selected === kind ? 0 : -1}
            onClick={() => { setSelectedKind(kind); setVersionsOpen(false) }} onKeyDown={event => {
              const next = event.key === 'Home' ? KINDS[0] : event.key === 'End' ? KINDS[1]
                : ['ArrowLeft', 'ArrowRight'].includes(event.key) ? KINDS.find(item => item !== kind) : undefined
              if (!next) return
              event.preventDefault()
              setSelectedKind(next)
              setVersionsOpen(false)
              document.getElementById(`application-tab-${next}`)?.focus()
            }}>{LABELS[kind]}</button>)}
        </div>
        <div className="preparation-doc-header-actions">
          {currentDraft.body && <button type="button" className="text-button" aria-expanded={versionsOpen}
            onClick={() => setVersionsOpen(current => !current)}>
            {versionsOpen ? 'Hide versions' : 'Version history'}
          </button>}
          {postingUrl && <a className="settings-inline-link" href="#apply-session-card">Jump to form ↓</a>}
        </div>
      </div>
      {(cv.draft?.saved.stale_inputs || letter.draft?.saved.stale_inputs) && <div className="preparation-warning" role="status">
        <p>The saved inputs changed after these documents were prepared.</p>
        <button type="button" disabled={!canPrepare} onClick={prepare}>Regenerate</button>
      </div>}
      <div id="application-document-panel" role="tabpanel" aria-labelledby={`application-tab-${selected}`}>
        {currentDraft.body ? <TailoredDocument key={selected} kind={selected} draft={currentDraft} documentsUrl={documentsUrl} query={query}
        photoUrl={photoUrl} canRevise={canRevise} onRevise={revise} task={task} dismissedOutput={dismissedOutput}
        dismissOutput={key => setDismissedOutput(current => [...current, key])}
        versionsOpen={versionsOpen} onCloseVersions={() => setVersionsOpen(false)}
        refresh={() => setRefresh(current => current + 1)} />
          : <p role="status">{LABELS[selected]} will appear here when it is ready.</p>}
      </div>
    </section>}

    {(profile.attachments ?? []).length > 0 && <section className="application-finish-card" aria-label="Additional profile documents">
      <div className="preparation-doc-header">
        <strong>Additional documents ({(profile.attachments ?? []).filter(a => a.include_by_default).length} included)</strong>
        <a className="settings-inline-link" href={editHref.replace('#profile-cv', '#profile-attachments')}>Manage in profile ↗</a>
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 8 }}>
        {(profile.attachments ?? []).map(att => (
          <div key={att.id} className="profile-pending-cv" style={{ marginTop: 0 }}>
            <p>
              <strong>{att.label}</strong> · {att.category === 'work_reference' ? 'Arbeitszeugnis' : att.category === 'certificate' ? 'Certificate / Zeugnis' : att.category === 'portfolio' ? 'Portfolio' : 'Weitere Unterlagen'}
              {' · '}{att.filename}{!att.include_by_default ? ' (not included by default)' : ''}
            </p>
            <a className="settings-inline-link" href={`${root}/attachments/${att.id}`} target="_blank" rel="noopener noreferrer">Open PDF ↗</a>
          </div>
        ))}
      </div>
    </section>}

    <ApplySessionPanel profileId={profile.id!} jobId={job.id} connected={connected} closed={closed}
      hasPostingUrl={Boolean(postingUrl)}
      pdfUrls={[cv, letter].flatMap((draft, index) => draft.draft ? [
        `${documentsUrl}/${KINDS[index]}/pdf${query}&version=${draft.draft.saved.version}&revision=${draft.draft.saved.revision}`,
      ] : [])} />
  </div>
}

function PreparationStatus({ task, children }: { task: Task; children: React.ReactNode }) {
  const active = isActive(task)
  const retryAt = task.next_attempt_at ? Date.parse(task.next_attempt_at) : NaN
  const eta = Number.isFinite(retryAt) ? Math.max(0, Math.ceil((retryAt - Date.now()) / 1000)) : null
  const stages = preparationStages(task.preparation?.mode)
  const stage = stages.find(step => step === task.stage)
  const failedStage = stages.find(step => step === task.failed_stage)
  const label = task.state === 'cancelling' ? 'Cancelling…'
    : task.state === 'cancelled' ? 'Cancelled'
      : task.state === 'partial' ? 'Preparation partially complete'
      : task.state === 'failed' ? (task.kind === 'revise' ? 'Revision failed' : 'Preparation failed')
        : task.stage === 'retry_wait' ? 'Waiting to retry'
          : task.stage === 'queued' ? 'Queued'
            : task.kind === 'revise' ? 'Revising a document'
              : task.stage === 'finalize' ? 'Saving documents'
                : stage === 'review' ? 'Reviewing documents'
                  : stage ? `Preparing ${LABELS[stage]}` : 'Starting preparation'
  return <div className="generation-status">
    <div role={task.state === 'failed' || task.state === 'partial' ? 'alert' : 'status'}>
      <strong>{label}</strong>
      {task.attempts > 0 && task.kind !== 'legacy' && <p>Attempt {task.attempts} of 3</p>}
      {eta !== null && <p>Next retry {eta > 0 ? `in about ${eta} seconds` : 'is due now'}.</p>}
      {failedStage && (task.state === 'partial' || task.state === 'failed' || task.stage === 'retry_wait')
        && <p>{LABELS[failedStage]} could not finish.{task.state === 'partial' && ' Your drafts are still available.'}</p>}
      {task.error_code && <p>{taskErrorMessage(task)}</p>}
    </div>
    {active && task.kind === 'prepare' && <ol aria-label="Preparation progress">
      {stages.map(step => <li key={step} aria-current={stage === step ? 'step' : undefined}>
        {LABELS[step]}{step !== stage && task.stages[step] ? ' · started' : ''}
      </li>)}
    </ol>}
    {children}
  </div>
}

type TailoredDocumentProps = {
  kind: DocumentKind
  draft: ReturnType<typeof useApplicationDraft>
  documentsUrl: string
  query: string
  photoUrl?: string
  canRevise: boolean
  onRevise: (kind: DocumentKind, unitId: string, instruction: string, version: Version) => void
  task: Task | null
  dismissedOutput: string[]
  dismissOutput: (key: string) => void
  versionsOpen: boolean
  onCloseVersions: () => void
  refresh: () => void
}

function TailoredDocument({
  kind, draft, documentsUrl, query, photoUrl, canRevise, onRevise, task, dismissedOutput, dismissOutput, versionsOpen, onCloseVersions, refresh,
}: TailoredDocumentProps) {
  const [versions, setVersions] = useState<Version[]>()
  const [selectedVersion, setSelectedVersion] = useState('')
  const [versionBusy, setVersionBusy] = useState(false)
  const [reverting, setReverting] = useState(false)
  const [reloading, setReloading] = useState(false)
  const [error, setError] = useState('')
  const [findingEdit, setFindingEdit] = useState<{ finding: Finding; original: string; text: string }>()
  const [pdfBusy, setPdfBusy] = useState(false)
  const [pdfError, setPdfError] = useState('')
  const [pdfRetryVersion, setPdfRetryVersion] = useState<number>()
  const downloadController = useRef<AbortController | null>(null)
  useEffect(() => () => downloadController.current?.abort(), [])

  const url = `${documentsUrl}/${kind}`
  useEffect(() => {
    if (!versionsOpen) {
      setVersions(undefined)
      setSelectedVersion('')
      return
    }
    const controller = new AbortController()
    setError('')
    setVersionBusy(true)
    void applicationRequest<{ versions: Version[] }>(`${url}/versions${query}`, { signal: controller.signal })
      .then(result => {
        if (!controller.signal.aborted) {
          setVersions(result.versions)
          setSelectedVersion('')
        }
      })
      .catch(reason => { if (!controller.signal.aborted) setError(message(reason)) })
      .finally(() => { if (!controller.signal.aborted) setVersionBusy(false) })
    return () => controller.abort()
  }, [versionsOpen, url, query])

  if (!draft.body || !draft.draft) return null
  const { body } = draft
  const { saved } = draft.draft
  const unsettled = draft.dirty || draft.saving || draft.conflict || reverting
  const readOnly = reverting || reloading || Boolean(draft.draft.held)
  const outputKey = `${task?.id}:${kind}`
  const showOutput = !dismissedOutput.includes(outputKey) && !isActive(task)
  const revision = showOutput && task?.state === 'completed' && task.kind === 'revise' ? task.result as Revision | undefined : undefined
  const originalUnit = revision?.document === kind && findUnitById(body, revision.unit_id)
  const suggestion = revision?.document === kind && !revision.applied && originalUnit
    && originalUnit.text !== revision.text ? revision : undefined
  const canAccept = Boolean(originalUnit && originalUnit.text === suggestion?.original_text && saved.revision === suggestion?.base_revision)
  const held = showOutput && task?.held?.[kind]

  async function getLatest() {
    const current = await applicationRequest<Documents>(documentsUrl + query, { signal: AbortSignal.timeout(15000) })
    if (!current[kind]) throw new Error('This document is no longer stored.')
    return current[kind]
  }

  async function reloadSaved() {
    setError('')
    setReloading(true)
    try {
      draft.reload(await getLatest())
    } catch (reason) { setError(message(reason)) }
    finally { setReloading(false) }
  }

  async function revertVersion() {
    if (unsettled || !selectedVersion) return
    setError('')
    setReverting(true)
    try {
      await applicationRequest(`${url}/revert${query}`, jsonRequest('POST', {
        version: Number(selectedVersion), expected_version: saved.version, expected_revision: saved.revision,
      }, AbortSignal.timeout(20000)))
      draft.receive(await getLatest())
      setVersions(undefined)
      setSelectedVersion('')
      onCloseVersions()
    } catch (reason) { setError(message(reason)) }
    finally { setReverting(false); refresh() }
  }

  async function download() {
    if (unsettled || downloadController.current) return
    const controller = new AbortController()
    downloadController.current = controller
    setPdfBusy(true)
    setPdfError('')
    const version = saved.version
    try {
      const pdf = await pollDocumentPdf(`${url}/pdf${query}&version=${version}&revision=${saved.revision}`, controller.signal, pdfRetryVersion === version)
      if (controller.signal.aborted) return
      const href = URL.createObjectURL(pdf)
      const anchor = document.createElement('a')
      anchor.href = href
      anchor.download = pdf.name
      anchor.click()
      setTimeout(() => URL.revokeObjectURL(href), 1000)
      setPdfRetryVersion(undefined)
    } catch (reason) {
      if (!controller.signal.aborted) {
        setPdfError(message(reason))
        setPdfRetryVersion(version)
      }
    } finally {
      downloadController.current = null
      if (!controller.signal.aborted) setPdfBusy(false)
    }
  }

  return <>
    {draft.error && <div className="preparation-actions">
      <button type="button" disabled={draft.saving} onClick={() => void draft.save()}>Retry save</button>
    </div>}
    {versionsOpen && <div className="preparation-actions preparation-versions-bar">
      {versionBusy ? <span className="finish-help" role="status">Loading versions…</span> : <>
        <label>Restore a previous version<select value={selectedVersion} onChange={event => setSelectedVersion(event.target.value)}>
          <option value="">Choose a version</option>
          {(versions ?? []).filter(item => item.version < saved.version).map(item => <option key={item.version} value={item.version}>
            Version {item.version} · {new Date(item.created_at).toLocaleString()}
          </option>)}
        </select></label>
        <button type="button" disabled={unsettled || !selectedVersion} onClick={() => void revertVersion()}>
          {reverting ? 'Restoring…' : 'Restore version'}
        </button>
      </>}
    </div>}
    {draft.conflict && <div className="preparation-warning" role="alert">
      <p>A newer version is saved in Radius. Your local edits are still here.</p>
      <div className="preparation-actions">
        <button type="button" disabled={draft.saving || reloading} onClick={() => void reloadSaved()}>Reload saved version</button>
        <button type="button" disabled={draft.saving || reloading || !draft.remote} onClick={() => { if (draft.remote) void draft.save(draft.remote) }}>
          Overwrite with my edits
        </button>
      </div>
    </div>}
    {error && <p className="preparation-error" role="alert">{error}</p>}
    {pdfBusy && <p role="status">Waiting for PDF rendering…</p>}
    {pdfError && pdfRetryVersion === saved.version && <p className="preparation-error" role="alert">
      {pdfError} <button type="button" disabled={unsettled} onClick={() => void download()}>Retry PDF</button>
    </p>}
    {held && task && <div className="preparation-warning">
      <p>A prepared {LABELS[kind].toLowerCase()} is available. Radius kept your newer edits as the saved version.</p>
      <details><summary>Preview generated document</summary>
        <DocumentEditor value={held.body} onChange={() => {}} findings={held.findings} photoUrl={photoUrl} readOnly />
      </details>
      <div className="preparation-actions">
        <button type="button" disabled={unsettled} onClick={() => {
          draft.adopt(held.body, { id: task.id, findings: held.findings, stale_inputs: held.stale_inputs })
          dismissOutput(outputKey)
        }}>Use generated document</button>
        <button type="button" onClick={() => dismissOutput(outputKey)}>Keep my document</button>
      </div>
    </div>}
    {findingEdit && <form className="preparation-review-panel" onSubmit={event => {
      event.preventDefault()
      const id = findingEdit.finding.unit_id
      if (readOnly || !id || findUnitById(body, id)?.text !== findingEdit.original) return
      draft.edit(updateUnitText(body, id, findingEdit.text))
      draft.dismiss(findingEdit.finding)
      setFindingEdit(undefined)
    }}>
      <p>{findingEdit.finding.suggestion}</p>
      <label>Replacement text
        <textarea value={findingEdit.text} maxLength={1200} rows={3}
          onChange={event => setFindingEdit({ ...findingEdit, text: event.target.value })} autoFocus />
      </label>
      <div className="preparation-actions">
        <button type="submit" disabled={readOnly || findingEdit.original === findingEdit.text
          || findUnitById(body, findingEdit.finding.unit_id!)?.text !== findingEdit.original}>Apply edit</button>
        <button type="button" onClick={() => setFindingEdit(undefined)}>Cancel</button>
      </div>
    </form>}
    <DocumentEditor value={body} onChange={draft.edit} photoUrl={photoUrl} findings={draft.findings}
      saving={draft.saving ? 'saving' : draft.error ? 'error' : unsettled ? 'idle' : 'saved'}
      saveError={draft.error} readOnly={readOnly}
      onDownloadPdf={() => void download()} downloadDisabled={unsettled || pdfBusy}
      onImproveUnit={(unitId, text) => {
        setFindingEdit(undefined)
        if (canRevise && !unsettled && findUnitById(body, unitId)) onRevise(kind, unitId, text, saved)
      }}
      improveDisabled={!canRevise || unsettled}
      suggestion={suggestion ? {
        unitId: suggestion.unit_id,
        text: suggestion.text,
        notes: suggestion.findings.map(finding => finding.message),
        canAccept: canAccept && !readOnly,
        onAccept: () => {
          draft.edit(updateUnitText(body, suggestion.unit_id, suggestion.text))
          dismissOutput(outputKey)
        },
        onDismiss: () => dismissOutput(outputKey),
      } : null}
      onDismissFinding={draft.dismiss}
      onApplyFinding={finding => {
        const unit = finding.unit_id && findUnitById(body, finding.unit_id)
        if (unit) {
          setFindingEdit({ finding, original: unit.text, text: unit.text })
        }
      }} />
  </>
}
