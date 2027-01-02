import { useCallback, useEffect, useRef, useState } from 'react'
import { NOT_YET_APPLIED, type ApplicationStatus } from './applications'
import { stageLabel } from './journeyModel'
import { saveStage } from './StageSelect'
import SiteHeader from './SiteHeader'
import { ApplyPrepSkeleton, SkeletonBlock, SkeletonLine } from './Skeleton'
import { selectCVLanguage } from './cv-language.js'
import { DocumentEditor } from './documents/DocumentEditor'
import type { MultiUnitSuggestion } from './documents/DocumentEditor'
import type { CvDocument, Finding } from './documents/types'
import { findUnitById, updateUnitText } from './documents/editing'
import { applyUnitUpdates } from './documents/selection'
import {
  ApplicationHttpError, applicationPostingURL, applicationRequest, applicationStartLink, isActive, jsonRequest, pollDocumentPdf,
  preparationStages, taskErrorMessage,
} from './applicationDocuments'
import type { DocumentKind, Documents, Language, Mode, Revision, Structure, Task, Version } from './applicationDocuments'
import { useApplicationDraft } from './useApplicationDraft'
import { resolveFinishStage, resolvePreparationNextAction } from './applyHandoff'
import ApplySessionPanel from './ApplySessionPanel'
import type { ApplyPanelStatus } from './ApplySessionPanel'
import type { Profile } from './profile'
import { readSafePreviousUrl, resolveApplyBackTarget } from './navigation'
import { goBackOrNavigate } from './router'
import './application-preparation.css'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const LABELS = { cv: 'CV', letter: 'Cover letter', review: 'Review' }
type WorkspaceTab = 'cv' | 'letter' | 'apply' | 'email' | 'setup'
const TAB_ORDER: readonly WorkspaceTab[] = ['cv', 'letter', 'apply', 'email', 'setup']
const AUTOMATIC_DIRECTION = 'auto:title'
type DirectionState = { options: { id: string; name: string }[]; choice: string | null; suggested: string | null }
type Job = { id: number; title: string; company_name: string; url?: string; apply_url?: string | null; description?: string | null; expired?: boolean; is_active?: boolean }

function message(reason: unknown) {
  return reason instanceof Error ? reason.message : 'Radius could not complete this request. Try again.'
}

function initialTabFromUrl(): WorkspaceTab | undefined {
  const raw = new URLSearchParams(window.location.search).get('tab')
  if (raw && (TAB_ORDER as readonly string[]).includes(raw)) return raw as WorkspaceTab
  return undefined
}

export default function ApplicationPreparationPage({ jobId }: { jobId: number }) {
  const [data, setData] = useState<{ job: Job; profiles: Profile[] }>()
  const [profileId, setProfileId] = useState(new URLSearchParams(location.search).get('profile_id') ?? '')
  const [error, setError] = useState('')
  const [initialPreviousUrl] = useState<string | null>(() =>
    readSafePreviousUrl(window.history.state, window.location.origin),
  )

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

  const postingUrl = data?.job ? applicationPostingURL(data.job.apply_url || data.job.url) : ''
  const { href: backHref, label: backLabel, activeNav } = resolveApplyBackTarget({
    jobId,
    search: window.location.search,
    profileId,
    previousUrl: initialPreviousUrl,
    origin: window.location.origin,
  })

  return <div className="app-shell application-workspace">
    <SiteHeader active={activeNav} />
    <main id="main-content" className="content application-finish-page apply-shell">
      <div className="apply-topbar">
        <a
          className="apply-back-link"
          href={backHref}
          onClick={event => {
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
            event.preventDefault()
            goBackOrNavigate(backHref)
          }}
        >
          ← {backLabel}
        </a>
        {postingUrl && <a className="apply-ext-link" href={postingUrl} target="_blank" rel="noopener noreferrer">Post ↗</a>}
      </div>
      {error ? <p className="error-banner" role="alert">{error}</p> : !data ? <ApplyPrepSkeleton /> : <>
        <header className="apply-job-head">
          <h1>{data.job.title}</h1>
          <p>{data.job.company_name}</p>
        </header>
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
          <FinishApplication key={`${data.job.id}:${profile.id}`} profileId={profile.id!} jobId={data.job.id} />
          <p>Add your CV to {profile.name} to prepare an application.</p>
          <a className="primary-button" href={editHref}>Attach CV to profile</a>
        </section> : <Preparation key={`${data.job.id}:${profile.id}`} job={data.job} profile={profile} editHref={editHref} />}
      </>}
    </main>
  </div>
}

function FinishApplication({
  profileId,
  jobId,
  emailSent = false,
  stage: controlledStage,
  saving: controlledSaving,
  error: controlledError,
  onFinish,
}: {
  profileId: number
  jobId: number
  emailSent?: boolean
  stage?: ApplicationStatus | null
  saving?: boolean
  error?: string
  onFinish?: () => Promise<void> | void
}) {
  const controlled = onFinish !== undefined
  const [localStage, setLocalStage] = useState<ApplicationStatus | null>()
  const [localSaving, setLocalSaving] = useState(false)
  const [localError, setLocalError] = useState('')
  const jobUrl = `${API}/api/v1/jobs/${jobId}?profile_id=${profileId}&include_analysis=false`

  const currentStage = useCallback(async (signal?: AbortSignal) => {
    const job = await applicationRequest<{ application?: { status: ApplicationStatus } | null }>(jobUrl, { signal })
    return job.application?.status ?? null
  }, [jobUrl])

  useEffect(() => {
    if (controlled) return
    const controller = new AbortController()
    const { signal } = controller
    const load = applicationRequest<{ status: ApplicationStatus | null }>(
      `${API}/api/v1/profiles/${profileId}/applications/${jobId}/start`, { method: 'POST', signal },
    ).then(result => result.status)
    void load.then(status => { if (!signal.aborted) setLocalStage(status) })
      .catch(() => { if (!signal.aborted) setLocalStage(null) })
    return () => controller.abort()
  }, [controlled, profileId, jobId])

  async function finish() {
    if (onFinish) {
      await onFinish()
      return
    }
    setLocalSaving(true)
    setLocalError('')
    try {
      const latest = await currentStage()
      if (latest && !NOT_YET_APPLIED.has(latest)) {
        setLocalStage(latest)
        return
      }
      setLocalStage((await saveStage(profileId, jobId, 'waiting_for_reply')).status)
    } catch (reason) {
      setLocalError(message(reason))
    } finally {
      setLocalSaving(false)
    }
  }

  const rawStage = controlled ? controlledStage : localStage
  const stage = resolveFinishStage(rawStage, emailSent, NOT_YET_APPLIED)
  const saving = controlled ? Boolean(controlledSaving) : localSaving
  const error = controlled ? (controlledError ?? '') : localError

  if (stage === undefined) return null
  if (stage && !NOT_YET_APPLIED.has(stage)) return <span className="preparation-summary-pill" role="status">{stageLabel(stage)}</span>
  return <div className="apply-finish">
    {error && <span className="preparation-error" role="alert">{error}</span>}
    <span id="finish-hint">Already applied?</span>
    <button type="button" className="apply-compact-action" aria-describedby="finish-hint"
      title="Mark as applied in Journey" disabled={saving} onClick={() => void finish()}>
      {saving ? 'Saving…' : 'Finish'}
    </button>
  </div>
}

