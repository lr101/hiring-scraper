import { useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { invalidateCache } from './apiCache'
import { saveStage } from './StageSelect'
import { NOT_YET_APPLIED, type Application, type ApplicationStatus } from './applications'
import { pollDocumentPdf, taskErrorMessage } from './applicationDocuments'
import type { Task } from './applicationDocuments'
import { buildJobApplyHref } from './navigation'
import { documentCopy, documentLabel, jobNegativeStageAction } from './journeyModel'
import type { DocumentStatus } from './journeyModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const POLL_MS = 2000
const KIND_LABELS = { cv: 'CV', letter: 'Cover letter' } as const
type Kind = keyof typeof KIND_LABELS

const isRunning = (task: Task | null) => task?.state === 'running' || task?.state === 'cancelling'

function taskLabel(task: Task) {
  if (task.state === 'cancelling') return 'Cancelling…'
  if (task.stage === 'queued') return 'Queued…'
  if (task.stage === 'retry_wait') return 'Waiting to retry…'
  if (task.stage === 'cv') return 'Writing CV…'
  if (task.stage === 'letter') return 'Writing cover letter…'
  if (task.stage === 'review') return 'Reviewing documents…'
  if (task.stage === 'finalize') return 'Saving documents…'
  return 'Generating…'
}

async function readTask(response: Response): Promise<Task | null> {
  const data = await response.json().catch(() => null) as { task?: Task | null; detail?: unknown } | null
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Radius could not start the documents. Try again.')
  return data?.task ?? null
}

/**
 * Document status for one application, with the action to (re)generate in place.
 * Generation runs on the server; this polls its task so progress shows live without leaving the page.
 */
export default function DocumentsPanel({ profileId, jobId, documents, jobOpen, status, onApplied, compact = false, leadingActions }: {
  profileId: number
  jobId: number
  documents: DocumentStatus | undefined
  jobOpen: boolean
  /** The application's stage; controls quick stage buttons ("Mark as applied", "Mark as not interested" / "Mark as rejected"). */
  status?: ApplicationStatus
  onApplied?: (application: Application) => void
  /** Compact unified footer bar for Journey expanded rows: "PDFs & copy" sits last so its tray opens directly underneath. */
  compact?: boolean
  leadingActions?: ReactNode
}) {
  const [savingStage, setSavingStage] = useState<ApplicationStatus | null>(null)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [task, setTask] = useState<Task | null>(null)
  const [polling, setPolling] = useState(documents?.state === 'generating')
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState('')
  const [pdfBusy, setPdfBusy] = useState<Kind | null>(null)
  const pdfAbort = useRef<AbortController | null>(null)
  const state = documents?.state ?? 'none'
  const running = isRunning(task) || (polling && !task)

  const refreshViews = useCallback(() => {
    invalidateCache(key => key.startsWith(`${API}/api/v1/applications?`) || key.startsWith(`${API}/api/v1/jobs/${jobId}`))
  }, [jobId])

  useEffect(() => { if (documents?.state === 'generating') setPolling(true) }, [documents?.state])

  useEffect(() => {
    if (!polling) return
    let stopped = false
    let timer = 0
    const tick = async () => {
      try {
        const next = await readTask(await fetch(
          `${API}/api/v1/profiles/${profileId}/application-documents/task?job_id=${jobId}`, { cache: 'no-store' }))
        if (stopped) return
        setTask(next)
        if (!isRunning(next)) {
          setPolling(false)
          refreshViews()
          return
        }
      } catch (reason) {
        if (!stopped) setError(reason instanceof Error ? reason.message : 'Could not read the generation status.')
      }
      if (!stopped) timer = window.setTimeout(() => void tick(), POLL_MS)
    }
    void tick()
    return () => { stopped = true; window.clearTimeout(timer) }
  }, [polling, profileId, jobId, refreshViews])

  useEffect(() => () => pdfAbort.current?.abort(), [])

  async function generate() {
    if (starting || running) return
    setStarting(true)
    setError('')
    try {
      const started = await readTask(await fetch(`${API}/api/v1/profiles/${profileId}/application-documents/prepare`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: jobId, language: documents?.language ?? 'en', mode: 'full' }),
      }))
      setTask(started)
      setPolling(true)
      refreshViews()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Radius could not start the documents. Try again.')
    } finally {
      setStarting(false)
    }
  }

  async function openPdf(kind: Kind, version: number) {
    pdfAbort.current?.abort()
    const controller = new AbortController()
    pdfAbort.current = controller
    // Open the tab during the click so pop-up blockers allow it, then load the PDF into it.
    const tab = window.open('', '_blank')
    tab?.document.write('<title>Rendering PDF…</title><p style="font-family:sans-serif">Rendering PDF…</p>')
    setPdfBusy(kind)
    setError('')
    try {
      const file = await pollDocumentPdf(
        `${API}/api/v1/profiles/${profileId}/application-documents/${kind}/pdf?job_id=${jobId}&version=${version}`,
        controller.signal)
      const url = URL.createObjectURL(file)
      if (tab && !tab.closed) tab.location.href = url
      else window.location.assign(url)
      window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
    } catch (reason) {
      tab?.close()
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : 'Could not render the PDF.')
    } finally {
      if (pdfAbort.current === controller) setPdfBusy(null)
    }
  }

  async function updateStage(next: ApplicationStatus) {
    if (savingStage !== null) return
    setSavingStage(next)
    setError('')
    try {
      onApplied?.(await saveStage(profileId, jobId, next))
    } catch (reason) {
      const fallback = next === 'waiting_for_reply'
        ? 'Could not mark this application as sent.'
        : next === 'rejected'
          ? 'Could not mark this application as rejected.'
          : 'Could not mark this role as not interested.'
      setError(reason instanceof Error ? reason.message : fallback)
    } finally {
      setSavingStage(null)
    }
  }

  const failedTask = task && (task.state === 'failed' || task.state === 'partial') ? task : null
  const shownState = running ? 'generating' : failedTask ? 'failed' : state
  const action = running ? null
    : shownState === 'failed' ? 'Retry'
      : shownState === 'outdated' ? 'Update'
        : shownState === 'partial' ? 'Complete'
          : shownState === 'none' && jobOpen ? 'Generate'
            : null
  const versions = documents?.versions ?? {}
  const pdfs = (['cv', 'letter'] as const).filter(kind => versions[kind])
  const canMarkApplied = status !== undefined && NOT_YET_APPLIED.has(status) && pdfs.length > 0 && !running
  const negativeAction = jobNegativeStageAction(status)
  const editDocsHref = buildJobApplyHref(jobId, profileId, typeof window !== 'undefined' ? window.location?.search ?? '' : '')
  const hasCopy = !running && Boolean(versions.letter)

  if (compact) {
    const compactActionLabel = action === 'Generate' ? 'Generate docs'
      : action === 'Update' ? 'Update docs'
        : action === 'Retry' ? 'Retry docs'
          : action === 'Complete' ? 'Complete docs'
            : action
    return <div className="documents-panel is-compact" aria-live="polite">
      {shownState === 'outdated' && !running && <p className="documents-panel-note">Documents are outdated — profile or posting changed.</p>}
      {failedTask && <p className="documents-panel-note is-error">{taskErrorMessage(failedTask) || failedTask.error || 'Generation failed.'}</p>}
      {!failedTask && !running && state === 'failed' && documents?.error && <p className="documents-panel-note is-error">{documents.error}</p>}
      {error && <p className="documents-panel-note is-error" role="alert">{error}</p>}

      <nav className="journey2-action-bar" aria-label="Job actions">
        {leadingActions}
        {running ? (
          <span className="journey2-status-pill">
            <span className="documents-spinner" aria-hidden="true" />
            {task ? taskLabel(task) : 'Generating…'}
          </span>
        ) : pdfs.length > 0 ? (
          <button type="button" className={`journey2-button${drawerOpen ? ' is-open' : ''}`}
            aria-expanded={drawerOpen} onClick={() => setDrawerOpen(open => !open)}>
            {hasCopy ? 'PDFs & copy' : 'PDFs'} {drawerOpen ? '▴' : '▾'}
          </button>
        ) : compactActionLabel ? (
          <button type="button" className="journey2-button" disabled={starting} onClick={() => void generate()}>
            {starting ? 'Starting…' : compactActionLabel}
          </button>
        ) : null}
      </nav>

      {!running && pdfs.length > 0 && drawerOpen && (
        <div className="documents-tray">
          <div className="documents-tray-group">
            <h4 className="documents-tray-heading">PDFs</h4>
            <div className="documents-tray-row">
              {pdfs.map(kind => <button type="button" key={kind} className="documents-panel-btn" disabled={pdfBusy === kind}
                onClick={() => void openPdf(kind, versions[kind]!)}>
                {pdfBusy === kind ? 'Rendering…' : `${kind === 'cv' ? 'CV' : 'Cover letter'} PDF ↗`}
              </button>)}
              {action && <button type="button" className="documents-panel-action" disabled={starting} onClick={() => void generate()}>
                {starting ? 'Starting…' : action}
              </button>}
            </div>
          </div>
          {hasCopy && (
            <div className="documents-tray-group">
              <h4 className="documents-tray-heading">Copy</h4>
              <CopyDetails profileId={profileId} jobId={jobId} letterVersion={versions.letter!} showLabel={false} />
            </div>
          )}
        </div>
      )}
    </div>
  }

  return <div className="documents-panel" aria-live="polite">
    <p className={`documents-panel-status tone-${documentCopy[shownState].tone}`}>
      {running && <span className="documents-spinner" aria-hidden="true" />}
      {running ? (task ? taskLabel(task) : 'Generating…') : documentLabel(documents && { ...documents, state: shownState })}
      {!running && documents?.hand_edited && state !== 'none' ? ' · edited' : ''}
      {action && <button type="button" className={`documents-panel-action${shownState === 'none' ? ' is-primary' : ''}`}
        disabled={starting} onClick={() => void generate()}>
        {starting ? 'Starting…' : action === 'Generate' ? 'Generate documents' : action}
      </button>}
    </p>
    {shownState === 'none' && action && <p className="documents-panel-note">Radius writes a CV and cover letter for this job. You can review them before applying.</p>}
    {shownState === 'outdated' && !running && <p className="documents-panel-note">Your profile or the posting changed after these were written.</p>}
    {failedTask && <p className="documents-panel-note is-error">{taskErrorMessage(failedTask) || failedTask.error || 'Generation failed.'}</p>}
    {!failedTask && !running && state === 'failed' && documents?.error && <p className="documents-panel-note is-error">{documents.error}</p>}
    {error && <p className="documents-panel-note is-error" role="alert">{error}</p>}
    <div className="documents-panel-links">
      {pdfs.map(kind => <button type="button" key={kind} className="documents-panel-btn" disabled={pdfBusy === kind}
        onClick={() => void openPdf(kind, versions[kind]!)}>
        {pdfBusy === kind ? `Rendering ${KIND_LABELS[kind]}…` : `${KIND_LABELS[kind]} PDF ↗`}
      </button>)}
      <a className="documents-panel-btn" href={editDocsHref}>Edit documents</a>
    </div>
    {!running && versions.letter && <CopyDetails profileId={profileId} jobId={jobId} letterVersion={versions.letter} />}
    {(canMarkApplied || negativeAction) && <div className="documents-panel-footer">
      {canMarkApplied && <button type="button" className="documents-panel-applied" disabled={savingStage !== null}
        onClick={() => void updateStage('waiting_for_reply')}>
        {savingStage === 'waiting_for_reply' ? 'Saving…' : 'Mark as applied'}
      </button>}
      {negativeAction && <button type="button" className="documents-panel-dismiss" disabled={savingStage !== null}
        onClick={() => void updateStage(negativeAction.status)}>
        {savingStage === negativeAction.status ? 'Saving…' : negativeAction.label}
      </button>}
    </div>}
  </div>
}