function Preparation({ job, profile, editHref }: { job: Job; profile: Profile; editHref: string }) {
  const root = `${API}/api/v1/profiles/${profile.id}`
  const documentsUrl = `${root}/application-documents`
  const query = `?job_id=${job.id}`
  const cv = useApplicationDraft(`${documentsUrl}/cv${query}`)
  const letter = useApplicationDraft(`${documentsUrl}/letter${query}`)
  const [language, setLanguage] = useState<Language>(() => selectCVLanguage('auto', `${job.title}\n${job.description ?? ''}`) === 'de' ? 'de' : 'en')
  const languageInitialized = useRef(false)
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
  const [motivationOpen, setMotivationOpen] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    applicationRequest<{ text: string }>(motivationUrl, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]) })
      .then(result => {
        setMotivation(result.text)
        setSavedMotivation(result.text)
        if (result.text.trim()) setMotivationOpen(true)
      })
      .catch(reason => { if (!controller.signal.aborted) setMotivationError(message(reason)) })
    return () => controller.abort()
  }, [motivationUrl])

  const directionUrl = `${documentsUrl}/direction${query}`
  const [direction, setDirection] = useState<DirectionState>()
  const [directionError, setDirectionError] = useState('')
  const [directionSaving, setDirectionSaving] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    applicationRequest<DirectionState>(directionUrl, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]) })
      .then(setDirection)
      .catch(reason => { if (!controller.signal.aborted) setDirectionError(message(reason)) })
    return () => controller.abort()
  }, [directionUrl])
  async function chooseDirection(choice: string | null) {
    setDirectionSaving(true)
    setDirectionError('')
    try {
      setDirection(await applicationRequest<DirectionState>(directionUrl, jsonRequest('PUT', { choice }, AbortSignal.timeout(15000))))
      setRefresh(current => current + 1)
    } catch (reason) { setDirectionError(message(reason)) }
    finally { setDirectionSaving(false) }
  }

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

  const [selectedTab, setSelectedTab] = useState<WorkspaceTab | undefined>(initialTabFromUrl)
  const [dismissedOutput, setDismissedOutput] = useState<string[]>([])
  const [connected, setConnected] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    void fetch(`${API}/api/v1/application-preparation`, { signal: controller.signal, cache: 'no-store' })
      .then(response => (response.ok ? response.json() : null))
      .then((data: { enabled?: boolean } | null) => {
        if (!controller.signal.aborted && data) setConnected(data.enabled === true)
      })
      .catch(() => {
        if (!controller.signal.aborted) setConnected(false)
      })
    return () => controller.abort()
  }, [])
  const [panelStatus, setPanelStatus] = useState<ApplyPanelStatus>({
    sessionActive: false, emailDraftReady: false, emailSent: false, recipient: '',
  })
  const [applicationStage, setApplicationStage] = useState<ApplicationStatus | null | undefined>(undefined)
  const [markingApplied, setMarkingApplied] = useState(false)
  const [markAppliedError, setMarkAppliedError] = useState('')
  const [handedOff, setHandedOff] = useState(false)
  const handleStatusChange = useCallback((next: ApplyPanelStatus) => {
    setPanelStatus(prev => (
      prev.sessionActive === next.sessionActive
      && prev.sessionState === next.sessionState
      && prev.emailDraftReady === next.emailDraftReady
      && prev.emailSent === next.emailSent
      && prev.recipient === next.recipient
    ) ? prev : next)
  }, [])

  const jobStatusUrl = `${API}/api/v1/jobs/${job.id}?profile_id=${profile.id}&include_analysis=false`
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    void applicationRequest<{ status: ApplicationStatus | null }>(
      `${API}/api/v1/profiles/${profile.id}/applications/${job.id}/start`, { method: 'POST', signal },
    )
      .then(result => { if (!signal.aborted) setApplicationStage(result.status) })
      .catch(() => { if (!signal.aborted) setApplicationStage(null) })
    return () => controller.abort()
  }, [profile.id, job.id])

  const markApplied = useCallback(async () => {
    if (markingApplied) return
    setMarkingApplied(true)
    setMarkAppliedError('')
    try {
      const latestJob = await applicationRequest<{ application?: { status: ApplicationStatus } | null }>(jobStatusUrl)
      const latest = latestJob.application?.status ?? null
      if (latest && !NOT_YET_APPLIED.has(latest)) {
        setApplicationStage(latest)
        return
      }
      setApplicationStage((await saveStage(profile.id!, job.id, 'waiting_for_reply')).status)
    } catch (reason) {
      setMarkAppliedError(message(reason))
    } finally {
      setMarkingApplied(false)
    }
  }, [job.id, jobStatusUrl, markingApplied, profile.id])

  const effectiveStage = resolveFinishStage(applicationStage, panelStatus.emailSent, NOT_YET_APPLIED)
  const applied = Boolean(effectiveStage && !NOT_YET_APPLIED.has(effectiveStage))

  const flushCv = cv.flush
  const flushLetter = letter.flush
  const flushDrafts = useCallback(async (): Promise<string[] | null> => {
    const [cvResult, letterResult] = await Promise.all([flushCv(), flushLetter()])
    if (!cvResult.ok || !letterResult.ok) return null
    const nextPdfUrls: string[] = []
    if (cvResult.saved) {
      nextPdfUrls.push(`${documentsUrl}/cv/pdf${query}&version=${cvResult.saved.version}&revision=${cvResult.saved.revision}`)
    }
    if (letterResult.saved) {
      nextPdfUrls.push(`${documentsUrl}/letter/pdf${query}&version=${letterResult.saved.version}&revision=${letterResult.saved.revision}`)
    }
    return nextPdfUrls
  }, [flushCv, flushLetter, documentsUrl, query])

  const closed = job.expired || job.is_active === false
  const postingUrl = applicationPostingURL(job.apply_url || job.url)
  const baseDirty = baseBody !== (base?.document ?? null)
  const active = isActive(task)
  const hasDocuments = Boolean(cv.body || letter.body)
  const defaultTab: WorkspaceTab = hasDocuments ? (cv.body ? 'cv' : 'letter') : 'setup'
  const activeTab: WorkspaceTab = selectedTab ?? defaultTab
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
        if (!languageInitialized.current) {
          const savedLang = latest.value.cv?.language ?? latest.value.letter?.language
          if (savedLang) setLanguage(savedLang)
          languageInitialized.current = true
        }
        setDocumentsLoaded(true)
      }
      if (status.status === 'fulfilled' && epoch === pollEpoch.current && !taskMutation.current) {
        const next = status.value.task
        if (!taskSettingsLoaded.current && next?.preparation) {
          setLanguage(next.preparation.language)
          setMode(next.preparation.mode)
          languageInitialized.current = true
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

  const canPrepare = !closed && !active && !busy && !directionSaving && connected && taskLoaded
    && base?.source === 'stored' && !baseDirty && !baseSaving
  async function prepare() {
    if (!canPrepare || !await saveMotivation()) return
    void taskAction(`${documentsUrl}/prepare`, { job_id: job.id, language, mode })
  }

  const canRevise = connected && taskLoaded && !closed && !active && !busy
  function revise(kind: DocumentKind, unitIds: string[], instruction: string, version: Version) {
    if (unitIds.length === 0) return
    void taskAction(`${documentsUrl}/${kind}/revise${query}`, {
      unit_id: unitIds[0],
      unit_ids: unitIds,
      instruction,
      expected_version: version.version,
      expected_revision: version.revision,
    })
  }

  function cancelTask() {
    if (!task || busy) return
    void taskAction(`${documentsUrl}/task/cancel${query}&task_id=${encodeURIComponent(task.id)}`, {})
  }

  const retryRevision = task?.kind === 'revise' ? task.revision : undefined
  const retryRevisionIds = retryRevision ? (retryRevision.unit_ids?.length ? retryRevision.unit_ids : [retryRevision.unit_id]) : []
  const revisionDraft = retryRevision?.document === 'cv' ? cv : letter
  const retryVersion = revisionDraft.draft?.saved
  const retryUnitsValid = Boolean(
    retryRevision && revisionDraft.body && retryRevisionIds.length > 0
    && retryRevisionIds.every(uid => findUnitById(revisionDraft.body!, uid)),
  )
  const canRetryRevision = canRevise && retryVersion !== undefined && retryUnitsValid
    && !revisionDraft.dirty && !revisionDraft.saving && !revisionDraft.conflict
  const retryPrepare = task?.kind === 'prepare' && (task.state === 'failed' || task.state === 'partial' || task.state === 'cancelled')
  const retryMatchesControls = !task?.preparation || (task.preparation.language === language && task.preparation.mode === mode)

  const baseNeedsAttention = Boolean(baseError) || (base !== undefined && (!baseBody || base.source !== 'stored'))
  const staleDocs = Boolean(cv.draft?.saved.stale_inputs || letter.draft?.saved.stale_inputs)
  const activePrepareTask = Boolean(task && task.kind === 'prepare' && (active || task.state === 'failed' || task.state === 'partial'))
  const showCompactPrepBanner = hasDocuments && activeTab !== 'setup' && (base?.source === 'imported' || activePrepareTask)

  function selectTab(next: WorkspaceTab) {
    setSelectedTab(next)
    if (next === 'apply' || next === 'email') {
      void cv.flush()
      void letter.flush()
    }
  }

  function selectLanguage(next: Language) {
    if (next === language) return
    if (baseDirty && !window.confirm('Discard unsaved edits to this base CV?')) return
    setBaseConflict(false)
    setBase(undefined)
    setBaseBody(null)
    setLanguage(next)
  }

  const languageDisabled = baseSaving || active || busy || !taskLoaded
  const modeDisabled = active || busy || !taskLoaded

  const prepareActionLabel = busy && !active
    ? 'Starting…'
    : retryPrepare && retryMatchesControls
      ? (task?.failed_stage === 'review' ? 'Retry review' : 'Retry preparation')
      : hasDocuments ? 'Regenerate documents' : 'Generate documents'

  const setupStatusBlock = <>
    {task && task.kind !== 'revise' && (active || task.state === 'failed' || task.state === 'partial' || task.state === 'cancelled') && <PreparationStatus task={task}>
      {task.state === 'running' && <button type="button" className="apply-compact-action" disabled={busy} onClick={cancelTask}>Cancel</button>}
    </PreparationStatus>}
    {actionError && <p className="preparation-error" role="alert">{actionError}</p>}
  </>

  const motivationContent = <>
    <div className="preparation-motivation">
      <textarea
        ref={motivationField}
        rows={3}
        maxLength={600}
        aria-labelledby="setup-group-motivation"
        value={motivation}
        disabled={savedMotivation === undefined}
        placeholder="e.g. a personal link to their product or customers, or why this step makes sense for you."
        onChange={event => setMotivation(event.target.value)}
        onBlur={() => void saveMotivation()}
      />
      <small className="setup-helper">The cover letter builds on this.</small>
    </div>
    {suggestions && (
      <div className="preparation-motivation-suggest">
        {suggestions.length ? <ul aria-label="Suggested reasons">
          {suggestions.map(item => <li key={item.text}>
            <p>{item.text}</p>
            <button type="button" className="apply-compact-action" onClick={() => applySuggestion(item.text)}>Use &amp; edit</button>
          </li>)}
        </ul> : <p className="setup-helper">No honest link found in your profile. Add your own reason, or fill in your personal story and career goals.</p>}
      </div>
    )}
    {motivationError && <p className="preparation-error" role="alert">{motivationError}</p>}
  </>

  const preparationBody = <div className="setup-groups">
    {!hasDocuments && (
      <div className="setup-top-cta">
        <div className="setup-top-cta-row">
          <div className="setup-top-cta-copy">
            <strong>Ready to draft your CV &amp; cover letter</strong>
            <span className="setup-helper">
              {base?.source === 'imported'
                ? 'Confirm your imported base CV below before generating.'
                : `${language === 'de' ? 'Deutsch' : 'English'} · ${mode === 'fast' ? 'Fast' : 'Full review'}`}
            </span>
          </div>
          <div className="setup-top-cta-actions">
            <button type="button" className="primary-button" disabled={!canPrepare} onClick={() => void prepare()}>
              {prepareActionLabel}
            </button>
            {retryPrepare && !retryMatchesControls && <button type="button" className="apply-ghost-btn" disabled={!task?.preparation || baseDirty || baseSaving}
              onClick={() => { if (task?.preparation) { setLanguage(task.preparation.language); setMode(task.preparation.mode) } }}>
              Restore previous settings
            </button>}
          </div>
        </div>
        {setupStatusBlock}
      </div>
    )}

    <section className="setup-group" aria-labelledby="setup-group-output">
      <div className="setup-group-head">
        <h3 id="setup-group-output">Generation</h3>
      </div>
      <div className="preparation-settings">
        <div className="setup-option">
          <span className="setup-option-label" id="setup-language-label">Document language</span>
          <div className="setup-segmented" role="group" aria-labelledby="setup-language-label">
            <button
              type="button"
              className={`setup-segmented-btn${language === 'en' ? ' is-active' : ''}`}
              aria-pressed={language === 'en'}
              disabled={languageDisabled}
              onClick={() => selectLanguage('en')}
            >
              English
            </button>
            <button
              type="button"
              className={`setup-segmented-btn${language === 'de' ? ' is-active' : ''}`}
              aria-pressed={language === 'de'}
              disabled={languageDisabled}
              onClick={() => selectLanguage('de')}
            >
              Deutsch
            </button>
          </div>
        </div>

        <div className="setup-option">
          <span className="setup-option-label" id="setup-mode-label">Preparation mode</span>
          <div className="setup-segmented" role="group" aria-labelledby="setup-mode-label">
            <button
              type="button"
              className={`setup-segmented-btn${mode === 'full' ? ' is-active' : ''}`}
              aria-pressed={mode === 'full'}
              disabled={modeDisabled}
              onClick={() => setMode('full')}
            >
              Full · review
            </button>
            <button
              type="button"
              className={`setup-segmented-btn${mode === 'fast' ? ' is-active' : ''}`}
              aria-pressed={mode === 'fast'}
              disabled={modeDisabled}
              onClick={() => setMode('fast')}
            >
              Fast
            </button>
          </div>
        </div>

        {direction && direction.options.length > 0 && <div className="setup-option">
          <label className="setup-option-label" htmlFor="setup-direction">Letter direction</label>
          <select id="setup-direction" value={direction.choice ?? AUTOMATIC_DIRECTION} disabled={modeDisabled || directionSaving}
            onChange={event => void chooseDirection(event.target.value === AUTOMATIC_DIRECTION ? null : event.target.value)}>
            <option value={AUTOMATIC_DIRECTION}>By job title ({direction.options.find(option => option.id === direction.suggested)?.name ?? 'Standard'})</option>
            <option value="">Standard</option>
            {direction.options.map(option => <option key={option.id} value={option.id}>{option.name}</option>)}
          </select>
        </div>}
      </div>
      {directionError && <p className="preparation-error" role="alert">{directionError}</p>}
    </section>

    {!hasDocuments ? (
      <details
        className="setup-group setup-collapsible"
        open={motivationOpen || Boolean(suggestions)}
        onToggle={event => setMotivationOpen(event.currentTarget.open)}
      >
        <summary className="setup-collapsible-summary">
          <span className="setup-group-title-row">
            <span id="setup-group-motivation" className="setup-collapsible-title">Why this job?</span>
            <span className="setup-group-tag">Optional</span>
          </span>
        </summary>
        <div className="setup-collapsible-body">
          <div className="setup-group-head">
            <span className="setup-helper">Add a personal reason for the cover letter, or let Radius suggest one.</span>
            <button
              type="button"
              className="apply-compact-action"
              disabled={suggesting || !connected || closed || savedMotivation === undefined}
              onClick={() => void suggestMotivation()}
            >
              {suggesting ? 'Looking for links…' : 'Suggest from profile'}
            </button>
          </div>
          {motivationContent}
        </div>
      </details>
    ) : (
      <section className="setup-group" aria-labelledby="setup-group-motivation">
        <div className="setup-group-head">
          <div className="setup-group-title-row">
            <h3 id="setup-group-motivation">Why this job?</h3>
            <span className="setup-group-tag">Optional</span>
          </div>
          <button
            type="button"
            className="apply-compact-action"
            disabled={suggesting || !connected || closed || savedMotivation === undefined}
            onClick={() => void suggestMotivation()}
          >
            {suggesting ? 'Looking for links…' : 'Suggest from profile'}
          </button>
        </div>
        {motivationContent}
      </section>
    )}

    <section className="setup-group" aria-labelledby="setup-group-sources">
      <div className="setup-group-head">
        <h3 id="setup-group-sources">Source documents</h3>
        <a className="apply-compact-action" href={editHref}>Profile CVs ↗</a>
      </div>
      {baseError && <p className="preparation-error" role="alert">{baseError}</p>}
      {!base ? <div className="skeleton-stack" aria-busy="true">
        {baseError ? <button type="button" className="apply-ghost-btn" onClick={() => setBaseReload(current => current + 1)}>Retry loading base CV</button> : <>
          <span className="visually-hidden">Loading base CV…</span>
          <SkeletonBlock height={40} radius={8} />
        </>}
      </div>
        : !baseBody ? <div className="setup-base-missing">
          <ul>{base.errors.map(error => <li key={error}>{error}</li>)}</ul>
          <a className="apply-ghost-btn" href={editHref}>Manage base CVs in your profile ↗</a>
        </div>
        : <details className="base-cv-review" open={baseOpen} onToggle={event => setBaseOpen(event.currentTarget.open)}>
          <summary>
            <span className={`apply-status-dot${base.source === 'imported' ? ' is-warn' : ''}`} aria-hidden="true" />
            <span>{base.source === 'imported' ? 'Review imported base CV' : 'Review or edit base CV'}</span>
          </summary>
          <p className="setup-helper">Used as the source for future applications in this language. Also editable in <a href="/profile#profile-cv">Profile → Base CV Studio</a>.</p>
          <DocumentEditor value={baseBody} onChange={setBaseBody} photoUrl={photoUrl} readOnly={baseSaving} saving={baseSaving} />
          <div className="setup-group-actions">
            <button type="button" className="primary-button" disabled={baseSaving || baseConflict || (!baseDirty && base.source === 'stored')} onClick={() => void saveBase()}>
              {baseSaving ? 'Saving base CV…' : base.source === 'imported' ? 'Confirm and save base CV' : 'Save base CV changes'}
            </button>
            {baseConflict && <button type="button" className="apply-ghost-btn" onClick={() => setBaseReload(current => current + 1)}>
              Discard local edits &amp; reload
            </button>}
          </div>
        </details>}

      {(profile.attachments ?? []).length > 0 && <div className="apply-attachments-list">
        <div className="apply-attachments-head">
          <strong>Additional PDFs ({(profile.attachments ?? []).filter(a => a.include_by_default).length} included)</strong>
          <a className="apply-compact-action" href={editHref.replace('#profile-cv', '#profile-attachments')}>Manage ↗</a>
        </div>
        <ul>
          {(profile.attachments ?? []).map(att => (
            <li key={att.id}>
              <span><strong>{att.label}</strong> · {att.filename}{!att.include_by_default ? ' (optional)' : ''}</span>
              <a className="apply-compact-action" href={`${root}/attachments/${att.id}`} target="_blank" rel="noopener noreferrer">Open ↗</a>
            </li>
          ))}
        </ul>
      </div>}
    </section>

    {hasDocuments && (
      <div className="setup-submit-bar">
        <div className="preparation-actions">
          <button type="button" className="primary-button" disabled={!canPrepare} onClick={() => void prepare()}>
            {prepareActionLabel}
          </button>
          {retryPrepare && !retryMatchesControls && <button type="button" className="apply-ghost-btn" disabled={!task?.preparation || baseDirty || baseSaving}
            onClick={() => { if (task?.preparation) { setLanguage(task.preparation.language); setMode(task.preparation.mode) } }}>
            Restore previous settings
          </button>}
        </div>
        {setupStatusBlock}
      </div>
    )}
  </div>

  const activeDocKind: DocumentKind = activeTab === 'letter' ? 'letter' : 'cv'
  const activeDraft = activeDocKind === 'cv' ? cv : letter
  const activeDocRevising = Boolean(
    active && task?.kind === 'revise' && task.revision?.document === activeDocKind,
  )
  const failedReviseForActiveDoc = Boolean(
    retryRevision && retryRevision.document === activeDocKind
    && (task?.state === 'failed' || task?.state === 'cancelled'),
  )

  const nextAction = resolvePreparationNextAction({
    closed,
    applied,
    documentsLoaded,
    hasDocuments,
    preparing: Boolean(active && task?.kind === 'prepare'),
    canPrepare,
    baseNeedsReview: base?.source === 'imported',
    emailReady: Boolean(panelStatus.emailDraftReady || panelStatus.recipient),
    recipient: panelStatus.recipient,
    hasPostingUrl: Boolean(postingUrl),
    handedOff,
    activeTab,
  })

  function runNextAction() {
    if (!nextAction) return
    if (nextAction.kind === 'generate') {
      if (canPrepare) {
        void prepare()
      } else {
        selectTab('setup')
      }
      return
    }
    if (nextAction.kind === 'review_base') {
      setBaseOpen(true)
      selectTab('setup')
      return
    }
    if (nextAction.kind === 'mark_applied') {
      void markApplied()
      return
    }
    if (nextAction.targetTab) {
      selectTab(nextAction.targetTab)
    }
  }

  return <div className="apply-workspace">
    {closed && <p className="preparation-warning">This posting is closed or expired. Check the original posting before applying.</p>}
    {pollError && <p className="preparation-warning" role="status">{pollError}</p>}

    <nav className="apply-nav" aria-label="Application workflow">
      <div className="apply-tabs" role="tablist" aria-label="Application sections">
        {([
          { id: 'cv', label: 'CV', dot: cv.body ? (cv.draft?.saved.stale_inputs ? 'warn' : undefined) : 'muted' },
          { id: 'letter', label: 'Letter', dot: letter.body ? (letter.draft?.saved.stale_inputs ? 'warn' : undefined) : 'muted' },
          { id: 'apply', label: 'Apply', dot: panelStatus.sessionActive ? 'live' : undefined },
          { id: 'email', label: 'Email', dot: panelStatus.emailSent ? 'ok' : panelStatus.emailDraftReady ? 'live' : undefined },
          { id: 'setup', label: 'Setup', dot: baseNeedsAttention || staleDocs ? 'warn' : activePrepareTask ? 'live' : undefined },
        ] as const).map((tab, index) => (
          <button
            key={tab.id}
            type="button"
            role="tab"
            id={`apply-tab-${tab.id}`}
            className={activeTab === tab.id ? 'is-active' : undefined}
            aria-selected={activeTab === tab.id}
            tabIndex={activeTab === tab.id ? 0 : -1}
            onClick={() => selectTab(tab.id)}
            onKeyDown={event => {
              const nextIndex = event.key === 'Home' ? 0
                : event.key === 'End' ? TAB_ORDER.length - 1
                  : event.key === 'ArrowRight' ? (index + 1) % TAB_ORDER.length
                    : event.key === 'ArrowLeft' ? (index - 1 + TAB_ORDER.length) % TAB_ORDER.length
                      : -1
              if (nextIndex < 0) return
              event.preventDefault()
              const next = TAB_ORDER[nextIndex]
              selectTab(next)
              document.getElementById(`apply-tab-${next}`)?.focus()
            }}
          >
            {tab.label}
            {tab.dot ? <span className={`apply-tab-dot tone-${tab.dot}`} aria-hidden="true" /> : null}
          </button>
        ))}
      </div>
      <FinishApplication
        profileId={profile.id!}
        jobId={job.id}
        emailSent={panelStatus.emailSent}
        stage={applicationStage}
        saving={markingApplied}
        error={markAppliedError}
        onFinish={markApplied}
      />
    </nav>

    {nextAction && (
      <section className="apply-next-action-bar" aria-label="Next step">
        <span className="apply-next-action-summary">{nextAction.summary}</span>
        <button
          type="button"
          className="apply-next-action-btn"
          disabled={
            (nextAction.kind === 'mark_applied' && markingApplied)
            || (nextAction.kind === 'generate' && busy)
          }
          onClick={runNextAction}
        >
          {nextAction.kind === 'mark_applied' && markingApplied
            ? 'Saving…'
            : nextAction.kind === 'generate' && busy
              ? 'Starting…'
              : nextAction.label}
        </button>
      </section>
    )}

    {showCompactPrepBanner && (
      <section className={`apply-compact-prep${activePrepareTask ? ' is-live' : ''}`} aria-labelledby="prepare-documents-heading">
        <div className="apply-compact-prep-row">
          <div className="apply-compact-prep-copy">
            <span className={`apply-status-dot${activePrepareTask ? ' is-live' : ' is-warn'}`} aria-hidden="true" />
            <div>
              <h2 id="prepare-documents-heading">
                {activePrepareTask ? 'Generating documents' : base?.source === 'imported' ? 'Base CV needs review' : 'Prepare your application'}
              </h2>
              {base?.source === 'imported' && !activePrepareTask && (
                <p className="apply-compact-prep-sub">Confirm your imported base CV before generating new drafts.</p>
              )}
            </div>
          </div>
          <button type="button" className="apply-compact-action" onClick={() => selectTab('setup')}>
            {base?.source === 'imported' && !activePrepareTask ? 'Review base CV' : 'Setup'}
          </button>
        </div>
        {activePrepareTask && task && <PreparationStatus task={task}>
          {task.state === 'running' && <button type="button" className="apply-compact-action" disabled={busy} onClick={cancelTask}>Cancel</button>}
        </PreparationStatus>}
      </section>
    )}

    {activeTab === 'setup' && (
      <section className="apply-panel" aria-labelledby="prepare-documents-heading">
        <div className="preparation-card-head">
          <h2 id="prepare-documents-heading">{hasDocuments ? 'Preparation & options' : 'Prepare your application'}</h2>
          <span className="preparation-summary-pill">{language === 'de' ? 'Deutsch' : 'English'} · {mode === 'fast' ? 'Fast' : 'Full'}</span>
        </div>
        {preparationBody}
      </section>
    )}

    {(activeTab === 'cv' || activeTab === 'letter') && (
      <section className="apply-doc-pane" role="tabpanel" aria-labelledby={`apply-tab-${activeTab}`}>
        {!documentsLoaded ? (
          <div className="apply-panel skeleton-card" aria-busy="true">
            <span className="visually-hidden">Loading saved documents…</span>
            <div className="skeleton-row skeleton-row-between">
              <SkeletonBlock width={140} height={32} radius={8} />
              <SkeletonBlock width={110} height={32} radius={8} />
            </div>
            <SkeletonLine width="60%" height={14} />
            <SkeletonBlock height={320} radius={10} />
          </div>
        ) : activeDraft.body ? (
          <>
            {staleDocs && <div className="apply-inline-banner" role="status">
              <span className="apply-inline-banner-copy">
                <span className="apply-status-dot is-warn" aria-hidden="true" />
                <span>Inputs changed after these documents were written.</span>
              </span>
              <button type="button" className="apply-compact-action" disabled={!canPrepare} onClick={prepare}>Regenerate</button>
            </div>}
            {failedReviseForActiveDoc && task && <div className="apply-inline-banner is-error" role="alert">
              <span className="apply-inline-banner-copy">
                <span className="apply-status-dot is-error" aria-hidden="true" />
                <span>{taskErrorMessage(task) || 'Revision failed.'}</span>
              </span>
              <button type="button" className="apply-compact-action" disabled={!canRetryRevision}
                onClick={() => { if (retryVersion !== undefined && retryRevision) revise(retryRevision.document, retryRevisionIds, retryRevision.instruction, retryVersion) }}>
                Retry revision
              </button>
            </div>}
            {actionError && <p className="preparation-error" role="alert">{actionError}</p>}
            <TailoredDocument
              key={activeDocKind}
              kind={activeDocKind}
              draft={activeDraft}
              documentsUrl={documentsUrl}
              query={query}
              photoUrl={photoUrl}
              canRevise={canRevise}
              aiConnected={connected}
              revising={activeDocRevising}
              revisingCount={task?.revision?.unit_ids?.length ?? 1}
              onCancelRevise={cancelTask}
              onRevise={revise}
              task={task}
              dismissedOutput={dismissedOutput}
              dismissOutput={key => setDismissedOutput(current => [...current, key])}
            />
          </>
        ) : (
          <div className="apply-panel apply-empty-doc" role="status">
            <div className="apply-empty-doc-head">
              <div>
                <h2>{activeDocKind === 'cv' ? 'No tailored CV yet' : 'No tailored cover letter yet'}</h2>
                <p>Generate a tailored CV and cover letter for this role from your base CV.</p>
              </div>
              <span className="preparation-summary-pill">{language === 'de' ? 'Deutsch' : 'English'} · {mode === 'fast' ? 'Fast' : 'Full'}</span>
            </div>
            {activePrepareTask && task ? (
              <PreparationStatus task={task}>
                {task.state === 'running' && <button type="button" className="apply-compact-action" disabled={busy} onClick={cancelTask}>Cancel</button>}
              </PreparationStatus>
            ) : (
              <div className="apply-empty-doc-actions">
                <button type="button" className="primary-button" disabled={!canPrepare} onClick={prepare}>
                  {busy && !active ? 'Starting…' : 'Generate documents'}
                </button>
                <button type="button" className="apply-ghost-btn" onClick={() => selectTab('setup')}>
                  Options
                </button>
              </div>
            )}
          </div>
        )}
      </section>
    )}

    <div hidden={activeTab !== 'apply' && activeTab !== 'email'}>
      <ApplySessionPanel
        profileId={profile.id!}
        jobId={job.id}
        connected={connected}
        closed={closed}
        hasPostingUrl={Boolean(postingUrl)}
        postingUrl={postingUrl}
        view={activeTab === 'email' ? 'email' : 'form'}
        onSwitchView={next => selectTab(next === 'email' ? 'email' : 'apply')}
        onStatusChange={handleStatusChange}
        applied={applied}
        markingApplied={markingApplied}
        onMarkApplied={markApplied}
        onHandoffOpened={() => setHandedOff(true)}
        onBeforeSubmit={flushDrafts}
        documentsKey={[
          cv.draft ? `cv:${cv.draft.saved.version}:${cv.draft.saved.revision}` : '',
          letter.draft ? `letter:${letter.draft.saved.version}:${letter.draft.saved.revision}` : '',
          ...(profile.attachments ?? []).map(att => `att:${att.id}:${att.include_by_default ? 1 : 0}`),
        ].join('|')}
        pdfUrls={[cv, letter].flatMap((draft, index) => draft.draft ? [
          `${documentsUrl}/${index === 0 ? 'cv' : 'letter'}/pdf${query}&version=${draft.draft.saved.version}&revision=${draft.draft.saved.revision}`,
        ] : [])}
      />
    </div>
  </div>
}

function PreparationStatus({ task, children }: { task: Task; children: React.ReactNode }) {
  const active = isActive(task)
  const retryAt = task.next_attempt_at ? Date.parse(task.next_attempt_at) : NaN
  const eta = Number.isFinite(retryAt) ? Math.max(0, Math.ceil((retryAt - Date.now()) / 1000)) : null
  const stages = preparationStages(task.preparation?.mode)
  const stage = stages.find(step => step === task.stage)
  const stageIndex = stage ? stages.indexOf(stage) : -1
  const failedStage = stages.find(step => step === task.failed_stage)
  const isError = task.state === 'failed' || task.state === 'partial'
  const label = task.state === 'cancelling' ? 'Cancelling…'
    : task.state === 'cancelled' ? 'Cancelled'
      : task.state === 'partial' ? 'Preparation partially complete'
      : task.state === 'failed' ? (task.kind === 'revise' ? 'Revision failed' : 'Preparation failed')
        : task.stage === 'retry_wait' ? 'Waiting to retry'
          : task.stage === 'queued' ? 'Queued'
            : task.kind === 'revise' ? 'Revising selected sections'
              : task.stage === 'finalize' ? 'Saving documents'
                : stage === 'review' ? 'Reviewing documents'
                  : stage ? `Preparing ${LABELS[stage]}` : 'Starting preparation'
  return <div className={`generation-status${active ? ' is-running' : ''}${isError ? ' is-error' : ''}`}>
    <div className="generation-status-head">
      <div className="generation-status-title" role={isError ? 'alert' : 'status'}>
        <span className={`apply-status-dot${active ? ' is-live' : isError ? ' is-error' : ' is-warn'}`} aria-hidden="true" />
        <strong>{label}</strong>
      </div>
      {children}
    </div>
    {(task.attempts > 0 && task.kind !== 'legacy' || eta !== null || failedStage || task.error_code) && (
      <div className="generation-status-notes">
        {task.attempts > 0 && task.kind !== 'legacy' && <p>Attempt {task.attempts} of 3</p>}
        {eta !== null && <p>Next retry {eta > 0 ? `in about ${eta} seconds` : 'is due now'}.</p>}
        {failedStage && (task.state === 'partial' || task.state === 'failed' || task.stage === 'retry_wait')
          && <p>{LABELS[failedStage]} could not finish.{task.state === 'partial' && ' Your drafts are still available.'}</p>}
        {task.error_code && <p>{taskErrorMessage(task)}</p>}
      </div>
    )}
    {active && task.kind === 'prepare' && <ol className="generation-steps" aria-label="Preparation progress">
      {stages.map((step, index) => {
        const isCurrent = stage === step
        const isDone = task.stage === 'finalize' || (stageIndex >= 0 && index < stageIndex)
        return <li
          key={step}
          className={isDone ? 'is-done' : isCurrent ? 'is-current' : undefined}
          aria-current={isCurrent ? 'step' : undefined}
        >
          <span className="generation-step-mark" aria-hidden="true">{isDone ? '✓' : index + 1}</span>
          <span>{LABELS[step]}</span>
        </li>
      })}
    </ol>}
  </div>
}

type TailoredDocumentProps = {
  kind: DocumentKind
  draft: ReturnType<typeof useApplicationDraft>
  documentsUrl: string
  query: string
  photoUrl?: string
  canRevise: boolean
  aiConnected: boolean
  revising: boolean
  revisingCount: number
  onCancelRevise: () => void
  onRevise: (kind: DocumentKind, unitIds: string[], instruction: string, version: Version) => void
  task: Task | null
  dismissedOutput: string[]
  dismissOutput: (key: string) => void
}

function TailoredDocument({
  kind,
  draft,
  documentsUrl,
  query,
  photoUrl,
  canRevise,
  aiConnected,
  revising,
  revisingCount,
  onCancelRevise,
  onRevise,
  task,
  dismissedOutput,
  dismissOutput,
}: TailoredDocumentProps) {
  const [reloading, setReloading] = useState(false)
  const [error, setError] = useState('')
  const [findingEdit, setFindingEdit] = useState<{ finding: Finding; original: string; text: string }>()
  const [pdfBusy, setPdfBusy] = useState(false)
  const [pdfError, setPdfError] = useState('')
  const [pdfRetryVersion, setPdfRetryVersion] = useState<number>()
  const [acceptedSuggestionUnits, setAcceptedSuggestionUnits] = useState<string[]>([])
  const downloadController = useRef<AbortController | null>(null)
  useEffect(() => () => {
    downloadController.current?.abort()
  }, [])

  const url = `${documentsUrl}/${kind}`
  const taskId = task?.id
  useEffect(() => {
    setAcceptedSuggestionUnits([])
  }, [taskId, kind])

  if (!draft.body || !draft.draft) return null
  const { body } = draft
  const { saved } = draft.draft
  const unsettled = draft.dirty || draft.saving || draft.conflict
  const readOnly = reloading || Boolean(draft.draft.held)
  const outputKey = `${task?.id}:${kind}`
  const showOutput = !dismissedOutput.includes(outputKey) && !isActive(task)
  const revision = showOutput && task?.state === 'completed' && task.kind === 'revise' ? task.result as Revision | undefined : undefined

  const multiSuggestion: MultiUnitSuggestion | null = (() => {
    if (!revision || revision.document !== kind || revision.applied) return null
    const rawItems = revision.revisions && revision.revisions.length > 0
      ? revision.revisions
      : [{
          unit_id: revision.unit_id,
          original_text: revision.original_text,
          text: revision.text,
          findings: revision.findings,
        }]
    const pendingItems = rawItems
      .filter(item => !acceptedSuggestionUnits.includes(item.unit_id))
      .map(item => {
        const currentUnit = findUnitById(body, item.unit_id)
        if (!currentUnit || currentUnit.text === item.text) return null
        const canAccept = !readOnly && currentUnit.text === item.original_text && saved.revision === revision.base_revision
        return {
          unitId: item.unit_id,
          originalText: item.original_text,
          text: item.text,
          notes: (item.findings ?? []).map(finding => finding.message),
          canAccept,
          onAccept: () => {
            if (!canAccept) return
            draft.edit(updateUnitText(body, item.unit_id, item.text))
            const nextAccepted = [...acceptedSuggestionUnits, item.unit_id]
            setAcceptedSuggestionUnits(nextAccepted)
            if (nextAccepted.length >= rawItems.length) dismissOutput(outputKey)
          },
        }
      })
      .filter((item): item is NonNullable<typeof item> => item !== null)
    if (pendingItems.length === 0) return null
    const acceptable = pendingItems.filter(item => item.canAccept)
    return {
      items: pendingItems,
      canAcceptAll: acceptable.length > 0 && acceptable.length === pendingItems.length,
      onAcceptAll: () => {
        if (acceptable.length === 0) return
        draft.edit(applyUnitUpdates(body, acceptable.map(item => ({ unitId: item.unitId, text: item.text }))))
        dismissOutput(outputKey)
      },
      onDismiss: () => dismissOutput(outputKey),
    }
  })()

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
    {draft.error && <div className="apply-inline-banner is-error">
      <span>{draft.error}</span>
      <button type="button" disabled={draft.saving} onClick={() => void draft.save()}>Retry save</button>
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
    {pdfBusy && <p className="apply-pdf-status" role="status">Rendering PDF…</p>}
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
    <DocumentEditor
      value={body}
      onChange={draft.edit}
      photoUrl={photoUrl}
      findings={draft.findings}
      saving={draft.saving ? 'saving' : draft.error ? 'error' : unsettled ? 'idle' : 'saved'}
      saveError={draft.error}
      readOnly={readOnly}
      showCopyText
      onDownloadPdf={() => void download()}
      downloadDisabled={unsettled || pdfBusy}
      aiConnected={aiConnected}
      revising={revising}
      revisingCount={revisingCount}
      onCancelRevise={onCancelRevise}
      onImproveUnits={(unitIds, text) => {
        setFindingEdit(undefined)
        const validIds = unitIds.filter(uid => findUnitById(body, uid))
        if (canRevise && !unsettled && validIds.length > 0) onRevise(kind, validIds, text, saved)
      }}
      improveDisabled={!canRevise || unsettled}
      suggestion={multiSuggestion}
      onDismissFinding={draft.dismiss}
      onApplyFinding={finding => {
        const unit = finding.unit_id && findUnitById(body, finding.unit_id)
        if (unit) {
          setFindingEdit({ finding, original: unit.text, text: unit.text })
        }
      }}
    />
  </>
}