type ApplyDetails = { subject: string; email_body: string; letter_text: string; contact_email: string | null }
type CopyField = 'contact_email' | 'subject' | 'email_body' | 'letter_text'
const COPY_LABELS: Record<CopyField, string> = {
  contact_email: 'Email address', subject: 'Subject', email_body: 'Email text', letter_text: 'Letter text',
}

/** One-click copies of what an employer's form or mail needs, from the latest documents. */
function CopyDetails({ profileId, jobId, letterVersion, showLabel = true }: {
  profileId: number
  jobId: number
  letterVersion: number
  showLabel?: boolean
}) {
  const [details, setDetails] = useState<ApplyDetails | null>(null)
  const [copied, setCopied] = useState<CopyField | null>(null)
  const [failed, setFailed] = useState('')

  // Loaded up front so the click copies straight away; browsers refuse slow clipboard writes.
  useEffect(() => {
    const controller = new AbortController()
    setDetails(null)
    fetch(`${API}/api/v1/profiles/${profileId}/apply-details?job_id=${jobId}`, { signal: controller.signal })
      .then(response => response.ok ? response.json() as Promise<ApplyDetails> : Promise.reject(new Error()))
      .then(setDetails)
      .catch(() => { if (!controller.signal.aborted) setFailed('Copy texts are unavailable right now.') })
    return () => controller.abort()
  }, [profileId, jobId, letterVersion])

  useEffect(() => {
    if (!copied) return
    const timer = window.setTimeout(() => setCopied(null), 1800)
    return () => window.clearTimeout(timer)
  }, [copied])

  async function copy(field: CopyField) {
    const text = details?.[field]
    if (!text) return
    try {
      await navigator.clipboard.writeText(text)
      setFailed('')
      setCopied(field)
    } catch {
      setFailed('Your browser blocked the clipboard.')
    }
  }

  if (failed && !details) return <p className="documents-panel-note">{failed}</p>
  const fields = (Object.keys(COPY_LABELS) as CopyField[]).filter(field => !details || details[field])
  return <div className={`documents-copy${showLabel ? '' : ' is-bare'}`}>
    {showLabel && <span className="documents-copy-label">Copy</span>}
    {fields.map(field => <button type="button" key={field} disabled={!details}
      className={copied === field ? 'is-copied' : ''} title={field === 'contact_email' ? details?.contact_email ?? undefined : undefined}
      onClick={() => void copy(field)}>{copied === field ? 'Copied ✓' : COPY_LABELS[field]}</button>)}
    {failed && <span className="documents-panel-note is-error" role="alert">{failed}</span>}
  </div>
}
